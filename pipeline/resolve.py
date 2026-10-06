"""Record how contracts settled, and derive the outcome of each question.

    python -m pipeline.resolve              # fetch settlements, write the DB
    python -m pipeline.resolve --dry-run    # fetch and print, write nothing

Sources of truth, in order:
  1. seeds/outcomes.csv (hand-entered; always wins). Use it when a race is
     called but the markets haven't settled yet, or to settle a conflict.
  2. The mapped Polymarket / Kalshi / SIG contracts' own settlements, oriented
     to our question (flipped where yes_means_yes = false). They must AGREE;
     a disagreement is printed and no outcome is recorded.

How each source reports a settlement:
  Kalshi      status 'finalized' and result 'yes' / 'no'
  Polymarket  closed, umaResolutionStatus 'resolved', outcome prices exactly 1 / 0
  SIG         market status 'settled'; settledWith 'YES' / 'NO' for a binary
              market, or the winning option's label for a multi-outcome market
              (an assumption from the API docs: check the first real settlement),
              'REFUND' for a voided market.

Every settled SIG contract is recorded, mapped or not, so `pipeline.calibrate`
can score SIG's own prices during the competition.
"""

from __future__ import annotations

import argparse
import csv
import sys
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from pipeline.seed import SEEDS_DIR
from pipeline.sources import kalshi, polymarket

OUTCOMES_IN = SEEDS_DIR / "outcomes.csv"
Resolution = Tuple[Optional[bool], Optional[str], str]  # (resolved_yes, resolved_at, raw)


# ---------------------------------------------------------------------------
# per-source: raw market -> Resolution, or None if not settled (pure)
# ---------------------------------------------------------------------------

def kalshi_resolution(raw: dict) -> Optional[Resolution]:
    result = (raw.get("result") or "").lower()
    if raw.get("status") != "finalized" or result not in ("yes", "no"):
        return None
    return result == "yes", raw.get("settlement_ts") or raw.get("close_time"), result


def polymarket_resolution(raw: dict) -> Optional[Resolution]:
    if not raw.get("closed") or raw.get("umaResolutionStatus") != "resolved":
        return None
    outcomes = [o.lower() for o in (polymarket._parse_json_list(raw.get("outcomes")) or [])]
    prices = polymarket._parse_json_list(raw.get("outcomePrices")) or []
    if "yes" not in outcomes or len(prices) != len(outcomes):
        return None
    p_yes = Decimal(str(prices[outcomes.index("yes")]))
    when = raw.get("closedTime") or raw.get("endDate")
    if p_yes == 1:
        return True, when, "Yes"
    if p_yes == 0:
        return False, when, "No"
    return None, when, f"split {p_yes}"   # 50-50 / voided


def sig_resolutions(markets: List[dict]) -> Dict[str, Resolution]:
    """{exchange_id: Resolution} for settled SIG markets; prints anything unclear."""
    out: Dict[str, Resolution] = {}
    for m in markets:
        sw = m.get("settledWith")
        if m.get("status") != "settled" or not sw:
            continue
        when = m.get("settledOn")
        for ex in m.get("exchanges", []):
            xid, opt = str(ex["id"]), (ex.get("option") or "YES")
            if sw.upper() == "REFUND":
                out[xid] = (None, when, sw)
            elif not m.get("isMultiOutcome"):
                if sw.upper() in ("YES", "NO"):
                    out[xid] = (sw.upper() == "YES", when, sw)
                else:
                    print(f"  SIG market {m['id']}: unexpected settledWith {sw!r} on a binary market, skipped")
            elif sw.upper() in ("YES", "NO"):
                print(f"  SIG market {m['id']}: multi-outcome settled with {sw!r}, can't tell which "
                      f"option won; add the outcome by hand")
            else:
                out[xid] = (sw.strip().lower() == opt.strip().lower(), when, sw)
    return out


# ---------------------------------------------------------------------------
# outcomes per question (pure)
# ---------------------------------------------------------------------------

def derive_outcomes(mappings: List[dict], resolutions: Dict[Tuple[str, str], Resolution],
                    manual: Dict[str, dict]) -> Tuple[Dict[str, dict], List[str]]:
    """mappings: [{source_id, external_id, question_key, yes_means_yes}].
    Returns ({question_key: {outcome, resolved_at, basis}}, [conflict messages])."""
    votes: Dict[str, List[Tuple[str, bool, Optional[str]]]] = {}
    for m in mappings:
        r = resolutions.get((m["source_id"], m["external_id"]))
        if not r or r[0] is None:
            continue
        yes = r[0] if m["yes_means_yes"] else not r[0]
        votes.setdefault(m["question_key"], []).append((m["source_id"], yes, r[1]))
    out, conflicts = {}, []
    for key, vs in votes.items():
        if key in manual:
            continue
        answers = {v[1] for v in vs}
        if len(answers) > 1:
            conflicts.append(f"{key}: " + ", ".join(f"{s}={'YES' if y else 'NO'}" for s, y, _ in vs))
            continue
        out[key] = {"outcome": answers.pop(), "resolved_at": min((v[2] for v in vs if v[2]), default=None),
                    "basis": "+".join(sorted({v[0] for v in vs}))}
    for key, m in manual.items():
        out[key] = m
    return out, conflicts


