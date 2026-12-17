#!/usr/bin/env python3
"""Assign every sampled observation to `raters_per_item` distinct annotators.

Workloads are balanced, queue orders and candidate display orders are shuffled
independently per annotator / per assignment, and everything is reproducible
from the seed in the study TOML. Infeasible designs are reported as errors;
the overlap is never silently reduced. Writes assignments.csv (pseudonyms
only, no emails) and assignment_report.json.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from atlas_annotation.assignments import ASSIGNMENT_COLUMNS, plan_assignments
from atlas_annotation.cli import friendly_errors
from atlas_annotation.config import load_config
from atlas_annotation.fileio import read_csv, sha256_file, warn_if_synced, write_csv, write_json
from atlas_annotation.validation import parse_observations


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True)
    ap.add_argument("--sample", required=True, help="sample CSV with candidates")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--allow-wording-change", action="store_true")
    args = ap.parse_args(argv)

    with friendly_errors():
        cfg = load_config(args.config, allow_wording_change=args.allow_wording_change)
        header, rows = read_csv(args.sample)
        obs = parse_observations(header, rows, allowed_years=cfg.allowed_years, k=cfg.k)
        cand_ids = {o.item_id: [c.label_id for c in o.candidates] for o in obs}
        rows_out, report = plan_assignments(
            study_id=cfg.study_id, candidate_ids=cand_ids, annotators=list(cfg.annotators),
            raters_per_item=cfg.raters_per_item, seed=cfg.assignment_seed,
            max_items_per_annotator=cfg.max_items_per_annotator)
        report["study_id"] = cfg.study_id
        report["sample_file"] = {"name": Path(args.sample).name, "sha256": sha256_file(args.sample)}

        print(f"{report['items']} items x {cfg.raters_per_item} raters = {report['total_assignments']} assignments")
        for a, n in report["load_per_annotator"].items():
            print(f"  {a:<12} {n} items")
        print(f"  rater pairs: {report['rater_pair_counts']}")
        for w in report["warnings"]:
            print(f"WARNING: {w}")
        if args.dry_run:
            print("Dry run: nothing written.")
            return
        out = Path(args.out_dir)
        warn_if_synced(out)
        write_csv(out / "assignments.csv", ASSIGNMENT_COLUMNS, rows_out, force=args.force)
        write_json(out / "assignment_report.json", report, force=args.force)
        print(f"Wrote {out / 'assignments.csv'} and {out / 'assignment_report.json'}")


if __name__ == "__main__":
    main()
