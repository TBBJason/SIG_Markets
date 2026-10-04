"""Phase 3: one fair probability per question from the outside markets.

    python -m pipeline.fairvalue              # from the latest DB snapshots; stores fair_values
    python -m pipeline.fairvalue --dry-run    # same, but writes nothing
    python -m pipeline.fairvalue --live       # fetch now, no DB at all (implies --dry-run)

Three steps, each simple enough to check by hand (the functions below are pure):

1. RACE-LEVEL DE-VIG (per source). If a source prices EVERY outcome of a race,
   its probabilities should sum to 1 but usually sum to 0.97-1.03 (each
   midpoint carries noise). Divide each by the race sum. This is the Phase 0
   formula p / sum(p), applied across a race's outcomes rather than YES/NO of
   one contract (which already sum to 1 on these exchanges; see phase1.md §2).

   Three guards, because dividing by a bad sum spreads the error everywhere:
     * every outcome of the race must be priced by that source;
     * every one of those quotes must come from a TIGHT book. A wide book
       falls back to a possibly stale last trade, and normalizing to it would
       launder that staleness into the other outcomes;
     * the sum must already be NEAR 1 (within DEVIG_TOL). A sum of 0.87 is
       not 13% of margin — it almost always means an outcome we haven't
       mapped (a third candidate). Forcing the mapped outcomes to sum to 1
       would silently delete that candidate's probability. Live example:
       Polymarket's AK-AL House DEM+REP summed to 0.868, and Kalshi's
       NE-SEN to 0.733 because it has no contract for the independent.

2. BLEND (per question). Weighted average across sources, weight = 1 / spread.
   A tight book is a confident, cheap-to-correct price; a wide one isn't.
   Wide-spread quotes (> $0.10, often a stale last trade) are dropped whenever
   a tight quote exists. Spread is floored at 0.005 so one ultra-tight book
   can't take all the weight.

3. RACE CONSISTENCY. Step 2 can weight a race's outcomes differently (one
   side's book is tight on Polymarket, the other's isn't), so the blended
   outcomes may no longer sum to 1 (seen live: IA-AG came out 0.457 + 0.580).
   If every outcome of a race has a fair value AND they already sum close to
   1, divide by their sum. The same near-1 guard as step 1 applies: a race
   summing to 0.87 is missing an outcome, and forcing it to 1 would delete
   that candidate's probability.

4. UNCERTAINTY BAND (per question). How far the fair value could reasonably
   be off: the larger of (a) half the gap between sources and (b) the
   weighted half-spread. Only edges BIGGER than the band are worth acting on.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, List, Optional

from db.ledger import record
from pipeline.pricing import WIDE_SPREAD

OUTSIDE = ("polymarket", "kalshi")
SPREAD_FLOOR = Decimal("0.005")
# How far a race's priced outcomes may sum from 1 and still be treated as
# margin rather than a missing outcome.
DEVIG_TOL = Decimal("0.05")
ONE, ZERO = Decimal(1), Decimal(0)


@dataclass
class FairValue:
    question_key: str
    race_key: str
    fair: Decimal
    band: Decimal
    inputs: Dict[str, Dict] = field(default_factory=dict)  # source -> {raw, devig, spread, weight}

    @property
    def n_sources(self) -> int:
        return sum(1 for i in self.inputs.values() if i["weight"] > 0)


def spread_of(q: dict) -> Optional[Decimal]:
    if q.get("bid") is None or q.get("ask") is None:
        return None
    return q["ask"] - q["bid"]


def is_tight(q: dict) -> bool:
    s = spread_of(q)
    return s is not None and s <= WIDE_SPREAD


def devig_races(data: Dict[str, Dict[str, dict]], race_members: Dict[str, List[str]],
                stats: Optional[Dict[str, int]] = None
                ) -> Dict[str, Dict[str, Optional[Decimal]]]:
    """{question_key: {source: de-vigged prob}} (step 1).

    A source's quotes within a race are normalized only when all three guards
    in the module docstring hold; otherwise the raw prob passes through.
    """
    out: Dict[str, Dict[str, Optional[Decimal]]] = defaultdict(dict)
    counts: Dict[str, int] = defaultdict(int)
    for race, members in race_members.items():
        for src in OUTSIDE:
            quotes = {k: data.get(k, {}).get(src, {}) for k in members}
            priced = {k: q for k, q in quotes.items() if q.get("prob") is not None}
            total = sum((q["prob"] for q in priced.values()), ZERO)
            if len(members) < 2 or not priced:
                reason = None
            elif len(priced) != len(members):
                reason = "missing an outcome"
            elif not all(is_tight(q) for q in priced.values()):
                reason = "a wide/stale book in the race"
            elif abs(total - ONE) > DEVIG_TOL:
                reason = "sum too far from 1 (likely an unmapped outcome)"
            else:
                reason = None
            devig = reason is None and len(members) > 1 and len(priced) == len(members) and total > 0
            if reason:
                counts[f"{src}: {reason}"] += 1
            for k, q in priced.items():
                out[k][src] = q["prob"] / total if devig else q["prob"]
    if stats is not None:
        stats.update(counts)
    return out


def blend(question_key: str, race_key: str, quotes: Dict[str, dict],
          devigged: Dict[str, Optional[Decimal]]) -> Optional[FairValue]:
    """Steps 2 and 3 for one question. None if no outside source prices it."""
    usable = {s: q for s, q in quotes.items() if s in OUTSIDE and devigged.get(s) is not None}
    if not usable:
        return None
    any_tight = any(is_tight(q) for q in usable.values())
    inputs, num, den, half_spread_num = {}, ZERO, ZERO, ZERO
    for src, q in sorted(usable.items()):
        s = spread_of(q)
        keep = is_tight(q) or not any_tight
        w = (ONE / max(s if s is not None else WIDE_SPREAD, SPREAD_FLOOR)) if keep else ZERO
        p = devigged[src]
        inputs[src] = {"raw": q["prob"], "devig": p, "spread": s, "weight": w}
        num += w * p
        den += w
        half_spread_num += w * (s if s is not None else WIDE_SPREAD) / 2
    fair = num / den
    used = [i["devig"] for i in inputs.values() if i["weight"] > 0]
    disagreement = (max(used) - min(used)) / 2 if len(used) > 1 else ZERO
    band = max(disagreement, half_spread_num / den)
    fair = min(max(fair, ZERO), ONE)
    return FairValue(question_key, race_key, fair, band, inputs)


def compute(data: Dict[str, Dict[str, dict]], race_of: Dict[str, str],
            stats: Optional[Dict[str, int]] = None) -> Dict[str, FairValue]:
    """{question_key: FairValue} for every question an outside market prices."""
    members: Dict[str, List[str]] = defaultdict(list)
    for k, r in race_of.items():
        members[r].append(k)
    devigged = devig_races(data, members, stats)
    out = {}
    for k, quotes in data.items():
        if k not in race_of:
            continue
        fv = blend(k, race_of[k], quotes, devigged.get(k, {}))
        if fv:
            out[k] = fv
    # Step 3: make each fully covered race sum to 1 — but only if it nearly
    # does already (see the module docstring).
    renorm_skipped = 0
    for race, keys in members.items():
        if len(keys) > 1 and all(k in out for k in keys):
            total = sum((out[k].fair for k in keys), ZERO)
            if total <= 0:
                continue
            if abs(total - ONE) > DEVIG_TOL:
                renorm_skipped += 1
                continue
            for k in keys:
                out[k].fair = out[k].fair / total
    if stats is not None and renorm_skipped:
        stats["blend: race sum too far from 1, left un-normalized"] = renorm_skipped
    return out


# ---------------------------------------------------------------------------
# I/O
# ---------------------------------------------------------------------------

def race_of_from_db() -> Dict[str, str]:
    from db.connection import get_connection

    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT question_key, race_key FROM questions")
        return dict(cur.fetchall())


def race_of_from_seeds() -> Dict[str, str]:
    from pipeline.seed import load_questions

    return {q["question_key"]: q["race_key"] for q in load_questions()}


def store(fvs: Dict[str, FairValue]) -> None:
    from db.connection import get_connection

    def _js(i):
        return {k: (f"{v:f}" if isinstance(v, Decimal) else v) for k, v in i.items()}

    with get_connection() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO fair_values (question_key, fair_prob, band, n_sources, inputs_json)
            VALUES (%s, %s, %s, %s, %s::jsonb)
            """,
            [(f.question_key, f.fair, f.band, f.n_sources,
              json.dumps({s: _js(i) for s, i in f.inputs.items()})) for f in fvs.values()],
        )
        conn.commit()


