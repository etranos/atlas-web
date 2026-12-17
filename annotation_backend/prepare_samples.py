#!/usr/bin/env python3
"""Draw the stratified sample (year x stratum) from a sampling frame CSV.

The frame has one row per candidate URL-year-Atlas-label observation with the
data-contract columns (candidates may already be present or added later with
build_candidates.py). Allocation, seed and allowed years come from the study
TOML file. Writes sample.csv and sampling_report.json (N_h, n_h, pi_h, seed).

Example (fictional demo):
  python annotation_backend/prepare_samples.py \
      --config annotation_backend/examples/study_demo.toml \
      --frame private_data/demo/frame_with_candidates.csv --out-dir private_data/demo
"""

from __future__ import annotations

import argparse
from pathlib import Path

from atlas_annotation.cli import friendly_errors
from atlas_annotation.config import load_config
from atlas_annotation.fileio import read_csv, sha256_file, warn_if_synced, write_csv, write_json
from atlas_annotation.sampling import stratified_sample
from atlas_annotation.validation import SAMPLE_COLUMNS, parse_observations


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="study TOML file")
    ap.add_argument("--frame", required=True, help="sampling frame CSV (private)")
    ap.add_argument("--out-dir", required=True, help="private output directory")
    ap.add_argument("--dry-run", action="store_true", help="validate and report, write nothing")
    ap.add_argument("--force", action="store_true", help="overwrite existing outputs")
    ap.add_argument("--allow-wording-change", action="store_true")
    args = ap.parse_args(argv)

    with friendly_errors():
        cfg = load_config(args.config, allow_wording_change=args.allow_wording_change)
        header, rows = read_csv(args.frame)
        has_cands = "candidates" in header and any((r.get("candidates") or "").strip() for r in rows)
        frame = parse_observations(header, rows, allowed_years=cfg.allowed_years,
                                   k=cfg.k if has_cands else None,
                                   require_candidates=has_cands, require_weights=False)
        sample, report = stratified_sample(
            frame, seed=cfg.sampling_seed, default_n=cfg.default_n_per_cell, n_per_cell=cfg.n_per_cell,
            on_insufficient=cfg.on_insufficient, allowed_years=cfg.allowed_years)
        report["study_id"] = cfg.study_id
        report["frame_file"] = {"name": Path(args.frame).name, "sha256": sha256_file(args.frame)}

        print(f"Frame: {len(frame)} observations in {len(report['cells'])} year x stratum cells")
        for c in report["cells"]:
            p = c["inclusion_probability"]
            print(f"  {c['year']} | {c['stratum']:<30} N_h={c['N_h']:>6}  n_h={c['n_h']:>4}  pi={p:.6f}")
        for w in report["warnings"]:
            print(f"WARNING: {w}")
        print(f"Sample: {len(sample)} observations; years {report['years_in_sample']}")
        if not has_cands:
            print("Note: no candidates yet; run build_candidates.py on the sample before assignment.")
        if args.dry_run:
            print("Dry run: nothing written.")
            return

        out = Path(args.out_dir)
        warn_if_synced(out)
        extra = sorted({k for o in sample for k in o.extra})
        header_out = SAMPLE_COLUMNS + [c for c in extra if c not in SAMPLE_COLUMNS]
        write_csv(out / "sample.csv", header_out, (o.to_row() for o in sample), force=args.force)
        write_json(out / "sampling_report.json", report, force=args.force)
        print(f"Wrote {out / 'sample.csv'} and {out / 'sampling_report.json'}")


if __name__ == "__main__":
    main()
