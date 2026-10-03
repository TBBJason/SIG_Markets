# Phase 3 — Concepts (the deep layer)

Phase 3 turns two outside prices per question into **one fair value with an
error bar**, and Phase 4 measures SIG against it. Code: `pipeline/fairvalue.py`
(pure functions, checkable by hand). Cards: `docs/flashcards/phase3.tsv`.
Numbers are from the live APIs on 2026-10-01.

---

## 1. De-vig across a race, not across YES/NO

Phase 1 showed a single Polymarket or Kalshi contract has no vig: YES and NO
are one book, so they sum to 1. But the **outcomes of a race** are separate
books, and their midpoints don't have to add up. IA-AG on Polymarket: DEM 0.39 +
REP 0.605 = 0.995. The Phase 0 formula still works, applied across outcomes:

```
p_i = raw_i / sum(raw over all outcomes in the race)
```

Three guards, because dividing by a bad sum spreads the error into every
outcome of the race:

1. The source must price **every** outcome. If it skips one (an independent),
   the true total is unknown.
2. Every one of those quotes must come from a **tight book**. A wide book
   falls back to a possibly stale last trade (Phase 2 §4), and normalizing to
   it launders that staleness into the other outcomes.
3. The sum must **already be near 1** (within 0.05). A sum of 0.87 is not 13%
   of margin — it almost always means an outcome nobody mapped. Live
   examples: Polymarket's AK-AL House DEM+REP summed to 0.868, and Kalshi's
   NE-SEN to 0.733 because Kalshi has no contract for the independent.
   Forcing those to 1 would silently delete that candidate's probability.

Guard 3 applies to step 3 as well. Without it, the race re-normalization just
puts the error back. Checking this removed IA-AG from the "biggest
disagreement" list entirely — the gap was an artifact of de-vigging a race
with a wide book — and cut GA-SOS from 0.056 to 0.038.

## 2. Blend by spread

A tight book is a price many people are willing to trade at right now; a wide
book is one nobody is defending. So each source gets weight `1 / spread`
(spread floored at 0.005). Wide books (> $0.10) are dropped entirely whenever
a tight one exists, because the display rule turns them into a possibly stale
last trade (Phase 2 §4).

Hand example: DEM de-vigs to 0.408 on Polymarket and 0.480 on Kalshi, both with
a 0.02 spread. Equal weights, so fair = 0.444.

## 3. Re-normalize the race

Blending each outcome separately can break the race total. Live: IA-AG-DEM used
only Kalshi (Polymarket's DEM book was 0.10/0.39 wide), while IA-AG-REP used
both, giving 0.457 + 0.580 = 1.037. When every outcome has a fair value, they're
divided by their sum once more: 0.441 + 0.559 = 1.

## 4. The band: how wrong could the fair value be?

```
band = max( half the gap between the sources used,  weighted half-spread )
```

Two markets 6.5 points apart (IA-AG) can't give a fair value more precise than
about ±3 points. One market with a 2-cent spread can't give better than ±1.
Across 1,107 questions the median band is about **0.0085**; 90% are under 0.016.

## 5. Net edge: what's left after doubt

```
buy YES edge = fair − SIG ask        buy NO edge = SIG bid − fair
net          = best edge − band
```

Only `net > 0` means SIG is off by more than our own uncertainty. Example: fair
0.372 ± 0.005, SIG 0.45 / 0.59. Buy NO edge is 0.078, net is 0.073. A raw 0.078
gap on a race where Polymarket and Kalshi disagree by 0.10 would net to below zero.

## 6. What it does NOT know

- **Resolution differences.** Fair value is about our question. If SIG's
  contract resolves on a different event, the number doesn't apply.
- **Correlation.** Races aren't independent (a wave moves all of them).
  That matters for sizing (Phase 5), not for the fair value of one race.
- **Liquidity on SIG.** A big net edge on a 1-lot SIG ask is worth little.
