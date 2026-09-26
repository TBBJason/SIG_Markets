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
    002_order_book_fields.sql  # best_bid / best_ask / last_trade + prob range CHECK
seeds/                    # hand-curated reference data (the source of truth)
  sources.csv
  questions.csv           # canonical questions, e.g. 2026-RI-SEN-REP
  mappings/polymarket.csv # external contract id -> our question (entity resolution)
pipeline/
  pricing.py              # pure math: midpoint, spread, display rule, side flips
  sources/polymarket.py   # fetch (HTTP only) + normalize (pure)
  seed.py                 # upsert seeds/ into the DB       -> python -m pipeline.seed
  ingest.py               # append a snapshot per question  -> python -m pipeline.ingest
  discover.py             # find candidate markets to map   -> python -m pipeline.discover "..."
docs/
  concepts/phaseN.md      # the deep "why" for each phase
  flashcards/phaseN.tsv   # atomic Anki cards (tab-separated, import directly)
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

## Daily use

```bash
python -m pipeline.seed                 # after editing anything in seeds/
python -m pipeline.ingest --dry-run     # fetch + print, writes nothing, needs no DB
python -m pipeline.ingest               # fetch + append one snapshot per question
python -m pipeline.discover "Arizona Senate" --show-rules   # find markets to map
```

To track a new race: run `discover`, read the resolution rules, add rows to
`seeds/questions.csv` and `seeds/mappings/polymarket.csv`, then run `seed`.

## Roadmap

- **Phase 0:** schema + skeleton + concepts. ✅
- **Phase 1:** Polymarket ingestor end-to-end (discover → map → seed → ingest). ✅
- **Phase 2:** add a second market + a forecaster; build the manual race-mapping table.
- **Phase 3:** de-vig, aggregate into fair value, rank races by cross-source disagreement.
- **Phase 4:** add SIG as a source; compute and rank edges.
- **Phase 5:** calibration (Brier/log loss) and Kelly-based sizing.

## Learning materials

Each phase ships a concept doc (`docs/concepts/`) and an Anki deck
(`docs/flashcards/`). In Anki: *File → Import*, pick the `.tsv`, field separator
Tab. Cards are intentionally atomic (one fact each). From Phase 1 on, decks set
their own sub-deck and topic tags (e.g. `phase1::microstructure`).

Cards are sometimes corrected as we learn more (with the Front text kept the
same). Re-import the `.tsv` with "update existing notes when first field
matches" to pick up fixes without creating duplicates.
