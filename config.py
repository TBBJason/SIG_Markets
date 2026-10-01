"""Central config. One place that reads the environment, so no other file
has to know *how* settings are loaded — they just import from here.

Why a module like this exists:
- Secrets (the DB URL, the SIG API key) live in the environment, never in code.
- If loading ever changes (e.g. AWS Secrets Manager later), only this file changes.

Settings are read eagerly but only *required* lazily (via the require_* helpers),
so a script that doesn't touch the DB (e.g. `--dry-run`) works without a DB URL.
"""

import os
from dotenv import load_dotenv

# Reads .env (if present) and puts its keys into os.environ.
# In real deployment there's no .env file — the platform sets real env vars —
# and load_dotenv() simply does nothing. That's the point: same code, both places.
load_dotenv()

DATABASE_URL = os.environ.get("DATABASE_URL")

# SIG / Super Market API. The key needs at least the `read` scope for ingestion.
SIG_API_KEY = os.environ.get("SIG_API_KEY")
SIG_API_BASE = os.environ.get("SIG_API_BASE", "https://sig.thesuper.market/api/v1")
# Default tournament slug, so you don't have to pass --tournament every run.
SIG_TOURNAMENT = os.environ.get("SIG_TOURNAMENT")


def require_database_url() -> str:
    if not DATABASE_URL:
        raise RuntimeError(
            "DATABASE_URL is not set. Copy .env.example to .env and paste your "
            "Neon connection string, or export DATABASE_URL in your shell."
        )
    return DATABASE_URL


def require_sig_api_key() -> str:
    if not SIG_API_KEY:
        raise RuntimeError(
            "SIG_API_KEY is not set. Generate one in Super Market under "
            "Settings -> API Keys (scope: read) and put it in .env."
        )
    return SIG_API_KEY
