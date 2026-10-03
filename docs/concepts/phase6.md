# Phase 6 — Concepts: choosing edges and executing them

Phase 5 worked out *how much* to bet. Phase 6 covers **which** edges to fund
when you can't fund them all (`pipeline/size.py`) and **how an order actually
reaches the market** (`pipeline/trade.py`). Cards: `docs/flashcards/phase6.tsv`.

---

## 1. When the budget binds, the plan stops being Kelly

With 58 edges and `--max-total 0.5`, Kelly asked for roughly three times the
budget. Every order was then scaled by the same factor, so a contract with
f* = 0.86 got the same stake as one with f* = 0.06. The plan was no longer
Kelly-weighted; it was **cap-weighted**, and the ranking was thrown away.

Two honest responses:

* **Spread evenly** (the default). Keeps idiosyncratic risk small: one wrong
  mapping costs ~1% of bankroll.
* **Fund the best N** (`--max-orders`). Uses the ranking, at the price of
  concentrating into fewer positions.

Note what neither option changes: **total exposure to the common factor.**
Both deploy the same budget into what is largely one bet ("the favourite
holds"). Only lowering `--max-total` reduces that. Reshaping weights is a
second-order decision; the budget is the first-order one.

## 2. The optimizer's curse

Ranking by estimated edge selects for estimation **error**, not just for real
edge. The contracts at the top of the list are disproportionately the ones
where the fair value is wrong: one source instead of two, a wide spread, a
stale last trade, a resolution rule nobody has read. Concentration puts the
most money exactly where you are most likely to be mistaken.

That's why the default ranking is **net ÷ band**, not net:

| `--rank` | what it prefers | failure mode |
|---|---|---|
| `net-per-band` (default) | edges that are large *relative to how well we measured them* | — |
| `net` | the biggest absolute gaps | over-weights poorly measured contracts |
| `kelly` | the biggest f* | f* explodes as cost → 1, so it loads up on near-certainties |

Live example: ranking by `kelly` picked MN-HOUSE-05 and MA-SEN-REP (f* 0.61,
0.57 but net/band only 3.3, 3.4). Ranking by `net-per-band` picked RI-SEN-DEM
and NH-HOUSE-01 (net/band 4.7, 3.9) — smaller Kelly fractions, better measured.

**Concentration is a bet on your own calibration.** Until `pipeline.calibrate`
has settled contracts to score, the even spread is the safer default, which is
why `--max-orders` is off unless you ask for it.

## 3. Limit orders, and the 0.005 tick

Every order the tool sends is a **limit** order at the plan's own limit price.
A market order would fill at whatever the book offers, and the plan's edge was
computed assuming you pay no more than that price — a market order can delete
the entire edge in one fill.

SIG requires limit prices on the **0.005 tick**, between 0.005 and 0.995;
off-tick values are rejected with `VALIDATION_ERROR` (verified: 0.9329 is
refused, 0.930 is accepted). So prices are snapped:

* a **buy** rounds **down** — you never pay more than planned, though you may
  not get filled;
* a **sell** rounds **up** — you never accept less.

Rounding the convenient way would silently spend the edge you just measured.

## 4. Side-relative prices

`price` on an order is **side-relative**: for `side: no` it's the cost per NO
share, not a YES price. So buying NO at 0.07 is `{"side": "no", "price": 0.07}`
— which is exactly the plan's `limit_cost`, so nothing is converted at send
time. (Careful: the realtime trade feed reports YES-denominated prices, a
different convention in the same API.)

## 5. Idempotency keys: the difference between a retry and a double bet

`POST /orders` requires a client-supplied `idempotencyKey`. Reusing a key with
an identical payload **replays the stored response**; reusing it with a changed
payload returns `409 CONFLICT`.

That turns a dangerous situation into a safe one. If the network drops
mid-plan, or a `502 ORDER_STATUS_UNKNOWN` says "the engine may have accepted
this", the correct move is to retry **with the same key** — never with a new
one. A new key would place a second real order.

Keys here are derived from a hash of the plan file plus the row, so:

* re-running the same plan is a no-op (verified: 5 orders, re-run, 5 replays
  and still 5 orders on the book);
* editing the plan changes the keys, so it places genuinely new orders.

## 6. Re-quoting without stacking

To move a resting quote, cancel first and confirm it's gone. `cancel-all`
scoped to an exchange is the documented way; after a `207` or `503` the sweep
may be partial, with `error.details` reporting cancelled vs remaining. Always
re-check `GET /orders?status=open` before re-posting, or new quotes stack on
top of old ones and your real exposure is double what you think.

## 7. Separation of decision and execution

`trade.py` computes nothing. It reads the CSV that `size --csv` wrote, so the
numbers you reviewed are the numbers sent. Everything is a dry run until
`--confirm`, `--max-spend` aborts an over-large plan before the first request,
and every result is appended to `orders_sent.csv` so there's a local record
independent of the API.

The reason to split it this way: a bug in the sizing math is a bad plan you can
read and reject, whereas a bug in a combined decide-and-send loop is a bad plan
that's already live.
