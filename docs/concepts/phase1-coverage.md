# Phase 1 (coverage) — from 11 markets to every race

Phase 1 hand-mapped 11 markets. SIG's competition covers far more, so the
pipeline now tracks **every 2026 party-winner market on Polymarket**: 1,058
questions across 527 races. It does this without giving up the Phase 1 rule
that fuzzy matching is forbidden. Numbers are from the live API on 2026-09-26.
Atomic cards: `docs/flashcards/phase1-coverage.tsv`.

| office | races | questions |
|---|---|---|
| House | 434 | 868 |
| Senate | 34 | 70 |
| Governor | 35 | 72 |
| Attorney General | 12 | 24 |
| Secretary of State | 7 | 14 |
| Lieutenant Governor | 3 | 6 |
| Chamber control (manual) | 2 | 4 |

---

## 1. Know your universe before you scale

Before writing the generator, I counted what *should* exist. There are 435
House seats in total (apportionment), 35 Senate races (33 regular + 2
specials), and 36 governorships. Then I diffed that against what the API
returned. The diff found three misses a naive approach would have hidden:

- **California Governor** has only the `governor-midterms` sub-tag, not
  `midterms`. So we union three tags and de-duplicate by event id.
- **CA-22, CA-27, ME-02** use different URL slugs (`which-party-will-win-the-
  house-race-for-the-ca-22-seat`). This is why matching is done on **event
  titles and question wording**, which are consistent, not on slugs.
