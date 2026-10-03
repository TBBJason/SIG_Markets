"""Score every predictor against what actually happened.

    python -m pipeline.calibrate                  # forecasts as of 24h before resolution
    python -m pipeline.calibrate --horizon 168    # ... as of one week before
    python -m pipeline.calibrate --bins 5

Run `python -m pipeline.resolve` first; it records the outcomes.

Predictors scored, each with the LAST forecast at or before the CUTOFF, so
nobody gets credit for seeing the result:

    cutoff = min(event date, settlement date) - horizon

Why the minimum, and not just the settlement date: sources settle at very
different times. SIG settles on *final, certified* results, "delayed until
final results are certified" after a recount or legal challenge — which can
be weeks after election night. Measuring back from settlement would then
select a forecast made days AFTER the winner was publicly known, and every
predictor would look brilliant. The event date (questions.resolves_on for a
question, source_contracts.closes_at for a SIG contract) anchors the cutoff
to before the election regardless of settlement lag.
  fair           our Phase 3 fair value (fair_values)
  polymarket     Polymarket implied_prob
  kalshi         Kalshi implied_prob
  sig            SIG implied_prob on contracts mapped to our questions
  sig-contracts  SIG implied_prob on EVERY settled SIG contract, mapped or
                 not, scored against SIG's own settlement. This one works
                 during the competition and answers "is SIG biased?"

Metrics (lower is better):
  Brier    = mean (p - outcome)^2.  0.25 = always saying 50%; 0 = perfect.
  log loss = -mean(o*ln p + (1-o)*ln(1-p)), p clipped to [0.001, 0.999].
             Punishes confident misses much harder than Brier.
Calibration table: in each probability bin, mean forecast vs how often it
actually happened. A well-calibrated 20% bin comes true ~20% of the time. If
SIG's 10-20% contracts come true only 5% of the time, SIG overprices longshots:
that's a systematic edge (sell longshots), whatever the fair value says.
"""

from __future__ import annotations

import argparse
import math
from typing import Dict, List, Sequence, Tuple

Pair = Tuple[float, bool]   # (forecast probability, outcome)
CLIP = 0.001


def brier(pairs: Sequence[Pair]) -> float:
    return sum((p - (1.0 if o else 0.0)) ** 2 for p, o in pairs) / len(pairs)


def log_loss(pairs: Sequence[Pair]) -> float:
    total = 0.0
    for p, o in pairs:
        p = min(max(p, CLIP), 1 - CLIP)
        total += -math.log(p if o else 1 - p)
    return total / len(pairs)


def calibration_table(pairs: Sequence[Pair], bins: int = 10) -> List[Tuple[float, float, int, float, float]]:
    """[(lo, hi, n, mean_forecast, observed_rate)] for non-empty bins."""
    rows = []
    for b in range(bins):
        lo, hi = b / bins, (b + 1) / bins
        sel = [(p, o) for p, o in pairs if lo <= p < hi or (b == bins - 1 and p == 1.0)]
        if sel:
            rows.append((lo, hi, len(sel), sum(p for p, _ in sel) / len(sel),
                         sum(1 for _, o in sel if o) / len(sel)))
    return rows


# ---------------------------------------------------------------------------
# DB reads: one (forecast, outcome) pair per question / contract
# ---------------------------------------------------------------------------

def _question_pairs(cur, source_id: str, horizon_h: int) -> List[Pair]:
    cur.execute(
        """
        SELECT s.implied_prob, o.outcome
          FROM outcomes o
          LEFT JOIN questions qq ON qq.question_key = o.question_key
          CROSS JOIN LATERAL (
                SELECT LEAST(qq.resolves_on::timestamptz, o.resolved_at) AS at) cut
          JOIN LATERAL (
                SELECT q.implied_prob FROM quote_snapshots q
                 WHERE q.source_id = %s AND q.question_key = o.question_key
                   AND q.implied_prob IS NOT NULL
                   AND (cut.at IS NULL OR q.captured_at <= cut.at - make_interval(hours => %s))
                 ORDER BY q.captured_at DESC LIMIT 1) s ON TRUE
        """,
        (source_id, horizon_h),
    )
    return [(float(p), bool(o)) for p, o in cur.fetchall()]


