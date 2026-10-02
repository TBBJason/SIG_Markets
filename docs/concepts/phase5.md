# Phase 5 — Concepts (the deep layer)

Phase 5 answers the last two questions: **how much** to bet on an edge
(`pipeline/size.py`), and **were we right** (`pipeline/resolve.py`,
`pipeline/calibrate.py`). Cards: `docs/flashcards/phase5.tsv`.

---

## 1. Kelly for a binary contract

Buy, at cost `c`, a contract that pays 1 with probability `q`. The bankroll
fraction that maximizes long-run growth of log wealth is

```
f* = (q − c) / (1 − c)
```

- Buy YES: `c` = SIG ask, `q` = P(YES).
- Buy NO: `c` = 1 − SIG bid, `q` = 1 − P(YES).

Example: q = 0.60, ask 0.50 gives f* = 0.10 / 0.50 = **20%** of bankroll. At an
ask of 0.55 the same q gives 0.05 / 0.45 = 11%. Kelly shrinks fast as the
price moves toward your probability.

## 2. Why not full Kelly

Kelly assumes `q` is exactly right. Ours is an estimate with a band, and
**overbetting is far worse than underbetting**: at 2× Kelly expected log growth
is zero; at 1/2 Kelly you keep 75% of the growth with much less variance. The
plan therefore:

1. Shades q by the band (fair − band for YES). An edge that's inside our own
   uncertainty sizes to zero.
2. Uses 1/4 Kelly by default (`--kelly`).
3. Caps each position (5% of bankroll), each race (10%), and the plan's total
   (50%, never more than cash). Shares you already hold count against the caps.

## 3. Correlation

Kelly per contract assumes independent bets. Elections aren't: a national
swing moves every race the same way, and two outcomes of one race are
mutually exclusive. The race cap handles the second directly. The first is
handled only crudely, by the total cap. Ten "independent" 5% bets on Democratic
House seats are really one large bet on the national environment.

## 4. Depth

The best ask may be only 40 shares. The plan walks the book level by level,
recomputing Kelly at each level's price, and stops when net edge falls below
`--min-net`. Its size is what you can actually fill at a price that's still good.

## 5. Tournament vs. bankroll

Kelly maximizes long-run wealth. A competition ranks players at a deadline. If
you're behind near the end, more variance can raise your chance of finishing
first; if you're ahead, less variance protects the lead. Kelly is the
disciplined default, not the competition-optimal answer.

## 6. Scoring forecasts

For each resolved question, take each predictor's **last forecast at least
`--horizon` hours before resolution** (default 24h), so nobody gets credit for
watching the result come in.

| metric | formula | always-50% | perfect |
|---|---|---|---|
| Brier | mean (p − o)² | 0.25 | 0 |
| log loss | −mean(o ln p + (1−o) ln(1−p)) | 0.693 | 0 |

Example: forecasts 0.9 (happened), 0.2 (didn't), 0.7 (didn't) give Brier
(0.01 + 0.04 + 0.49) / 3 = **0.18**. The one confident miss contributes most of it.

## 7. Calibration, and the competition's free edge

A calibration table bins forecasts and compares the average forecast with how
often the event happened. Scoring **SIG's own prices against SIG's own
settlements** (`sig-contracts`) works during the competition, long before
election day. If SIG's 10–20% contracts come true 5% of the time, SIG traders
overpay for longshots. That is a systematic edge, independent of any fair value.

## 8. Ground truth

`resolve` records each source's settlement, then derives our question's
outcome only if every mapped source **agrees**. A disagreement usually means the
resolution rules differ (Phase 2 §2): it's printed as a CONFLICT and settled by
hand in `seeds/outcomes.csv`, which always wins.
