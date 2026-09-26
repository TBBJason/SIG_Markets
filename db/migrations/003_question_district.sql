-- ============================================================================
-- Migration 003: House district on questions
-- ============================================================================
-- Scaling from a handful of statewide races to every 2026 race adds ~435
-- House seats. The district is already inside race_key ('2026-AZ-HOUSE-01'),
-- but parsing keys with string functions is fragile. A real column lets you
-- write  WHERE office = 'HOUSE' AND district = '01'  directly.
--
-- NULL for statewide offices (Senate, Governor, ...). 'AL' = at-large (a
-- state with a single House seat, e.g. AK-AL).
-- ============================================================================

ALTER TABLE questions ADD COLUMN IF NOT EXISTS district TEXT;

CREATE INDEX IF NOT EXISTS idx_questions_office ON questions (office, state);
