"""Turn SIG edges into position sizes with fractional Kelly. Prints a plan; places NOTHING.

    python -m pipeline.size                      # fair values from the latest DB snapshots
    python -m pipeline.size --live               # outside prices fetched now (no DB)
    python -m pipeline.size --kelly 0.25 --max-position 0.05 --max-race 0.10 --max-total 0.5
    python -m pipeline.size --csv plan.csv       # also save the plan

Kelly for a binary contract
---------------------------
Buying at cost c a contract that pays 1 with probability q, the bankroll
fraction that maximizes long-run log growth is

    f* = (q - c) / (1 - c)

  buy YES:  c = SIG ask,      q = P(YES)
  buy NO:   c = 1 - SIG bid,  q = P(NO) = 1 - P(YES)

Three layers of caution, because the fair value is an estimate, not the truth:
  1. q is shaded by the fair value's band (fair - band for YES, 1 - fair - band
     for NO), so an edge that disappears inside our own uncertainty sizes to 0.
  2. Fractional Kelly (default 1/4). Full Kelly on a wrong probability
     overbets badly; 1/4 Kelly gives up little growth and most of the risk.
  3. Caps: per contract, per race (outcomes of one race are correlated, and so
     are races in a wave year), and total deployed (never more than your cash).

Choosing WHICH edges to fund (--max-orders, --rank)
---------------------------------------------------
When Kelly demand exceeds --max-total, the budget binds and every order is
scaled by the same factor. That spreads money evenly but throws the ranking
away: a 0.86 Kelly fraction gets the same stake as a 0.06 one.

--max-orders N keeps only the best N edges (then still scales proportionally
within them). --rank picks the measure:

  net-per-band  (default)  net edge divided by the fair value's band
  net                      net edge per share, in absolute terms
  kelly                    the full Kelly fraction f*

net-per-band is the default because it prefers edges we have MEASURED well.
Ranking by raw size instead selects for estimation error — the biggest
apparent edges are disproportionately the ones where the fair value is wrong
(one source, a wide spread, a resolution rule nobody has read). Ranking by
`kelly` is worse still: f* is largest when 1-cost is tiny, so it loads up on
near-certainties where you risk a lot to win a little.

Concentration is a bet on your own calibration. Until `pipeline.calibrate`
has settled contracts to score, the even spread is the safer default, which
is why --max-orders is off unless you ask for it.

Depth: the plan walks SIG's order book and only takes levels that still have
net edge >= --min-net, so the size is what's actually fillable at a good price.

Equivalent bets are collapsed. In a two-party race whose fair values sum to
~1, "buy YES on DEM" and "buy NO on REP" are the SAME bet; sizing both would
double the exposure. The plan keeps whichever side executes cheaper.

Existing positions are netted: if you already hold the shares, the plan only
tops up. If you hold the OPPOSITE side, it's flagged for review instead.

A mapping whose `notes` contain RULES-DIFFER is never sized: SIG settles it on
a materially different event, so an "edge" against our question is not real.
It still appears in `compare`, flagged, so you can watch it.

--band-floor adds irreducible model risk (wrong mapping, different resolution
rule, stale fair value) to the band. It matters most on near-certain
contracts: at an ask of 0.955 you risk 0.955 to win 0.045, so a 2-point error
in the fair value flips the trade. The default is 0.01.

Tournament note: Kelly maximizes expected log wealth. A competition ranks
players, which can reward more risk (if you're behind) or less (if you're
ahead near the end). Treat these sizes as a disciplined starting point.
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, List, Optional, Sequence, Tuple

from config import SIG_TOURNAMENT
from pipeline.pricing import to_decimal
from pipeline.seed import RULES_DIFFER

ONE, ZERO = Decimal(1), Decimal(0)


@dataclass
class Order:
    question_key: str
    race_key: str
    exchange_id: str
    title: str
    side: str              # "yes" / "no" (on the SIG contract)
    shares: Decimal
    limit_cost: Decimal    # worst cost per share we accept (NO: 1 - YES bid)
    best_cost: Decimal
    q: Decimal             # conservative win probability (band-shaded)
    band: Decimal          # the fair value's uncertainty used for that shading
    kelly_full: Decimal    # f* at the best level
    held: Decimal          # existing shares on this side
    n_sources: int = 0
    bet_on: str = ""       # what must happen for this to pay (for the exposure summary)
    note: str = ""

    @property
    def yes_price(self) -> Decimal:
        """The limit as a YES-normalized price (SIG quotes everything in YES terms)."""
        return self.limit_cost if self.side == "yes" else ONE - self.limit_cost

    @property
    def max_cost(self) -> Decimal:
        return self.shares * self.limit_cost


# ---------------------------------------------------------------------------
# pure functions
# ---------------------------------------------------------------------------

def kelly_fraction(q: Decimal, cost: Decimal) -> Decimal:
    """f* = (q - c) / (1 - c); 0 if there's no edge."""
    if cost <= 0 or cost >= 1 or q <= cost:
        return ZERO
    return (q - cost) / (ONE - cost)


