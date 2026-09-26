# prediction-edge

A research pipeline to find mispriced contracts in a simulated prediction-market
competition (SIG). It pulls implied probabilities from public prediction markets
and forecasters, stores them as an append-only time series in Neon Postgres, and
builds a "fair value" per question so we can spot where SIG's price diverges.

> Research/analysis only — not financial or betting advice.

## Where things are

```
config.py                 # loads DATABASE_URL from the environment
db/
  connection.py           # single place that opens a DB connection
  migrate.py              # tiny, transparent migration runner  ->  python -m db.migrate
  migrations/
    001_init.sql          # canonical schema (questions, sources, mappings, snapshots)
docs/
  concepts/phase0.md      # the deep "why" behind Phase 0
  flashcards/phase0.tsv   # atomic Anki cards (tab-separated, import directly)
```

## Setup

1. Create/activate a virtualenv, then install deps:
   ```bash
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and paste your Neon connection string
   (the direct, non-pooled one, with `?sslmode=require`).
3. Apply the schema:
   ```bash
   python -m db.migrate
   ```
   Re-running is safe — already-applied migrations are skipped.

## Roadmap

- **Phase 0 (this):** schema + skeleton + concepts. ✅
- **Phase 1:** one real ingestor end-to-end (Polymarket → normalize → store a snapshot).
- **Phase 2:** add a second market + a forecaster; build the manual race-mapping table.
- **Phase 3:** de-vig, aggregate into fair value, rank races by cross-source disagreement.
- **Phase 4:** add SIG as a source; compute and rank edges.
- **Phase 5:** calibration (Brier/log loss) and Kelly-based sizing.

## Learning materials

Each phase ships a concept doc (`docs/concepts/`) and an Anki deck
(`docs/flashcards/`). In Anki: *File → Import*, pick the `.tsv`, field separator
Tab. Cards are intentionally atomic (one fact each).
