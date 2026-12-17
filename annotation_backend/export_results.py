#!/usr/bin/env python3
"""Admin-only export of annotation results.

Writes to a new private directory (default: <private data dir>/exports/<study>-<UTC time>/):
  assignments.csv  one row per assignment, including incomplete ones;
                   pseudonymous annotator IDs only (no emails or names)
  candidates.csv   frozen candidate sets with private retrieval rank/similarity
  summary.json     completion/missingness counts, descriptive rates by year
                   with explicit denominators, agreement statistics
  items.csv        ONLY with --with-item-text: URL, Common Crawl address, summary
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from atlas_annotation.cli import friendly_errors
from atlas_annotation.db import connect, describe, db_url
from atlas_annotation.export import (CANDIDATE_COLUMNS, EXPORT_COLUMNS, ITEM_COLUMNS, fetch_candidates,
                                     fetch_export, fetch_items, summarise)
from atlas_annotation.fileio import private_data_dir, warn_if_synced, write_csv, write_json


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--study-id", required=True)
    ap.add_argument("--out-dir")
    ap.add_argument("--with-item-text", action="store_true", help="also export URL, CC address and summary")
    args = ap.parse_args(argv)

    with friendly_errors():
        url = db_url()
        with connect(url) as conn:
            exists = conn.execute("select status from annotation.studies where study_id = %s",
                                  (args.study_id,)).fetchone()
            if not exists:
                raise ValueError(f"study {args.study_id} not found on {describe(url)}")
            rows = fetch_export(conn, args.study_id)
            cands = fetch_candidates(conn, args.study_id)
            items = fetch_items(conn, args.study_id) if args.with_item_text else None
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out = Path(args.out_dir or private_data_dir() / "exports" / f"{args.study_id}-{stamp}")
        warn_if_synced(out)
        write_csv(out / "assignments.csv", EXPORT_COLUMNS, rows)
        write_csv(out / "candidates.csv", CANDIDATE_COLUMNS, cands)
        if items is not None:
            write_csv(out / "items.csv", ITEM_COLUMNS, items)
        summary = summarise(rows, args.study_id)
        summary["study_status"] = exists[0]
        write_json(out / "summary.json", summary)
        c = summary["completion"]
        print(f"Exported {c['assignments']} assignments ({c['complete']} complete, {c['q1_only']} Q1 only, "
              f"{c['not_started']} not started) to {out}")
        print(json.dumps(summary["descriptive_rates_by_year"], indent=2))


if __name__ == "__main__":
    main()