def walk_book(q: Decimal, levels: Sequence[Tuple[Decimal, Decimal]], bankroll: Decimal,
              kelly: Decimal, min_net: Decimal) -> Tuple[Decimal, Optional[Decimal]]:
    """(shares, limit_cost) to buy, walking levels [(cost, qty)] from cheapest.

    At each level, the Kelly target (in shares) is recomputed at THAT level's
    cost; we stop when the edge falls below min_net or the target is reached.
    """
    shares, limit, cum = ZERO, None, ZERO
    for cost, qty in levels:
        if q - cost < min_net:
            break
        target = kelly * kelly_fraction(q, cost) * bankroll / cost
        if target <= cum:
            break
        take = min(target, cum + qty)
        shares, limit, cum = take, cost, cum + qty
        if take < cum:
            break
    return shares, limit


def side_levels(book: dict, side: str) -> List[Tuple[Decimal, Decimal]]:
    """Order-book levels as (cost per share, qty) for buying `side`, cheapest first."""
    if side == "yes":
        lv = [(to_decimal(a["price"]), to_decimal(a["quantity"])) for a in book.get("asks", [])]
    else:  # buying NO lifts YES bids: cost = 1 - bid
        lv = [(ONE - to_decimal(b["price"]), to_decimal(b["quantity"])) for b in book.get("bids", [])]
    return sorted((c, q) for c, q in lv if c is not None and q and 0 < c < 1)


EXHAUSTIVE_TOL = Decimal("0.03")


def dedupe_equivalent(orders: List[Order], fair_by_key: Dict[str, Decimal],
                      race_keys: Dict[str, List[str]]) -> Tuple[List[Order], List[str]]:
    """Collapse bets that are economically the same within one race.

    Only applied to a race whose MAPPED questions are two parties whose fair
    values sum to ~1 (so "not A" really does mean "B"; a race with a live
    independent isn't exhaustive and is left alone).
    """
    keep, dropped = [], []
    by_race: Dict[str, List[Order]] = defaultdict(list)
    for o in orders:
        by_race[o.race_key].append(o)
    for race, os_ in by_race.items():
        members = [k for k in race_keys.get(race, []) if k in fair_by_key]
        parties = {k.rsplit("-", 1)[-1] for k in members}
        total = sum((fair_by_key[k] for k in members), ZERO)
        exhaustive = len(parties) == 2 and abs(total - ONE) <= EXHAUSTIVE_TOL
        if not exhaustive:
            for o in os_:
                party = o.question_key.rsplit("-", 1)[-1]
                o.bet_on = party if o.side == "yes" else f"not-{party}"
            keep.extend(os_)
            continue
        best: Dict[str, Order] = {}
        for o in os_:
            party = o.question_key.rsplit("-", 1)[-1]
            other = (parties - {party}).pop()
            # Canonical bet: which party has to WIN for this to pay.
            bet = party if o.side == "yes" else other
            o.bet_on = bet
            cur = best.get(bet)
            if cur is None or o.limit_cost < cur.limit_cost:
                if cur is not None:
                    dropped.append(f"{cur.question_key} {cur.side.upper()}: same bet as "
                                   f"{o.question_key} {o.side.upper()} at a better price")
                best[bet] = o
            else:
                dropped.append(f"{o.question_key} {o.side.upper()}: same bet as "
                               f"{cur.question_key} {cur.side.upper()} at a better price")
        keep.extend(best.values())
    return keep, dropped


