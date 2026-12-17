"""Strict validation of the offline data contract.

Input CSV (UTF-8), one row per sampled URL-year-Atlas-label observation:
item_id, year, url, summary, cc_address, atlas_label_id, atlas_label,
candidates (JSON array of {label_id, label, rank?, similarity?}), stratum,
inclusion_probability, sampling_weight. Extra columns are kept as private
provenance metadata.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any

CORE_COLUMNS = ["item_id", "year", "url", "summary", "cc_address", "atlas_label_id", "atlas_label", "stratum"]
CANDIDATE_COLUMN = "candidates"
WEIGHT_COLUMNS = ["inclusion_probability", "sampling_weight"]
SAMPLE_COLUMNS = CORE_COLUMNS[:7] + [CANDIDATE_COLUMN, "stratum"] + WEIGHT_COLUMNS
MAX_TEXT = 20000


class ValidationError(ValueError):
    def __init__(self, problems: list[str]):
        self.problems = problems
        shown = "\n  - ".join(problems[:50])
        more = f"\n  ... and {len(problems) - 50} more" if len(problems) > 50 else ""
        super().__init__(f"{len(problems)} validation problem(s):\n  - {shown}{more}")


@dataclass
class Candidate:
    label_id: str
    label: str
    rank: int | None = None
    similarity: float | None = None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"label_id": self.label_id, "label": self.label}
        if self.rank is not None:
            out["rank"] = self.rank
        if self.similarity is not None:
            out["similarity"] = self.similarity
        return out


@dataclass
class Observation:
    item_id: str
    year: int
    url: str
    summary: str
    cc_address: str
    atlas_label_id: str
    atlas_label: str
    stratum: str
    candidates: list[Candidate] | None = None
    inclusion_probability: float | None = None
    sampling_weight: float | None = None
    extra: dict[str, str] = field(default_factory=dict)

    def to_row(self) -> dict[str, Any]:
        row: dict[str, Any] = {
            "item_id": self.item_id,
            "year": self.year,
            "url": self.url,
            "summary": self.summary,
            "cc_address": self.cc_address,
            "atlas_label_id": self.atlas_label_id,
            "atlas_label": self.atlas_label,
            "candidates": json.dumps([c.to_json() for c in self.candidates], ensure_ascii=False)
            if self.candidates is not None else "",
            "stratum": self.stratum,
            "inclusion_probability": "" if self.inclusion_probability is None else repr(self.inclusion_probability),
            "sampling_weight": "" if self.sampling_weight is None else repr(self.sampling_weight),
        }
        row.update(self.extra)
        return row


def norm_label(text: str) -> str:
    return " ".join(text.split()).casefold()


def _has_bad_chars(text: str) -> bool:
    return any((ord(ch) < 32 and ch not in "\n\r\t") or ch == "\x7f" for ch in text)


def parse_candidates(raw: str, where: str, problems: list[str]) -> list[Candidate] | None:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        problems.append(f"{where}: candidates is not valid JSON ({exc.msg})")
        return None
    if not isinstance(data, list) or not data:
        problems.append(f"{where}: candidates must be a non-empty JSON array")
        return None
    out: list[Candidate] = []
    for i, c in enumerate(data):
        if not isinstance(c, dict):
            problems.append(f"{where}: candidates[{i}] must be an object with label_id and label")
            return None
        label_id, label = c.get("label_id"), c.get("label")
        if not isinstance(label_id, str) or not label_id.strip() or not isinstance(label, str) or not label.strip():
            problems.append(f"{where}: candidates[{i}] needs non-empty string label_id and label")
            return None
        rank = c.get("rank")
        if rank is not None and (isinstance(rank, bool) or not isinstance(rank, int) or rank < 1):
            problems.append(f"{where}: candidates[{i}].rank must be a positive integer")
            return None
        sim = c.get("similarity", c.get("distance"))
        if sim is not None and (isinstance(sim, bool) or not isinstance(sim, (int, float)) or not math.isfinite(sim)):
            problems.append(f"{where}: candidates[{i}].similarity must be a finite number")
            return None
        out.append(Candidate(label_id.strip(), label.strip(), rank, None if sim is None else float(sim)))
    return out


def parse_observations(
    header: list[str],
    rows: list[dict[str, str]],
    *,
    allowed_years: tuple[int, ...],
    k: int | None = None,
    require_candidates: bool = True,
    require_weights: bool = True,
) -> list[Observation]:
    """Parse and validate rows; raise ValidationError listing every problem."""
    problems: list[str] = []
    needed = list(CORE_COLUMNS)
    if require_candidates:
        needed.append(CANDIDATE_COLUMN)
    if require_weights:
        needed += WEIGHT_COLUMNS
    missing = [c for c in needed if c not in header]
    if missing:
        raise ValidationError([f"missing required column(s): {', '.join(missing)}"])
    known = set(CORE_COLUMNS) | {CANDIDATE_COLUMN} | set(WEIGHT_COLUMNS)
    extra_cols = [c for c in header if c not in known]

    observations: list[Observation] = []
    seen_ids: dict[str, int] = {}
    seen_unit: dict[tuple[str, int, str], int] = {}
    label_text_by_id: dict[str, tuple[str, str]] = {}
    label_id_by_text: dict[str, tuple[str, str]] = {}

    def register_label(label_id: str, text: str, where: str) -> None:
        prev = label_text_by_id.get(label_id)
        if prev and prev[0] != text:
            problems.append(f"{where}: label_id {label_id!r} has display text {text!r} but {prev[1]} uses {prev[0]!r}")
        else:
            label_text_by_id.setdefault(label_id, (text, where))
        key = norm_label(text)
        prev_id = label_id_by_text.get(key)
        if prev_id and prev_id[0] != label_id:
            problems.append(
                f"{where}: display text {text!r} is used by label_id {label_id!r} and {prev_id[0]!r} "
                f"({prev_id[1]}); resolve duplicate display names before fielding"
            )
        else:
            label_id_by_text.setdefault(key, (label_id, where))

    for idx, row in enumerate(rows):
        where = f"row {idx + 2}"
        vals = {c: (row.get(c) or "").strip() for c in CORE_COLUMNS}
        bad = False
        for col in CORE_COLUMNS:
            if not vals[col]:
                problems.append(f"{where}: {col} is empty")
                bad = True
            elif len(vals[col]) > MAX_TEXT:
                problems.append(f"{where}: {col} is longer than {MAX_TEXT} characters")
                bad = True
            elif _has_bad_chars(vals[col]):
                problems.append(f"{where}: {col} contains control characters")
                bad = True
        if bad:
            continue
        item_id = vals["item_id"]
        where = f"row {idx + 2} (item {item_id})"
        if item_id in seen_ids:
            problems.append(f"{where}: duplicate item_id (also row {seen_ids[item_id]})")
            continue
        seen_ids[item_id] = idx + 2
        try:
            year = int(vals["year"])
        except ValueError:
            problems.append(f"{where}: year {vals['year']!r} is not an integer")
            continue
        if year not in allowed_years:
            problems.append(f"{where}: year {year} is not one of the allowed years {list(allowed_years)}")
            continue
        unit = (vals["url"], year, vals["atlas_label_id"])
        if unit in seen_unit:
            problems.append(f"{where}: same URL-year-Atlas-label observation as row {seen_unit[unit]}")
        seen_unit.setdefault(unit, idx + 2)
        register_label(vals["atlas_label_id"], vals["atlas_label"], where)

        obs = Observation(
            item_id=item_id,
            year=year,
            url=vals["url"],
            summary=vals["summary"],
            cc_address=vals["cc_address"],
            atlas_label_id=vals["atlas_label_id"],
            atlas_label=vals["atlas_label"],
            stratum=vals["stratum"],
            extra={c: row.get(c) or "" for c in extra_cols},
        )

        raw_cands = (row.get(CANDIDATE_COLUMN) or "").strip()
        if raw_cands:
            cands = parse_candidates(raw_cands, where, problems)
            if cands is not None:
                ids = [c.label_id for c in cands]
                texts = [norm_label(c.label) for c in cands]
                if len(set(ids)) != len(ids):
                    problems.append(f"{where}: duplicate label_id in candidates")
                if len(set(texts)) != len(texts):
                    problems.append(f"{where}: duplicate display labels in candidates")
                n_atlas = ids.count(obs.atlas_label_id)
                if n_atlas != 1:
                    problems.append(f"{where}: Atlas label {obs.atlas_label_id!r} appears {n_atlas} times in candidates (must be exactly once)")
                for c in cands:
                    if c.label_id == obs.atlas_label_id and c.label != obs.atlas_label:
                        problems.append(f"{where}: Atlas candidate text {c.label!r} differs from atlas_label {obs.atlas_label!r}")
                    register_label(c.label_id, c.label, where)
                if k is not None and len(cands) != k:
                    problems.append(f"{where}: {len(cands)} candidates but k = {k}")
                obs.candidates = cands
        elif require_candidates:
            problems.append(f"{where}: candidates is empty")

        if require_weights or (row.get("inclusion_probability") or row.get("sampling_weight")):
            try:
                p = float((row.get("inclusion_probability") or "").strip())
                w = float((row.get("sampling_weight") or "").strip())
            except ValueError:
                problems.append(f"{where}: inclusion_probability and sampling_weight must be numbers")
            else:
                if not (0 < p <= 1) or not math.isfinite(p):
                    problems.append(f"{where}: inclusion_probability {p} must be in (0, 1]")
                elif not math.isclose(w * p, 1.0, rel_tol=1e-9, abs_tol=1e-12):
                    problems.append(f"{where}: sampling_weight {w} is not 1 / inclusion_probability ({1 / p})")
                else:
                    obs.inclusion_probability, obs.sampling_weight = p, w
        observations.append(obs)

    if not rows:
        problems.append("no data rows")
    if problems:
        raise ValidationError(problems)
    return observations


def label_table(observations: list[Observation]) -> dict[str, str]:
    """label_id -> display text for every label used (Atlas labels and candidates)."""
    out: dict[str, str] = {}
    for o in observations:
        out[o.atlas_label_id] = o.atlas_label
        for c in o.candidates or []:
            out[c.label_id] = c.label
    return out
