"""Shared helpers for the command-line scripts."""

from __future__ import annotations

import sys
from contextlib import contextmanager

from .assignments import InfeasibleAllocation
from .config import ConfigError
from .validation import ValidationError


@contextmanager
def friendly_errors():
    """Turn expected input problems into a clear message and exit code 2."""
    try:
        yield
    except (ConfigError, ValidationError, InfeasibleAllocation, FileExistsError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)
    except Exception as exc:  # noqa: BLE001 - database/upload errors
        name = type(exc).__name__
        if name in {"UploadError", "AuthAdminError"} or exc.__class__.__module__.startswith("psycopg"):
            diag = getattr(exc, "diag", None)
            detail = f"\n{diag.message_detail}" if diag is not None and diag.message_detail else ""
            print(f"ERROR ({name}): {exc}{detail}", file=sys.stderr)
            sys.exit(2)
        raise