def rank_score(o: Order, metric: str) -> Decimal:
    """Higher is better. `net` is already net of the band, since q is shaded."""
    net = o.q - o.best_cost
    if metric == "kelly":
        return o.kelly_full
    if metric == "net":
        return net
    return net / o.band if o.band > 0 else net   # net-per-band


def select_best(orders: List[Order], metric: str, max_orders: Optional[int]
                ) -> Tuple[List[Order], List[str]]:
    if not max_orders or len(orders) <= max_orders:
        return orders, []
    ranked = sorted(orders, key=lambda o: -rank_score(o, metric))
    kept, dropped = ranked[:max_orders], ranked[max_orders:]
    msgs = [f"{o.question_key} {o.side.upper()}: outside the top {max_orders} by {metric} "
            f"(score {rank_score(o, metric):.2f})" for o in dropped]
    return kept, msgs


def apply_caps(orders: List[Order], bankroll: Decimal, cash: Decimal,
               max_position: Decimal, max_race: Decimal, max_total: Decimal) -> List[Order]:
    """Scale shares down to respect the per-contract, per-race and total limits."""
    for o in orders:
        # The cap is on the whole position, so shares already held count against it.
        cap = max(ZERO, max_position * bankroll - o.held * o.limit_cost)
        if o.max_cost > cap:
            o.shares = cap / o.limit_cost
            o.note = (o.note + " position-capped").strip()
    by_race: Dict[str, List[Order]] = defaultdict(list)
    for o in orders:
        by_race[o.race_key].append(o)
    for race, os_ in by_race.items():
        held_cost = sum((o.held * o.limit_cost for o in os_), ZERO)
        new = sum((o.max_cost for o in os_), ZERO)
        room = max(ZERO, max_race * bankroll - held_cost)
        if new > room:
            k = room / new if new else ZERO
            for o in os_:
                o.shares *= k
                o.note = (o.note + " race-capped").strip()
    total = sum((o.max_cost for o in orders), ZERO)
    limit = min(max_total * bankroll, cash)
    if total > limit > 0:
        k = limit / total
        for o in orders:
            o.shares *= k
            o.note = (o.note + " total-capped").strip()
    for o in orders:
        o.shares = Decimal(math.floor(o.shares))
    return [o for o in orders if o.shares > 0]


# ---------------------------------------------------------------------------
# assembly (I/O)
# ---------------------------------------------------------------------------

