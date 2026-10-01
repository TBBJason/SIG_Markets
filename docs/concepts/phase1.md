# Phase 1 — Concepts (the deep layer)

Phase 1 moves one real source (Polymarket) through the whole loop:
**discover → map by hand → seed → fetch → normalize → append.** Every number
below comes from the live API on 2026-09-26, so you can re-derive each one.
The atomic cards for this material are in `docs/flashcards/phase1.tsv`.

---

## 1. Anatomy of an order book

An order book is two queues of resting orders for one YES token:

| term | meaning | RI-SEN-REP (market 630912) |
|---|---|---|
| **best bid** | highest price someone will pay for YES | 0.004 |
| **best ask** | lowest price someone will sell YES for | 0.013 |
| **midpoint** | `(bid + ask) / 2`, the book's center | 0.0085 |
| **spread** | `ask − bid`, the disagreement/cost to trade | 0.009 |
| **last trade** | price of the most recent fill | 0.031 (stale!) |

The **midpoint is an estimate, not a price you can trade at.** To buy YES here
you pay the ask (0.013), which is about 50% more than the midpoint. Spread is
tiny in absolute terms but huge relative to a longshot probability. That's why
edges on longshots are harder to realize than they look.

## 2. Why Polymarket has no per-contract "vig" (a Phase 0 correction)

On Polymarket, YES and NO are **complementary tokens in one book**: buying NO
at `p` is the same bet as selling YES at `1 − p`. So the YES and NO midpoints
always sum to exactly 1 (`0.0085 + 0.9915`). The proportional de-vig formula
from Phase 0 (`yes / (yes + no)`) does nothing here.

The cost of trading doesn't vanish; it moves into the **spread** (plus fees).
That's why migration `002` promotes `best_bid`, `best_ask`, and `last_trade` to
real columns. **The spread is our per-quote trust signal.**

## 3. Choosing one number: the display rule

Polymarket's displayed price is the midpoint, **unless the spread is wider than
$0.10**, in which case it shows the last traded price. We mirror that rule in
`pricing.displayed_price()` so our number matches what a human sees, and we
record *which* rule fired in `extra_json.price_rule`.

This rule has a weakness: the last trade can be **stale**. RI-SEN-REP last
traded at 0.031, almost 4× the current midpoint. Storing all the raw inputs
(bid, ask, last, source price) means we can switch rules later without
re-fetching history.

## 4. Flipping sides (when a source's YES is our NO)

If a source only lists the opposite side (`yes_means_yes = false`), everything
must be complemented. **Bid and ask also swap:**

```
NO bid = 1 − YES ask      (0.987 = 1 − 0.013)
NO ask = 1 − YES bid      (0.996 = 1 − 0.004)
```

Why the swap: the best price to *buy* NO is the complement of the best price
someone will *buy* YES at. That's because selling YES to the best YES bidder
is economically the same as buying NO. Getting this backwards silently turns a
tight book inside out.

## 5. Where the overround actually lives: across a race

Each Polymarket winner **event** is a set of mutually exclusive binary
**markets**. Their YES probabilities should sum to ≈ 1:

| race | outcomes | sum of midpoints | overround |
|---|---|---|---|
| 2026-RI-SEN | 2 | 1.0000 | +0.0000 |
| 2026-DE-SEN | 2 | 0.9865 | −0.0135 |
| 2026-RI-GOV | 3 | 1.0025 | +0.0025 |

Two lessons:
- **RI-GOV needs the independent outcome** (≈1.2%). If you drop it, DEM+REP
  looks mispriced when it isn't. That's why `race_key` must cover *all*
  outcomes.
- **Midpoint sums can fall below 1** (DE-SEN). Midpoints aren't tradable
  prices, so noise pushes the sum either way. Here the DEM contract has a
  3.4¢ spread. Ask prices can't sum below 1 without creating a free-money
  arbitrage.

Normalizing across a race's outcomes is the *real* de-vig. It needs every
outcome of the race at once, so it belongs in Phase 3's aggregation step,
not in the per-contract ingestor.

## 6. Entity resolution in practice: three traps we actually hit

A search for "Rhode Island Senate" returned all three:

1. **Placeholders.** Polymarket pre-creates dummy outcomes ("Person A",
   "Party B") with a 0/1 book. *Corrected at scale:* some show no prices,
   but others show a fake 0.5 / 0.5. The reliable test is `active == false`,
   which `is_placeholder()` now uses (see `phase1-coverage.md` §2).
2. **Previous cycle.** Event 10255 (2020, closed) asks almost the same
   question. Same words, different election. Filter on `closed` and read the
   dates.
3. **Look-alike contract.** Market 3344096 ("Will the Republican Party
   candidate win…") sits inside the *margin-of-victory* event, priced 0.0055
   vs 0.0085 for the winner-event market. Two near-identical questions on the
   *same* platform, priced differently.

The workflow that defends against all three is **machine proposes, human
decides**. `discover` flags candidates, you read the **resolution rules**
(source: AP + Fox + NBC, runoffs included, independents excluded from party
outcomes), and only then add a CSV row. (At full scale, `catalog` takes
over the "machine proposes" half for ~1,000 markets. See
`phase1-coverage.md`.) That independents rule matters: when
SIG opens, check whether *its* "Democratic Party" question treats a
party-affiliated independent the same way.

Polymarket's hierarchy: **event** (RI Senate Winner) → **market** (a YES/NO
question) → **token** (one per outcome, each with its own book).

## 7. Data-engineering patterns in this phase

- **Reference data is upserted; observations are appended.** `seed` uses
  `INSERT … ON CONFLICT DO UPDATE`, so re-running it is harmless
  (**idempotent**). `ingest` only ever inserts.
- **CSV is the source of truth for mappings.** Deleting a row and re-seeding
  deletes the mapping. History is safe because snapshots reference
  `question_key`, not the mapping.
- **One `captured_at` per run.** Every quote in a run describes the same
  instant, so race sums and cross-question comparisons are fair.
  `source_updated_at` (when *they* last changed it) is kept separately. The
  gap between the two reveals staleness.
- **One transaction per run.** A run fully lands or not at all; there are no
  half-runs.
- **Fail loudly, but locally.** `raise_for_status()` means an error page is
  never stored as data. A single bad market is reported and the rest of the
  run still lands, with a nonzero exit code as the signal.
- **Guardrails in the database.** `CHECK (implied_prob BETWEEN 0 AND 1)`
  turns an upstream bug into an immediate error instead of a poisoned series.
- **Decimal, never float.** `0.1 + 0.2 ≠ 0.3` in binary floating point.
  Convert floats with `Decimal(str(x))`, because `Decimal(0.1)` keeps the
  float's error.
- **Pure core, thin I/O shell.** `fetch_*` only does HTTP. `normalize()` and
  `pricing.py` are pure functions you can check with a pencil and test
  offline. An API change is contained to one file.
- **Never edit an applied migration.** The runner skips it, so an edit would
  never run and your databases would diverge. Schema changes go in a new
  numbered file (`002`).
- **Gamma vs CLOB.** Gamma is Polymarket's indexed metadata API (search,
  descriptions, a copy of best bid/ask). The CLOB is the real matching engine.
  For hourly research snapshots, Gamma is enough.
