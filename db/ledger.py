"""Record every pipeline run in the database, and report on freshness.

Why this module exists
----------------------
The pipeline is a set of commands you (or cron) run by hand. Nothing currently
knows whether they ran. "Did ingest succeed in the last 6 hours?" can only be
answered by eyeballing max(captured_at) and guessing — and that inference is
wrong in the two cases that matter:

  * `ingest` commits the rows it *did* collect even when some markets errored,
    so a partial snapshot leaves a fresh timestamp and looks healthy.
  * `fairvalue` on stale input computes zero rows, prints "0 fair values" and
    exits 0. A silent no-op is indistinguishable from success.

So each stage writes a ledger row: one INSERT when it starts, one UPDATE when
it ends. See db/migrations/007_run_ledger.sql for the schema rationale.

The cardinal rule here
----------------------
**Observability must never break the thing it observes.** Every database call
in this module is wrapped so that a ledger failure degrades to a warning on
stderr and the pipeline carries on. An ingest run must not die because the
bookkeeping table was unreachable. This is why `record()` opens its own
short-lived connection instead of joining the caller's transaction: if the
caller rolls back, we still want the evidence that it tried, and if we fail,
the caller's commit is untouched.

Usage
-----
    from db.ledger import record

    with record("ingest:polymarket") as run:
        rows = do_the_work()
        run.rows = len(rows)
        if errors:
            run.partial(f"{len(errors)} markets errored")

Reporting
---------
This module doubles as the operational surface for the pipeline — the one
place to ask "is it healthy" and "how much room is left":

    python -m db.ledger                 # recent runs + freshness per stage
    python -m db.ledger --stage ingest:kalshi --limit 20
    python -m db.ledger --check         # exit 1 if any stage is stale or unhealthy
    python -m db.ledger --storage       # table sizes + days of headroom
"""

from __future__ import annotations

import argparse
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

# How old a stage's last *successful* run may be before it is "stale".
#
# Rule of thumb: set the tolerance to roughly 2x the schedule, so one missed
# run is a warning rather than an alarm, but two in a row is an alarm. These
# mirror the cadence in the Makefile and RUNBOOK.md — if you change the cron
# schedule, change these too. The coupling is deliberate and worth stating:
# the 6-hour figure is the same assumption baked into the --max-age-hours
# default in compare.py/fairvalue.py/size.py, which silently drops older data.
FRESHNESS_SLA_HOURS: Dict[str, float] = {
    "seed": 24 * 14,        # reference data; human-gated, changes rarely
    "ingest:polymarket": 6,  # cron every 3h
    "ingest:kalshi": 6,      # cron every 3h
    "fairvalue": 6,          # runs immediately after ingest
    "ingest_sig": 1,         # cron every 5 min; 1h means ~12 misses in a row
    "resolve": 24 * 7,       # only meaningful once contracts start settling
}

_MAX_ERROR_CHARS = 2000

# A burn-rate projection needs a window spanning several ingest cycles. Below
# this, `--storage` reports what it has and declines to extrapolate.
MIN_PROJECTION_HOURS = 6.0


def _warn(msg: str) -> None:
    print(f"  (ledger: {msg})", file=sys.stderr)


class Run:
    """Handle a stage uses to describe its own outcome.

    Set `rows` to the number of rows written so you can later alert on volume,
    not just on exceptions. Call `partial()` when the run committed useful data
    but something went wrong — that distinction is the point of the table.
    """

    def __init__(self, stage: str) -> None:
        self.stage = stage
        self.rows: Optional[int] = None
        self.detail: Optional[str] = None
        self.status: str = "ok"
        self._id: Optional[int] = None

    def partial(self, detail: Optional[str] = None) -> None:
        self.status = "partial"
        if detail:
            self.detail = detail

    def note(self, detail: str) -> None:
        self.detail = detail


def _start(stage: str) -> Optional[int]:
    """Insert the 'running' row. Returns its id, or None if the write failed."""
    try:
        from db.connection import get_connection

        with get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO run_ledger (stage, status) VALUES (%s, 'running') RETURNING id",
                (stage,),
            )
            run_id = cur.fetchone()[0]
            conn.commit()
            return run_id
    except Exception as exc:  # never let bookkeeping break the pipeline
        _warn(f"could not open a ledger row for {stage}: {exc}")
        return None


