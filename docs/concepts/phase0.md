# Phase 0 — Concepts (the deep layer)

This is the "why" behind the schema and skeleton. Read it once end-to-end; the
flashcards in `docs/flashcards/phase0.tsv` are the atomic recall layer that keeps
these ideas fresh.

---

## 1. Price ≈ probability (the whole reason this works)

In a binary market a contract pays $1 if an event happens and $0 if it doesn't.
If people are willing to pay $0.30 for it, the market is collectively saying the
event is ~30% likely. So a **price in [0, 1] is a probability estimate**. That
single fact is what lets us compare a prediction market against a poll-based
forecast: both ultimately output a probability.

## 2. The vig / overround (why raw prices lie a little)

If YES trades at 0.30 and NO trades at 0.73, they sum to **1.03**, not 1.00.
That extra 0.03 is the **overround** (a.k.a. "the vig") — the market's built-in
margin/spread. It means the raw YES price *overstates* the true probability.

**De-vigging** removes it by normalizing so the two sides sum to 1:

```
p_yes = raw_yes / (raw_yes + raw_no)
      = 0.30 / (0.30 + 0.73)
      = 0.291
```

We store both the raw prices *and* this derived `implied_prob`. Keeping the raw
numbers means that if we improve the de-vig method later, we can recompute from
originals instead of having thrown information away. **Never destroy raw data.**

> **Refined in Phase 1:** this formula is bookmaker math. On an order-book
> market like Polymarket, YES and NO midpoints already sum to exactly 1, and
> the cost of trading lives in the bid-ask spread instead. The overround that
> *does* matter shows up across a race's outcomes. See `phase1.md` §2 and §5.

> Forecaster *models* (poll aggregators) have no vig — their output is already a
> probability. That's exactly why `sources.type` distinguishes `market` vs `model`:
> they need different handling.

## 3. Canonical questions vs. source contracts (entity resolution)

Every source words the same event differently and gives it a different ID.
Polymarket, Kalshi, and SIG might each have "GOP wins the RI Senate" under a
different title, a different ID, and *possibly a slightly different resolution
rule*. If we compare them blindly, we might be comparing things that aren't the
same event.

So we define our **own canonical `questions`** (with a readable key like
`2026-RI-SEN-REP`) and keep a **`source_mappings`** table that explicitly says
"this external contract = this canonical question." That linking step is called
**entity resolution**.

We do it **by hand** on purpose. Automatic fuzzy string matching feels tempting
but silently pairs contracts whose resolution rules differ (e.g. different call
dates), which corrupts every downstream number in a way that's very hard to
notice. A wrong mapping is worse than a missing one.

## 4. Append-only snapshots (keep the time series)

`quote_snapshots` is **insert-only** — we never UPDATE a price, we add a new row
with a fresh `captured_at`. Overwriting "latest" would throw away history, but
the history *is* the asset: it lets us watch how probabilities move, see which
source reacts first to news, and backtest strategies once races resolve.

The tradeoff is storage growth, which is cheap and easy to manage. Losing
history is not recoverable. When in doubt, append.

## 5. SIG is just another source

There's no special SIG table. When the competition opens, SIG becomes one more
row in `sources` (type `market`) and its contracts get rows in `source_mappings`.
Our "edge" is then just: compare SIG's `implied_prob` for a question against our
blended fair value for that same question. Modeling SIG as ordinary data keeps
the pipeline uniform.

## 6. Migrations as version control for the database

The schema lives in numbered `.sql` files, applied in order and recorded in
`schema_migrations`. This makes the database's shape reproducible: anyone can
rebuild it from an empty Neon instance by running the migrations. Editing tables
by clicking around in a console is the thing this replaces — it's unrepeatable
and undocumented.
