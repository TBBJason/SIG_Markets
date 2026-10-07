"""Place, list and cancel real SIG orders. Needs a key with the `trade` scope.

    python -m pipeline.trade plan --file plan.csv            # show what WOULD be sent
    python -m pipeline.trade plan --file plan.csv --confirm   # actually send it
    python -m pipeline.trade orders                           # resting orders
    python -m pipeline.trade cancel --order 1001
    python -m pipeline.trade cancel-all [--exchange 1076]
    python -m pipeline.trade positions                        # holdings + P&L
    python -m pipeline.trade close --exchange 1076 [--quantity 50] [--limit 0.92] --confirm
    python -m pipeline.trade close --exchange 1076,1081,1090 --confirm   # several at once
    python -m pipeline.trade close --all [--min-value 100] [--slippage 0.02] --confirm
    python -m pipeline.trade close --profitable [--min-profit 25] --confirm  # winners only

This module does NOT decide anything. It reads a plan CSV written by
`python -m pipeline.size --csv plan.csv`, so the numbers you review are
exactly the numbers that get sent. If you want different sizes, re-run `size`.

Safety rules, in order of importance
------------------------------------
1. Nothing is sent without --confirm. The default prints the exact payloads.
2. Every order is a LIMIT order at the plan's own limit price. Never a market
   order: the plan's edge assumes you don't pay worse than that price.
3. Prices are rounded DOWN to SIG's 0.005 tick (off-tick is rejected
   outright). Rounding down can mean no fill; rounding up would mean paying
   more than the plan allowed, which silently deletes the edge.
4. `price` is SIDE-RELATIVE: for a NO order it's the cost per NO share. That's
   exactly the plan's `limit_cost` column, so no conversion happens here.
5. Every order carries an idempotencyKey derived from the plan's contents plus
   the row. Re-running the same plan REPLAYS the stored result instead of
   double-placing — so an interrupted run is safe to repeat. Changing the plan
   changes the keys, which is what you want.
6. --max-spend aborts before sending anything if the plan's total cost exceeds
   it, and the run also stops if the tournament's cash can't cover the plan.
7. Results are appended to orders_sent.csv (order ids, fills, errors) so there
   is a local record independent of the API.
8. `close` selects only on FACTS the exchange reports — which ids you named,
   or the sign of unrealized P&L (`--profitable`). It will not select on edge,
   and there is no "raise N of cash" mode: deciding which edge to give up is a
   sizing judgement and this module deliberately makes none. The dry run
   prints per-position proceeds and a total so you can choose the subset.

   Note what `--profitable` actually is. "Sell the winners" is a rule about
   your own entry price, and the market has no memory of it: a contract at
   0.92 is worth 0.92 whether you paid 0.80 or 0.96. Harvesting gains while
   holding losers is the disposition effect, and in a prediction market it is
   backwards more often than not — a position that moved your way did so
   because the odds improved, which is frequently the one you should keep.
   `pipeline.size` is the thing that knows whether edge remains. Use this when
   you want cash or want out, not as a strategy.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import sys
import time
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from pathlib import Path
from typing import List, Tuple

from config import SIG_TOURNAMENT
from pipeline.pricing import to_decimal
from pipeline.sources import sig

ONE = Decimal(1)
TICK = Decimal("0.005")
MIN_PRICE, MAX_PRICE = Decimal("0.005"), Decimal("0.995")
SENT_LOG = Path("orders_sent.csv")
PAUSE_SECONDS = 0.25   # be polite; order endpoints are rate limited per key


def to_tick(price: Decimal, side_is_buy: bool = True) -> Decimal:
    """Snap to SIG's 0.005 tick. A buy rounds DOWN (never pay more than
    planned); a sell rounds UP (never accept less)."""
    rounding = ROUND_DOWN if side_is_buy else ROUND_UP
    snapped = (price / TICK).quantize(Decimal("1"), rounding=rounding) * TICK
    return min(max(snapped, MIN_PRICE), MAX_PRICE)


def sell_levels(book: dict, side: str) -> List[Tuple[Decimal, Decimal]]:
    """Levels you can SELL `side` into, as (proceeds per share, qty), best first.

    Selling YES shares hits the resting YES bids. Selling NO shares hits the
    resting YES asks, because a YES ask at `a` is the same order as a NO bid
    at 1 - a — so proceeds per NO share are 1 - a, which is side-relative and
    directly comparable to the plan's `limit_cost`.

    Derived from the bids/asks arrays rather than the response's bestBid /
    bestAsk scalars: the arrays are what pipeline.size already reads, so they
    are known to be present on this endpoint.
    """
    if side == "yes":
        raw = [(to_decimal(b.get("price")), to_decimal(b.get("quantity")))
               for b in book.get("bids") or []]
    else:
        raw = [(to_decimal(a.get("price")), to_decimal(a.get("quantity")))
               for a in book.get("asks") or []]
        raw = [(None if p is None else ONE - p, q) for p, q in raw]
    levels = [(p, q) for p, q in raw if p is not None and q and 0 < p < 1]
    return sorted(levels, reverse=True)   # best proceeds first


def walk_sell(levels: List[Tuple[Decimal, Decimal]], qty: Decimal,
              floor_price: Decimal) -> Tuple[Decimal, Decimal]:
    """(shares fillable, gross proceeds) selling `qty` with a limit of floor_price.

    This is the number that matters for a liquidation and the one a single
    best-bid quote hides: a limit AT the best bid only trades against the
    shares resting AT that level. Dumping 5,000 shares into a 50-share bid
    raises 50 shares' worth of cash and leaves the rest resting.
    """
    filled, proceeds = Decimal(0), Decimal(0)
    for price, available in levels:
        if price < floor_price or filled >= qty:
            break
        take = min(available, qty - filled)
        filled += take
        proceeds += take * price
    return filled, proceeds


def plan_rows(path: Path) -> List[dict]:
    with path.open(newline="") as f:
        rows = list(csv.DictReader(f))
    required = {"exchange_id", "side", "shares", "limit_cost"}
    missing = required - set(rows[0] if rows else {})
    if missing:
        raise SystemExit(f"{path}: missing columns {sorted(missing)} — regenerate with "
                         f"`python -m pipeline.size --csv {path}`")
    return rows


def plan_fingerprint(path: Path) -> str:
    """Hash of the plan file, so idempotency keys are stable for THIS plan
    and different for any edited one."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def idempotency_key(fingerprint: str, row: dict, price: Decimal, qty: int) -> str:
    body = f"{fingerprint}|{row['exchange_id']}|{row['side']}|{qty}|{price}"
    return "pe-" + hashlib.sha256(body.encode()).hexdigest()[:32]


