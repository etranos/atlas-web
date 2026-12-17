#!/usr/bin/env python3
"""Create/invite annotator accounts and register their pseudonyms.

Roster CSV (PRIVATE, keep in the private data directory): pseudonym,email
Public sign-up stays disabled; accounts are created only here.

Modes
  invite         Supabase emails an invitation link (needs working SMTP; the
                 built-in Supabase mailer is rate-limited and for testing only).
  generate-link  Creates one-time invitation links without sending email and
                 writes them to a private 0600 CSV for out-of-band delivery.
  link-existing  Only registers pseudonyms for accounts that already exist.
  local-password LOCAL DEVELOPMENT ONLY (localhost Supabase or the emulator):
                 creates confirmed users with the given fictional password.

Annotators open the link, set a password on the annotation page and then
sign in with email + password. The emails stay in Supabase Auth; only
pseudonym <-> user UUID is stored in annotation.annotators.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from atlas_annotation.cli import friendly_errors
from atlas_annotation.config import PSEUDONYM_RE
from atlas_annotation.db import confirm_remote, connect, db_url
from atlas_annotation.fileio import load_env_file, private_data_dir, read_csv
from atlas_annotation.supabase_admin import SupabaseAdmin
from atlas_annotation.validation import ValidationError

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def mask(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


def check_redirect(url: str, supabase_url: str, *, allow_local: bool = False) -> None:
    parts = urlsplit(url)
    local = parts.hostname in {"localhost", "127.0.0.1"}
    if parts.scheme != "https" and not local:
        raise ValidationError([f"redirect URL must use https (got {url!r})"])
    if local and not is_local_url(supabase_url) and not allow_local:
        raise ValidationError(["a localhost redirect URL must not be used with a hosted Supabase project "
                               "(use --allow-local-redirect only for a smoke-test account of your own)"])


def is_local_url(url: str) -> bool:
    return urlsplit(url).hostname in {"localhost", "127.0.0.1"}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--roster", required=True, help="private CSV with pseudonym,email")
    ap.add_argument("--mode", required=True, choices=["invite", "generate-link", "link-existing", "local-password"])
    ap.add_argument("--redirect-to", help="annotation page URL (default: ANNOTATION_REDIRECT_URL)")
    ap.add_argument("--links-out", help="generate-link mode: private CSV for the links")
    ap.add_argument("--allow-local-redirect", action="store_true",
                    help="TESTING ONLY: allow a localhost redirect with a hosted project, to try the hosted "
                         "project from a local copy of the page with your own test account. Never use it "
                         "for real annotators (their links would point at your computer).")
    ap.add_argument("--password-env", default="ATLAS_DEMO_PASSWORD",
                    help="local-password mode: environment variable holding the fictional password")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args(argv)

    with friendly_errors():
        load_env_file()
        _, rows = read_csv(args.roster)
        roster = []
        problems = []
        for i, r in enumerate(rows, start=2):
            p, e = (r.get("pseudonym") or "").strip(), (r.get("email") or "").strip().lower()
            if not PSEUDONYM_RE.match(p):
                problems.append(f"row {i}: invalid pseudonym {p!r}")
            if not EMAIL_RE.match(e):
                problems.append(f"row {i}: invalid email")
            roster.append((p, e))
        if len({p for p, _ in roster}) != len(roster) or len({e for _, e in roster}) != len(roster):
            problems.append("duplicate pseudonyms or emails in roster")
        if problems:
            raise ValidationError(problems)

        admin = SupabaseAdmin.from_env()
        supabase_url = os.environ["SUPABASE_URL"]
        redirect = args.redirect_to or os.environ.get("ANNOTATION_REDIRECT_URL", "")
        if args.mode in ("invite", "generate-link"):
            if not redirect:
                raise ValidationError(["set --redirect-to or ANNOTATION_REDIRECT_URL"])
            check_redirect(redirect, supabase_url, allow_local=args.allow_local_redirect)
        password = None
        if args.mode == "local-password":
            if not is_local_url(supabase_url):
                raise ValidationError(["local-password mode is only allowed against a local Supabase/emulator"])
            password = os.environ.get(args.password_env)
            if not password or len(password) < 8:
                raise ValidationError([f"set {args.password_env} to a fictional password (>= 8 characters)"])

        url = db_url()
        if not args.dry_run:
            confirm_remote(url, f"Provisioning {len(roster)} annotator(s) ({args.mode})", args.yes)
        links: list[dict[str, str]] = []
        # Phase 1: read the registry (short transaction; no DB transaction is
        # held open while calling the Auth API).
        with connect(url) as conn:
            registry = {p: str(u) for p, u in conn.execute("select pseudonym, user_id from annotation.annotators")}
        by_user = {u: p for p, u in registry.items()}
        to_register: list[tuple[str, str]] = []
        # Phase 2: create/invite accounts through the Auth admin API.
        for pseudonym, email in roster:
            user = admin.find_user_by_email(email)
            action = "existing account"
            if args.dry_run:
                print(f"  {pseudonym:<10} {mask(email):<28} "
                      f"{'exists' if user else 'would be created'} ({args.mode})")
                continue
            if user is None and args.mode == "link-existing":
                print(f"  {pseudonym:<10} {mask(email):<28} NO ACCOUNT (skipped)")
                continue
            if args.mode == "generate-link":
                # New accounts get an invite link (which creates the user);
                # existing ones a password-recovery link. Both let the
                # annotator set a password on the annotation page.
                kind = "invite" if user is None else "recovery"
                link = admin.generate_link(kind, email, redirect)
                links.append({"pseudonym": pseudonym, "email": email, "link_type": kind,
                              "action_link": link.get("action_link") or link.get("properties", {}).get("action_link", "")})
                user = user or link
                action = f"{kind} link generated"
            elif user is None and args.mode == "invite":
                user = admin.invite(email, redirect)
                action = "invited by email"
            elif user is None:
                user = admin.create_user(email, password=password, email_confirm=True)
                action = "account created with local demo password"
            user = user.get("user", user)
            uid = user["id"]
            if pseudonym in registry and registry[pseudonym] != uid:
                raise ValidationError([f"pseudonym {pseudonym} is already linked to a different account"])
            if uid in by_user and by_user[uid] != pseudonym:
                raise ValidationError([f"{mask(email)} is already registered as {by_user[uid]}"])
            if pseudonym not in registry:
                to_register.append((uid, pseudonym))
                registry[pseudonym] = uid
                by_user[uid] = pseudonym
            print(f"  {pseudonym:<10} {mask(email):<28} {action}")
        if args.dry_run:
            print("Dry run: nothing changed.")
            return
        # Phase 3: register pseudonym <-> account in one transaction.
        with connect(url) as conn:
            for uid, pseudonym in to_register:
                conn.execute("insert into annotation.annotators (user_id, pseudonym) values (%s, %s)",
                             (uid, pseudonym))
            conn.commit()
        print(f"Registered {len(to_register)} new pseudonym(s); {len(roster) - len(to_register)} already registered.")

        if links:
            out = Path(args.links_out or private_data_dir() /
                       f"invite_links_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.csv")
            fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=["pseudonym", "email", "link_type", "action_link"])
                w.writeheader()
                w.writerows(links)
            print(f"One-time links written to {out} (mode 0600). Send each privately, then delete the file.",
                  file=sys.stderr)


if __name__ == "__main__":
    main()
