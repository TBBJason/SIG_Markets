# Runbook

How to operate this pipeline: what to run, how often, how to tell whether it is
healthy, and what to do when it is not.

`README.md` explains what each command *is*. This explains when to run it and
what to do at 7am when something broke overnight. `make help` lists every
target; `make cron` prints a schedule to install.

---

## 1. The shape of the thing

Fourteen commands, but only four tiers, and they want completely different
treatment. Conflating them is what makes this feel harder to run than it is.

| Tier | Commands | Cadence | Who triggers it |
|---|---|---|---|
| **Reference data** | `catalog`, `catalog-kalshi`, `catalog-sig`, `seed` | weekly, and when a race appears | **you**, after reading a diff |
| **Observation** | `snapshot` (= `ingest` + `fairvalue`), `sig-poll` | every 3h / every 5 min | cron |
| **Decision** | `compare`, `edges`, `size`, `plan` | daily, when you are at the keyboard | you |
| **Execution** | `trade ... --confirm` | only deliberately | **you, by hand** |
| **Settlement** | `resolve`, `calibrate` | daily from election day | cron / you |

Two rules follow from this table, and they are the whole operating model:

**Reference data never goes in cron.** `pipeline/seed.py` deletes mappings that
are absent from the CSVs:

```sql
DELETE FROM source_mappings WHERE source_id = %s AND NOT (external_id = ANY(%s))
```

A truncated API response during `catalog` therefore becomes silent data loss
the moment you seed it. `catalog` regenerates CSVs; `git diff seeds/` is the
review gate; `seed` applies it. Automating across that gate removes the only
check that exists.

**Execution never goes in cron either.** `make trade-plan` shows you the orders
and sends nothing. The `--confirm` command is deliberately *not* a make target,
so that placing real orders is never one tab-completion away from `make plan`.

---

## 2. First-time setup

```bash
make install                 # .venv + dependencies
cp .env.example .env         # then paste your Neon URL (direct, non-pooled, ?sslmode=require)
make migrate                 # apply all migrations, including 007_run_ledger
make seed                    # load seeds/ into the database
make ingest-dry              # does the outside world answer? writes nothing, needs no DB
make snapshot                # first real snapshot + fair value
make ledger                  # confirm the run was recorded
```

For SIG, add `SIG_API_KEY` (scope `read`) and `SIG_TOURNAMENT` to `.env`.
`python -m pipeline.ingest_sig --whoami` verifies the key and lists tournament
slugs.

---

## 3. Scheduling

```bash
make cron          # prints a crontab block
crontab -e         # paste it
```

What that installs, and why each line is the way it is:

| Schedule | Target | Reasoning |
|---|---|---|
| `0 */3 * * *` | `snapshot` | ingest then fairvalue, under one lock |
| `*/5 * * * *` | `sig-poll` | one SIG snapshot; cron is the supervisor |
| `15 8 * * *` | `health` | mails you only when something is wrong |
| `20 8 * * 1` | `storage` | the 0.5 GB quota is the binding constraint |
| `30 8 * * *` | `resolve` | from election day on |

**Why 3 hours and not hourly.** `compare.py`, `fairvalue.py` and `size.py` all
default to `--max-age-hours 6` and *silently drop* anything older. Three hours
gives you exactly one missed run of tolerance before the pipeline goes dark —
and §6 shows that hourly does not fit in the storage budget anyway.

**Why `sig-poll` and not `ingest_sig --loop 60`.** Two reasons.

Capacity: `ingest_sig` writes one row per open contract per poll. At 60s and
~100 open contracts that is ~58 MB/day on its own, which exhausts a 0.5 GB
quota in about nine days. See §6.

Supervision: `--loop` swallows exceptions *inside* the loop, but the startup
`client.tournament()` call sits outside it. A `SigError` there kills the
collector permanently, and nothing restarts it — you lose history until you
happen to notice. Under cron, a dead poll is just one missing tick; the next
one starts fresh. `make sig-loop` still exists for foreground debugging.

**Why every scheduled target is `flock`-guarded.** `quote_snapshots` is
INSERT-only with no unique key on `(source_id, external_id, captured_at)`. Two
overlapping runs do not collide — they silently duplicate, and a duplicated row
skews every downstream average for good. `flock -n` makes the second run exit
immediately instead of queueing: a skipped snapshot is cheap, a doubled one is
corrupting.

---

## 4. Daily routine

```bash
make health         # 5 seconds; the only thing you must not skip
make compare        # where SIG disagrees with fair value
make edges          # only gaps >= 3 points
make size           # what Kelly says to stake
```

Weekly, or whenever SIG adds markets:

