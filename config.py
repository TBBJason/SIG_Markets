"""Central config. One place that reads the environment, so no other file
has to know *how* settings are loaded — they just import from here.

Why a module like this exists:
- Secrets (the DB URL) live in the environment, never in code.
- If loading ever changes (e.g. AWS Secrets Manager later), only this file changes.
"""

import os
from dotenv import load_dotenv

# Reads .env (if present) and puts its keys into os.environ.
# In real deployment there's no .env file — the platform sets real env vars —
# and load_dotenv() simply does nothing. That's the point: same code, both places.
load_dotenv()

DATABASE_URL = os.environ.get("DATABASE_URL")

if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is not set. Copy .env.example to .env and paste your "
        "Neon connection string, or export DATABASE_URL in your shell."
    )
