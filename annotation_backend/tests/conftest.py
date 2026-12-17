"""Shared fixtures.

Database tests need a DISPOSABLE local PostgreSQL in ATLAS_TEST_DB_URL, e.g.
  PGlite:          postgresql://postgres@127.0.0.1:54342/postgres?sslmode=disable
  supabase start:  postgresql://postgres:postgres@127.0.0.1:54322/postgres
They drop and recreate the annotation schemas. They are skipped when the
variable is unset and refuse to run against non-local hosts.
Set ATLAS_TEST_REAL_SUPABASE=1 for a `supabase start` database (keeps its auth
schema and roles instead of applying the emulation).
Tests marked `realpg` open many simultaneous sessions. They also run on PGlite,
but PGlite executes one transaction at a time, so true parallel row locking is
only exercised on real PostgreSQL (e.g. `supabase start`).
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(BACKEND / "devtools"))

TEST_DB_URL = os.environ.get("ATLAS_TEST_DB_URL")


def pytest_configure(config):
    config.addinivalue_line("markers", "db: needs ATLAS_TEST_DB_URL (disposable local PostgreSQL)")
    config.addinivalue_line("markers", "browser: needs Playwright + Google Chrome")
    config.addinivalue_line("markers", "realpg: fully meaningful only on real PostgreSQL (true parallel sessions)")


@pytest.fixture(scope="session")
def db_url():
    if not TEST_DB_URL:
        pytest.skip("ATLAS_TEST_DB_URL not set")
    from localdb import require_local, reset_and_migrate

    require_local(TEST_DB_URL)
    reset_and_migrate(TEST_DB_URL, emulate_supabase=not os.environ.get("ATLAS_TEST_REAL_SUPABASE"))
    return TEST_DB_URL


def connect(url, autocommit=False):
    import psycopg

    return psycopg.connect(url, prepare_threshold=None, autocommit=autocommit, cursor_factory=psycopg.ClientCursor)


class Actor:
    """Calls RPCs exactly like PostgREST: SET LOCAL ROLE + transaction-local JWT claims."""

    def __init__(self, url: str, user_id: str | None, role: str = "authenticated", claims: dict | None = None):
        self.url, self.user_id, self.role = url, user_id, role
        self.claims = claims if claims is not None else (
            {"sub": user_id, "role": role, "aud": "authenticated"} if user_id else {"role": role})

    def sql(self, query: str, params=()):
        from psycopg import sql as psql

        with connect(self.url) as conn:
            with conn.transaction():
                conn.execute(psql.SQL("set local role {}").format(psql.Identifier(self.role)))
                conn.execute("select set_config('request.jwt.claims', %s, true)", (json.dumps(self.claims),))
                cur = conn.execute(query, params)
                return cur.fetchall() if cur.description else None

    def rpc(self, fn: str, **kwargs):
        args = ", ".join(f"{k} => %s" for k in kwargs)
        rows = self.sql(f"select public.{fn}({args})", tuple(kwargs.values()))
        return rows[0][0]


def create_user(conn, email: str) -> str:
    """Create an auth user (emulation) and return its UUID."""
    uid = str(uuid.uuid4())
    conn.execute("insert into auth.users (id, email, email_confirmed_at) values (%s, %s, now())", (uid, email))
    return uid


def make_study(url: str, *, study_id: str | None = None, n_items: int = 3, k: int = 3, raters: int = 2,
               n_annotators: int = 2, exceptions=None, freeze: bool = True):
    """Create a small fictional study directly in SQL; return a dict with ids."""
    study_id = study_id or f"t-{uuid.uuid4().hex[:10]}"
    exceptions = [{"code": "none_of_these", "label": "None of these"}] if exceptions is None else exceptions
    labels = [(f"L{i:02d}", f"Fictional label {i:02d} {study_id}") for i in range(k + 2)]
    users = []
    with connect(url) as conn:
        conn.execute(
            "insert into annotation.studies (study_id, title, protocol_version, k, q1_text, q2_text, exception_options)"
            " values (%s, 'Test study (fictional)', 'test-v1', %s, 'Q1 text?', 'Q2 text?', %s::jsonb)",
            (study_id, k, json.dumps(exceptions)))
        for lid, text in labels:
            conn.execute("insert into annotation.labels values (%s, %s, %s)", (study_id, lid, text))
        items = []
        for i in range(n_items):
            item = f"I{i:03d}"
            atlas = labels[i % len(labels)][0]
            conn.execute(
                "insert into annotation.observations (study_id, item_id, year, url, summary, cc_address,"
                " atlas_label_id, stratum, inclusion_probability, sampling_weight)"
                " values (%s, %s, %s, %s, %s, %s, %s, %s, 0.5, 2)",
                (study_id, item, 2021 if i % 2 == 0 else 2024, f"https://item{i}.example/",
                 f"Fictional summary {i}", f"FICTIONAL/cc/{i}", atlas, "S1"))
            cands = [atlas] + [lid for lid, _ in labels if lid != atlas][: k - 1]
            for r, lid in enumerate(cands, 1):
                conn.execute("insert into annotation.candidates values (%s, %s, %s, %s, %s)",
                             (study_id, item, lid, r, 1 - r / 10))
            items.append({"item_id": item, "atlas": atlas, "candidates": cands})
        for a in range(n_annotators):
            uid = create_user(conn, f"{study_id}-a{a}@example.org")
            conn.execute("insert into annotation.annotators (user_id, pseudonym) values (%s, %s)",
                         (uid, f"T{uuid.uuid4().hex[:8]}"))
            users.append(uid)
        assignments = {u: [] for u in users}
        for i, it in enumerate(items):
            for j in range(raters):
                u = users[(i + j) % len(users)]
                order = list(reversed(it["candidates"])) if j % 2 else list(it["candidates"])
                pos = len(assignments[u]) + 1
                aid = conn.execute(
                    "insert into annotation.assignments (study_id, item_id, user_id, queue_position, candidate_order)"
                    " values (%s, %s, %s, %s, %s) returning assignment_id",
                    (study_id, it["item_id"], u, pos, order)).fetchone()[0]
                assignments[u].append({"assignment_id": str(aid), "item": it, "order": order})
        if freeze:
            conn.execute("select annotation.freeze_study(%s)", (study_id,))
        conn.commit()
    return {"study_id": study_id, "users": users, "items": items, "assignments": assignments}


# ---------------------------------------------------------------- HTTP (emulator) helpers

REPO = BACKEND.parent


def free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def set_password(url: str, user_id: str, password: str) -> None:
    from fake_supabase import hash_password

    with connect(url) as conn:
        conn.execute("update auth.users set encrypted_password = %s where id = %s", (hash_password(password), user_id))
        conn.commit()


def user_email(url: str, user_id: str) -> str:
    with connect(url) as conn:
        return conn.execute("select email from auth.users where id = %s", (user_id,)).fetchone()[0]


class Http:
    """Minimal client for the emulated Supabase API (what supabase-js does on the wire)."""

    def __init__(self, api_base: str, key: str | None = None):
        from fake_supabase import DEMO_PUBLISHABLE_KEY

        self.base, self.key = api_base, key if key is not None else DEMO_PUBLISHABLE_KEY

    def request(self, method: str, path: str, body=None, token: str | None = None, headers: dict | None = None):
        import urllib.error
        import urllib.request

        h = {"Content-Type": "application/json"}
        if self.key:
            h["apikey"] = self.key
        if token:
            h["Authorization"] = f"Bearer {token}"
        h.update(headers or {})
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw, status, rh = resp.read(), resp.status, dict(resp.headers)
        except urllib.error.HTTPError as e:
            raw, status, rh = e.read(), e.code, dict(e.headers)
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = raw.decode(errors="replace")
        return status, parsed, rh

    def login(self, email: str, password: str) -> dict:
        status, body, _ = self.request("POST", "/auth/v1/token?grant_type=password",
                                       {"email": email, "password": password})
        assert status == 200, body
        return body

    def rpc(self, token: str | None, fn: str, **args):
        status, body, _ = self.request("POST", f"/rest/v1/rpc/{fn}", args, token=token)
        return status, body


@pytest.fixture
def servers(db_url):
    """Factory: start an emulator (API + site serving docs/) for a given study."""
    from fake_supabase import Servers

    started = []

    def start(study_id: str, **kw):
        kw.setdefault("dev_endpoints", True)
        kw.setdefault("api_port", free_port())
        srv = Servers(db_url, site_port=free_port(), site_root=REPO / "docs", study_id=study_id, **kw).start()
        started.append(srv)
        return srv

    yield start
    for srv in started:
        srv.stop()
