"""File helpers: strict CSV I/O, hashing, private data directory, .env loading."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Iterable

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
SYNCED_MARKERS = ("Dropbox", "OneDrive", "CloudStorage", "Google Drive", "iCloud")


def read_csv(path: str | Path) -> tuple[list[str], list[dict[str, str]]]:
    """Read a UTF-8 CSV (BOM tolerated). Rejects ragged rows and empty headers."""
    path = Path(path)
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, strict=True)
        header = list(reader.fieldnames or [])
        if not header or any(not h or not h.strip() for h in header):
            raise ValueError(f"{path}: missing or empty column names in header")
        if len(set(header)) != len(header):
            raise ValueError(f"{path}: duplicate column names in header")
        rows = []
        for line_no, row in enumerate(reader, start=2):
            if None in row or any(v is None for v in row.values()):
                raise ValueError(f"{path}:{line_no}: wrong number of fields")
            rows.append(row)
    return header, rows


def write_csv(path: str | Path, header: list[str], rows: Iterable[dict[str, Any]], *, force: bool = False) -> Path:
    path = Path(path)
    if path.exists() and not force:
        raise FileExistsError(f"{path} exists; refusing to overwrite (use --force)")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=header, extrasaction="raise", lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    tmp.replace(path)
    return path


def write_json(path: str | Path, data: Any, *, force: bool = False) -> Path:
    path = Path(path)
    if path.exists() and not force:
        raise FileExistsError(f"{path} exists; refusing to overwrite (use --force)")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=False) + "\n", encoding="utf-8")
    return path


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def private_data_dir(create: bool = True) -> Path:
    """Gitignored directory for private study inputs/outputs.

    Defaults to <repo>/private_data. Override with ATLAS_ANNOTATION_DATA_DIR,
    which should point to an institutionally approved location for real data.
    """
    path = Path(os.environ.get("ATLAS_ANNOTATION_DATA_DIR") or (REPO_ROOT / "private_data")).expanduser()
    if create:
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return path


def warn_if_synced(path: str | Path) -> None:
    """Warn when private data would land in a cloud-synchronised folder."""
    resolved = str(Path(path).resolve())
    if any(marker in resolved for marker in SYNCED_MARKERS):
        print(
            f"WARNING: {resolved} is inside a cloud-synchronised folder. Fictional demo data "
            "is fine there, but store real study data only in an approved location "
            "(set ATLAS_ANNOTATION_DATA_DIR).",
            file=sys.stderr,
        )


def load_env_file(path: str | Path | None = None) -> None:
    """Minimal KEY=VALUE loader (no dependency). Existing variables win."""
    path = Path(path or os.environ.get("ATLAS_ANNOTATION_ENV_FILE") or (BACKEND_DIR / ".env"))
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key, value)
