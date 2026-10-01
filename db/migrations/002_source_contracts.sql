-- ============================================================================
-- Migration 002: source contracts + order-book fields on snapshots
-- ============================================================================
-- Why: 001 required every snapshot to point at a canonical question, which
-- means we could only record prices for contracts we'd already hand-mapped.
-- During the competition we want to capture EVERY SIG (and watched Polymarket)
-- contract from minute one, and map them to questions later. History you
-- didn't record can't be recovered; mappings can be added any time.
--
-- So:
--   * source_contracts = the catalogue of everything a source lists.
--   * quote_snapshots now keys on (source_id, external_id); question_key
--     becomes optional and is filled in when a mapping exists.
--   * best_bid / best_ask / last_price are stored explicitly so we can judge
--     how trustworthy a quote is (a 0.01 / 0.99 book says almost nothing).
-- ============================================================================


-- ---------------------------------------------------------------------------
-- source_contracts: one row per tradable contract a source lists.
--   SIG:        external_id = exchange id   (market_id = SIG market id)
--   Polymarket: external_id = condition id  (market_id = event slug)
-- Upserted on every ingest run; last_seen_at shows it's still listed.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS source_contracts (
    source_id     TEXT NOT NULL REFERENCES sources(source_id),
    external_id   TEXT NOT NULL,

    market_id     TEXT,          -- parent grouping (multi-outcome siblings share it)
    title         TEXT NOT NULL, -- the source's own wording of the question
    option        TEXT,          -- outcome label the YES price refers to ("YES", "Trump", ...)
    status        TEXT,          -- source's lifecycle status (open/closed/settled...)
    closes_at     TIMESTAMPTZ,   -- settlement / end date as reported by the source
    extra_json    JSONB,         -- categories, token ids, flags, etc.

    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),

    PRIMARY KEY (source_id, external_id)
);

CREATE INDEX IF NOT EXISTS idx_contracts_market ON source_contracts (source_id, market_id);


-- ---------------------------------------------------------------------------
-- quote_snapshots: key on the source contract; question link becomes optional.
-- ---------------------------------------------------------------------------
ALTER TABLE quote_snapshots ADD COLUMN IF NOT EXISTS external_id TEXT;
ALTER TABLE quote_snapshots ADD COLUMN IF NOT EXISTS best_bid    NUMERIC;  -- YES bid
ALTER TABLE quote_snapshots ADD COLUMN IF NOT EXISTS best_ask    NUMERIC;  -- YES ask
ALTER TABLE quote_snapshots ADD COLUMN IF NOT EXISTS last_price  NUMERIC;  -- last YES trade

ALTER TABLE quote_snapshots ALTER COLUMN question_key DROP NOT NULL;

ALTER TABLE quote_snapshots
    ADD CONSTRAINT fk_snap_contract
    FOREIGN KEY (source_id, external_id)
    REFERENCES source_contracts (source_id, external_id);

-- "Time series for one contract" — the main read pattern before mapping exists.
CREATE INDEX IF NOT EXISTS idx_snap_contract_time
    ON quote_snapshots (source_id, external_id, captured_at DESC);


-- ---------------------------------------------------------------------------
-- Seed the two sources this phase ingests.
-- ---------------------------------------------------------------------------
INSERT INTO sources (source_id, name, type, url) VALUES
    ('polymarket', 'Polymarket',                 'market', 'https://polymarket.com'),
    ('sig',        'SIG (Super Market) competition', 'market', 'https://sig.thesuper.market')
ON CONFLICT (source_id) DO NOTHING;