def build_plan(args) -> Tuple[List[Order], List[str], Decimal, Decimal]:
    from pipeline import compare, fairvalue, ingest_sig
    from pipeline.sources import sig

    slug = args.tournament
    client = sig.SigClient()
    t = client.tournament(slug)
    tid = t["id"]
    cash = to_decimal(t.get("myBalance")) or ZERO
    pos = client.positions(slug)
    held = {str(p["exchangeId"]): to_decimal(p["quantity"]) or ZERO
            for p in pos.get("positions", []) if not p.get("settled")}
    mv = to_decimal((pos.get("summary") or {}).get("totalMarketValue")) or ZERO
    bankroll = Decimal(str(args.bankroll)) if args.bankroll else cash + mv

    if args.live:
        data, race_of = compare.latest_live(include_sig=False), fairvalue.race_of_from_seeds()
    else:
        data, race_of = compare.latest_from_db(args.max_age_hours), fairvalue.race_of_from_db()
    fvs = fairvalue.compute(data, race_of)

    mappings = ingest_sig.load_sig_mappings(use_db=not args.live)
    markets = client.tournament_markets(slug, status="open")
    titles = {c["external_id"]: c["title"] for c in sig.contracts(markets, slug)}

    kelly, min_net = Decimal(str(args.kelly)), Decimal(str(args.min_net))
    band_floor = Decimal(str(args.band_floor))
    orders, skipped = [], []
    for xid, m in sorted(mappings.items()):
        if RULES_DIFFER in (m.get("notes") or ""):
            skipped.append(f"{xid} ({m['question_key']}): mapping marked {RULES_DIFFER} — SIG settles "
                           f"this on a different event; decide by hand, never sized automatically")
            continue
        fv = fvs.get(m["question_key"])
        if xid not in titles:
            skipped.append(f"{xid}: not an open contract in {slug}")
            continue
        if fv is None:
            skipped.append(f"{xid} ({m['question_key']}): no fair value (no recent outside prices)")
            continue
        # Fair value is for OUR question; orient it to the SIG contract's YES.
        p_yes = fv.fair if m["yes_means_yes"] else ONE - fv.fair
        band = max(fv.band, band_floor)
        book = client.orderbook(xid, tid, depth=args.depth)
        h = held.get(xid, ZERO)
        best: Optional[Order] = None
        for side, q in (("yes", p_yes - band), ("no", ONE - p_yes - band)):
            levels = side_levels(book, side)
            if not levels:
                continue
            shares, limit = walk_book(q, levels, bankroll, kelly, min_net)
            if not shares or limit is None:
                continue
            o = Order(m["question_key"], fv.race_key, xid, titles[xid], side, shares, limit,
                      levels[0][0], q, band, kelly_fraction(q, levels[0][0]),
                      held=(h if side == "yes" else -h) if h else ZERO,
                      n_sources=fv.n_sources)
            if best is None or o.kelly_full > best.kelly_full:
                best = o
        if best is None:
            continue
        if best.held < 0:
            skipped.append(f"{xid} ({best.question_key}): edge says buy {best.side.upper()} but you "
                           f"hold {-best.held} of the other side; review by hand")
            continue
        if args.min_sources and best.n_sources < args.min_sources:
            skipped.append(f"{xid} ({best.question_key}): only {best.n_sources} outside source(s)")
            continue
        if best.held > 0:
            best.shares -= best.held
            best.note = f"tops up {best.held} held"
            if best.shares <= 0:
                skipped.append(f"{xid} ({best.question_key}): already at or above target")
                continue
        orders.append(best)

    members: Dict[str, List[str]] = defaultdict(list)
    for k, r in race_of.items():
        members[r].append(k)
    orders, dropped = dedupe_equivalent(orders, {k: f.fair for k, f in fvs.items()}, members)
    skipped.extend(dropped)
    orders, cut = select_best(orders, args.rank, args.max_orders)
    skipped.extend(cut)
    orders = apply_caps(orders, bankroll, cash, Decimal(str(args.max_position)),
                        Decimal(str(args.max_race)), Decimal(str(args.max_total)))
    return orders, skipped, bankroll, cash


def report(orders: List[Order], skipped: List[str], bankroll: Decimal, cash: Decimal) -> None:
    print(f"bankroll {bankroll:.2f} (cash {cash:.2f} + open positions)\n")
    if not orders:
        print("No trades: no mapped SIG contract has net edge above --min-net after the band.")
    else:
        print(f"{'question':28} {'exch':>6} {'side':4} {'shares':>7} {'limit':>6} {'YESpx':>6} "
              f"{'max cost':>9} {'q':>6} {'f*':>6} {'n/b':>5} {'src':>3}  note")
        for o in sorted(orders, key=lambda o: -o.max_cost):
            print(f"{o.question_key:28} {o.exchange_id:>6} {o.side.upper():4} {o.shares:>7.0f} "
                  f"{o.limit_cost:6.3f} {o.yes_price:6.3f} {o.max_cost:9.2f} {o.q:6.3f} "
                  f"{o.kelly_full:6.3f} {rank_score(o, 'net-per-band'):5.1f} {o.n_sources:>3}  {o.note}")
        total = sum((o.max_cost for o in orders), ZERO)
        print(f"\n{len(orders)} orders, at most {total:.2f} deployed ({total / bankroll:.1%} of bankroll)")
        print("limit = worst cost per share; YESpx = the same limit as a YES price. Nothing was placed.")
        exposure_summary(orders, total)
    for s in skipped:
        print(f"  skipped {s}")


