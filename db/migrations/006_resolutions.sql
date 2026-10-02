-- ============================================================================
-- Migration 006: what actually happened (resolutions + outcomes)
-- ============================================================================
-- Calibration needs ground truth. Two levels, because they answer different
-- questions:
--
--   contract_resolutions: how each SOURCE settled its own contract (YES of
--     that contract). Lets us score SIG's own prices on every settled SIG
--     contract, mapped or not, which works during the competition, long
--     before election day.
--
--   outcomes: the answer to OUR question. Derived from the mapped sources'
--     resolutions (flipped where yes_means_yes = false) or entered by hand in
--     seeds/outcomes.csv. If two sources settle the same question differently,
--     no outcome is recorded and the conflict is reported: that's a
--     resolution-rule difference, and exactly the case to look at by hand.
-- ============================================================================

CREATE TABLE IF NOT EXISTS contract_resolutions (
    source_id     TEXT NOT NULL REFERENCES sources(source_id),
    external_id   TEXT NOT NULL,
    resolved_yes  BOOLEAN,              -- NULL = refunded / voided
    resolved_at   TIMESTAMPTZ,
    raw           TEXT,                 -- the source's own value ("yes", "YES", "Shapiro", "REFUND")
    recorded_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source_id, external_id)
);

CREATE TABLE IF NOT EXISTS outcomes (
    question_key  TEXT PRIMARY KEY REFERENCES questions(question_key),
    outcome       BOOLEAN NOT NULL,     -- TRUE = our question's YES happened
    resolved_at   TIMESTAMPTZ,
    basis         TEXT NOT NULL,        -- 'manual' or e.g. 'kalshi+polymarket'
    recorded_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
