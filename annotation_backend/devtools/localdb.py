"""LOCAL TESTING ONLY: reset a local database and apply emulation + migrations."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

import psycopg

BACKEND = Path(__file__).resolve().parents[1]
EMULATION_SQL = BACKEND / "devtools" / "supabase_emulation.sql"
MIGRATIONS = sorted((BACKEND / "supabase" / "migrations").glob("*.sql"))
WRAPPERS = [
    "public.annotation_get_task(text)",
    "public.annotation_get_progress(text)",
    "public.annotation_submit_q1(uuid, boolean, text)",
    "public.annotation_submit_q2(uuid, text, text, text)",
]


def require_local(url: str) -> None:
    if urlsplit(url).hostname not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit(f"Refusing to reset a non-local database ({urlsplit(url).hostname}).")


def reset_and_migrate(url: str, *, emulate_supabase: bool = True) -> None:
    """Drop the annotation schemas (and emulated auth users) and re-apply everything.

    emulate_supabase=False is for a local `supabase start` database, which
    already has the auth schema and roles (its auth.users is left alone).
    """
    require_local(url)
    with psycopg.connect(url, autocommit=True, prepare_threshold=None, cursor_factory=psycopg.ClientCursor) as conn:
        with conn.transaction():
            conn.execute("drop schema if exists annotation_api cascade")
            conn.execute("drop schema if exists annotation cascade")
            for fn in WRAPPERS:
                conn.execute(f"drop function if exists {fn}")
        if emulate_supabase:
            with conn.transaction():
                conn.execute(EMULATION_SQL.read_text(encoding="utf-8"))
                conn.execute("delete from auth.users")
        for path in MIGRATIONS:
            with conn.transaction():
                conn.execute(path.read_text(encoding="utf-8"))
