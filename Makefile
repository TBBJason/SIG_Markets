# ============================================================================
# prediction-edge operations
# ============================================================================
# The stage order used to live only in README prose. Prose cannot stop you from
# running `fairvalue` on stale snapshots, and it cannot stop cron from starting
# a second `ingest` while the first is still running. This file can.
#
# Two ideas do most of the work here:
#
#   1. Dependencies are encoded, not documented. `make snapshot` runs ingest
#      and fairvalue under one lock with `&&`, so fair value is never computed
#      on data that failed to arrive.
#
#   2. Scheduled targets are mutually exclusive via flock. quote_snapshots has
#      no unique key and is INSERT-only, so two overlapping runs do not clash,
#      they silently duplicate — and a duplicated row skews every downstream
#      average forever. A skipped snapshot is cheap; a doubled one is corrupting.
#
# `make help` lists everything. `make cron` prints a crontab to install.
# ============================================================================

.DEFAULT_GOAL := help
SHELL := /bin/bash

# Prefer the project virtualenv when it exists, so cron (which has no shell
# profile and a near-empty PATH) picks the right interpreter without any
# activate step. This is the single most common reason cron jobs "work in my
# terminal" and fail silently at 3am.
PY  ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)

LOCK_DIR ?= .locks
LOG_DIR  ?= logs
FLOCK    ?= flock

# SIG poll interval, in seconds. 300 (not the README's 60) is a capacity
# decision: ingest_sig writes one row per open contract per poll, so at 60s and
# ~100 open contracts it alone burns ~58 MB/day against a 0.5 GB quota. Check
# the real figure with `make storage` before lowering this.
SIG_POLL_SECONDS ?= 300

# Cadence for the snapshot cycle, used only to generate the crontab block.
SNAPSHOT_HOURS ?= 3

REPO_DIR := $(shell pwd)

# --- locking -----------------------------------------------------------------
# flock -E 99 reports "another process holds the lock" as exit 99. Contention
# is then benign (exit 0, one line of explanation) while a genuine failure
# still propagates its own exit code to cron, which mails you on non-zero.
#
# Caveat, since it is the kind of thing that bites a year later: if a wrapped
# command ever exits 99 itself, this treats it as contention and hides it.
# Nothing here does — the pipeline modules return 0, 1 or 2 — but if you add a
# tool that uses 99, change this code.
define locked
@mkdir -p $(LOCK_DIR)
@$(FLOCK) -nE 99 $(LOCK_DIR)/$(1).lock $(2); rc=$$?; \
	if [ $$rc -eq 99 ]; then \
		echo "[$(1)] already running, skipping this tick"; \
	elif [ $$rc -ne 0 ]; then \
		echo "[$(1)] FAILED with exit $$rc" >&2; exit $$rc; \
	fi
endef

.PHONY: help install migrate seed catalog catalog-check catalog-kalshi catalog-sig \
        ingest ingest-dry ingest-sig fairvalue snapshot sig-poll sig-loop \
        compare edges size plan trade-plan orders positions close-all close-green resolve calibrate \
        health ledger storage check-flock cron clean-locks

help: ## show this help
	@echo "prediction-edge — make targets (python: $(PY))"
	@echo
	@grep -hE '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'
	@echo
	@echo "Scheduled targets (flock-guarded, safe for cron): snapshot, sig-poll"
	@echo "Run 'make cron' for a crontab block to install."

# --- setup -------------------------------------------------------------------

install: ## create .venv and install dependencies
	python3 -m venv .venv
	.venv/bin/pip install --upgrade pip
	.venv/bin/pip install -r requirements.txt
	@echo "Done. Copy .env.example to .env and fill in DATABASE_URL."

migrate: ## apply pending database migrations (idempotent)
	$(PY) -m db.migrate

# --- reference data (human-gated: never put these in cron) -------------------

catalog-check: ## show what pipeline.catalog WOULD change, writing nothing
	$(PY) -m pipeline.catalog --check

catalog: ## regenerate Polymarket mappings (then REVIEW THE GIT DIFF)
	$(PY) -m pipeline.catalog
	@echo
	@echo ">>> Review 'git diff seeds/' before 'make seed'."
	@echo ">>> seed DELETEs mappings absent from these CSVs: a truncated API"
	@echo ">>> response becomes silent data loss if you seed it unreviewed."

catalog-kalshi: ## regenerate Kalshi mappings (then REVIEW THE GIT DIFF)
	$(PY) -m pipeline.catalog_kalshi

catalog-sig: ## regenerate SIG mappings (then REVIEW THE GIT DIFF)
	$(PY) -m pipeline.catalog_sig

seed: ## upsert seeds/ into the database (run after reviewing a catalog diff)
	$(PY) -m pipeline.seed

# --- observation -------------------------------------------------------------

ingest-dry: ## fetch and summarize outside markets, write nothing, no DB needed
	$(PY) -m pipeline.ingest --source all --dry-run

ingest: ## snapshot Polymarket + Kalshi once (unlocked; use 'snapshot' for cron)
	$(PY) -m pipeline.ingest --source all

ingest-sig: ## snapshot every open SIG contract once
	$(PY) -m pipeline.ingest_sig

fairvalue: ## compute and store fair value from the latest snapshots
	$(PY) -m pipeline.fairvalue

snapshot: check-flock ## [CRON] ingest outside markets then recompute fair value, under one lock
	$(call locked,snapshot,$(SHELL) -c '$(PY) -m pipeline.ingest --source all && $(PY) -m pipeline.fairvalue')

sig-poll: check-flock ## [CRON] one SIG snapshot, skipped if the previous is still running
	$(call locked,sig-poll,$(PY) -m pipeline.ingest_sig)

