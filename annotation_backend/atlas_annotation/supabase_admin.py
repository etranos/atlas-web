"""Minimal Supabase Auth admin client (standard library only).

Uses the project's SECRET key (sb_secret_... or the legacy service_role key),
read from SUPABASE_SECRET_KEY. Run only on a trusted admin machine; the key
must never appear in the website, in Git, or in logs.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .fileio import load_env_file

USER_AGENT = "atlas-annotation-admin/1.0"


class AuthAdminError(RuntimeError):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"Supabase Auth admin API returned HTTP {status}: {body[:300]}")


class SupabaseAdmin:
    def __init__(self, url: str, secret_key: str, timeout: float = 30.0):
        if secret_key.startswith("sb_publishable_"):
            raise ValueError("SUPABASE_SECRET_KEY holds a publishable key; admin calls need the secret key")
        self.base = url.rstrip("/") + "/auth/v1"
        self.key = secret_key
        self.timeout = timeout

    @classmethod
    def from_env(cls) -> "SupabaseAdmin":
        load_env_file()
        url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SECRET_KEY")
        if not url or not key:
            sys.exit("Set SUPABASE_URL and SUPABASE_SECRET_KEY (see annotation_backend/.env.example).")
        return cls(url, key)

    def _request(self, method: str, path: str, body: dict | None = None,
                 query: dict[str, str] | None = None) -> Any:
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, method=method)
        # Same headers supabase-js sends for an admin client.
        req.add_header("apikey", self.key)
        req.add_header("Authorization", f"Bearer {self.key}")
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", USER_AGENT)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode() or "null"
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            raise AuthAdminError(exc.code, exc.read().decode(errors="replace")) from None

    def find_user_by_email(self, email: str) -> dict | None:
        email = email.strip().lower()
        page = 1
        while True:
            data = self._request("GET", "/admin/users", query={"page": str(page), "per_page": "1000"})
            users = data.get("users", []) if isinstance(data, dict) else []
            for u in users:
                if (u.get("email") or "").lower() == email:
                    return u
            if len(users) < 1000:
                return None
            page += 1

    def create_user(self, email: str, password: str | None = None, email_confirm: bool = True) -> dict:
        body: dict[str, Any] = {"email": email, "email_confirm": email_confirm}
        if password:
            body["password"] = password
        return self._request("POST", "/admin/users", body)

    def invite(self, email: str, redirect_to: str) -> dict:
        return self._request("POST", "/invite", {"email": email}, query={"redirect_to": redirect_to})

    def generate_link(self, link_type: str, email: str, redirect_to: str) -> dict:
        return self._request("POST", "/admin/generate_link",
                             {"type": link_type, "email": email, "redirect_to": redirect_to},
                             query={"redirect_to": redirect_to})