```bash
make catalog-check              # what would change? writes nothing
make catalog                    # regenerate
git diff seeds/                 # <-- THE REVIEW GATE. Read it.
make seed                       # apply
make storage                    # headroom check
```

In the `git diff`, look for: mappings *disappearing* (a truncated API response,
not a delisted market), a race moving to a different `question_key`, and new
rows in `seeds/catalog/*_review.csv` that deserve a manual mapping.

---

## 5. Is it healthy?

```bash
make health     # exit 0 = healthy, non-zero = problems listed
make ledger     # per-stage freshness + recent runs
```

Every write stage now records itself in `run_ledger` (migration 007): one row
inserted on start, updated on finish. That exists because *timestamps alone
cannot tell you the pipeline is healthy*:

- `ingest` commits the rows it did collect even when some markets errored, so a
  partial snapshot leaves a perfectly fresh `max(captured_at)`.
- `fairvalue` on stale input computes zero rows, prints `0 fair values`, and
  exits **0**. A silent no-op is indistinguishable from a clean run.

`make health` reports five distinct conditions:

| Signal | Meaning |
|---|---|
| `STALE` | no successful run inside the stage's SLA — cron dead, key expired, API moved |
| `STUCK` | a row still `running` long past its SLA — the process was killed without recording a failure |
| `FAILED` | the most recent run raised |
| `LOW ROWS` | succeeded but wrote under half the usual volume — the HTTP-200-and-still-broken case |
| `MISSING` | a stage with an SLA that has never run |

`LOW ROWS` is the one that earns its keep. Nothing throws when
`MIDTERM_TAG_IDS` in `pipeline/sources/polymarket.py` goes stale for a future
cycle — the API cheerfully returns an empty list. Volume is the only signal
that catches it.

The SLAs live in `FRESHNESS_SLA_HOURS` in `db/ledger.py`, set to roughly 2x
each stage's cadence so one miss warns and two alarm. **If you change the cron
schedule, change them too** — that coupling is real and nothing enforces it.

Full detail on any stage:

```bash
python -m db.ledger --stage ingest:kalshi --limit 20
python -m db.ledger --stage ingest:kalshi --full     # complete error text
```

---

## 6. Capacity

The binding constraint, and the one thing most likely to break before election
day. Neon's free plan is 0.5 GB; `quote_snapshots` and `fair_values` are both
append-only with no retention policy.

```bash
make storage
```

reports table sizes, percent of quota, and — the number that matters — **days
of headroom at the current observed burn rate**, derived from the last 24 hours
of actual writes rather than an assumption.

Per-cycle costs, measured at ~400–600 bytes/row including indexes:

| Stage | Rows per run | Per run |
|---|---|---|
| `ingest --source all` | ~2,120 | ~0.85 MB |
| `fairvalue` | ~1,100 (one per question) | ~0.44 MB |
| `ingest_sig` | one per **open contract** | varies |

A 30-day budget that actually closes:

| Stage | Interval | Per day | 30 days |
|---|---|---|---|
| `snapshot` (ingest + fairvalue) | 3 h | ~10 MB | ~310 MB |
| `sig-poll` @ ~100 contracts | 5 min | ~2.9 MB | ~86 MB |
| `run_ledger` | — | ~0.06 MB | ~2 MB |
| | | | **~400 MB of 500 MB** |

Note that `fairvalue` costs nearly as much as `ingest` — easy to miss, and the
reason it is chained to the snapshot cycle rather than run on its own loop.

**If headroom gets tight**, in order of preference:

1. **Measure first.** `SELECT count(*) FROM source_contracts WHERE source_id='sig' AND status='open';`
   The SIG poll is almost always the dominant term.
2. **Raise the poll interval.** `make cron SIG_POLL_SECONDS=600`.
3. **Sample by tier.** `ingest_sig` snapshots *every* open contract, but only
   the mapped ones are tradeable. Poll mapped contracts often and the rest
   rarely — unmapped contracts only need a discovery-rate sample. This is the
   real fix and the biggest saving available.
4. **Downsample history.** `fair_values` is fully reproducible from
   `quote_snapshots`, and snapshots older than a week do not need minute
   resolution. Keep full resolution for 7 days, then roll up to hourly:

   ```sql
   -- inspect before deleting anything
   SELECT date_trunc('day', captured_at) AS d, count(*)
     FROM quote_snapshots GROUP BY d ORDER BY d;
   ```

   Storage cost is resolution x retention, and you rarely need full resolution
   forever.

---

## 7. When something breaks

### `make health` says STALE but the command works by hand

Almost always cron's environment, not your code. cron runs with no shell
profile and a near-empty `PATH`. Check `logs/snapshot.log`, then confirm cron
is even firing (`grep CRON /var/log/syslog`). The generated crontab sets
`SHELL` and `PATH` explicitly for this reason.