def _f(x) -> str:
    return "  -   " if x is None else f"{x:6.3f}"


def report(fvs: Dict[str, FairValue], top: int, stats: Optional[Dict[str, int]] = None) -> None:
    n2 = sum(1 for f in fvs.values() if f.n_sources >= 2)
    print(f"{len(fvs)} fair values ({n2} from 2 sources, {len(fvs) - n2} from 1).")
    bands = sorted(f.band for f in fvs.values())
    if bands:
        print(f"band: median {bands[len(bands) // 2]:.4f} | p90 {bands[int(len(bands) * 0.9)]:.4f}")
    if stats:
        print("\nraces left un-de-vigged (raw prices used instead):")
        for reason, n in sorted(stats.items(), key=lambda kv: -kv[1]):
            print(f"  {n:4}  {reason}")

    # Roadmap item: rank races by cross-source disagreement.
    races: Dict[str, Decimal] = defaultdict(Decimal)
    for f in fvs.values():
        used = [i["devig"] for i in f.inputs.values() if i["weight"] > 0]
        if len(used) > 1:
            races[f.race_key] = max(races[f.race_key], max(used) - min(used))
    ranked = sorted(races.items(), key=lambda kv: -kv[1])[:top]
    print("\nraces where Polymarket and Kalshi disagree most (after de-vig, tight books only):")
    print(f"{'race':26} {'gap':>6}   question: poly / kalshi -> fair ± band   (* = wide book, not used)")
    for race, gap in ranked:
        qs = sorted((f for f in fvs.values() if f.race_key == race), key=lambda f: f.question_key)
        def _src(f, s):
            i = f.inputs.get(s)
            if not i:
                return "-"
            return f"{i['devig']:.3f}" + ("" if i["weight"] > 0 else "*")

        detail = "; ".join(
            f"{f.question_key.rsplit('-', 1)[-1]}: {_src(f, 'polymarket')} / {_src(f, 'kalshi')}"
            f" -> {f.fair:.3f}±{f.band:.3f}" for f in qs)
        print(f"{race:26} {gap:6.3f}   {detail}")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true", help="fetch now, no DB (implies --dry-run)")
    parser.add_argument("--dry-run", action="store_true", help="compute and print, store nothing")
    parser.add_argument("--top", type=int, default=15)
    parser.add_argument("--max-age-hours", type=int, default=6)
    args = parser.parse_args(argv)

    from pipeline import compare

    storing = not (args.live or args.dry_run)
    with record("fairvalue", enabled=storing) as run:
        if args.live:
            data, race_of = compare.latest_live(include_sig=False), race_of_from_seeds()
        else:
            data, race_of = compare.latest_from_db(args.max_age_hours), race_of_from_db()
        stats: Dict[str, int] = {}
        fvs = compute(data, race_of, stats)
        report(fvs, args.top, stats)
        if not storing:
            print("\n(dry run: nothing stored)")
        else:
            store(fvs)
            run.rows = len(fvs)
            print(f"\nstored {len(fvs)} rows in fair_values")
            if not fvs:
                # The quiet failure this whole module is most prone to: with no
                # snapshot inside --max-age-hours, compute() returns nothing,
                # we store nothing, and the exit code is still 0. Say so out
                # loud and record it, rather than looking like a clean run.
                msg = (f"computed 0 fair values — no snapshots within "
                       f"{args.max_age_hours}h; run pipeline.ingest first")
                run.partial(msg)
                print(f"WARNING: {msg}", file=sys.stderr)


if __name__ == "__main__":
    main()
