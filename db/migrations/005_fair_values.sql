-- ============================================================================
-- Migration 005: fair_values — the blended probability per question, over time
-- ============================================================================
-- Append-only, like quote_snapshots: every `python -m pipeline.fairvalue` run
-- adds one row per question. Keeping the history means Phase 5 can score our
-- fair values (Brier / log loss) against outcomes, and we can later ask
-- "did SIG move toward our fair value?" for any past moment.
--
-- inputs_json records exactly which source prices went in and with what
-- weight, so any stored number can be re-derived by hand.
-- ============================================================================

CREATE TABLE IF NOT EXISTS fair_values (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    question_key  TEXT NOT NULL REFERENCES questions(question_key),
    computed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    fair_prob     NUMERIC NOT NULL CHECK (fair_prob >= 0 AND fair_prob <= 1),
    band          NUMERIC NOT NULL CHECK (band >= 0),   -- ± uncertainty
    n_sources     INT NOT NULL,                          -- sources with weight > 0
    inputs_json   JSONB                                  -- {source: {raw, devig, spread, weight}}
);

CREATE INDEX IF NOT EXISTS idx_fair_question_time
    ON fair_values (question_key, computed_at DESC);
