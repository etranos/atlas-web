"""Database access for trusted admin scripts (direct PostgreSQL connection).

The connection string comes from ATLAS_ANNOTATION_DB_URL (environment or the
gitignored annotation_backend/.env). It is never printed.
"""

from __future__ import annotations

import os
import sys
from urllib.parse import urlsplit

from .fileio import load_env_file

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def db_url(explicit: str | None = None) -> str:
    load_env_file()
    url = explicit or os.environ.get("ATLAS_ANNOTATION_DB_URL")
    if not url:
        sys.exit("Set ATLAS_ANNOTATION_DB_URL (see annotation_backend/.env.example).")
    return url


def describe(url: str) -> str:
    """Host/database description safe to print (no user or password)."""
    parts = urlsplit(url)
    return f"{parts.hostname}:{parts.port or 5432}{parts.path or '/'}"


def is_local(url: str) -> bool:
    return (urlsplit(url).hostname or "") in LOCAL_HOSTS


def connect(url: str | None = None, *, autocommit: bool = False):
    import psycopg

    # ClientCursor binds parameters client-side, so every statement travels as one
    # simple-protocol Query message, and prepare_threshold=None avoids server-side
    # prepared statements. Both keep the scripts compatible with Supabase's poolers
    # and with the PGlite test server, whose connection multiplexer is only safe
    # for single-message statements outside transactions.
    return psycopg.connect(db_url(url), autocommit=autocommit, prepare_threshold=None, connect_timeout=15,
                           cursor_factory=psycopg.ClientCursor)


def confirm_remote(url: str, action: str, assume_yes: bool) -> None:
    """Ask before changing a non-local database."""
    if is_local(url) or assume_yes:
        return
    answer = input(f"{action} on REMOTE database {describe(url)}. Type 'yes' to continue: ")
    if answer.strip().lower() != "yes":
        sys.exit("Aborted.")
