# prediction-edge

A research pipeline to find mispriced contracts in a simulated prediction-market
competition (SIG). It pulls implied probabilities from public prediction markets
and forecasters, stores them as an append-only time series in Neon Postgres, and
builds a "fair value" per question so we can spot where SIG's price diverges.

> Research/analysis only — not financial or betting advice.

## Where things are

```
config.py                 # loads DATABASE_URL / SIG_API_KEY / SIG_TOURNAMENT from the environment
clients/                  # thin HTTP clients (fetch JSON only, with retry/backoff)
  polymarket.py           # Polymarket Gamma API (public, no key)
  sig.py                  # SIG / Super Market API v1 (needs a `read` key)
ingest/                   # fetch -> normalize to Quote -> store
  common.py               # shared de-vig + storage + CLI loop
  polymarket.py           # python -m ingest.polymarket
  sig.py                  # python -m ingest.sig
db/
  connection.py           # single place that opens a DB connection
  migrate.py              # tiny, transparent migration runner  ->  python -m db.migrate
  migrations/
    001_init.sql          # canonical schema (questions, sources, mappings, snapshots)
    002_source_contracts.sql  # contract catalogue; snapshots no longer need a mapping first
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
4. For SIG, add `SIG_API_KEY` (Settings → API Keys, scope `read`) to `.env`, then:
   ```bash
   python -m ingest.sig --whoami          # verifies the key, lists tournament slugs
   ```
   Put the competition's slug in `SIG_TOURNAMENT`.

## Collecting prices

Every command accepts `--dry-run` (print, don't store) and `--loop SECONDS`.

```bash
# SIG: every open exchange in the tournament, from the tournament's own book
python -m ingest.sig --dry-run
python -m ingest.sig --loop 60

# Polymarket: by event slug (from the polymarket.com URL), search, or top-N by volume
python -m ingest.polymarket --event which-party-will-win-the-senate-in-2026
python -m ingest.polymarket --search "senate 2026" --loop 300
python -m ingest.polymarket --top 50
```

All contracts are recorded in `source_contracts` and snapshotted in `quote_snapshots`
whether or not they're mapped yet. Add a `source_mappings` row (SIG: exchange id;
Polymarket: condition id) and future snapshots get their `question_key` filled in.

Implied probability from the book: `ask / (ask + (1 - bid))`. The spread is
the overround, so this is the Phase 0 de-vig formula. If one side of the book is
empty it falls back to the last trade; if there's no book and no trade it's NULL.

## Roadmap

- **Phase 0:** schema + skeleton + concepts. ✅
- **Phase 1:** one real ingestor end-to-end (Polymarket → normalize → store a snapshot). ✅
  SIG ingestion was pulled forward from Phase 4 because the competition is live.
- **Phase 2:** add a second market + a forecaster; build the manual race-mapping table.
- **Phase 3:** de-vig, aggregate into fair value, rank races by cross-source disagreement.
- **Phase 4:** compute and rank edges vs SIG (SIG ingestion itself already done).
- **Phase 5:** calibration (Brier/log loss) and Kelly-based sizing.

## Learning materials

Each phase ships a concept doc (`docs/concepts/`) and an Anki deck
(`docs/flashcards/`). In Anki: *File → Import*, pick the `.tsv`, field separator
Tab. Cards are intentionally atomic (one fact each).