def load_manual() -> Dict[str, dict]:
    if not OUTCOMES_IN.exists():
        return {}
    with OUTCOMES_IN.open(newline="") as f:
        rows = list(csv.DictReader(f))
    out = {}
    for r in rows:
        val = r["outcome"].strip().lower()
        if val not in ("true", "false"):
            raise ValueError(f"seeds/outcomes.csv: outcome for {r['question_key']} must be true/false")
        out[r["question_key"]] = {"outcome": val == "true", "resolved_at": r.get("resolved_at") or None,
                                  "basis": "manual"}
    return out


# ---------------------------------------------------------------------------
# I/O
# ---------------------------------------------------------------------------

def fetch_all(mappings: List[dict]) -> Dict[Tuple[str, str], Resolution]:
    res: Dict[Tuple[str, str], Resolution] = {}
    ids = {s: [m["external_id"] for m in mappings if m["source_id"] == s] for s in ("polymarket", "kalshi")}
    for xid, raw in kalshi.fetch_markets(ids["kalshi"]).items():
        r = kalshi_resolution(raw)
        if r:
            res[("kalshi", xid)] = r
    for xid, raw in polymarket.fetch_markets(ids["polymarket"]).items():
        r = polymarket_resolution(raw)
        if r:
            res[("polymarket", xid)] = r
    try:
        from config import SIG_TOURNAMENT
        from pipeline.sources import sig

        if SIG_TOURNAMENT:
            client = sig.SigClient()
            for xid, r in sig_resolutions(client.tournament_markets(SIG_TOURNAMENT, status="settled")).items():
                res[("sig", xid)] = r
    except Exception as exc:
        print(f"(SIG skipped: {exc})")
    return res


def mappings_from_db(cur) -> List[dict]:
    cur.execute("SELECT source_id, external_id, question_key, yes_means_yes FROM source_mappings")
    return [dict(zip(("source_id", "external_id", "question_key", "yes_means_yes"), r)) for r in cur.fetchall()]


def mappings_from_seeds() -> List[dict]:
    from pipeline.seed import load_mappings_from_csv

    return [{**m, "source_id": s} for s in ("polymarket", "kalshi", "sig") for m in load_mappings_from_csv(s)]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print only; no DB needed")
    args = parser.parse_args(argv)

    if args.dry_run:
        mappings = mappings_from_seeds()
    else:
        from db.connection import get_connection

        with get_connection() as conn, conn.cursor() as cur:
            mappings = mappings_from_db(cur)
    resolutions = fetch_all(mappings)
    outcomes, conflicts = derive_outcomes(mappings, resolutions, load_manual())

    by_src: Dict[str, int] = {}
    for (s, _), _r in resolutions.items():
        by_src[s] = by_src.get(s, 0) + 1
    print("settled contracts: " + (", ".join(f"{s}={n}" for s, n in sorted(by_src.items())) or "none yet"))
    print(f"question outcomes: {len(outcomes)}")
    for c in conflicts:
        print(f"  CONFLICT {c}  (resolution rules differ? decide in seeds/outcomes.csv)")

    if args.dry_run:
        print("(dry run: nothing written)")
        return 0
    from db.connection import get_connection
    from db.ledger import record

    with record("resolve") as run_row, get_connection() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO contract_resolutions (source_id, external_id, resolved_yes, resolved_at, raw)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (source_id, external_id) DO UPDATE SET
                resolved_yes = EXCLUDED.resolved_yes, resolved_at = EXCLUDED.resolved_at,
                raw = EXCLUDED.raw, recorded_at = now()
            """,
            [(s, x, r[0], r[1], r[2]) for (s, x), r in resolutions.items()],
        )
        cur.executemany(
            """
            INSERT INTO outcomes (question_key, outcome, resolved_at, basis)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (question_key) DO UPDATE SET
                outcome = EXCLUDED.outcome, resolved_at = EXCLUDED.resolved_at,
                basis = EXCLUDED.basis, recorded_at = now()
            """,
            [(k, o["outcome"], o["resolved_at"], o["basis"]) for k, o in outcomes.items()],
        )
        conn.commit()
        run_row.rows = len(resolutions)
        run_row.note(f"{len(resolutions)} resolutions, {len(outcomes)} outcomes")
        if conflicts:
            run_row.partial(f"{len(conflicts)} conflicting settlement(s) need a manual outcome")
    print(f"wrote {len(resolutions)} contract resolutions, {len(outcomes)} outcomes")
    return 1 if conflicts else 0


if __name__ == "__main__":
    sys.exit(main())