### `fairvalue` reports 0 fair values

Its input is stale: no snapshot inside `--max-age-hours`. It now warns on
stderr and records `partial` rather than looking like a clean run. Fix the
cause — run `make snapshot` and check why `ingest` stopped — rather than
raising `--max-age-hours`, which just hides it.

### `ingest` exits 1 with per-market errors

Partial success: the good rows **are already committed**, the ledger row says
`partial`. A handful of `market X not returned by API` lines is normal
(delisted markets). Hundreds means the mapping set has drifted — run
`make catalog-check`.

### A run is STUCK in `running`

The process was killed (OOM, reboot, closed laptop). The lock is already
released — `flock` locks die with the process — so the next tick recovers on
its own. Nothing to clean up. `make clean-locks` exists but is rarely needed.

### `resolve` exits 1 with CONFLICT

Not a crash. Two sources settled the same question differently, which means
their resolution rules differ. Nothing is recorded for that question by design.
Read both rule sets, then put the answer in `seeds/outcomes.csv` (hand-entered
outcomes win) and re-run. If the contract settles on a materially different
event, mark its mapping `RULES-DIFFER` in `notes`: it stays visible in
`compare` but `size` will never stake it.

### SIG data is missing from `compare`

Either the contract is unmapped — unmapped contracts are still snapshotted, so
nothing is lost while you map them — or `resolve` printed `(SIG skipped: ...)`,
which catches broadly and will report a genuine schema change as a benign skip.
Run `python -m pipeline.ingest_sig --whoami` to check the key first.

### Ledger warnings on stderr

`(ledger: could not open a ledger row ...)` means bookkeeping failed but the
pipeline continued, which is deliberate: observability must never break the
thing it observes. The run still happened; it just is not recorded. Usually a
Neon cold start.

---

## 8. Placing orders

Deciding and sending are separate on purpose. Never automate past step 3.

```bash
make size                      # 1. look at the edges, stake nothing
make plan                      # 2. write the 10 best-measured to plan.csv
                               # 3. READ plan.csv
make trade-plan                # 4. show the exact orders; sends NOTHING
                               # 5. then, by hand:
python -m pipeline.trade plan --file plan.csv --confirm
make orders                    # 6. what is resting
make positions                 # 7. holdings + P&L
```

Guardrails already in `trade.py`: `--confirm` is mandatory, `--max-spend`
aborts, a plan costing more than tournament cash aborts, every order is a LIMIT
(never market), prices snap to a 0.005 tick rounded *down* for buys, and each
order carries an idempotency key derived from the plan file's fingerprint.

Two sharp edges to know:

**Orders are sent one at a time with no transaction.** A crash mid-loop leaves
an arbitrary prefix of orders live on the exchange. Always run `make orders`
and `make positions` afterward and compare against `orders_sent.csv`. Nothing
does that reconciliation for you yet.

**`orders_sent.csv` is CWD-relative and gitignored.** Run `trade` from a
different directory and your only audit trail of real orders silently splits in
two. Always run it from the repo root.

**SIG's resolution rules are not in the API.** The mapping assumes SIG settles
"party X wins office Y in 2026" the way we mean it. Read a contract's rules in
the SIG UI before trading it.

### `trade plan` aborts: costs more than the cash in the tournament

`size` caps a plan at `min(--max-total x bankroll, cash)`, so a plan that
exceeds cash was sized when you had more cash than you have now. **plan.csv is
stale — it is a snapshot, not a live view.** Find where the cash went, in this
order, because the options are not equally cheap:

```bash
make orders          # 1. resting BUY orders reserve collateral
make positions       # 2. what is already held, and its market value
tail -20 orders_sent.csv   # 3. did an earlier run of this plan already fill?
```

1. **Resting orders — cancel them.** Collateral held by an unfilled buy is
   free to reclaim: `python -m pipeline.trade cancel-all --confirm`. No spread
   crossed, nothing given up. Always check this first.
2. **Re-size.** The cheapest real fix. Re-running `make plan` picks up current
   cash and scales every order down proportionally.
3. **Sell positions.** The expensive option — see below.

Re-sizing to *exactly* cash leaves no buffer, and `trade plan` aborts on
`total > cash`, so any fill between sizing and sending re-triggers the abort.
Leave room:

```bash
python -m pipeline.size --max-orders 10 --max-total 0.42 --csv plan.csv
```

### Raising cash by closing positions

Selling to fund a buy crosses the spread twice. At a 0.005 tick that is 0.01
per share round trip, against a `--min-net` default of 0.01 — so funding a new
trade by liquidating an old one can hand over the entire edge of the new trade.
Prefer re-sizing unless you actively want out of the position.

