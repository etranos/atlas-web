#!/usr/bin/env python3
"""Convert a hand-drawn Atlas node sample into the annotation sample contract.

Input CSV (private), one row per URL-year, as exported from the Atlas pipeline:
parent_url, summary, year, cc_url and pairs node_N / combined_label_N. The
numbering may have gaps (for example node_0, node_2, ..., node_5).

Mapping (confirmed by the study team on 2026-12-16):
  item_id          <prefix>-NNN in source row order
  url              parent_url
  summary          summary
  year             year
  cc_address       cc_url
  atlas_label_id   node_0            (Q1 label; change with --atlas-slot)
  atlas_label      combined_label_0
  candidates       every non-empty node_N / combined_label_N pair, Atlas
                   label included; rank = position in column order. The
                   display order is reshuffled per assignment later by
                   make_assignments.py, so column order never reaches the page.
  stratum          one constant value (--stratum), since the source has none

Hand-drawn samples are not probability samples. With --placeholder-weights
every inclusion probability and weight is 1, and the provenance says so: use
it for pilots only, never for estimates.

    python annotation_backend/import_node_sample.py \
      --input "$ATLAS_ANNOTATION_DATA_DIR/sample_to_annotate_demo.csv" \
      --output "$ATLAS_ANNOTATION_DATA_DIR/pilot-1/sample_with_candidates.csv" \
      --provenance-out "$ATLAS_ANNOTATION_DATA_DIR/pilot-1/conversion_provenance.json" \
      --item-prefix p1 --placeholder-weights
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from atlas_annotation import __version__
from atlas_annotation.cli import friendly_errors
from atlas_annotation.fileio import read_csv, sha256_file, warn_if_synced, write_csv, write_json
from atlas_annotation.validation import CORE_COLUMNS, ValidationError, parse_observations

SOURCE_COLUMNS = ["parent_url", "summary", "year", "cc_url"]
PROVENANCE_COLUMNS = ["source_row", "source_node_columns"]


def node_slots(header: list[str]) -> list[int]:
    slots = sorted(int(m.group(1)) for c in header if (m := re.fullmatch(r"node_(\d+)", c)))
    problems = [f"node_{n} has no combined_label_{n} column" for n in slots if f"combined_label_{n}" not in header]
    problems += [f"{c} has no matching node column" for c in header
                 if (m := re.fullmatch(r"combined_label_(\d+)", c)) and int(m.group(1)) not in slots]
    if not slots:
        problems.append("no node_N columns found")
    if problems:
        raise ValidationError(problems)
    return slots


def convert(header: list[str], rows: list[dict[str, str]], *, item_prefix: str, atlas_slot: int = 0,
            stratum: str = "pilot", placeholder_weights: bool = False) -> tuple[list[str], list[dict[str, str]]]:
    """Return (header, rows) in the sample contract. Raises ValidationError on bad input."""
    missing = [c for c in SOURCE_COLUMNS if c not in header]
    if missing:
        raise ValidationError([f"missing source column(s): {', '.join(missing)}"])
    slots = node_slots(header)
    if atlas_slot not in slots:
        raise ValidationError([f"--atlas-slot {atlas_slot}: there is no node_{atlas_slot} column (found {slots})"])
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", item_prefix):
        raise ValidationError([f"item prefix {item_prefix!r} must match ^[a-z0-9][a-z0-9_-]{{0,31}}$"])

    out_header = CORE_COLUMNS[:7] + ["candidates", "stratum"]
    if placeholder_weights:
        out_header += ["inclusion_probability", "sampling_weight"]
    out_header += PROVENANCE_COLUMNS

    problems: list[str] = []
    out_rows = []
    for i, r in enumerate(rows, start=1):
        line = i + 1  # header is line 1
        used = [n for n in slots if r[f"node_{n}"].strip() or r[f"combined_label_{n}"].strip()]
        for n in used:
            if not (r[f"node_{n}"].strip() and r[f"combined_label_{n}"].strip()):
                problems.append(f"line {line}: node_{n} and combined_label_{n} must both be filled or both empty")
        if atlas_slot not in used:
            problems.append(f"line {line}: node_{atlas_slot} (the Atlas label) is empty")
        cands = [{"label_id": r[f"node_{n}"].strip(), "label": r[f"combined_label_{n}"].strip(), "rank": pos}
                 for pos, n in enumerate(used, start=1)]
        row = {
            "item_id": f"{item_prefix}-{i:03d}",
            "year": r["year"].strip(),
            "url": r["parent_url"].strip(),
            "summary": r["summary"].strip(),
            "cc_address": r["cc_url"].strip(),
            "atlas_label_id": r[f"node_{atlas_slot}"].strip(),
            "atlas_label": r[f"combined_label_{atlas_slot}"].strip(),
            "candidates": json.dumps(cands, ensure_ascii=False),
            "stratum": stratum,
            "source_row": str(line),
            "source_node_columns": ",".join(f"node_{n}" for n in used),
        }
        if placeholder_weights:
            row["inclusion_probability"] = "1"
            row["sampling_weight"] = "1"
        out_rows.append(row)
    if problems:
        raise ValidationError(problems)

    # Same checks as the rest of the pipeline (Atlas label once among the
    # candidates, consistent label IDs and texts, ...). k and the allowed years
    # are checked against the study TOML later, by make_assignments.py.
    years = tuple(sorted({int(r["year"]) for r in out_rows if r["year"].isdigit()}))
    parse_observations(out_header, out_rows, allowed_years=years, require_weights=placeholder_weights)
    return out_header, out_rows


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True, help="Atlas node sample CSV (private)")
    ap.add_argument("--output", required=True, help="sample CSV in the annotation contract")
    ap.add_argument("--provenance-out", required=True, help="JSON record of the conversion")
    ap.add_argument("--item-prefix", required=True, help="item IDs become <prefix>-001, <prefix>-002, ...")
    ap.add_argument("--atlas-slot", type=int, default=0, help="node_N column holding the Atlas label (default 0)")
    ap.add_argument("--stratum", default="pilot", help="stratum value for every row (default: pilot)")
    ap.add_argument("--placeholder-weights", action="store_true",
                    help="set inclusion probability and weight to 1 (pilots only: NOT a probability sample)")
    ap.add_argument("--dry-run", action="store_true", help="convert and validate, write nothing")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)

    with friendly_errors():
        warn_if_synced(args.output)
        header, rows = read_csv(args.input)
        out_header, out_rows = convert(header, rows, item_prefix=args.item_prefix, atlas_slot=args.atlas_slot,
                                       stratum=args.stratum, placeholder_weights=args.placeholder_weights)
        if args.dry_run:
            print(f"Dry run: {len(out_rows)} items converted and validated; nothing written.")
            return
        write_csv(args.output, out_header, out_rows, force=args.force)
        slots = node_slots(header)
        write_json(args.provenance_out, {
            "tool": "import_node_sample.py",
            "tool_version": __version__,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source_file": Path(args.input).name,
            "source_sha256": sha256_file(args.input),
            "output_sha256": sha256_file(args.output),
            "rows": len(out_rows),
            "mapping": {
                "item_id": f"{args.item_prefix}-NNN in source row order",
                "url": "parent_url", "summary": "summary", "year": "year", "cc_address": "cc_url",
                "atlas_label": f"node_{args.atlas_slot} / combined_label_{args.atlas_slot}",
                "candidates": f"non-empty node_N / combined_label_N pairs among N = {slots}; rank = position "
                              "in that order; display order reshuffled per assignment by make_assignments.py",
                "stratum": f"constant {args.stratum!r} (no stratum in the source)",
                "weights": ("placeholder: inclusion_probability = sampling_weight = 1; hand-drawn sample, "
                            "NOT a probability sample - do not use for estimates")
                           if args.placeholder_weights else "none",
            },
        }, force=args.force)
    print(f"Wrote {len(out_rows)} items to {args.output} and provenance to {args.provenance_out}")


if __name__ == "__main__":
    main()
