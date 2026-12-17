"""Forced-inclusion candidate sets from PRECOMPUTED embeddings.

This module never computes embeddings and never picks an embedding model:
callers supply summary and label vectors produced by the Atlas pipeline and
must declare the model and taxonomy versions used.

Rule: rank all taxonomy labels by cosine similarity to the summary vector
(ties broken by label_id ascending); take the k-1 best labels whose label_id
differs from the original Atlas label; add the Atlas label. The candidate set
therefore has exactly k distinct labels and is not necessarily the literal
top-k. Rank (1 = most similar, over the full taxonomy) and similarity are kept
for every candidate, including the Atlas label, for offline audit only.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np

from .validation import Candidate, Observation, ValidationError, norm_label


def load_embeddings(path: str | Path) -> tuple[list[str], np.ndarray]:
    """Load an .npz file with arrays `ids` (strings) and `vectors` (n x d)."""
    with np.load(Path(path), allow_pickle=False) as data:
        if "ids" not in data or "vectors" not in data:
            raise ValueError(f"{path}: expected arrays 'ids' and 'vectors'")
        ids = [str(x) for x in data["ids"].tolist()]
        vectors = np.asarray(data["vectors"], dtype=np.float64)
    if vectors.ndim != 2 or vectors.shape[0] != len(ids):
        raise ValueError(f"{path}: 'vectors' must be a 2-D array with one row per id")
    if len(set(ids)) != len(ids):
        raise ValueError(f"{path}: duplicate ids")
    if not np.all(np.isfinite(vectors)):
        raise ValueError(f"{path}: vectors contain NaN or infinite values")
    return ids, vectors


def _normalise(m: np.ndarray, what: str) -> np.ndarray:
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    if np.any(norms == 0):
        raise ValueError(f"{what}: zero-length vector(s) cannot be compared by cosine similarity")
    return m / norms


def validate_taxonomy(taxonomy: dict[str, str]) -> None:
    problems = []
    seen: dict[str, str] = {}
    for label_id, text in taxonomy.items():
        if not label_id.strip() or not text.strip():
            problems.append(f"taxonomy: empty label_id or label for {label_id!r}")
            continue
        key = norm_label(text)
        if key in seen:
            problems.append(f"taxonomy: display text {text!r} used by {seen[key]!r} and {label_id!r}; "
                            "resolve duplicate display names before fielding")
        seen[key] = label_id
    if problems:
        raise ValidationError(problems)


def build_candidate_sets(
    observations: list[Observation],
    taxonomy: dict[str, str],
    label_ids: list[str],
    label_vectors: np.ndarray,
    summary_ids: list[str],
    summary_vectors: np.ndarray,
    k: int,
) -> list[Observation]:
    validate_taxonomy(taxonomy)
    problems: list[str] = []
    if k < 2:
        problems.append("k must be at least 2")
    if label_vectors.shape[1] != summary_vectors.shape[1]:
        problems.append(f"dimension mismatch: labels {label_vectors.shape[1]} vs summaries {summary_vectors.shape[1]}")
    missing_vec = sorted(set(taxonomy) - set(label_ids))
    if missing_vec:
        problems.append(f"{len(missing_vec)} taxonomy label(s) have no embedding, e.g. {missing_vec[:5]}")
    unknown_vec = sorted(set(label_ids) - set(taxonomy))
    if unknown_vec:
        problems.append(f"{len(unknown_vec)} embedded label id(s) are not in the taxonomy, e.g. {unknown_vec[:5]}")
    if len(taxonomy) < k:
        problems.append(f"taxonomy has {len(taxonomy)} labels; cannot build k = {k} candidates")
    summary_index = {s: i for i, s in enumerate(summary_ids)}
    for o in observations:
        if o.item_id not in summary_index:
            problems.append(f"item {o.item_id}: no summary embedding")
        if o.atlas_label_id not in taxonomy:
            problems.append(f"item {o.item_id}: Atlas label {o.atlas_label_id!r} is not in the taxonomy")
        elif taxonomy[o.atlas_label_id] != o.atlas_label:
            problems.append(f"item {o.item_id}: atlas_label {o.atlas_label!r} differs from taxonomy text "
                            f"{taxonomy[o.atlas_label_id]!r}")
    if problems:
        raise ValidationError(problems)

    order = sorted(range(len(label_ids)), key=lambda i: label_ids[i])  # canonical label order
    ids_sorted = [label_ids[i] for i in order]
    L = _normalise(label_vectors[order], "label vectors")
    S = _normalise(summary_vectors, "summary vectors")

    out: list[Observation] = []
    for o in observations:
        sims = L @ S[summary_index[o.item_id]]
        # Stable sort on -similarity keeps label_id ascending order among ties.
        ranking = np.argsort(-sims, kind="stable")
        rank_of = {ids_sorted[j]: r + 1 for r, j in enumerate(ranking)}
        alternatives = [ids_sorted[j] for j in ranking if ids_sorted[j] != o.atlas_label_id][: k - 1]
        chosen = alternatives + [o.atlas_label_id]
        sim_of = {ids_sorted[j]: float(sims[j]) for j in range(len(ids_sorted))}
        cands = [Candidate(lid, taxonomy[lid], rank_of[lid], round(sim_of[lid], 6)) for lid in chosen]
        cands.sort(key=lambda c: c.rank)
        out.append(replace(o, candidates=cands))
    return out