```bash
make close-all                                      # DRY RUN: what it would raise
python -m pipeline.trade close --all                # same thing
python -m pipeline.trade close --all --min-value 100    # skip dust
python -m pipeline.trade close --exchange 1077,987,1061 # just these
python -m pipeline.trade close --exchange 1077,987 --confirm
make close-green                                    # DRY RUN: everything in the green
python -m pipeline.trade close --profitable --min-profit 25 --confirm
```

The dry run walks each book and prints `fillable` next to `selling`. **That
column is the point.** A limit at the best bid only trades against the shares
resting *at that level*: 5,847 shares into a 200-share bid raises 200 shares'
worth of cash and leaves 5,647 resting. `--slippage 0.02` lets each limit sit
2 cents under its own best bid to reach deeper levels, at a worse average.

`close` selects only on facts the exchange reports: the ids you named, or the
sign of unrealized P&L. There is no "raise N of cash" mode, because picking
which edge to abandon is a sizing judgement and `trade.py` makes none — read
the dry-run totals and pass the subset you want. `--quantity` and `--limit`
are per-contract and refuse to run against several positions at once.

### Selling the winners (`--profitable`)

`--profitable` closes every position with unrealized P&L above zero. It tests
the P&L the exchange reports, **not** `currentPrice > avgCost`, and that
distinction is not cosmetic. SIG quotes prices in YES terms, so a NO position
bought at 0.855 sits in a market whose `currentPrice` reads 0.145; if YES
drifts to 0.12 the position is up, while `0.12 > 0.855` says it is down. A
price comparison would sell your losers and keep your winners — precisely
inverted. Cost per share is recovered from
`(marketValue - unrealizedPnl) / |quantity|`, which needs no price convention.

The table prints two P&L columns and they routinely disagree:

| column | means |
| --- | --- |
| `paper` | the exchange's mark on the whole position |
| `realizable` | P&L on only the shares that would fill at these limits |

A position marked `GREEN ON PAPER, NOT AT THE BID` is profitable at the mark
and unprofitable once you cross the spread — the mark is mid-book, and selling
is not. `--min-profit 25` filters on `realizable`, which is the number you can
actually bank.

**Be clear about what this is.** "Sell the winners" is a rule about your entry
price, which the market has no memory of: a contract at 0.92 is worth 0.92
whether you paid 0.80 or 0.96. Harvesting gains while holding losers is the
disposition effect, and here it is usually backwards — a position that moved
your way did so because the odds improved, which is often the one worth
keeping. `make size` is what knows whether edge remains. Reach for
`--profitable` when you want cash or want out, not as a strategy.

Partial fills rest as open orders, so after a close run: `make orders`, then
`make positions` to see real cash before re-sizing.

---

## 9. Election day and after

```bash
make resolve        # record settlements; exit 1 = conflict to decide by hand
make calibrate      # Brier / log loss per predictor
```

`resolve` is idempotent (upserts), so run it as often as you like.
`calibrate --horizon 24` scores each forecast as of 24 hours before the
*event*, not before settlement — anchoring to settlement would let information
that did not exist at prediction time leak into the score, which would make a
late-settling source look prescient.

One caveat worth writing down next to any calibration result: the mapped
universe is **not a random sample**. The ~160 contracts in
`seeds/catalog/*_review.csv` are the ones the templates could not map safely —
systematically the thin, oddly-worded, down-ballot markets, which are also
where cross-source disagreement is largest. Coverage is biased conservatively,
but it is biased.

---

## 10. Known gaps

Not bugs to fix today — things to know before they surprise you.

- **No tests.** `pricing.py`, `fairvalue.compute`, `resolve.derive_outcomes` and
  `size.walk_book` are pure functions, cheap to test, and two of them gate real
  money.
- **No reconciliation after sending orders.** `ORDER_STATUS_UNKNOWN` is retried
  on the same idempotency key but never verified against the exchange.
- **No duplicate protection** on `quote_snapshots` or `fair_values`. `flock`
  prevents the likely cause; the database would still accept duplicates.
- **Hardcoded values** that will silently return nothing rather than fail:
  `MIDTERM_TAG_IDS` in `sources/polymarket.py` (cycle-specific), `TICK` and
  `PAUSE_SECONDS` in `trade.py`.
- **Broad `except Exception`** in `resolve.py`, `compare.py` and
  `ingest_sig.py` will report an API schema change as a benign "skipped".
- **No connection retry.** `get_connection` opens a fresh connection per call;
  a Neon cold start aborts the stage. Re-running is safe for upsert stages and
  duplicative for `ingest`/`fairvalue`.
