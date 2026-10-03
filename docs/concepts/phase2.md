# Phase 2 — Concepts (the deep layer)

Phase 2 adds a second outside market (Kalshi), the market we actually trade
(SIG), and a first report that lines them up. All numbers are from the live
APIs on 2026-10-01. Atomic cards: `docs/flashcards/phase2.tsv`.

---

## 1. Same question, two contracts

Kalshi's `SENATEWY-26-R` and Polymarket's market 630xxx are different
contracts that we map onto **one** question, `2026-WY-SEN-REP`. That shared
key is the whole point of Phase 0's canonical questions: the comparison is a
join on `question_key`, with no string matching at query time.

`pipeline.catalog_kalshi` maps by **resolution rules text**, not by title.
Kalshi titles are terse ("Wyoming Senate winner?"); the rules say exactly what
pays out. A market is auto-mapped only if the rules match a fully anchored
template, the place/office in the rules agree with the event title, and the
party in the rules agrees with the ticker suffix (`-D`/`-DEM`, `-R`/`-GOP`).
The run maps 1,069 markets, 1,022 of them onto questions Polymarket already
covers. The other 81 live markets (named-candidate events like Maine Senate
"(Person)") go to `kalshi_review.csv` for a human.

## 2. Rules differ slightly; know how

Polymarket resolves on who **wins** the election. Kalshi resolves on who is
**sworn in / inaugurated**. They differ only if the winner never takes office
(death, contested result, party switch before swearing-in). Close enough to
compare, not identical. Before trading SIG against either one, read SIG's rule
for that contract: SIG may resolve on yet another event (AP call, certification).

**Worked example, SIG Senate control (exchange 843).** SIG: "the party holding
the majority of seats when the new Congress is seated", settled manually once
major news organizations call it. Polymarket: "majority of voting seats; a
50-50 tie goes to the VP's party". At 50-50, Polymarket names a winner and
SIG's wording names nobody. A 50-50 Senate is not a remote scenario, so an
"edge" on this contract is partly a disagreement about the rule, not the
probability. Its mapping carries the `RULES-DIFFER` marker: the contract stays
mapped and visible in `compare`, but `size` never stakes it.

Minnesota is a trap worth remembering: Kalshi writes "Democratic (DFL)", and a
strict template that didn't allow it silently mapped only the Republican side
of MN-SEN and MN-02. The race-sum report caught it (one outcome summing to 0.13).

## 3. Empty books lie differently on each source

| source | "nobody is quoting" looks like |
|---|---|
| Polymarket | `bestBid`/`bestAsk` null, or a placeholder at a fake 0.5 |
| Kalshi | `yes_bid = 0`, `yes_ask = 1` |
| SIG | `bestBid`/`bestAsk` null; `latestPrice` null until a tournament trade |

Taken literally, Kalshi's 0/1 is a 0.50 midpoint for a market nobody trades.
Each source module turns its own sentinel into `None` before the shared display
rule (`pipeline.quote.build_quote`) runs, so probabilities mean the same thing
everywhere.

## 4. Wide spreads make stale numbers

The display rule falls back to the **last trade** when the spread is over
$0.10. On a thin book that trade can be days old. Live example: Kalshi
TX-LTGOV-DEM had bid 0.05 / ask 0.36, so it showed its last trade, 0.73.
Polymarket's tight book said 0.245. The 0.49 "disagreement" is staleness, not
information. `pipeline.compare` therefore builds the consensus from tight books
only when one exists, and flags wide-book gaps.

Across 1,028 questions both markets price, the median gap is about **0.01**.
Two liquid markets agreeing that closely is the baseline that makes a 5–10
point SIG deviation interesting.

## 5. Edge is measured at the price you can trade

Comparing SIG's midpoint to consensus overstates the edge by half the spread.
The report uses the executable side instead:

```
buy YES edge = consensus − SIG ask     (YES looks cheap)
buy NO  edge = SIG bid  − consensus    (YES looks rich; selling YES = buying NO)
```

Example: consensus 0.375, SIG bid 0.45 / ask 0.59. Buying YES loses 0.215;
buying NO gains 0.075 per share in expectation, *if* consensus is right.

## 6. Record SIG before you understand it

SIG's contract list only appears when the competition opens, and its price
history from minute one can't be fetched later. So SIG is the one source where
every contract is snapshotted whether or not it's mapped (`source_contracts`
plus `question_key` NULL, migration 004). Mapping is a seed edit you can make
any time; missed history is gone.