def log_sent(records: List[dict]) -> None:
    cols = ["sent_at", "exchange_id", "question_key", "side", "action", "quantity", "price",
            "idempotency_key", "order_id", "open", "remaining", "status", "detail"]
    new = not SENT_LOG.exists()
    with SENT_LOG.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, lineterminator="\n")
        if new:
            w.writeheader()
        for r in records:
            w.writerow({c: r.get(c, "") for c in cols})


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def cmd_plan(client: sig.SigClient, slug: str, tid: str, args) -> int:
    path = Path(args.file)
    rows = plan_rows(path)
    fingerprint = plan_fingerprint(path)
    cash = Decimal(str((client.tournament(slug) or {}).get("myBalance") or 0))

    prepared, total = [], Decimal(0)
    for r in rows:
        qty = int(Decimal(r["shares"]))
        if qty <= 0:
            continue
        planned = Decimal(r["limit_cost"])
        price = to_tick(planned, side_is_buy=True)
        cost = price * qty
        total += cost
        prepared.append({"row": r, "qty": qty, "price": price, "planned": planned, "cost": cost})

    if not prepared:
        print(f"{path} has no rows with shares > 0.")
        return 0

    print(f"plan {path} ({fingerprint}), {len(prepared)} orders, at most {total:.2f} "
          f"of {cash:.2f} cash\n")
    print(f"{'question':28} {'exch':>6} {'side':4} {'qty':>7} {'planned':>8} {'sent':>7} {'cost':>9}")
    for p in prepared:
        r = p["row"]
        shaved = "" if p["price"] == p["planned"] else "  <- rounded down to tick"
        print(f"{r.get('question_key', '')[:28]:28} {r['exchange_id']:>6} {r['side'].upper():4} "
              f"{p['qty']:>7} {p['planned']:>8} {p['price']:>7} {p['cost']:>9.2f}{shaved}")

    max_spend = Decimal(str(args.max_spend)) if args.max_spend is not None else None
    if max_spend is not None and total > max_spend:
        print(f"\nABORT: plan costs {total:.2f}, above --max-spend {max_spend:.2f}.")
        return 1
    if total > cash:
        print(f"\nABORT: plan costs {total:.2f}, more than the {cash:.2f} cash in the tournament.")
        return 1
    if not args.confirm:
        print("\nDRY RUN: nothing sent. Re-run with --confirm to place these as limit orders.")
        return 0

    print(f"\nsending {len(prepared)} limit orders...")
    records, placed, failed = [], 0, 0
    for p in prepared:
        r = p["row"]
        key = idempotency_key(fingerprint, r, p["price"], p["qty"])
        rec = {"sent_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "exchange_id": r["exchange_id"], "question_key": r.get("question_key", ""),
               "side": r["side"], "action": "buy", "quantity": p["qty"], "price": p["price"],
               "idempotency_key": key}
        try:
            resp = client.place_order(idempotency_key=key, exchange_id=r["exchange_id"],
                                      side=r["side"], action="buy", quantity=p["qty"],
                                      price=float(p["price"]), tournament_id=tid)
            rec.update({"order_id": resp.get("orderId"), "open": resp.get("open"),
                        "remaining": resp.get("remainingQuantity"), "status": "ok"})
            filled = p["qty"] - Decimal(str(resp.get("remainingQuantity") or 0))
            print(f"  ok   {r['exchange_id']:>6} {r['side'].upper():4} order "
                  f"{resp.get('orderId')} open={resp.get('open')} filled≈{filled}")
            placed += 1
        except sig.SigError as exc:
            rec.update({"status": f"error {exc.code}", "detail": str(exc)[:200]})
            print(f"  FAIL {r['exchange_id']:>6} {r['side'].upper():4} {exc}", file=sys.stderr)
            failed += 1
            if exc.code in ("INSUFFICIENT_SCOPES", "ACCOUNT_BANNED", "FORBIDDEN"):
                print("  stopping: this is a key/permission problem, not a per-order one.",
                      file=sys.stderr)
                records.append(rec)
                break
        records.append(rec)
        time.sleep(PAUSE_SECONDS)

    log_sent(records)
    print(f"\n{placed} placed, {failed} failed. Recorded in {SENT_LOG}.")
    print("Check resting orders with `python -m pipeline.trade orders`.")
    return 1 if failed else 0