def _fair_pairs(cur, horizon_h: int) -> List[Pair]:
    cur.execute(
        """
        SELECT f.fair_prob, o.outcome
          FROM outcomes o
          LEFT JOIN questions qq ON qq.question_key = o.question_key
          CROSS JOIN LATERAL (
                SELECT LEAST(qq.resolves_on::timestamptz, o.resolved_at) AS at) cut
          JOIN LATERAL (
                SELECT fv.fair_prob FROM fair_values fv
                 WHERE fv.question_key = o.question_key
                   AND (cut.at IS NULL OR fv.computed_at <= cut.at - make_interval(hours => %s))
                 ORDER BY fv.computed_at DESC LIMIT 1) f ON TRUE
        """,
        (horizon_h,),
    )
    return [(float(p), bool(o)) for p, o in cur.fetchall()]


def _sig_contract_pairs(cur, horizon_h: int) -> List[Pair]:
    """SIG's own price vs SIG's own settlement, in the CONTRACT's orientation.
    Snapshots of flipped mappings store our question's side, so flip back."""
    cur.execute(
        """
        SELECT s.implied_prob, s.rule, r.resolved_yes
          FROM contract_resolutions r
          LEFT JOIN source_contracts c
                 ON c.source_id = r.source_id AND c.external_id = r.external_id
          CROSS JOIN LATERAL (
                SELECT LEAST(c.closes_at, r.resolved_at) AS at) cut
          JOIN LATERAL (
                SELECT q.implied_prob, q.extra_json->>'price_rule' AS rule FROM quote_snapshots q
                 WHERE q.source_id = 'sig' AND q.external_id = r.external_id
                   AND q.implied_prob IS NOT NULL
                   AND (cut.at IS NULL OR q.captured_at <= cut.at - make_interval(hours => %s))
                 ORDER BY q.captured_at DESC LIMIT 1) s ON TRUE
         WHERE r.source_id = 'sig' AND r.resolved_yes IS NOT NULL
        """,
        (horizon_h,),
    )
    out = []
    for p, rule, yes in cur.fetchall():
        p = float(p)
        out.append((1 - p if (rule or "").endswith("+flipped") else p, bool(yes)))
    return out


def load_all(horizon_h: int) -> Dict[str, List[Pair]]:
    from db.connection import get_connection

    with get_connection() as conn, conn.cursor() as cur:
        return {
            "fair": _fair_pairs(cur, horizon_h),
            "polymarket": _question_pairs(cur, "polymarket", horizon_h),
            "kalshi": _question_pairs(cur, "kalshi", horizon_h),
            "sig": _question_pairs(cur, "sig", horizon_h),
            "sig-contracts": _sig_contract_pairs(cur, horizon_h),
        }


def report(scored: Dict[str, List[Pair]], bins: int) -> None:
    print(f"{'predictor':14} {'n':>5} {'Brier':>7} {'log loss':>9}")
    for name, pairs in scored.items():
        if pairs:
            print(f"{name:14} {len(pairs):>5} {brier(pairs):7.4f} {log_loss(pairs):9.4f}")
        else:
            print(f"{name:14} {0:>5}       -         -")
    print("(always-50% baseline: Brier 0.2500, log loss 0.6931)")
    for name in ("fair", "sig-contracts"):
        pairs = scored.get(name) or []
        if len(pairs) < 10:
            continue
        print(f"\ncalibration: {name}")
        print(f"{'bin':>11} {'n':>5} {'forecast':>9} {'happened':>9}")
        for lo, hi, n, mf, obs in calibration_table(pairs, bins):
            print(f"{lo:4.2f}-{hi:4.2f}  {n:>5} {mf:9.3f} {obs:9.3f}")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--horizon", type=int, default=24,
                        help="hours before min(event date, settlement) (default 24)")
    parser.add_argument("--bins", type=int, default=10)
    args = parser.parse_args(argv)
    scored = load_all(args.horizon)
    if not any(scored.values()):
        print("Nothing to score yet: no resolved questions or settled SIG contracts with forecasts "
              "before them. Run `python -m pipeline.resolve` after markets settle.")
        return
    print(f"forecasts as of {args.horizon}h before min(event date, settlement)\n")
    report(scored, args.bins)


if __name__ == "__main__":
    main()