sig-loop: ## run the SIG collector in the foreground (prefer 'sig-poll' via cron)
	@echo "Polling every $(SIG_POLL_SECONDS)s. Ctrl-C to stop."
	@echo "No supervisor: if this dies you lose history until you notice."
	$(PY) -m pipeline.ingest_sig --loop $(SIG_POLL_SECONDS)

# --- decision ----------------------------------------------------------------

compare: ## SIG vs fair value, and Polymarket vs Kalshi
	$(PY) -m pipeline.compare

edges: ## only SIG contracts with at least 3 points of net edge
	$(PY) -m pipeline.compare --min-gap 0.03

size: ## fractional-Kelly order sizes; prints only, places nothing
	$(PY) -m pipeline.size

plan: ## write the 10 best-measured edges to plan.csv for review
	$(PY) -m pipeline.size --max-orders 10 --csv plan.csv
	@echo
	@echo ">>> Read plan.csv, then: make trade-plan   (still sends nothing)"

trade-plan: ## show the exact orders plan.csv would place; sends NOTHING
	$(PY) -m pipeline.trade plan --file plan.csv
	@echo
	@echo ">>> To place these, run the command below BY HAND."
	@echo ">>> It is deliberately not a make target: sending real orders should"
	@echo ">>> never be one tab-completion away from 'make plan'."
	@echo ">>>   $(PY) -m pipeline.trade plan --file plan.csv --confirm"

orders: ## list resting orders
	$(PY) -m pipeline.trade orders

positions: ## list holdings and P&L
	$(PY) -m pipeline.trade positions

close-all: ## DRY RUN: what selling every open position would raise; sends NOTHING
	$(PY) -m pipeline.trade close --all
	@echo
	@echo ">>> To actually liquidate, run it BY HAND with --confirm."
	@echo ">>> Not a make target: a full exit should never be one tab-completion away."

close-green: ## DRY RUN: what selling every position in the green would raise; sends NOTHING
	$(PY) -m pipeline.trade close --profitable
	@echo
	@echo ">>> Compare the paper and realizable columns before trusting either."
	@echo ">>> To send, BY HAND:  $(PY) -m pipeline.trade close --profitable --confirm"

# --- settlement --------------------------------------------------------------

resolve: ## record settlements and question outcomes (exit 1 = conflict to resolve by hand)
	$(PY) -m pipeline.resolve

calibrate: ## Brier / log loss per predictor
	$(PY) -m pipeline.calibrate

# --- operations --------------------------------------------------------------

health: ## exit non-zero if any stage is stale, stuck, failed or wrote too little
	@$(PY) -m db.ledger --check

ledger: ## recent pipeline runs and per-stage freshness
	@$(PY) -m db.ledger

storage: ## table sizes and days of headroom against the storage quota
	@$(PY) -m db.ledger --storage || { \
		echo "(non-zero exit is the headroom warning above, not a broken build —"; \
		echo " it is what makes cron mail you. See RUNBOOK.md section 6.)"; exit 1; }

check-flock:
	@command -v $(FLOCK) >/dev/null 2>&1 || { \
		echo "ERROR: '$(FLOCK)' not found."; \
		echo "  Linux: it ships with util-linux."; \
		echo "  macOS: brew install flock"; \
		echo "Without it, overlapping cron runs would duplicate snapshot rows."; \
		exit 1; }

clean-locks: ## remove stale lock files (safe: flock locks are released on exit)
	rm -rf $(LOCK_DIR)

cron: ## print a crontab block to install with 'crontab -e'
	@mkdir -p $(LOG_DIR)
	@echo "# prediction-edge — generated by 'make cron' on $$(date +%F)"
	@echo "# Install with: crontab -e"
	@echo "#"
	@echo "# cron runs with a minimal environment and no shell profile, so set"
	@echo "# PATH explicitly and let the Makefile find .venv/bin/python."
	@echo "SHELL=/bin/bash"
	@echo "PATH=/usr/local/bin:/usr/bin:/bin"
	@echo "MAILTO=\"\"   # set an address to be mailed on non-zero exit"
	@echo ""
	@echo "# Outside markets + fair value, every $(SNAPSHOT_HOURS)h."
	@echo "# Each cycle writes ~1.3 MB. Must be <= 6h apart or the"
	@echo "# --max-age-hours 6 default starts silently dropping data."
	@echo "0 */$(SNAPSHOT_HOURS) * * * cd $(REPO_DIR) && make snapshot >> $(LOG_DIR)/snapshot.log 2>&1"
	@echo ""
	@echo "# SIG contracts, every $$(( $(SIG_POLL_SECONDS) / 60 )) minutes. cron is the supervisor:"
	@echo "# if a poll dies, the next tick starts a fresh one. That is why this"
	@echo "# is preferred over 'ingest_sig --loop', which has no restart path."
	@echo "*/$$(( $(SIG_POLL_SECONDS) / 60 )) * * * * cd $(REPO_DIR) && make sig-poll >> $(LOG_DIR)/sig.log 2>&1"
	@echo ""
	@echo "# Health check each morning. Mails you only when something is wrong,"
	@echo "# because a check that always prints is a check you stop reading."
	@echo "15 8 * * * cd $(REPO_DIR) && make health >> $(LOG_DIR)/health.log 2>&1 || make health"
	@echo ""
	@echo "# Capacity check on Mondays — the 0.5 GB quota is the binding constraint."
	@echo "20 8 * * 1 cd $(REPO_DIR) && make storage >> $(LOG_DIR)/storage.log 2>&1"
	@echo ""
	@echo "# From election day on, record settlements daily. Exit 1 means a"
	@echo "# conflict needing a manual row in seeds/outcomes.csv, not a crash."
	@echo "30 8 * * * cd $(REPO_DIR) && make resolve >> $(LOG_DIR)/resolve.log 2>&1"