def cmd_orders(client: sig.SigClient, slug: str, tid: str, args) -> int:
    orders = client.list_orders(tid, status=args.status, exchange_id=args.exchange)
    if not orders:
        print(f"no {args.status} orders.")
        return 0
    print(f"{'id':>8} {'exch':>6} {'side':4} {'action':6} {'qty':>7} {'limit':>6} {'open':>5}")
    for o in orders:
        print(f"{o.get('id'):>8} {o.get('exchangeId'):>6} {o.get('side', ''):4} "
              f"{o.get('action', ''):6} {o.get('quantity'):>7} "
              f"{str(o.get('priceLimit')):>6} {str(o.get('open')):>5}")
    print(f"\n{len(orders)} {args.status} order(s).")
    return 0


def cmd_cancel(client: sig.SigClient, slug: str, tid: str, args) -> int:
    if not args.confirm:
        print(f"DRY RUN: would cancel order {args.order}. Re-run with --confirm.")
        return 0
    client.cancel_order(args.order)
    print(f"cancelled order {args.order}.")
    return 0


def cmd_cancel_all(client: sig.SigClient, slug: str, tid: str, args) -> int:
    scope = f"exchange {args.exchange}" if args.exchange else "the whole tournament"
    if not args.confirm:
        n = len(client.list_orders(tid, "open", args.exchange))
        print(f"DRY RUN: would cancel {n} open order(s) in {scope}. Re-run with --confirm.")
        return 0
    resp = client.cancel_all(tid, args.exchange)
    print(f"cancel-all for {scope}: {resp}")
    print("Confirm nothing is left resting with `python -m pipeline.trade orders` before re-quoting.")
    return 0


