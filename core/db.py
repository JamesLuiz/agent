"""Postgres connection helpers (Supabase).

Schema and connection pool will be added with the customer memory tool.
"""

from core.config import DATABASE_URL


def get_database_url() -> str:
    if not DATABASE_URL:
        raise RuntimeError(
            "DATABASE_URL is not set. Add it to .env.local (Supabase connection string)."
        )
    return DATABASE_URL
