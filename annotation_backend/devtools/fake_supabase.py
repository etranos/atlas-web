#!/usr/bin/env python3
"""LOCAL DEVELOPMENT/TESTING ONLY - a small emulator of the Supabase APIs used
by the annotation page. Never deploy it and never point it at real data.

It emulates, against a local PostgreSQL/PGlite database prepared with
devtools/supabase_emulation.sql and the annotation migration:
  * Supabase Auth (GoTrue) endpoints used by supabase-js: password sign-in,
    refresh-token rotation, get/update user, logout, password recovery,
    invite/verify links, and the admin endpoints used by
    provision_annotators.py. Public sign-up is disabled. HS256 JWTs.
  * PostgREST RPC: POST /rest/v1/rpc/<function> for functions in schema
    public, executed like PostgREST does (SET LOCAL ROLE anon|authenticated,
    request.jwt.claims set transaction-locally), with PostgREST-style errors.
    Table routes answer like an API that exposes only `public`.
  * A static file server for the rendered site (docs/ by default) that serves
    a FICTIONAL local-demo annotation-config.js instead of the real one.
  * Optional /__dev endpoints for tests: fault injection (dropped connection,
    HTTP 503, commit-then-drop, delay), an auth email outbox, and session
    revocation.

Differences from real Supabase are documented in annotation_backend/README.md.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import json
import mimetypes
import os
import secrets
import socket
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import psycopg
from psycopg import sql

DEMO_PUBLISHABLE_KEY = "sb_publishable_LOCAL-DEMO-ONLY-not-a-real-key"
DEMO_SECRET_KEY = "sb_secret_LOCAL-DEMO-ONLY-not-a-real-key"
EXPOSED_SCHEMAS = ("public", "graphql_public")
REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Small crypto helpers
# ---------------------------------------------------------------------------

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


class JWTError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def sign_jwt(claims: dict, secret: str) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(json.dumps(claims, separators=(",", ":")).encode())
    sig = hmac.new(secret.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64(sig)}"


def verify_jwt(token: str, secret: str) -> dict:
    try:
        header, payload, sig = token.split(".")
        expected = hmac.new(secret.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _unb64(sig)):
            raise JWTError("PGRST301", "JWT could not be decoded")
        if json.loads(_unb64(header)).get("alg") != "HS256":
            raise JWTError("PGRST301", "JWT could not be decoded")
        claims = json.loads(_unb64(payload))
    except JWTError:
        raise
    except Exception:  # noqa: BLE001
        raise JWTError("PGRST301", "JWT could not be decoded") from None
    if int(claims.get("exp", 0)) <= time.time():
        raise JWTError("PGRST303", "JWT expired")
    return claims


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        return False
    _, salt_hex, digest_hex = stored.split("$")
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1)
    return hmac.compare_digest(digest.hex(), digest_hex)


def _iso(value) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Emulator state
# ---------------------------------------------------------------------------

class Emulator:
    def __init__(self, db_url: str, api_base: str, site_origins: list[str], *, jwt_secret: str | None = None,
                 jwt_expiry: int = 3600, dev_endpoints: bool = False, redirect_allow: list[str] | None = None):
        self.db_url = db_url
        self.api_base = api_base.rstrip("/")
        self.site_origins = site_origins
        self.jwt_secret = jwt_secret or secrets.token_hex(32)
        self.jwt_expiry = jwt_expiry
        self.dev_endpoints = dev_endpoints
        self.redirect_allow = redirect_allow or [o + "/" for o in site_origins]
        self.lock = threading.Lock()
        # PGlite (the local test database) multiplexes all client connections onto
        # one backend and can mix up replies when several connections start at
        # once, so the emulator does all of its database work one request at a time.
        self.db_lock = threading.Lock()
        self.refresh_tokens: dict[str, dict] = {}
        self.verify_tokens: dict[str, dict] = {}
        self.outbox: list[dict] = []
        self.faults: list[dict] = []
        self.rpc_log: list[dict] = []

    # -- database ----------------------------------------------------------
    @contextlib.contextmanager
    def connect(self):
        with self.db_lock, psycopg.connect(self.db_url, prepare_threshold=None, connect_timeout=10,
                                                   cursor_factory=psycopg.ClientCursor) as conn:
            yield conn

    def user_by_email(self, conn, email: str):
        return conn.execute("select id, email, encrypted_password, email_confirmed_at, invited_at, last_sign_in_at,"
                            " banned_until, created_at, updated_at from auth.users where lower(email) = lower(%s)",
                            (email,)).fetchone()

    def user_by_id(self, conn, user_id: str):
        return conn.execute("select id, email, encrypted_password, email_confirmed_at, invited_at, last_sign_in_at,"
                            " banned_until, created_at, updated_at from auth.users where id = %s",
                            (user_id,)).fetchone()

    @staticmethod
    def user_json(row) -> dict:
        uid, email, _pw, confirmed, invited, last, _banned, created, updated = row
        return {
            "id": str(uid), "aud": "authenticated", "role": "authenticated", "email": email,
            "email_confirmed_at": _iso(confirmed), "confirmed_at": _iso(confirmed), "invited_at": _iso(invited),
            "last_sign_in_at": _iso(last), "created_at": _iso(created), "updated_at": _iso(updated),
            "app_metadata": {"provider": "email", "providers": ["email"]}, "user_metadata": {},
            "identities": [], "is_anonymous": False,
        }

    # -- sessions ----------------------------------------------------------
    def issue_session(self, user_row, session_id: str | None = None) -> dict:
        now = int(time.time())
        session_id = session_id or str(uuid.uuid4())
        claims = {
            "aud": "authenticated", "iss": f"{self.api_base}/auth/v1", "iat": now, "exp": now + self.jwt_expiry,
            "sub": str(user_row[0]), "email": user_row[1], "role": "authenticated", "aal": "aal1",
            "session_id": session_id, "is_anonymous": False,
        }
        refresh = secrets.token_urlsafe(24)
        with self.lock:
            self.refresh_tokens[refresh] = {"user_id": str(user_row[0]), "session_id": session_id, "revoked": False}
        return {
            "access_token": sign_jwt(claims, self.jwt_secret), "token_type": "bearer",
            "expires_in": self.jwt_expiry, "expires_at": now + self.jwt_expiry, "refresh_token": refresh,
            "user": self.user_json(user_row),
        }

    def revoke_user_sessions(self, user_id: str, session_id: str | None = None) -> None:
        with self.lock:
            for tok in self.refresh_tokens.values():
                if tok["user_id"] == user_id and (session_id is None or tok["session_id"] == session_id):
                    tok["revoked"] = True

    def add_verification(self, user_id: str, email: str, kind: str, redirect_to: str) -> dict:
        token = secrets.token_urlsafe(24)
        with self.lock:
            self.verify_tokens[token] = {"user_id": user_id, "type": kind, "redirect_to": redirect_to,
                                         "expires": time.time() + 3600, "used": False}
        link = f"{self.api_base}/auth/v1/verify?" + urlencode({"token": token, "type": kind, "redirect_to": redirect_to})
        entry = {"to": email, "type": kind, "action_link": link, "hashed_token": token,
                 "at": datetime.now(timezone.utc).isoformat()}
        with self.lock:
            self.outbox.append(entry)
        return entry

    def allowed_redirect(self, url: str | None) -> str:
        default = self.redirect_allow[0]
        if not url:
            return default
        return url if any(url.startswith(prefix) for prefix in self.redirect_allow) else default

    def take_fault(self, fn: str) -> dict | None:
        with self.lock:
            for f in self.faults:
                if f["count"] > 0 and (not f.get("match") or f["match"] == fn):
                    f["count"] -= 1
                    return dict(f)
        return None


# ---------------------------------------------------------------------------
# HTTP handlers
# ---------------------------------------------------------------------------

class _Base(BaseHTTPRequestHandler):
    server_version = "LocalDemo/1.0"
    emulator: Emulator

    def log_message(self, fmt, *args):  # quieter logs
        if os.environ.get("FAKE_SUPABASE_VERBOSE"):
            super().log_message(fmt, *args)

    def send_json(self, status: int, body, headers: dict | None = None):
        data = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        self.cors_headers()
        if body is not None:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def cors_headers(self):
        origin = self.headers.get("Origin")
        if origin and origin in self.emulator.site_origins:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Expose-Headers", "content-range, x-supabase-api-version")

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return None

    def drop_connection(self):
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class ApiHandler(_Base):
    def do_OPTIONS(self):
        self.send_response(204)
        self.cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", self.headers.get("Access-Control-Request-Headers") or
                         "authorization, apikey, content-type, x-client-info, x-supabase-api-version")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PUT(self):
        self.route("PUT")

    def do_PATCH(self):
        self.route("PATCH")

    def do_DELETE(self):
        self.route("DELETE")

    # -- routing -----------------------------------------------------------
    def route(self, method: str):
        parts = urlsplit(self.path)
        path, query = parts.path, {k: v[-1] for k, v in parse_qs(parts.query).items()}
        try:
            if path.startswith("/__dev/"):
                return self.dev(method, path, query)
            if path == "/auth/v1/verify" and method == "GET":
                return self.verify(query)  # opened from an email link: no apikey
            apikey = self.headers.get("apikey")
            if apikey not in (DEMO_PUBLISHABLE_KEY, DEMO_SECRET_KEY):
                return self.send_json(401, {"message": "Invalid API key", "hint": "Double check your Supabase `anon` or `service_role` API key."})
            if path.startswith("/auth/v1/"):
                return self.auth(method, path[len("/auth/v1"):], query, apikey)
            if path.startswith("/rest/v1/rpc/") and method == "POST":
                return self.rpc(path[len("/rest/v1/rpc/"):], apikey)
            if path.startswith("/rest/v1/"):
                return self.table_route(path[len("/rest/v1/"):])
            return self.send_json(404, {"message": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001 - surface emulator bugs as HTTP 500
            import traceback
            traceback.print_exc()
            try:
                self.send_json(500, {"message": f"emulator error: {type(exc).__name__}"})
            except OSError:
                pass

    # -- PostgREST emulation -----------------------------------------------
    def bearer(self) -> str | None:
        auth = self.headers.get("Authorization") or ""
        return auth[7:].strip() if auth.lower().startswith("bearer ") else None

    def role_and_claims(self, apikey: str):
        token = self.bearer()
        if token in (None, "", DEMO_PUBLISHABLE_KEY):
            return "anon", {"role": "anon"}
        if token == DEMO_SECRET_KEY and apikey == DEMO_SECRET_KEY:
            return "service_role", {"role": "service_role"}
        claims = verify_jwt(token, self.emulator.jwt_secret)
        role = claims.get("role")
        if role not in ("anon", "authenticated"):
            raise JWTError("PGRST301", "JWT could not be decoded")
        return role, claims

    def table_route(self, name: str):
        profile = self.headers.get("Accept-Profile") or self.headers.get("Content-Profile") or "public"
        if profile not in EXPOSED_SCHEMAS:
            return self.send_json(406, {"code": "PGRST106", "details": None, "hint": None,
                                        "message": f"Invalid schema: {profile}. The schema must be one of the following: {', '.join(EXPOSED_SCHEMAS)}"})
        return self.send_json(404, {"code": "PGRST205", "details": None, "hint": None,
                                    "message": f"Could not find the table '{profile}.{name}' in the schema cache"})

    def rpc(self, fn: str, apikey: str):
        try:
            role, claims = self.role_and_claims(apikey)
        except JWTError as exc:
            return self.send_json(401, {"code": exc.code, "details": None, "hint": None, "message": str(exc)},
                                  {"WWW-Authenticate": f'Bearer error="invalid_token", error_description="{exc}"'})
        args = self.read_json()
        if not isinstance(args, dict):
            return self.send_json(400, {"code": "PGRST102", "details": None, "hint": None, "message": "Invalid body"})

        fault = self.emulator.take_fault(fn)
        if fault and fault["mode"] == "network":
            return self.drop_connection()
        if fault and fault["mode"] == "http503":
            return self.send_json(503, {"message": "Service Unavailable (injected fault)"})
        if fault and fault["mode"] == "delay":
            time.sleep(fault.get("delay_ms", 1000) / 1000)

        with self.emulator.connect() as conn:
            sig = conn.execute(
                """select p.proargnames, p.pronargs, p.pronargdefaults,
                          array(select format_type(t, null) from unnest(p.proargtypes::oid[]) with ordinality as x(t, o) order by o)
                     from pg_proc p where p.pronamespace = 'public'::regnamespace and p.proname = %s""",
                (fn,)).fetchall()
            match = None
            for names, nargs, ndefaults, types in sig:
                names = list(names or [])[:nargs]
                required = set(names[: nargs - ndefaults])
                if set(args) <= set(names) and required <= set(args):
                    match = (names, types)
            if match is None:
                return self.send_json(404, {"code": "PGRST202", "details": None, "hint": None,
                                            "message": f"Could not find the function public.{fn}({', '.join(sorted(args))}) in the schema cache"})
            names, types = match
            call_args = [sql.SQL("{} => {}::{}").format(sql.Identifier(n), sql.Placeholder(), sql.SQL(types[i]))
                         for i, n in enumerate(names) if n in args]
            values = [args[n] if (args[n] is None or isinstance(args[n], (str, bool))) else
                      (json.dumps(args[n]) if isinstance(args[n], (dict, list)) else str(args[n]))
                      for n in names if n in args]
            query = sql.SQL("select public.{}({})").format(sql.Identifier(fn), sql.SQL(", ").join(call_args))
            try:
                with conn.transaction():
                    conn.execute(sql.SQL("set local role {}").format(sql.Identifier(role)))
                    conn.execute("select set_config('request.jwt.claims', %s, true)", (json.dumps(claims),))
                    result = conn.execute(query, values).fetchone()[0]
            except psycopg.Error as exc:
                code = exc.sqlstate or "XX000"
                diag = exc.diag
                status = 500
                if code == "42501":
                    status = 401 if role == "anon" else 403
                elif code in ("23503", "23505"):
                    status = 409
                elif code[:2] in ("22", "23", "P0") or code == "42883":
                    status = 400 if code != "42883" else 404
                self.emulator.rpc_log.append({"fn": fn, "role": role, "status": status, "code": code})
                return self.send_json(status, {"code": code, "details": diag.message_detail, "hint": diag.message_hint,
                                               "message": diag.message_primary or str(exc)})
        self.emulator.rpc_log.append({"fn": fn, "role": role, "status": 200})
        if fault and fault["mode"] == "commit_then_drop":
            return self.drop_connection()
        return self.send_json(200, result)

    # -- GoTrue emulation --------------------------------------------------
    def auth_error(self, status: int, code: str, msg: str):
        return self.send_json(status, {"code": status, "error_code": code, "msg": msg})

    def current_user(self, conn):
        token = self.bearer()
        if not token:
            return None, self.auth_error(401, "no_authorization", "This endpoint requires a Bearer token")
        try:
            claims = verify_jwt(token, self.emulator.jwt_secret)
        except JWTError as exc:
            return None, self.auth_error(403, "bad_jwt", f"invalid JWT: {exc}")
        row = self.emulator.user_by_id(conn, claims["sub"])
        if row is None:
            return None, self.auth_error(403, "user_not_found", "User from sub claim in JWT does not exist")
        return (row, claims), None

    def auth(self, method: str, path: str, query: dict, apikey: str):
        em = self.emulator
        body = self.read_json() if method in ("POST", "PUT") else {}
        if body is None:
            return self.auth_error(400, "bad_json", "Could not parse request body as JSON")
        if path == "/health":
            return self.send_json(200, {"version": "local-emulator", "name": "GoTrue (emulated)"})
        if path == "/settings":
            return self.send_json(200, {"disable_signup": True, "external": {"email": True}, "mailer_autoconfirm": False})
        if path == "/signup":
            return self.auth_error(422, "signup_disabled", "Signups not allowed for this instance")
        if path.startswith("/admin/") or path == "/invite":
            if apikey != DEMO_SECRET_KEY or self.bearer() != DEMO_SECRET_KEY:
                return self.auth_error(403, "not_admin", "User not allowed")
            return self.admin(method, path, query, body)

        with em.connect() as conn:
            if path == "/token" and query.get("grant_type") == "password":
                row = em.user_by_email(conn, str(body.get("email") or ""))
                if row is None or not check_password(str(body.get("password") or ""), row[2]):
                    return self.auth_error(400, "invalid_credentials", "Invalid login credentials")
                if row[6] is not None and row[6] > datetime.now(timezone.utc):
                    return self.auth_error(400, "user_banned", "User is banned")
                if row[3] is None:
                    return self.auth_error(400, "email_not_confirmed", "Email not confirmed")
                conn.execute("update auth.users set last_sign_in_at = now() where id = %s", (row[0],))
                conn.commit()
                return self.send_json(200, em.issue_session(em.user_by_id(conn, row[0])))

            if path == "/token" and query.get("grant_type") == "refresh_token":
                token = str(body.get("refresh_token") or "")
                with em.lock:
                    rec = em.refresh_tokens.get(token)
                    valid = rec is not None and not rec["revoked"]
                    if valid:
                        rec["revoked"] = True  # rotation
                if not valid:
                    return self.auth_error(400, "refresh_token_not_found", "Invalid Refresh Token: Refresh Token Not Found")
                row = em.user_by_id(conn, rec["user_id"])
                return self.send_json(200, em.issue_session(row, rec["session_id"]))

            if path == "/user" and method == "GET":
                found, err = self.current_user(conn)
                return err if found is None else self.send_json(200, em.user_json(found[0]))

            if path == "/user" and method == "PUT":
                found, err = self.current_user(conn)
                if found is None:
                    return err
                password = body.get("password")
                if password is not None:
                    if not isinstance(password, str) or len(password) < 8:
                        return self.auth_error(422, "weak_password", "Password should be at least 8 characters.")
                    conn.execute("update auth.users set encrypted_password = %s, updated_at = now() where id = %s",
                                 (hash_password(password), found[0][0]))
                    conn.commit()
                return self.send_json(200, em.user_json(em.user_by_id(conn, found[0][0])))

            if path == "/logout" and method == "POST":
                found, err = self.current_user(conn)
                if found is None:
                    return err
                scope = query.get("scope", "global")
                em.revoke_user_sessions(str(found[0][0]), None if scope == "global" else found[1].get("session_id"))
                return self.send_json(204, None)

            if path == "/recover" and method == "POST":
                row = em.user_by_email(conn, str(body.get("email") or ""))
                if row is not None:
                    em.add_verification(str(row[0]), row[1], "recovery",
                                        em.allowed_redirect(query.get("redirect_to") or body.get("redirect_to")))
                return self.send_json(200, {})
        return self.auth_error(404, "not_found", f"Unsupported auth endpoint {method} {path}")

    def admin(self, method: str, path: str, query: dict, body: dict):
        em = self.emulator
        with em.connect() as conn:
            if path == "/admin/users" and method == "GET":
                page, per = int(query.get("page", 1)), int(query.get("per_page", 50))
                rows = conn.execute("select id from auth.users order by created_at, id limit %s offset %s",
                                    (per, (page - 1) * per)).fetchall()
                return self.send_json(200, {"users": [em.user_json(em.user_by_id(conn, r[0])) for r in rows],
                                            "aud": "authenticated"})
            if path in ("/admin/users", "/invite", "/admin/generate_link") and method == "POST":
                email = str(body.get("email") or "").strip().lower()
                if "@" not in email:
                    return self.auth_error(400, "validation_failed", "Unable to validate email address")
                row = em.user_by_email(conn, email)
                kind = body.get("type") if path == "/admin/generate_link" else "invite"
                if kind not in ("invite", "recovery"):
                    return self.auth_error(400, "validation_failed", "Unsupported link type in emulator")
                creates = path != "/admin/generate_link" or kind == "invite"
                if creates and row is not None:
                    # Like GoTrue: invites and createUser refuse existing accounts.
                    return self.auth_error(422, "email_exists",
                                           "A user with this email address has already been registered")
                if not creates and row is None:
                    return self.auth_error(404, "user_not_found", "User not found")
                if creates:
                    pw = body.get("password") if path == "/admin/users" else None
                    confirmed = path == "/admin/users" and bool(body.get("email_confirm"))
                    conn.execute(
                        """insert into auth.users (email, encrypted_password, email_confirmed_at, invited_at)
                           values (%s, %s, case when %s then now() end, case when %s then now() end)""",
                        (email, hash_password(pw) if pw else None, confirmed, path != "/admin/users"))
                    conn.commit()
                    row = em.user_by_email(conn, email)
                user = em.user_json(row)
                if path == "/admin/users":
                    return self.send_json(200, user)
                redirect = em.allowed_redirect(query.get("redirect_to") or body.get("redirect_to"))
                entry = em.add_verification(user["id"], email, kind, redirect)
                if path == "/invite":
                    return self.send_json(200, user)
                with em.lock:
                    em.outbox.remove(entry)  # generate_link does not send email
                return self.send_json(200, {**user, "action_link": entry["action_link"], "email_otp": "000000",
                                            "hashed_token": entry["hashed_token"], "verification_type": kind,
                                            "redirect_to": redirect})
        return self.auth_error(404, "not_found", f"Unsupported admin endpoint {method} {path}")

    def verify(self, query: dict):
        em = self.emulator
        token = query.get("token", "")
        with em.lock:
            rec = em.verify_tokens.get(token)
            ok = rec is not None and not rec["used"] and rec["expires"] > time.time() and rec["type"] == query.get("type")
            if ok:
                rec["used"] = True
        redirect = em.allowed_redirect(query.get("redirect_to") or (rec or {}).get("redirect_to"))
        if not ok:
            frag = urlencode({"error": "access_denied", "error_code": "otp_expired",
                              "error_description": "Email link is invalid or has expired"})
            self.send_response(303)
            self.send_header("Location", f"{redirect}#{frag}")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        with em.connect() as conn:
            conn.execute("update auth.users set email_confirmed_at = coalesce(email_confirmed_at, now()) where id = %s",
                         (rec["user_id"],))
            conn.commit()
            session = em.issue_session(em.user_by_id(conn, rec["user_id"]))
        frag = urlencode({"access_token": session["access_token"], "expires_at": session["expires_at"],
                          "expires_in": session["expires_in"], "refresh_token": session["refresh_token"],
                          "token_type": "bearer", "type": rec["type"]})
        self.send_response(303)
        self.send_header("Location", f"{redirect}#{frag}")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # -- test-only endpoints -------------------------------------------------
    def dev(self, method: str, path: str, query: dict):
        em = self.emulator
        if not em.dev_endpoints:
            return self.send_json(404, {"message": "not found"})
        if path == "/__dev/faults" and method == "POST":
            body = self.read_json() or {}
            with em.lock:
                em.faults.append({"mode": body.get("mode", "network"), "count": int(body.get("count", 1)),
                                  "match": body.get("match"), "delay_ms": int(body.get("delay_ms", 1000))})
            return self.send_json(200, {"ok": True})
        if path == "/__dev/faults" and method == "DELETE":
            with em.lock:
                em.faults.clear()
            return self.send_json(200, {"ok": True})
        if path == "/__dev/outbox":
            with em.lock:
                return self.send_json(200, list(em.outbox))
        if path == "/__dev/rpc_log":
            return self.send_json(200, list(em.rpc_log))
        if path == "/__dev/revoke_sessions" and method == "POST":
            body = self.read_json() or {}
            with em.connect() as conn:
                row = em.user_by_email(conn, str(body.get("email") or ""))
            if row:
                em.revoke_user_sessions(str(row[0]))
            return self.send_json(200, {"ok": bool(row)})
        return self.send_json(404, {"message": "not found"})


class SiteHandler(_Base):
    site_root: Path
    demo_config_js: str

    def do_GET(self):
        self.serve(head=False)

    def do_HEAD(self):
        self.serve(head=True)

    def serve(self, head: bool):
        path = urlsplit(self.path).path
        if path == "/annotation/annotation-config.js":
            data = self.demo_config_js.encode()
            ctype = "text/javascript; charset=utf-8"
        else:
            rel = path.lstrip("/") or "index.html"
            target = (self.site_root / rel).resolve()
            if target.is_dir():
                target = target / "index.html"
            if self.site_root not in target.parents and target != self.site_root or not target.is_file():
                self.send_response(404)
                self.send_header("Content-Length", "0")
                return self.end_headers()
            data = target.read_bytes()
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head:
            self.wfile.write(data)


def demo_config_js(api_base: str, study_id: str, key: str = DEMO_PUBLISHABLE_KEY,
                   environment: str = "local-demo") -> str:
    cfg = {
        "supabaseUrl": api_base,
        "supabasePublishableKey": key,
        "studyId": study_id,
        "environment": environment,
        "contactEmail": "study-team@example.org",
        "redirectUrl": "",
    }
    return ("// LOCAL configuration served by devtools/fake_supabase.py - never deploy.\n"
            f"window.ATLAS_ANNOTATION_CONFIG = Object.freeze({json.dumps(cfg, indent=2)});\n")


class Servers:
    """Run the API and site servers in background threads."""

    def __init__(self, db_url: str, *, api_port: int = 54341, site_port: int = 4321, site_root: Path | None = None,
                 study_id: str = "atlas-demo", jwt_expiry: int = 3600, dev_endpoints: bool = False,
                 host: str = "127.0.0.1"):
        api_base = f"http://{host}:{api_port}"
        site_origin = f"http://{host}:{site_port}"
        self.emulator = Emulator(db_url, api_base, [site_origin, f"http://localhost:{site_port}"],
                                 jwt_expiry=jwt_expiry, dev_endpoints=dev_endpoints,
                                 redirect_allow=[f"{site_origin}/annotation.html", f"http://localhost:{site_port}/annotation.html"])
        api_cls = type("Api", (ApiHandler,), {"emulator": self.emulator})
        site_cls = type("Site", (SiteHandler,), {
            "emulator": self.emulator,
            "site_root": (site_root or REPO_ROOT / "docs").resolve(),
            "demo_config_js": demo_config_js(api_base, study_id),
        })
        self.api = ThreadingHTTPServer((host, api_port), api_cls)
        self.site = ThreadingHTTPServer((host, site_port), site_cls)
        self.api.daemon_threads = self.site.daemon_threads = True
        self.api_base, self.site_origin = api_base, site_origin
        self.threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (self.api, self.site)]

    def start(self) -> "Servers":
        for t in self.threads:
            t.start()
        return self

    def stop(self) -> None:
        for s in (self.api, self.site):
            s.shutdown()
            s.server_close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db-url", default=os.environ.get("ATLAS_ANNOTATION_DB_URL",
                                                       "postgresql://postgres@127.0.0.1:54342/postgres?sslmode=disable"))
    ap.add_argument("--api-port", type=int, default=54341)
    ap.add_argument("--site-port", type=int, default=4321)
    ap.add_argument("--site-root", default=str(REPO_ROOT / "docs"))
    ap.add_argument("--study-id", default="atlas-demo")
    ap.add_argument("--jwt-expiry", type=int, default=3600)
    ap.add_argument("--dev-endpoints", action="store_true", help="enable /__dev fault injection (tests)")
    ap.add_argument("--site-only", action="store_true",
                    help="serve only the site, configured for a real LOCAL Supabase (`supabase start`)")
    ap.add_argument("--supabase-url", default="http://127.0.0.1:54321", help="with --site-only")
    ap.add_argument("--publishable-key", help="with --site-only: key printed by `supabase status`")
    args = ap.parse_args()
    if args.site_only:
        if urlsplit(args.supabase_url).hostname not in ("127.0.0.1", "localhost") or not args.publishable_key:
            sys.exit("--site-only needs a local --supabase-url and --publishable-key")
        site_cls = type("Site", (SiteHandler,), {
            "emulator": Emulator("", args.supabase_url, []),
            "site_root": Path(args.site_root).resolve(),
            "demo_config_js": demo_config_js(args.supabase_url, args.study_id, args.publishable_key, "local-supabase"),
        })
        httpd = ThreadingHTTPServer(("127.0.0.1", args.site_port), site_cls)
        print(f"[site] LOCAL SUPABASE mode: http://127.0.0.1:{args.site_port}/annotation.html -> {args.supabase_url}")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        return
    if urlsplit(args.db_url).hostname not in ("127.0.0.1", "localhost"):
        sys.exit("The emulator only runs against a local database.")
    servers = Servers(args.db_url, api_port=args.api_port, site_port=args.site_port, site_root=Path(args.site_root),
                      study_id=args.study_id, jwt_expiry=args.jwt_expiry, dev_endpoints=args.dev_endpoints).start()
    print(f"[emulator] FICTIONAL LOCAL DEMO. API {servers.api_base}  site {servers.site_origin}/annotation.html")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        servers.stop()


if __name__ == "__main__":
    main()