- **CA-40** has *no* party market, because both finalists are Republicans
  (California's top-two primary). This is a genuine hole, not a bug.

> Coverage claims need a denominator. "We found 431 House races" means
> nothing until you know there are 435.

## 2. Two silent-data-loss bugs that only appear at scale

Both were invisible with 11 markets and would have quietly corrupted a
1,000-market pipeline:

1. **Default page size.** `GET /markets?id=…` returns **at most 20 rows**
   unless you pass `limit`. Phase 1 asked for up to 50 ids per request. With
   11 ids it never showed; at 1,000 it would have dropped ~60% of markets per
   batch with **no error**.
2. **Hidden closed markets.** The same endpoint excludes closed markets
   unless you pass `closed=true`. On election night every market closes, so
   every mapping would come back "not returned by API", exactly when the
   final prices matter most. The fix is two passes: open first, then
   `closed=true` for whatever is missing.

And one bad assumption:

3. **Placeholders with prices.** GA Lt Gov "Person A" shows a fake 0.5 / 0.5
   price with an empty book, so the Phase 1 test "has no prices" would have
   ingested it as a 50% probability. The reliable signal is `active == false`.
   Resolved real markets keep `active == true` (with `closed == true`), which
   I checked, so this doesn't drop them after the election.

> Always test a pipeline at production scale, not just on the sample you
> built it with. Silent truncation is worse than a crash, because a crash
> gets noticed.

## 3. Scaling entity resolution without fuzzy matching

Hand-typing ~1,000 rows invites typos, so `pipeline/catalog.py` generates
the mappings instead. The trick is that the generator uses **strict, fully
anchored templates**, not similarity scores. A market is auto-mapped only if:

1. The event title is exactly `<place> <office> Election Winner`. This alone
   rejects the RI look-alike, whose event is "…Margin of Victory".
2. The question matches one known wording **completely** (`^…$`).
3. The place and office in the question **agree** with the event title.
   These are two independent sources that must match.
4. It is live, not a placeholder.
5. **No other market produces the same `question_key`.** Uniqueness works as
   an ambiguity detector: two candidates means *neither* is trusted.
6. It isn't excluded, and a manual mapping doesn't already own it.

Fuzzy matching answers "how similar is this?" and needs a threshold that is
always wrong somewhere. Template matching answers "is this exactly a shape I
have verified?", so it is either right or it refuses. The generator
reproduced all 11 Phase 1 hand mappings exactly (11/11), which is a
regression check against the known-good sample.

## 4. Everything else goes to a human: the review file

78 live markets didn't fit a template. They land in
`seeds/catalog/polymarket_review.csv` with a reason:

- **Named-candidate races (56):** Alaska Senate and Governor (top-four
  primary with ranked-choice voting), California Governor (top-two primary),
  AK-AL, and the independents in Idaho (Achilles) and South Dakota (Bengs).
- **Non-standard events (22):** California "(Individual)" House races and
  non-partisan offices (NC Supreme Court, TX Railroad Commissioner).

**Mapping a candidate to a party is a judgment call.** For example, Mary
Peltola is a Democrat, but Alaska's system means "the Democratic Party
wins" and "Peltola wins" are not guaranteed to be the same event. That's
exactly the kind of decision the machine must not make silently.

The generator also reports **partly mapped races** (AK-AL, ID-SEN, SD-SEN).
Their outcome sums fall short of 1 because an outcome lives in the review
file. That's why ID-SEN sums to 0.90: Todd Achilles holds ~10% and isn't
mapped yet.

## 5. Generated vs hand-written data

```
seeds/questions/manual.csv              hand-written
seeds/questions/polymarket_catalog.csv  GENERATED
seeds/mappings/polymarket.manual.csv    hand-written  (wins over generated)
seeds/mappings/polymarket.catalog.csv   GENERATED
seeds/catalog/polymarket_exclude.csv    hand-written  (never auto-map these ids)
seeds/catalog/polymarket_review.csv     GENERATED     (your to-do list)
```

- **Never hand-edit a generated file.** The next run overwrites it. Human
  decisions live in files the generator only *reads*.
- **Deterministic output.** Rows are sorted and there are no timestamps or
  prices, so two runs on the same data are byte-identical. Every `git diff`
  is then a real change. Prices were deliberately left out of the review
  file: they change every minute and would bury real changes in noise.
- **Rules drift detection for free.** Each mapping's `notes` holds a hash of
  its rules text. If Polymarket edits a market's rules, the hash changes and
  shows up in the diff.
- **Rules templates.** A second hash blanks out places and parties, so
  markets with identical rules apart from *which race* share a template.
  Senate has 2: 66 regular + 4 **special** elections (FL, OH). House has 4:
  most use one wording, and 136 add a clause defining party by ballot
  listing. Read one example of each variant once, instead of 1,000 rule texts.
- **Carry-forward.** When a race resolves, its event disappears from the
  "open events" listing. Without carry-forward, the generator would delete
  the mapping the moment it resolved and you'd never record the final price.
  Previously generated mappings that vanish are kept and tagged
  `carried-forward`.

## 6. Guardrails in `seed`

Two checks run **before any write**:

- An `external_id` may appear once per source, and a `question_key` may be
  mapped once per source. The RI look-alike (3344096) added as a second
  RI-SEN-REP mapping is rejected. Two contracts feeding one question would
  silently double-weight it in every Phase 3 average.
- Every mapping must reference a known question. Otherwise the run would
  fail halfway through on a foreign-key error.

`seed` also switched from one `execute` per row to **`executemany`**, which
psycopg sends as one pipelined batch. With ~2,100 rows over the internet to
Neon, one round trip per row adds up to minutes; batched, it takes seconds.

## 7. What the broad view already shows

From one full run (1,058 quotes):

- **99.5% priced by midpoint.** Median spread is 1.0¢, 90th percentile 2.8¢,
  and only 2 books are wider than $0.10.
- **The widest gaps are in thin down-ballot markets.** GA Attorney General
  sums to 0.87: bid 0.35 / ask 0.70 with only ~$800 of volume, so the display
  rule falls back to the last trade. That's a noisy number, not a free edge.
  Compare the NH Senate spread of 1¢ on ~$120k volume.
- **Down-ballot markets are where cross-source disagreement will be
  largest,** and also least trustworthy. Phase 3's weighting needs to use
  spread and volume, not treat every quote equally.

## 8. Storage budget

Measured: **~400 bytes per snapshot row** (including indexes), so ~1,058
rows ≈ **0.42 MB per run**. Neon's free plan has 0.5 GB per project.

| schedule | per day | until election day (~38 days) |
|---|---|---|
| hourly | ~10 MB | ~0.39 GB |
| every 3 h | ~3.4 MB | ~0.13 GB |

Hourly fits, but only just. That's why static attributes (slug, condition
id) were moved out of every snapshot's `extra_json` and into the mapping
notes: **don't repeat static data in a time series**. Frequency is a
budget decision. Match it to how fast the information moves.
