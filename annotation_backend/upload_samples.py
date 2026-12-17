#!/usr/bin/env python3
"""Upload a validated study (sample, candidates, assignments) and optionally freeze it.

Runs in one transaction against ATLAS_ANNOTATION_DB_URL. --dry-run performs
every insert and database validation, then rolls back. Frozen studies are
never modified (the database rejects it); a draft can be reloaded with
--replace-draft. Freezing locks observations, candidates, assignments and the
question wording for the protocol version.

DO NOT run against a hosted project with real Atlas data until the research
team and the university have approved hosted storage.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from atlas_annotation import SCHEMA_VERSION, __version__
from atlas_annotation.assignments import parse_assignment_rows
from atlas_annotation.cli import friendly_errors
from atlas_annotation.config import load_config
from atlas_annotation.db import confirm_remote, connect, db_url, describe
from atlas_annotation.fileio import read_csv, sha256_file
from atlas_annotation.upload import upload_study
from atlas_annotation.validation import ValidationError, parse_observations


def _load_json(path: str | None) -> dict | None:
    return json.loads(Path(path).read_text(encoding="utf-8")) if path else None


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True)
    ap.add_argument("--sample", required=True)
    ap.add_argument("--assignments", required=True)
    ap.add_argument("--sampling-report")
    ap.add_argument("--candidates-provenance")
    ap.add_argument("--assignment-report")
    ap.add_argument("--dry-run", action="store_true", help="validate in the database, then roll back")
    ap.add_argument("--replace-draft", action="store_true", help="delete and reload an existing DRAFT study")
    ap.add_argument("--freeze", action="store_true", help="freeze the study after loading")
    ap.add_argument("--yes", action="store_true", help="do not ask for confirmation on remote databases")
    ap.add_argument("--allow-wording-change", action="store_true")
    args = ap.parse_args(argv)

    with friendly_errors():
        cfg = load_config(args.config, allow_wording_change=args.allow_wording_change)
        header, rows = read_csv(args.sample)
        obs = parse_observations(header, rows, allowed_years=cfg.allowed_years, k=cfg.k)
        cand_ids = {o.item_id: [c.label_id for c in o.candidates] for o in obs}
        _, arows = read_csv(args.assignments)
        assignments = parse_assignment_rows(arows, cfg.study_id, cand_ids)
        unknown = sorted({a["annotator"] for a in assignments} - set(cfg.annotators))
        if unknown:
            raise ValidationError([f"assignments use annotators not listed in the config: {unknown}"])

        design = {
            "schema_version": SCHEMA_VERSION,
            "tool_version": __version__,
            "uploaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "config": cfg.public_summary(),
            "inputs": {Path(p).name: sha256_file(p) for p in
                       [args.config, args.sample, args.assignments,
                        *(x for x in (args.sampling_report, args.candidates_provenance, args.assignment_report) if x)]},
            "sampling_report": _load_json(args.sampling_report),
            "candidates_provenance": _load_json(args.candidates_provenance),
            "assignment_report": _load_json(args.assignment_report),
        }

        url = db_url()
        if not args.dry_run:
            confirm_remote(url, f"Uploading study {cfg.study_id}{' and FREEZING it' if args.freeze else ''}", args.yes)
        with connect(url) as conn:
            summary = upload_study(conn, cfg, obs, assignments, design,
                                   replace_draft=args.replace_draft, freeze=args.freeze and not args.dry_run)
            if args.dry_run:
                conn.rollback()
                print(f"Dry run against {describe(url)}: all checks passed; rolled back.")
            else:
                conn.commit()
                print(f"Uploaded to {describe(url)}.")
        for key, value in summary.items():
            print(f"  {key}: {value}")


if __name__ == "__main__":
    main()