def cmd_positions(client: sig.SigClient, slug: str, tid: str, args) -> int:
    data = client.positions(slug)
    rows = [p for p in data.get("positions", []) if not p.get("settled")]
    if not rows:
        print("no open positions.")
    else:
        print(f"{'exch':>6} {'option':10} {'qty':>8} {'avg':>7} {'now':>7} {'value':>10} "
              f"{'unreal':>9}  market")
        for p in sorted(rows, key=lambda p: -abs(float(p.get("marketValue") or 0))):
            print(f"{p['exchangeId']:>6} {str(p.get('option'))[:10]:10} {p['quantity']:>8} "
                  f"{p.get('avgCost'):>7} {str(p.get('currentPrice')):>7} "
                  f"{p.get('marketValue'):>10} {p.get('unrealizedPnl'):>9}  "
                  f"{str(p.get('marketTitle'))[:48]}")
    s = data.get("summary") or {}
    print(f"\nvalue {s.get('totalMarketValue')}  cost {s.get('totalCostBasis')}  "
          f"unrealized {s.get('totalUnrealizedPnl')}")
    print("quantity > 0 means YES shares, < 0 means NO shares.")
    return 0


def position_pnl(pos: dict) -> Tuple[Optional[Decimal], Optional[Decimal]]:
    """(paper unrealized P&L, cost per share) for a position. Side-agnostic.

    Cost per share is DERIVED as (marketValue - unrealizedPnl) / |quantity|
    rather than read from avgCost, and that choice is load-bearing.

    The obvious test for "in the green" is currentPrice > avgCost. It is a trap
    for NO positions. SIG reports prices as YES prices, so a NO position bought
    at 0.855 per NO share sits in a market whose currentPrice reads 0.145; if
    YES then falls to 0.12 the position is UP, while 0.12 > 0.855 says it is
    down. Nothing in the API docs pins down whether avgCost follows the YES
    convention or the side-relative one, and guessing wrong does not merely
    mislabel — it selects and sells exactly the losers instead of the winners.

    So lean on the identity the API's own summary confirms,
    marketValue = costBasis + unrealizedPnl, which holds whichever side you
    hold and needs no price convention at all. unrealizedPnl is signed by the
    exchange and is the authority on green vs red.
    """
    pnl = to_decimal(pos.get("unrealizedPnl"))
    mv = to_decimal(pos.get("marketValue"))
    qty = to_decimal(pos.get("quantity"))
    if pnl is None or mv is None or not qty:
        return pnl, None
    return pnl, (mv - pnl) / abs(qty)


def _num(x: str) -> int:
    return int(x) if x.isdigit() else 0


def _resolve_targets(positions: List[dict], args) -> Tuple[List[str], List[str]]:
    """(exchange ids to close, complaints) for --all / --profitable / --exchange."""
    by_id = {str(p["exchangeId"]): p for p in positions}
    if args.all:
        return sorted(by_id, key=_num), []
    if args.profitable:
        green, blind = [], []
        for xid, pos in by_id.items():
            pnl, _ = position_pnl(pos)
            if pnl is None:
                blind.append(f"{xid}: no unrealizedPnl reported, so green and red are "
                             f"indistinguishable; close it by id if you want out")
            elif pnl > 0:
                green.append(xid)
        return sorted(green, key=_num), blind
    wanted = [e for e in str(args.exchange or "").replace(",", " ").split() if e]
    unknown = [e for e in wanted if e not in by_id]
    return [e for e in wanted if e in by_id], [
        f"{e}: no open position" for e in unknown]


