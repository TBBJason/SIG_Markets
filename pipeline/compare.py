"""Line up every source's latest probability per question, and rank the gaps.

    python -m pipeline.compare            # from the latest snapshots in the DB
    python -m pipeline.compare --live     # fetch right now, no DB (mappings from seeds/)
    python -m pipeline.compare --top 40 --min-gap 0.03

Two tables:
  1. SIG vs fair value, for every SIG contract mapped to a question. Uses the
     prices you can actually TRADE at, not the midpoint:
         buy YES edge = fair - SIG ask     (positive = YES looks cheap)
         buy NO  edge = SIG bid - fair     (positive = YES looks rich)
     net = edge - band: what's left after the fair value's own uncertainty.
     Only net > 0 is a real signal; sorted by net.
  2. Polymarket vs Kalshi: where the two outside markets disagree most.
     Big gaps here mean the "consensus" itself is uncertain: be careful
     trading SIG against it.

fair value and band come from pipeline.fairvalue (race-level de-vig,
spread-weighted blend). Read its docstring before trusting a number.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from decimal import Decimal
from typing import Dict

from pipeline.pricing import WIDE_SPREAD

OUTSIDE = ("polymarket", "kalshi")
MAX_AGE_HOURS = 6   # ignore snapshots older than this in DB mode


def latest_from_db(max_age_hours: int) -> Dict[str, Dict[str, dict]]:
    """{question_key: {source_id: {prob, bid, ask, at}}} from the newest snapshot of each.

    question_key is stamped on a snapshot at INSERT time, so rows captured
    before a contract was mapped have NULL and would be invisible here — which
    is the normal case for SIG, where we snapshot from minute one and map
    later. So the mapping is resolved again at query time.

    A row whose mapping is flipped (yes_means_yes = false) is skipped unless it
    was stamped, because the stored implied_prob is then in the CONTRACT's
    orientation, not our question's, and silently flipping it here would be a
    lie. Those rows become usable on the next ingest of that source.
    """
    from db.connection import get_connection

    with get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (source_id, resolved_key)
                   resolved_key, source_id, implied_prob, best_bid, best_ask, captured_at
              FROM (
                SELECT q.source_id, q.implied_prob, q.best_bid, q.best_ask, q.captured_at,
                       COALESCE(q.question_key, m.question_key) AS resolved_key
                  FROM quote_snapshots q
                  LEFT JOIN source_mappings m
                         ON m.source_id = q.source_id AND m.external_id = q.external_id
                 WHERE q.captured_at > now() - make_interval(hours => %s)
                   AND (q.question_key IS NOT NULL
                        OR (m.question_key IS NOT NULL AND m.yes_means_yes))
              ) r
             WHERE resolved_key IS NOT NULL
             ORDER BY source_id, resolved_key, captured_at DESC
            """,
            (max_age_hours,),
        )
        out: Dict[str, Dict[str, dict]] = defaultdict(dict)
        for key, src, prob, bid, ask, at in cur.fetchall():
            out[key][src] = {"prob": prob, "bid": bid, "ask": ask, "at": at}
        return out


def latest_live(include_sig: bool = True) -> Dict[str, Dict[str, dict]]:
    from pipeline import ingest
    from pipeline.seed import load_mappings_from_csv

    out: Dict[str, Dict[str, dict]] = defaultdict(dict)
    for src in OUTSIDE:
        rows, errors = ingest.collect(src, load_mappings_from_csv(src))
        for m, q in rows:
            out[m["question_key"]][src] = {"prob": q.implied_prob, "bid": q.best_bid, "ask": q.best_ask}
        if errors:
            print(f"({src}: {len(errors)} markets could not be fetched)")
    if not include_sig:
        return out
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


def _f(x) -> str:
    return "  -   " if x is None else f"{x:6.3f}"


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true", help="fetch now instead of reading the DB")
    parser.add_argument("--top", type=int, default=25)
    parser.add_argument("--min-gap", type=float, default=None,
                        help="hide rows whose net edge / gap is below this (default: show all)")
    parser.add_argument("--max-age-hours", type=int, default=MAX_AGE_HOURS)
    args = parser.parse_args(argv)
    data = latest_live() if args.live else latest_from_db(args.max_age_hours)
    min_gap = Decimal(str(args.min_gap)) if args.min_gap is not None else None

    # 1. SIG vs fair value -------------------------------------------------------
    from pipeline import fairvalue
    from pipeline.ingest_sig import load_sig_mappings
    from pipeline.seed import RULES_DIFFER

    race_of = fairvalue.race_of_from_seeds() if args.live else fairvalue.race_of_from_db()
    try:
        flagged = {m["question_key"] for m in load_sig_mappings(use_db=not args.live).values()
                   if RULES_DIFFER in (m.get("notes") or "")}
    except Exception:
        flagged = set()
    fvs = fairvalue.compute(data, race_of)
    sig_rows = []
    for key, by_src in data.items():
        s, fv = by_src.get("sig"), fvs.get(key)
        if not s or fv is None:
            continue
        buy_yes = fv.fair - s["ask"] if s["ask"] is not None else None
        buy_no = s["bid"] - fv.fair if s["bid"] is not None else None
        options = [(e, side) for e, side in ((buy_yes, "YES"), (buy_no, "NO")) if e is not None]
        best, side = max(options, default=(None, "-"), key=lambda o: o[0])
        net = best - fv.band if best is not None else None
        sig_rows.append((net, key, s, fv, buy_yes, buy_no, side))
    print(f"\nSIG vs fair value ({len(sig_rows)} mapped SIG contracts with outside prices)")
    if sig_rows:
        print(f"{'question':30} {'SIGbid':>6} {'SIGask':>6} {'fair':>6} {'±band':>6} "
              f"{'buyYES':>7} {'buyNO':>7} {'net':>6}  side  n_src")
        sig_rows.sort(key=lambda r: (r[0] is None, -(r[0] or 0)))
        for net, key, s, fv, by, bn, side in sig_rows[:args.top]:
            if min_gap is not None and (net is None or net < min_gap):
                continue
            mark = f"  {RULES_DIFFER}: not comparable, never sized" if key in flagged else ""
            print(f"{key:30} {_f(s['bid'])} {_f(s['ask'])} {_f(fv.fair)} {_f(fv.band)} "
                  f"{_f(by):>7} {_f(bn):>7} {_f(net)}  {side if (net or 0) > 0 else '-':4}  "
                  f"{fv.n_sources}{mark}")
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
        if min_gap is not None and gap < min_gap:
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
