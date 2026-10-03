"""Place, list and cancel real SIG orders. Needs a key with the `trade` scope.

    python -m pipeline.trade plan --file plan.csv            # show what WOULD be sent
    python -m pipeline.trade plan --file plan.csv --confirm   # actually send it
    python -m pipeline.trade orders                           # resting orders
    python -m pipeline.trade cancel --order 1001
    python -m pipeline.trade cancel-all [--exchange 1076]
    python -m pipeline.trade positions                        # holdings + P&L
    python -m pipeline.trade close --exchange 1076 [--quantity 50] [--limit 0.92] --confirm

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
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import sys
import time
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from pathlib import Path
from typing import List

from config import SIG_TOURNAMENT
from pipeline.sources import sig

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


def cmd_close(client: sig.SigClient, slug: str, tid: str, args) -> int:
    """Sell out of a position. Exiting YES shares is a SELL on side=yes."""
    data = client.positions(slug)
    pos = next((p for p in data.get("positions", [])
                if str(p["exchangeId"]) == str(args.exchange) and not p.get("settled")), None)
    if pos is None or not pos.get("quantity"):
        print(f"no open position on exchange {args.exchange}.")
        return 1
    qty_held = Decimal(str(pos["quantity"]))
    side = "yes" if qty_held > 0 else "no"
    qty = int(min(Decimal(str(args.quantity)), abs(qty_held))) if args.quantity else int(abs(qty_held))

    if args.limit is not None:
        price = to_tick(Decimal(str(args.limit)), side_is_buy=False)
    else:
        # Sell into the best resting bid for that side, in side-relative terms.
        book = client.orderbook(str(args.exchange), tid, depth=1)
        best = book.get("bestBid") if side == "yes" else book.get("bestAsk")
        if best is None:
            print("no resting bid to sell into; pass --limit explicitly.")
            return 1
        raw = Decimal(str(best)) if side == "yes" else Decimal(1) - Decimal(str(best))
        price = to_tick(raw, side_is_buy=False)

    print(f"exchange {args.exchange}: holding {qty_held} ({side.upper()} shares), "
          f"selling {qty} at limit {price} ({side}-relative)")
    if not args.confirm:
        print("DRY RUN: nothing sent. Re-run with --confirm.")
        return 0
    key = "pe-close-" + hashlib.sha256(
        f"{args.exchange}|{side}|{qty}|{price}|{time.strftime('%Y%m%d%H%M')}".encode()).hexdigest()[:24]
    resp = client.place_order(idempotency_key=key, exchange_id=str(args.exchange), side=side,
                              action="sell", quantity=qty, price=float(price), tournament_id=tid)
    print(f"order {resp.get('orderId')} open={resp.get('open')} "
          f"remaining={resp.get('remainingQuantity')}")
    log_sent([{"sent_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "exchange_id": args.exchange, "side": side, "action": "sell", "quantity": qty,
               "price": price, "idempotency_key": key, "order_id": resp.get("orderId"),
               "open": resp.get("open"), "remaining": resp.get("remainingQuantity"),
               "status": "ok"}])
    return 0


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
    args = p.parse_args(argv)

    if not args.tournament:
        print("No tournament: pass --tournament SLUG or set SIG_TOURNAMENT.", file=sys.stderr)
        return 1
    if args.command == "cancel" and not args.order:
        print("cancel needs --order ID.", file=sys.stderr)
        return 1
    if args.command == "close" and not args.exchange:
        print("close needs --exchange ID.", file=sys.stderr)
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
