"""Settings read from environment variables.

Locally they come from the .env file; on Vercel from the project's Environment Variables.
"""

import os

from dotenv import load_dotenv

# Copy values from .env into os.environ (if the file exists). On Vercel there is no
# .env file, so this does nothing and the real environment variables are used.
load_dotenv()

# --- LLM settings -----------------------------------------------------------------------
# Model names can be changed in .env without touching code.
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
LLM_TIMEOUT_SECONDS = 10.0  # max time for ONE call to an LLM
EXTRACT_BUDGET_SECONDS = 20.0  # max time for ALL extraction attempts together


def _int_env(name: str, default: int, low: int, high: int) -> int:
    """Read a whole number from the environment, falling back to the default, kept within [low, high]."""
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        value = default
    return max(low, min(high, value))


# --- Bulk CSV settings (change on Vercel without touching code) --------------------------
TICK_SIZE = _int_env("TICK_SIZE", 6, 1, 20)  # rows claimed per tick request
BATCH_CONCURRENCY = _int_env("BATCH_CONCURRENCY", 3, 1, 10)  # leads processed at once in a tick


def get_groq_api_key() -> str | None:
    """Groq key, or None if it isn't set (then Groq is skipped)."""
    return os.environ.get("GROQ_API_KEY", "").strip() or None


def get_gemini_api_key() -> str | None:
    """Gemini key, or None if it isn't set (then Gemini is skipped)."""
    return os.environ.get("GEMINI_API_KEY", "").strip() or None


def get_database_url() -> str:
    """Return the Neon connection string in the form SQLAlchemy + psycopg3 expects."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError(
            "DATABASE_URL is not set. Put it in .env locally, or in Vercel's Environment Variables."
        )
    # Neon gives "postgresql://...". SQLAlchemy would then look for the old psycopg2
    # driver, so we tell it explicitly to use psycopg (version 3).
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url.removeprefix(prefix)
    return url