def _finish(
    run_id: Optional[int],
    status: str,
    rows: Optional[int],
    detail: Optional[str],
    error: Optional[str],
) -> None:
    if run_id is None:
        return
    try:
        from db.connection import get_connection

        with get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE run_ledger
                   SET status = %s, finished_at = now(), rows_written = %s,
                       detail = %s, error = %s
                 WHERE id = %s
                """,
                (status, rows, detail, error, run_id),
            )
            conn.commit()
    except Exception as exc:
        _warn(f"could not close ledger row {run_id}: {exc}")


@contextmanager
def record(stage: str, enabled: bool = True):
    """Record one run of `stage`, whatever happens inside the block.

    Pass enabled=False for --dry-run paths: they write nothing, need no
    database, and should not appear in the ledger as if they had.

    On an exception the row is marked 'failed' with the exception text, and the
    exception is re-raised untouched — this wrapper observes, it never
    swallows. BaseException is caught so that a Ctrl-C on the long-running SIG
    collector still closes its row instead of leaving it stuck in 'running'.
    """
    run = Run(stage)
    if enabled:
        run._id = _start(stage)
    try:
        yield run
    except BaseException as exc:
        text = f"{type(exc).__name__}: {exc}"[:_MAX_ERROR_CHARS]
        if enabled:
            _finish(run._id, "failed", run.rows, run.detail, text)
        raise
    if enabled:
        _finish(run._id, run.status, run.rows, run.detail, None)


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def recent(cur, stage: Optional[str], limit: int) -> List[tuple]:
    if stage:
        cur.execute(
            """
            SELECT stage, status, started_at, finished_at, rows_written, detail, error
              FROM run_ledger WHERE stage = %s
             ORDER BY started_at DESC LIMIT %s
            """,
            (stage, limit),
        )
    else:
        cur.execute(
            """
            SELECT stage, status, started_at, finished_at, rows_written, detail, error
              FROM run_ledger
             ORDER BY started_at DESC LIMIT %s
            """,
            (limit,),
        )
    return cur.fetchall()


def freshness(cur) -> List[tuple]:
    """Per stage: last successful run, last run of any kind, and median volume.

    DISTINCT ON is the Postgres-idiomatic "latest row per group" — cheaper than
    a window function and it rides the (stage, started_at DESC) indexes.
    """
    cur.execute(
        """
        WITH ok AS (
            SELECT DISTINCT ON (stage) stage, started_at, rows_written
              FROM run_ledger WHERE status = 'ok'
             ORDER BY stage, started_at DESC
        ), latest AS (
            SELECT DISTINCT ON (stage) stage, status, started_at
              FROM run_ledger
             ORDER BY stage, started_at DESC
        ), typical AS (
            SELECT stage, percentile_disc(0.5) WITHIN GROUP (ORDER BY rows_written) AS median_rows
              FROM run_ledger
             WHERE status = 'ok' AND rows_written IS NOT NULL
             GROUP BY stage
        )
        SELECT latest.stage, latest.status, latest.started_at,
               ok.started_at, ok.rows_written, typical.median_rows
          FROM latest
          LEFT JOIN ok USING (stage)
          LEFT JOIN typical USING (stage)
         ORDER BY latest.stage
        """
    )
    return cur.fetchall()


def _age(ts: Optional[datetime]) -> str:
    if ts is None:
        return "never"
    secs = (datetime.now(timezone.utc) - ts).total_seconds()
    if secs < 90:
        return f"{int(secs)}s ago"
    if secs < 5400:
        return f"{secs / 60:.0f}m ago"
    if secs < 172800:
        return f"{secs / 3600:.1f}h ago"
    return f"{secs / 86400:.1f}d ago"


def check(cur) -> int:
    """Health check. Returns the number of problems found (0 = healthy).

    Three independent failure modes, because they fail differently:
      stale    — the stage has not succeeded within its SLA (cron is dead,
                 credentials expired, API changed shape)
      stuck    — a row is still 'running' long past its SLA, i.e. the process
                 was killed without ever recording a failure
      low rows — it succeeded but wrote far less than usual, which is the
                 HTTP-200-and-still-broken case no exception will catch
    """
    problems: List[str] = []
    rows = freshness(cur)
    seen = {r[0] for r in rows}

    for stage, status, last_any, last_ok, last_rows, median_rows in rows:
        sla = FRESHNESS_SLA_HOURS.get(stage)
        if sla is None:
            continue
        limit = timedelta(hours=sla)
        now = datetime.now(timezone.utc)

        if last_ok is None:
            problems.append(f"STALE    {stage}: no successful run on record")
        elif now - last_ok > limit:
            problems.append(
                f"STALE    {stage}: last success {_age(last_ok)}, SLA {sla:g}h"
            )
        if status == "running" and now - last_any > limit:
            problems.append(
                f"STUCK    {stage}: a run started {_age(last_any)} never finished "
                f"(process killed?)"
            )
        if status == "failed":
            problems.append(f"FAILED   {stage}: most recent run failed ({_age(last_any)})")
        if (
            last_rows is not None
            and median_rows
            and median_rows >= 20
            and last_rows < median_rows * 0.5
        ):
            problems.append(
                f"LOW ROWS {stage}: last success wrote {last_rows}, "
                f"typical is {median_rows} — succeeded but probably incomplete"
            )

    for stage in sorted(set(FRESHNESS_SLA_HOURS) - seen):
        problems.append(f"MISSING  {stage}: has never run")

    if not problems:
        print(f"healthy: {len(seen)} stage(s), all within their freshness SLA.")
        return 0
    print(f"{len(problems)} problem(s):")
    for p in problems:
        print(f"  {p}")
    return len(problems)


def report(cur, stage: Optional[str], limit: int, full: bool = False) -> None:
    print(f"{'stage':22} {'last run':>12} {'status':>8} {'last success':>14} {'rows':>7} {'typical':>8}")
    for s, status, last_any, last_ok, last_rows, median_rows in freshness(cur):
        print(
            f"{s:22} {_age(last_any):>12} {status:>8} {_age(last_ok):>14} "
            f"{('-' if last_rows is None else last_rows):>7} "
            f"{('-' if median_rows is None else median_rows):>8}"
        )

    rows = recent(cur, stage, limit)
    if not rows:
        print("\nNo runs recorded yet. Run the pipeline once (migration 007 applied?).")
        return
    label = f"{stage} runs" if stage else "runs"
    print(f"\nlast {len(rows)} {label}:")
    for s, status, started, finished, nrows, detail, error in rows:
        dur = f"{(finished - started).total_seconds():.0f}s" if finished else "--"
        line = (f"  {started:%Y-%m-%d %H:%M:%S} {s:22} {status:8} {dur:>6} "
                f"{('' if nrows is None else nrows):>6}")
        # The full exception is kept in the database, but a requests ProxyError
        # carries the entire batched URL (1,000+ chars) and would make this
        # table unreadable. One line per run matters more here than one
        # complete stack trace; query the row by id when you need the rest.
        raw = error or detail
        extra = raw if full else _one_line(raw)
        print(f"{line}  {extra}" if extra else line)
    if not full and any((e or d) and len(e or d) > 96 for *_, d, e in rows):
        print("\n(some messages truncated; add --full for the complete text)")


def _one_line(text: Optional[str], width: int = 96) -> str:
    if not text:
        return ""
    flat = " ".join(text.split())
    return flat if len(flat) <= width else flat[: width - 1] + "…"


def storage(cur, quota_mb: float) -> int:
    """Table sizes plus a burn-rate projection against the storage quota.

    Capacity is a live operational risk here, not a someday problem: Neon's
    free plan is 0.5 GB and quote_snapshots is append-only with no retention
    policy. The number that matters is not "how big is it" but "how many days
    of headroom is the current cadence buying me", so this projects forward
    from the last 24 hours of actual writes.
    """
    cur.execute(
        """
        SELECT c.relname,
               pg_total_relation_size(c.oid) AS bytes,
               s.n_live_tup
          FROM pg_class c
          JOIN pg_stat_user_tables s ON s.relid = c.oid
         WHERE c.relkind = 'r'
         ORDER BY bytes DESC
        """
    )
    tables = cur.fetchall()
    cur.execute("SELECT pg_database_size(current_database())")
    total = cur.fetchone()[0]

    print(f"{'table':24} {'size':>10} {'rows':>10} {'bytes/row':>10}")
    for name, nbytes, nrows in tables:
        per = f"{nbytes / nrows:.0f}" if nrows else "-"
        print(f"{name:24} {nbytes / 1e6:9.1f}M {('-' if nrows is None else nrows):>10} {per:>10}")

    quota = quota_mb * 1e6
    print(f"\ndatabase total: {total / 1e6:.1f}M of {quota_mb:.0f}M quota "
          f"({100 * total / quota:.1f}%)")

    # Burn rate from observed writes, not from assumptions.
    #
    # The window has to be wide enough to contain several ingest cycles.
    # Extrapolating from a single cycle is worse than not projecting at all:
    # ~2,100 rows land within a couple of seconds of each other, so a naive
    # rows/elapsed calculation reads that as ~100k rows/day and screams about
    # 10 days of headroom when the real figure is months.
    cur.execute(
        """
        SELECT count(*), min(captured_at), max(captured_at)
          FROM quote_snapshots
         WHERE captured_at > now() - interval '7 days'
        """
    )
    n, first, last = cur.fetchone()
    if not n or not first:
        print("no snapshots in the last 7 days; nothing to project.")
        return 0

    span_hours = (last - first).total_seconds() / 3600
    if span_hours < MIN_PROJECTION_HOURS:
        print(f"{n} snapshot rows so far, spanning {span_hours:.1f}h. "
              f"A burn rate needs at least {MIN_PROJECTION_HOURS:g}h of history "
              f"(a few ingest cycles) before it means anything.")
        return 0

    rows_per_day = n * 24 / span_hours
    # Derive bytes/row from this database rather than hardcoding the ~400 B
    # figure measured in docs/concepts/phase1-coverage.md — indexes grow too.
    snap = next((b for name, b, _ in tables if name == "quote_snapshots"), None)
    snap_rows = next((r for name, _, r in tables if name == "quote_snapshots"), None)
    per_row = (snap / snap_rows) if snap and snap_rows else 400.0
    mb_per_day = rows_per_day * per_row / 1e6
    headroom = (quota - total) / (mb_per_day * 1e6) if mb_per_day > 0 else float("inf")

    print(f"observed: {n} snapshot rows over {span_hours:.1f}h "
          f"=> {rows_per_day:.0f} rows/day at {per_row:.0f} B/row")
    print(f"burn rate: {mb_per_day:.1f} MB/day -> {headroom:.0f} days of headroom")
    if headroom < 45:
        print(f"\nWARNING: under 45 days of headroom. Slow the SIG poll interval, "
              f"or downsample quote_snapshots (see RUNBOOK.md 'Capacity').")
        return 1
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stage", help="only show runs of this stage")
    parser.add_argument("--limit", type=int, default=15)
    parser.add_argument("--check", action="store_true",
                        help="exit non-zero if any stage is stale, stuck or thin")
    parser.add_argument("--storage", action="store_true",
                        help="table sizes and days of headroom against the quota")
    parser.add_argument("--quota-mb", type=float, default=500.0,
                        help="storage quota in MB (default 500, Neon free plan)")
    parser.add_argument("--full", action="store_true",
                        help="print complete error text instead of one line per run")
    args = parser.parse_args(argv)

    from db.connection import get_connection

    with get_connection() as conn, conn.cursor() as cur:
        if args.check:
            return 1 if check(cur) else 0
        if args.storage:
            return storage(cur, args.quota_mb)
        report(cur, args.stage, args.limit, args.full)
    return 0


if __name__ == "__main__":
    sys.exit(main())
