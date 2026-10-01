-- ============================================================================
-- Migration 004: record SIG contracts before they are mapped
-- ============================================================================
-- Why: until now a snapshot could only be stored for a contract that was
-- already mapped to one of our questions. That's right for Polymarket and
-- Kalshi (we choose what to follow), but wrong for SIG: SIG is the market we
-- TRADE, its list of contracts is only revealed when the competition opens,
-- and SIG's price history from minute one is exactly what we'll want later.
-- History we didn't record can't be recovered; a mapping can be added any time.
--
-- So:
--   * source_contracts = catalogue of what a source lists (filled for SIG).
--   * quote_snapshots.external_id records WHICH contract a row came from
--     (now filled for every source).
--   * quote_snapshots.question_key becomes optional: NULL = "not mapped yet".
--     Old rows and Polymarket/Kalshi rows always have it.
-- ============================================================================

CREATE TABLE IF NOT EXISTS source_contracts (
    source_id     TEXT NOT NULL REFERENCES sources(source_id),
    external_id   TEXT NOT NULL,          -- SIG: exchange id

    market_id     TEXT,                   -- parent market; multi-outcome siblings share it
    title         TEXT NOT NULL,          -- the source's own wording
    option        TEXT,                   -- outcome label the YES price refers to ("YES", "Shapiro", ...)
    status        TEXT,                   -- open / closed / settled
    closes_at     TIMESTAMPTZ,            -- settlement date as reported by the source
    extra_json    JSONB,                  -- categories, composite/multi-outcome flags, tournament

    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),

    PRIMARY KEY (source_id, external_id)
);

CREATE INDEX IF NOT EXISTS idx_contracts_market ON source_contracts (source_id, market_id);

ALTER TABLE quote_snapshots ADD COLUMN IF NOT EXISTS external_id TEXT;
ALTER TABLE quote_snapshots ALTER COLUMN question_key DROP NOT NULL;

-- "Time series for one contract": the main read pattern for unmapped SIG rows.
CREATE INDEX IF NOT EXISTS idx_snap_contract_time
    ON quote_snapshots (source_id, external_id, captured_at DESC);
