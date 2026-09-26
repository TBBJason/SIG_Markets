-- ============================================================================
-- Migration 001: initial schema
-- ============================================================================
-- Design goals, in plain terms:
--   1. Have ONE canonical description of each thing we bet on ("questions"),
--      independent of any source's wording or IDs.
--   2. Record WHERE each number came from ("sources").
--   3. Explicitly map each source's contract to our canonical question
--      ("source_mappings") — this is "entity resolution", done by hand on purpose.
--   4. Store every observation forever, append-only ("quote_snapshots"), so we
--      keep the full time series instead of just "latest".
-- ============================================================================


-- ---------------------------------------------------------------------------
-- questions: the canonical, source-independent thing we care about.
-- One row per binary yes/no question, e.g. "Will the GOP win the RI Senate?"
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS questions (
    -- A human-readable stable key we assign ourselves, e.g. '2026-RI-SEN-REP'.
    -- Chosen over a random UUID so mapping tables stay readable while you learn.
    question_key   TEXT PRIMARY KEY,

    -- race_key groups the outcomes of the SAME race, e.g. '2026-RI-SEN'.
    -- Lets us later check consistency: P(REP win) + P(DEM win) should ~= 1.
    race_key       TEXT NOT NULL,

    cycle          INT  NOT NULL,          -- election year, e.g. 2026
    state          TEXT NOT NULL,          -- e.g. 'RI'
    office         TEXT NOT NULL,          -- 'SENATE' | 'GOVERNOR' | ...
    party          TEXT NOT NULL,          -- the party the YES outcome refers to
    title          TEXT NOT NULL,          -- readable prompt for humans
    resolves_on    DATE,                   -- when reality settles it (election day)

    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_questions_race ON questions (race_key);


-- ---------------------------------------------------------------------------
-- sources: every place a probability can come from.
-- 'market' = a real prediction market (price implies probability).
-- 'model'  = a forecaster/poll aggregator (a modeled probability, no price/vig).
-- SIG's own market will just be another row here (type 'market') — no special case.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sources (
    source_id   TEXT PRIMARY KEY,          -- e.g. 'polymarket', 'kalshi', 'sig'
    name        TEXT NOT NULL,
    type        TEXT NOT NULL CHECK (type IN ('market', 'model')),
    url         TEXT
);


-- ---------------------------------------------------------------------------
-- source_mappings: the entity-resolution table.
-- "This external contract, from this source, IS our canonical question."
-- Built and maintained BY HAND on purpose — auto fuzzy-matching silently
-- mismatches resolution rules and corrupts everything downstream.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS source_mappings (
    source_id     TEXT NOT NULL REFERENCES sources(source_id),

    -- The source's own identifier for the contract
    -- (Polymarket token_id / condition_id, Kalshi ticker, etc.).
    external_id   TEXT NOT NULL,

    question_key  TEXT NOT NULL REFERENCES questions(question_key),

    -- Does the source's "YES" mean the same as our question's YES?
    -- Sometimes a source only lists the opposite side, so we flag it and flip later.
    yes_means_yes BOOLEAN NOT NULL DEFAULT TRUE,

    notes         TEXT,                     -- e.g. "resolves on AP call, matches"

    PRIMARY KEY (source_id, external_id)
);

CREATE INDEX IF NOT EXISTS idx_mappings_question ON source_mappings (question_key);


-- ---------------------------------------------------------------------------
-- quote_snapshots: append-only observations. NEVER updated, only inserted.
-- Each row = "at this instant, this source priced this question like so".
-- The growing history is what lets us watch moves and backtest later.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS quote_snapshots (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id     TEXT NOT NULL REFERENCES sources(source_id),
    question_key  TEXT NOT NULL REFERENCES questions(question_key),
    captured_at   TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Raw numbers exactly as reported, before any cleaning.
    -- For markets these are prices in [0,1]; for models raw_yes is the prob.
    raw_yes       NUMERIC,
    raw_no        NUMERIC,

    -- De-vigged probability we compute at ingest: raw_yes / (raw_yes + raw_no).
    -- Storing both raw and derived means we can always recompute if the
    -- formula improves, without having lost the originals.
    implied_prob  NUMERIC,

    volume        NUMERIC,   -- liquidity signals: how much to trust this quote
    liquidity     NUMERIC,

    extra_json    JSONB      -- anything source-specific we don't want to lose
);


-- Fast lookups of "the time series for one question" and "latest per source".
CREATE INDEX IF NOT EXISTS idx_snap_question_time
    ON quote_snapshots (question_key, captured_at DESC);

CREATE INDEX IF NOT EXISTS idx_snap_source_time
    ON quote_snapshots (source_id, captured_at DESC);


-- ---------------------------------------------------------------------------
-- schema_migrations: bookkeeping so the runner knows what's already applied.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename    TEXT PRIMARY KEY,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