def _signed(x: Optional[Decimal]) -> str:
    return "        -" if x is None else f"{x:+9.2f}"


def cmd_close(client: sig.SigClient, slug: str, tid: str, args) -> int:
    """Sell out of one or many positions. Exiting YES shares is a SELL on side=yes.

    One order per position, each a limit sell, each logged. The dry run walks
    every book so the proceeds total is what the depth can actually absorb,
    not what the top of the book advertises.
    """
    data = client.positions(slug)
    open_pos = [p for p in data.get("positions", [])
                if not p.get("settled") and p.get("quantity")]
    if not open_pos:
        print("no open positions to close.")
        return 1

    targets, complaints = _resolve_targets(open_pos, args)
    for c in complaints:
        print(c, file=sys.stderr)
    if not targets:
        return 1

    # --quantity and --limit are per-contract numbers. Applying one limit price
    # across several different contracts is meaningless, so refuse rather than
    # guess: 0.92 might be a bargain on one book and a giveaway on the next.
    if len(targets) > 1 and (args.quantity or args.limit is not None):
        print("--quantity/--limit apply to a single position; drop them or pass one "
              "--exchange. For several positions use --slippage to shade every limit "
              "below its own best bid.", file=sys.stderr)
        return 1

    by_id = {str(p["exchangeId"]): p for p in open_pos}
    slip = Decimal(str(args.slippage or 0))
    min_value = Decimal(str(args.min_value or 0))
    min_profit = None if args.min_profit is None else Decimal(str(args.min_profit))
    legs, skipped = [], []

    for xid in targets:
        pos = by_id[xid]
        qty_held = Decimal(str(pos["quantity"]))
        side = "yes" if qty_held > 0 else "no"
        want = Decimal(min(Decimal(str(args.quantity)), abs(qty_held))) if args.quantity \
            else abs(qty_held)
        want = Decimal(int(want))
        levels = sell_levels(client.orderbook(xid, tid, depth=args.depth), side)

        if args.limit is not None:
            price = to_tick(Decimal(str(args.limit)), side_is_buy=False)
        elif levels:
            # Rounded UP even after the slippage shave: the limit is the least
            # you will accept, so a tick of ambiguity should favour you.
            price = to_tick(levels[0][0] - slip, side_is_buy=False)
        else:
            skipped.append(f"{xid}: nothing resting on the {side.upper()} side; "
                           f"pass --limit to leave an offer out there")
            continue

        fillable, proceeds = walk_sell(levels, want, price)
        if proceeds < min_value:
            skipped.append(f"{xid}: would raise {proceeds:.2f}, under --min-value "
                           f"{min_value:.2f}")
            continue

        # Paper P&L is the exchange's mark on the whole position. Realizable
        # P&L is what the shares that would actually FILL are worth minus what
        # they cost — the only one of the two you can spend.
        paper, cost_per_share = position_pnl(pos)
        real = None if cost_per_share is None else proceeds - cost_per_share * fillable
        if min_profit is not None:
            if real is None:
                skipped.append(f"{xid}: cannot compute realizable P&L (incomplete position "
                               f"data), so --min-profit cannot be checked")
                continue
            if real < min_profit:
                skipped.append(f"{xid}: realizable P&L {real:+.2f} is under --min-profit "
                               f"{min_profit:+.2f}" + ("" if paper is None else
                               f" (paper says {paper:+.2f})"))
                continue

        legs.append({"xid": xid, "side": side, "qty": int(want), "price": price,
                     "held": qty_held, "fillable": fillable, "proceeds": proceeds,
                     "top": levels[0][0], "paper": paper, "real": real,
                     "title": str(pos.get("marketTitle") or "")})

    for s in skipped:
        print(f"  skipped {s}")
    if not legs:
        print("nothing to close.")
        return 1

    print(f"\n{'exch':>6} {'side':4} {'holding':>9} {'selling':>8} {'top':>6} {'limit':>6} "
          f"{'fillable':>8} {'proceeds':>10} {'paper':>9} {'realizable':>10}  market")
    faded = 0
    for l in legs:
        notes = []
        if l["fillable"] < l["qty"]:
            notes.append("book too thin for the full size")
        if (l["fillable"] > 0 and l["paper"] is not None and l["real"] is not None
                and l["paper"] > 0 >= l["real"]):
            notes.append("GREEN ON PAPER, NOT AT THE BID")
            faded += 1
        print(f"{l['xid']:>6} {l['side'].upper():4} {l['held']:>9} {l['qty']:>8} "
              f"{l['top']:6.3f} {l['price']:6.3f} {l['fillable']:>8.0f} "
              f"{l['proceeds']:>10.2f} {_signed(l['paper'])} {_signed(l['real'])}  "
              f"{l['title'][:28]}" + ("  <- " + "; ".join(notes) if notes else ""))

    total = sum((l["proceeds"] for l in legs), Decimal(0))
    unfillable = sum((Decimal(l["qty"]) - l["fillable"] for l in legs), Decimal(0))
    banked = [l["real"] for l in legs if l["real"] is not None]
    print(f"\n{len(legs)} position(s), about {total:.2f} raised if the book holds still.")
    if banked:
        print(f"paper = the exchange's mark on the whole position; realizable = P&L on just "
              f"the shares that would fill at these limits.")
        print(f"realizable P&L across these: {sum(banked, Decimal(0)):+.2f}")
    if unfillable > 0:
        print(f"{unfillable:.0f} share(s) have no bid at these limits and would rest "
              f"unfilled — the cash above is the optimistic case. A larger --slippage "
              f"reaches deeper levels at a worse average price.")
    if faded:
        print(f"{faded} position(s) are profitable at the exchange's mark but NOT once you "
              f"cross to the bid. 'In the green' is priced mid-book; selling is not.")
    if args.all and not args.min_value:
        print("NOTE: --all means every open position. This is a full liquidation.")
    if args.profitable:
        print("NOTE: --profitable sells winners and keeps losers. That is a rule about "
              "your entry price, which the market has no memory of — if a position still "
              "has edge in `pipeline.size`, being up is not a reason to exit it.")

    if not args.confirm:
        print("\nDRY RUN: nothing sent. Re-run with --confirm to place these limit sells.")
        return 0

    print(f"\nsending {len(legs)} limit sells...")
    records, placed, failed = [], 0, 0
    for l in legs:
        # The minute bucket makes an interrupted bulk close safe to re-run: the
        # same leg replays instead of selling twice. It also means a deliberate
        # second sell of the same size within the same minute is swallowed —
        # wait a minute, or vary --quantity.
        key = "pe-close-" + hashlib.sha256(
            f"{l['xid']}|{l['side']}|{l['qty']}|{l['price']}|"
            f"{time.strftime('%Y%m%d%H%M')}".encode()).hexdigest()[:24]
        rec = {"sent_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "exchange_id": l["xid"], "side": l["side"], "action": "sell",
               "quantity": l["qty"], "price": l["price"], "idempotency_key": key}
        try:
            resp = client.place_order(idempotency_key=key, exchange_id=l["xid"],
                                      side=l["side"], action="sell", quantity=l["qty"],
                                      price=float(l["price"]), tournament_id=tid)
            rec.update({"order_id": resp.get("orderId"), "open": resp.get("open"),
                        "remaining": resp.get("remainingQuantity"), "status": "ok"})
            sold = l["qty"] - Decimal(str(resp.get("remainingQuantity") or 0))
            print(f"  ok   {l['xid']:>6} {l['side'].upper():4} order {resp.get('orderId')} "
                  f"open={resp.get('open')} sold≈{sold}")
            placed += 1
        except sig.SigError as exc:
            rec.update({"status": f"error {exc.code}", "detail": str(exc)[:200]})
            print(f"  FAIL {l['xid']:>6} {l['side'].upper():4} {exc}", file=sys.stderr)
            failed += 1
            if exc.code in ("INSUFFICIENT_SCOPES", "ACCOUNT_BANNED", "FORBIDDEN"):
                print("  stopping: this is a key/permission problem, not a per-order one.",
                      file=sys.stderr)
                records.append(rec)
                break
        records.append(rec)
        time.sleep(PAUSE_SECONDS)

    log_sent(records)
    print(f"\n{placed} sent, {failed} failed. Recorded in {SENT_LOG}.")
    print("Partial fills rest as open orders: check `python -m pipeline.trade orders`, "
          "and re-check cash with `python -m pipeline.trade positions` before re-sizing.")
    return 1 if failed else 0


