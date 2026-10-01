-- ============================================================================
-- Migration 002: order-book fields + a data-quality guard
-- ============================================================================
-- Why this exists (learned from real Polymarket data in Phase 1):
--
--   Polymarket's YES and NO prices are *complementary* (a NO bid at p is the
--   same thing as a YES ask at 1-p), so outcomePrices always sum to exactly 1.
--   There is no per-contract "vig" hiding in them. The market's uncertainty /
--   cost-to-trade shows up instead in the BID-ASK SPREAD. So the spread — not
--   raw_yes + raw_no — is our main per-quote trust signal, and it deserves real
--   columns rather than being buried in extra_json.
--
-- Rule of thumb: never edit a migration that has already been applied
-- (001 is live in Neon). Schema changes always go in a NEW numbered file.
-- ============================================================================

ALTER TABLE quote_snapshots
    ADD COLUMN IF NOT EXISTS best_bid   NUMERIC,   -- highest price a buyer will pay for YES
    ADD COLUMN IF NOT EXISTS best_ask   NUMERIC,   -- lowest price a seller will accept for YES
    ADD COLUMN IF NOT EXISTS last_trade NUMERIC;   -- price of the most recent fill (can be stale!)

-- Data-quality guard at the database layer: a probability outside [0, 1] is
-- always a bug upstream (bad parse, flipped side, wrong units). Rejecting it
-- here means a bug fails loudly instead of silently polluting the time series.
ALTER TABLE quote_snapshots
    ADD CONSTRAINT chk_implied_prob_range
    CHECK (implied_prob IS NULL OR (implied_prob >= 0 AND implied_prob <= 1));
