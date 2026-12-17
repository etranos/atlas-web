#!/usr/bin/env python3
"""FICTIONAL synthetic embeddings for the demo (not a language model).

Creates deterministic vectors so build_candidates.py can be demonstrated and
tested without real Atlas embeddings: each taxonomy label gets a vector made
of a sector component plus hashed word features; each summary is embedded
with the same hashed word features. Cosine similarity therefore reflects word
overlap and sector only. Never use this for the real study.

Writes <out>/labels_demo.npz and <out>/summaries_demo.npz (arrays ids, vectors).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import re
from pathlib import Path

import numpy as np

DIM = 64
STOP = {"and", "of", "the", "for", "with", "to", "a", "in", "at", "on", "its", "by", "from", "their", "across"}
SECTOR_WORDS = {
    "M": "manufacture factory workshop producer engineering metal",
    "H": "cafe restaurant food hotel catering pub coffee bakery",
    "D": "clinic health medical treatment dental pharmacy",
    "R": "retail shop store online selling retailer",
}


def tokens(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z]+", text.lower()) if w not in STOP and len(w) > 2]


def word_vec(word: str) -> np.ndarray:
    stem = word[:5]  # crude stemming so "bicycles"/"bicycle" match
    seed = int.from_bytes(hashlib.sha256(stem.encode()).digest()[:8], "big")
    return np.random.default_rng(seed).standard_normal(DIM)


def embed(text: str) -> np.ndarray:
    toks = tokens(text)
    v = sum((word_vec(t) for t in toks), np.zeros(DIM))
    return v / max(len(toks), 1)


def main() -> None:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--taxonomy", default=str(here / "taxonomy_demo.csv"))
    ap.add_argument("--frame", default=str(here / "frame_demo.csv"))
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    with open(args.taxonomy, encoding="utf-8") as f:
        tax = list(csv.DictReader(f))
    label_ids = [r["label_id"] for r in tax]
    label_vecs = np.stack([embed(r["label"]) + 0.5 * embed(SECTOR_WORDS[r["label_id"].split("-")[1][0]])
                           for r in tax])
    with open(args.frame, encoding="utf-8") as f:
        frame = list(csv.DictReader(f))
    summary_ids = [r["item_id"] for r in frame]
    summary_vecs = np.stack([embed(r["summary"]) for r in frame])
    np.savez(out / "labels_demo.npz", ids=np.array(label_ids), vectors=label_vecs)
    np.savez(out / "summaries_demo.npz", ids=np.array(summary_ids), vectors=summary_vecs)
    print(f"FICTIONAL synthetic embeddings: {len(label_ids)} labels, {len(summary_ids)} summaries -> {out}")


if __name__ == "__main__":
    main()
