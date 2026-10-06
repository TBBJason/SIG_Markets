-- ============================================================================
-- Migration 007: the run ledger (did the pipeline actually run?)
-- ============================================================================
-- Every other table in this schema answers a question about the *world*:
-- what were the prices, what is fair value, what settled. None of them answer
-- a question about the *pipeline*: did ingest run in the last 6 hours, did it
-- succeed, and how much did it write?
--
-- Today that is only inferrable. You look at max(captured_at) in
-- quote_snapshots and guess. That inference breaks in the one case that
-- matters most: a run that half-worked. `ingest` commits the rows it did
-- collect even when some markets errored (see pipeline/ingest.py), so a
-- partial snapshot leaves a fresh max(captured_at) and looks perfectly
-- healthy. Worse, `fairvalue` on stale data computes zero rows, prints
-- "0 fair values" and exits 0 — a failure that looks exactly like success.
--
-- So: the pipeline's own execution history is data, and it belongs in the
-- database next to everything else. Logs tell you what happened *during* a
-- run if you still have the terminal open. A ledger tells you whether the
-- system is healthy *right now*, from SQL, and that is the only form a
-- sizing or trading step can actually check before it risks capital.
--
-- Design notes:
--   * A row is INSERTed when a stage starts (status 'running') and UPDATEd
--     when it ends. A row stuck in 'running' is itself the signal that a
--     process was killed — crashes that never write a "failed" row are
--     precisely the ones you need to see.
--   * status is a CHECK-ed enum, not free text, so a typo can't invent a
--     state that health queries then silently ignore.
--   * 'partial' is a first-class outcome, distinct from 'ok' and 'failed'.
--     It maps to ingest's "committed good rows but some markets errored"
--     case, which is the whole reason this table exists.
--   * rows_written lets you alert on *volume*, not just on exceptions. A run
--     that writes 3 rows where it normally writes 1,050 returned HTTP 200 on
--     every call and is still broken (e.g. the hardcoded Polymarket tag ids
--     going stale for a future cycle).
--   * Cost: ~200 bytes/row. At one snapshot cycle every 3h plus a 5-minute
--     SIG poll that is ~1.8 MB over a 30-day cycle — about 0.4% of Neon's
--     free 0.5 GB, and it is the cheapest row in the schema per unit of
--     operational certainty.
-- ============================================================================

CREATE TABLE IF NOT EXISTS run_ledger (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    stage         TEXT NOT NULL,              -- 'ingest:polymarket', 'fairvalue', 'ingest_sig', ...
    status        TEXT NOT NULL DEFAULT 'running'
                  CHECK (status IN ('running', 'ok', 'partial', 'failed')),
    started_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at   TIMESTAMPTZ,                -- NULL while running, or if the process was killed
    rows_written  INTEGER,                    -- for volume assertions, not just error checks
    detail        TEXT,                       -- short human note, e.g. '1054 quotes, 2 errors'
    error         TEXT                        -- exception text when status = 'failed'
);

-- "what happened to this stage recently", the ledger's main read pattern.
CREATE INDEX IF NOT EXISTS idx_ledger_stage_time
    ON run_ledger (stage, started_at DESC);

-- "when did this stage last fully succeed" — the freshness question a sizing
-- step must ask. A partial index keeps it small and makes the lookup a single
-- index hit even once the table has tens of thousands of rows.
CREATE INDEX IF NOT EXISTS idx_ledger_stage_ok
    ON run_ledger (stage, started_at DESC)
    WHERE status = 'ok';
