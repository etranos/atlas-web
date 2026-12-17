#!/usr/bin/env python3
"""Add forced-inclusion candidate sets to a sample (or frame) CSV.

Requires PRECOMPUTED embeddings from the Atlas pipeline; this script does not
embed text and does not choose a model. The embedding model and taxonomy
version are taken from the study TOML (they must be declared there) and are
recorded in the provenance file together with k, the retrieval rule and input
hashes.

Inputs:
  --taxonomy            CSV with label_id,label (the frozen taxonomy snapshot)
  --label-embeddings    .npz with arrays ids (label_id) and vectors
  --summary-embeddings  .npz with arrays ids (item_id) and vectors
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path

from atlas_annotation.candidates import build_candidate_sets, load_embeddings
from atlas_annotation.cli import friendly_errors
from atlas_annotation.config import load_config
from atlas_annotation.fileio import read_csv, sha256_file, warn_if_synced, write_csv, write_json
from atlas_annotation.validation import SAMPLE_COLUMNS, ValidationError, parse_observations


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True)
    ap.add_argument("--input", required=True, help="sample or frame CSV without candidates")
    ap.add_argument("--taxonomy", required=True)
    ap.add_argument("--label-embeddings", required=True)
    ap.add_argument("--summary-embeddings", required=True)
    ap.add_argument("--output", required=True, help="CSV with the candidates column filled")
    ap.add_argument("--provenance-out", required=True, help="JSON provenance record")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--allow-wording-change", action="store_true")
    args = ap.parse_args(argv)

    with friendly_errors():
        cfg = load_config(args.config, allow_wording_change=args.allow_wording_change)
        header, rows = read_csv(args.input)
        has_weights = all(c in header for c in ("inclusion_probability", "sampling_weight"))
        obs = parse_observations(header, rows, allowed_years=cfg.allowed_years, k=None,
                                 require_candidates=False, require_weights=has_weights)
        if any(o.candidates for o in obs):
            raise ValidationError(["input already has candidates; refusing to overwrite them"])
        th, trows = read_csv(args.taxonomy)
        if not {"label_id", "label"} <= set(th):
            raise ValidationError(["taxonomy CSV needs columns label_id,label"])
        taxonomy: dict[str, str] = {}
        for r in trows:
            lid, text = r["label_id"].strip(), r["label"].strip()
            if lid in taxonomy:
                raise ValidationError([f"taxonomy: duplicate label_id {lid!r}"])
            taxonomy[lid] = text
        label_ids, label_vecs = load_embeddings(args.label_embeddings)
        summary_ids, summary_vecs = load_embeddings(args.summary_embeddings)
        out_obs = build_candidate_sets(obs, taxonomy, label_ids, label_vecs, summary_ids, summary_vecs, cfg.k)

        provenance = {
            "rule": cfg.retrieval_rule,
            "k": cfg.k,
            "similarity": "cosine",
            "tie_break": "label_id ascending",
            "embedding_model": cfg.embedding_model,
            "taxonomy_version": cfg.taxonomy_version,
            "taxonomy_labels": len(taxonomy),
            "inputs": {Path(p).name: sha256_file(p) for p in
                       (args.input, args.taxonomy, args.label_embeddings, args.summary_embeddings)},
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        out = Path(args.output)
        warn_if_synced(out.parent)
        extra = sorted({k for o in out_obs for k in o.extra})
        write_csv(out, SAMPLE_COLUMNS + [c for c in extra if c not in SAMPLE_COLUMNS],
                  (o.to_row() for o in out_obs), force=args.force)
        write_json(args.provenance_out, provenance, force=args.force)
        print(f"Built {cfg.k} candidates for {len(out_obs)} observations "
              f"(model: {cfg.embedding_model}; taxonomy: {cfg.taxonomy_version}) -> {out}")


if __name__ == "__main__":
    main()
