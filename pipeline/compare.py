"""Line up every source's latest probability per question, and rank the gaps.

    python -m pipeline.compare            # from the latest snapshots in the DB
    python -m pipeline.compare --live     # fetch right now, no DB (mappings from seeds/)
    python -m pipeline.compare --top 40 --min-gap 0.03

Two tables:
  1. SIG vs consensus, for every SIG contract mapped to a question. Uses the
     prices you can actually TRADE at, not the midpoint:
         buy YES edge = consensus - SIG ask     (positive = YES looks cheap)
         buy NO  edge = SIG bid  - consensus    (positive = YES looks rich)
  2. Polymarket vs Kalshi: where the two outside markets disagree most.
     Big gaps here mean the "consensus" itself is uncertain: be careful
     trading SIG against it.

consensus = plain average of the outside markets' implied_prob. This is a
deliberately simple placeholder for the Phase 3 fair value (liquidity-
weighted, de-noised); don't over-trust it on thin or wide-spread books.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from decimal import Decimal
from typing import Dict, Optional

from pipeline.pricing import WIDE_SPREAD

OUTSIDE = ("polymarket", "kalshi")
MAX_AGE_HOURS = 6   # ignore snapshots older than this in DB mode


def latest_from_db(max_age_hours: int) -> Dict[str, Dict[str, dict]]:
    """{question_key: {source_id: {prob, bid, ask, at}}} from the newest snapshot of each."""
    from db.connection import get_connection

    with get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (source_id, question_key)
                   question_key, source_id, implied_prob, best_bid, best_ask, captured_at
              FROM quote_snapshots
             WHERE question_key IS NOT NULL
               AND captured_at > now() - make_interval(hours => %s)
             ORDER BY source_id, question_key, captured_at DESC
            """,
            (max_age_hours,),
        )
        out: Dict[str, Dict[str, dict]] = defaultdict(dict)
        for key, src, prob, bid, ask, at in cur.fetchall():
            out[key][src] = {"prob": prob, "bid": bid, "ask": ask, "at": at}
        return out


def latest_live() -> Dict[str, Dict[str, dict]]:
    from pipeline import ingest
    from pipeline.seed import load_mappings_from_csv

    out: Dict[str, Dict[str, dict]] = defaultdict(dict)
    for src in OUTSIDE:
        rows, errors = ingest.collect(src, load_mappings_from_csv(src))
        for m, q in rows:
            out[m["question_key"]][src] = {"prob": q.implied_prob, "bid": q.best_bid, "ask": q.best_ask}
        if errors:
            print(f"({src}: {len(errors)} markets could not be fetched)")
    try:
        from config import SIG_TOURNAMENT
        from pipeline import ingest_sig
        from pipeline.sources import sig

        maps = ingest_sig.load_sig_mappings(use_db=False)
        if maps and SIG_TOURNAMENT:
            client = sig.SigClient()
            t = client.tournament(SIG_TOURNAMENT)
            for c, q in ingest_sig.collect(client, SIG_TOURNAMENT, t["id"], "open", maps):
                if c["question_key"]:
                    out[c["question_key"]]["sig"] = {"prob": q.implied_prob, "bid": q.best_bid,
                                                     "ask": q.best_ask, "title": c["title"]}
    except Exception as exc:  # no key / no tournament yet: outside markets still useful
        print(f"(SIG skipped: {exc})")
    return out


def _tight(q: dict) -> bool:
    return q["bid"] is not None and q["ask"] is not None and q["ask"] - q["bid"] <= WIDE_SPREAD


def consensus(by_src: Dict[str, dict]) -> Optional[Decimal]:
    """Average of outside probabilities, using only tight books if any exist.

    A wide-spread book falls back to its last trade (the display rule), which
    can be days stale: e.g. Kalshi TX-LTGOV-DEM showed 0.73 on a 0.05/0.36
    book while Polymarket's tight book said 0.245. Never average that in.
    """
    quotes = [by_src[s] for s in OUTSIDE if s in by_src and by_src[s]["prob"] is not None]
    tight = [q for q in quotes if _tight(q)]
    use = tight or quotes
    return sum(q["prob"] for q in use) / len(use) if use else None


def _f(x) -> str:
    return "  -   " if x is None else f"{x:6.3f}"


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true", help="fetch now instead of reading the DB")
    parser.add_argument("--top", type=int, default=25)
    parser.add_argument("--min-gap", type=float, default=0.0, help="hide gaps smaller than this")
    parser.add_argument("--max-age-hours", type=int, default=MAX_AGE_HOURS)
    args = parser.parse_args(argv)
    data = latest_live() if args.live else latest_from_db(args.max_age_hours)
    min_gap = Decimal(str(args.min_gap))

    # 1. SIG vs consensus ------------------------------------------------------
    sig_rows = []
    for key, by_src in data.items():
        s, c = by_src.get("sig"), consensus(by_src)
        if not s or c is None:
            continue
        buy_yes = c - s["ask"] if s["ask"] is not None else None
        buy_no = s["bid"] - c if s["bid"] is not None else None
        best = max((e for e in (buy_yes, buy_no) if e is not None), default=None)
        sig_rows.append((best, key, s, c, buy_yes, buy_no))
    print(f"\nSIG vs consensus ({len(sig_rows)} mapped SIG contracts with outside prices)")
    if sig_rows:
        print(f"{'question':30} {'SIGbid':>6} {'SIGask':>6} {'cons':>6} {'buyYES':>7} {'buyNO':>7}")
        sig_rows.sort(key=lambda r: (r[0] is None, -(r[0] or 0)))
        for best, key, s, c, by, bn in sig_rows[:args.top]:
            if best is not None and best < min_gap:
                continue
            print(f"{key:30} {_f(s['bid'])} {_f(s['ask'])} {_f(c)} {_f(by):>7} {_f(bn):>7}")
    else:
        print("  none yet: map SIG exchanges in seeds/mappings/sig.manual.csv (see pipeline.ingest_sig)")

    # 2. Polymarket vs Kalshi ---------------------------------------------------
    gaps = []
    for key, by_src in data.items():
        p, k = by_src.get("polymarket"), by_src.get("kalshi")
        if p and k and p["prob"] is not None and k["prob"] is not None:
            gaps.append((abs(p["prob"] - k["prob"]), key, p, k))
    gaps.sort(key=lambda g: -g[0])
    both = len(gaps)
    print(f"\nPolymarket vs Kalshi: {both} questions priced by both; largest disagreements:")
    print(f"{'question':30} {'poly':>6} {'kalshi':>6} {'gap':>6}  {'poly spr':>8} {'kal spr':>8}")
    for gap, key, p, k in gaps[:args.top]:
        if gap < min_gap:
            break
        ps = p["ask"] - p["bid"] if p["ask"] is not None and p["bid"] is not None else None
        ks = k["ask"] - k["bid"] if k["ask"] is not None and k["bid"] is not None else None
        flag = "" if _tight(p) and _tight(k) else "  wide book: likely stale, not a real gap"
        print(f"{key:30} {_f(p['prob'])} {_f(k['prob'])} {_f(gap)}  {_f(ps):>8} {_f(ks):>8}{flag}")
    if gaps:
        med = sorted(g[0] for g in gaps)[both // 2]
        print(f"\nmedian |poly - kalshi| = {med:.4f} over {both} questions")


if __name__ == "__main__":
    main()