def exposure_summary(orders: List[Order], total: Decimal) -> None:
    """Where the risk actually is. Kelly sizes each bet as if it were
    independent; these groupings show how much is really ONE bet."""
    by_conf: Dict[str, Decimal] = defaultdict(Decimal)
    for o in orders:
        label = ("near-certain (q>=0.95)" if o.q >= Decimal("0.95") else
                 "likely (0.85-0.95)" if o.q >= Decimal("0.85") else
                 "leaning (0.70-0.85)" if o.q >= Decimal("0.70") else "close (<0.70)")
        by_conf[label] += o.max_cost
    print("\nexposure by confidence (Kelly's edge is largest where a small error flips the trade):")
    for label in ("near-certain (q>=0.95)", "likely (0.85-0.95)", "leaning (0.70-0.85)", "close (<0.70)"):
        if by_conf.get(label):
            print(f"  {label:24} {by_conf[label]:9.2f}  ({by_conf[label] / total:5.1%})")

    by_party: Dict[str, Decimal] = defaultdict(Decimal)
    for o in orders:
        by_party[o.bet_on or "?"] += o.max_cost
    named = {k: v for k, v in by_party.items() if not k.startswith("not-")}
    if named:
        print("exposure by party that must win:")
        for party, cost in sorted(named.items(), key=lambda kv: -kv[1]):
            print(f"  {party:24} {cost:9.2f}  ({cost / total:5.1%})")
        top = max(named.values()) / total
        if top > Decimal("0.7"):
            print("  WARNING: most of the plan needs the SAME party to win. A national swing "
                  "moves all of these together, so this is closer to one bet than to "
                  f"{len(orders)} independent ones.")
    near = by_conf.get("near-certain (q>=0.95)", ZERO)
    if total and near / total > Decimal("0.5"):
        print("  WARNING: over half the plan is in near-certain contracts, where you risk a lot "
              "to win a little and a wrong mapping or resolution rule costs far more than the edge. "
              "Consider a larger --band-floor or a smaller --max-total.")


def write_csv(path: str, orders: List[Order]) -> None:
    cols = ["question_key", "exchange_id", "side", "shares", "limit_cost", "yes_price", "max_cost",
            "q", "band", "kelly_full", "net_per_band", "n_sources", "bet_on", "held", "note", "title"]
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for o in orders:
            w.writerow([o.question_key, o.exchange_id, o.side, o.shares, f"{o.limit_cost:.4f}",
                        f"{o.yes_price:.4f}", f"{o.max_cost:.2f}", f"{o.q:.4f}", f"{o.band:.4f}",
                        f"{o.kelly_full:.4f}", f"{rank_score(o, 'net-per-band'):.3f}",
                        o.n_sources, o.bet_on, o.held, o.note, o.title])


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--tournament", default=SIG_TOURNAMENT, metavar="SLUG")
    p.add_argument("--live", action="store_true", help="fetch outside prices now (no DB)")
    p.add_argument("--kelly", type=float, default=0.25, help="fraction of full Kelly (default 0.25)")
    p.add_argument("--min-net", type=float, default=0.01, help="min edge after band, per share (default 0.01)")
    p.add_argument("--band-floor", type=float, default=0.01,
                   help="minimum uncertainty to assume, for model/resolution risk (default 0.01)")
    p.add_argument("--max-orders", type=int, metavar="N",
                   help="fund only the best N edges (default: all of them)")
    p.add_argument("--rank", default="net-per-band", choices=["net-per-band", "net", "kelly"],
                   help="how --max-orders picks the best edges (default net-per-band)")
    p.add_argument("--min-sources", type=int, default=1,
                   help="require this many outside sources behind the fair value (default 1)")
    p.add_argument("--max-position", type=float, default=0.05, help="max bankroll share per contract")
    p.add_argument("--max-race", type=float, default=0.10, help="max bankroll share per race")
    p.add_argument("--max-total", type=float, default=0.50, help="max bankroll share deployed in this plan")
    p.add_argument("--bankroll", type=float, help="override (default: SIG cash + position value)")
    p.add_argument("--depth", type=int, default=20, help="order-book levels to read")
    p.add_argument("--max-age-hours", type=int, default=6)
    p.add_argument("--csv", metavar="PATH", help="also write the plan to a CSV")
    args = p.parse_args(argv)
    if not args.tournament:
        print("No tournament: pass --tournament SLUG or set SIG_TOURNAMENT.", file=sys.stderr)
        return 1
    orders, skipped, bankroll, cash = build_plan(args)
    report(orders, skipped, bankroll, cash)
    if args.csv:
        write_csv(args.csv, orders)
        print(f"plan written to {args.csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