COMMANDS = {"plan": cmd_plan, "orders": cmd_orders, "cancel": cmd_cancel,
            "cancel-all": cmd_cancel_all, "positions": cmd_positions, "close": cmd_close}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=sorted(COMMANDS))
    p.add_argument("--tournament", default=SIG_TOURNAMENT, metavar="SLUG")
    p.add_argument("--file", default="plan.csv", help="plan CSV from `pipeline.size --csv`")
    p.add_argument("--confirm", action="store_true", help="actually send (default: print only)")
    p.add_argument("--max-spend", type=float, help="abort if the plan costs more than this")
    p.add_argument("--status", default="open", choices=["open", "closed", "expired", "all"])
    p.add_argument("--exchange", metavar="ID")
    p.add_argument("--order", metavar="ID")
    p.add_argument("--quantity", type=int, help="shares to sell (close); default the whole position")
    p.add_argument("--limit", type=float, help="limit price for close (default: the best bid)")
    p.add_argument("--all", action="store_true",
                   help="close EVERY open position (full liquidation)")
    p.add_argument("--profitable", action="store_true",
                   help="close every position with unrealized P&L above zero")
    p.add_argument("--min-profit", type=float, metavar="AMOUNT",
                   help="skip positions whose REALIZABLE P&L is under this (may be negative)")
    p.add_argument("--slippage", type=float, default=0.0, metavar="PRICE",
                   help="shade each close limit this far below its best bid to reach "
                        "deeper levels (default 0: top of book only)")
    p.add_argument("--min-value", type=float, metavar="AMOUNT",
                   help="skip positions that would raise less than this")
    p.add_argument("--depth", type=int, default=20,
                   help="order-book levels to read when estimating proceeds")
    args = p.parse_args(argv)

    if not args.tournament:
        print("No tournament: pass --tournament SLUG or set SIG_TOURNAMENT.", file=sys.stderr)
        return 1
    if args.command == "cancel" and not args.order:
        print("cancel needs --order ID.", file=sys.stderr)
        return 1
    if args.command == "close":
        selectors = [bool(args.exchange), args.all, args.profitable]
        if not any(selectors):
            print("close needs --exchange ID[,ID...], --all or --profitable.", file=sys.stderr)
            return 1
        if sum(selectors) > 1:
            print("pass exactly one of --exchange, --all, --profitable.", file=sys.stderr)
            return 1

    try:
        client = sig.SigClient()
        t = client.tournament(args.tournament)
        return COMMANDS[args.command](client, args.tournament, t["id"], args)
    except sig.SigError as exc:
        if exc.code == "INSUFFICIENT_SCOPES":
            print(f"{exc}\nThis key lacks the `trade` scope. Reads work; placing orders needs a "
                  f"key with `trade`.", file=sys.stderr)
        else:
            print(exc, file=sys.stderr)
        return 1
    except (RuntimeError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
