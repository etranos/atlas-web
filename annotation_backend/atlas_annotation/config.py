"""Study configuration loaded from TOML.

All research parameters (sample allocation, k, exception options, rater
overlap, seeds, annotators) are read from the study file. There are no
hidden defaults for them: a missing parameter is an error.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .protocol import Q1_TEXT, Q2_TEXT, RETRIEVAL_RULE

STUDY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")
EXCEPTION_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
PSEUDONYM_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class ConfigError(ValueError):
    """The study configuration is missing a parameter or is inconsistent."""


@dataclass(frozen=True)
class ExceptionOption:
    code: str
    label: str


@dataclass(frozen=True)
class StudyConfig:
    path: Path
    study_id: str
    title: str
    protocol_version: str
    allowed_years: tuple[int, ...]
    q1_text: str
    q2_text: str
    k: int
    exception_options: tuple[ExceptionOption, ...]
    retrieval_rule: str
    embedding_model: str
    taxonomy_version: str
    sampling_seed: int
    default_n_per_cell: int | None
    n_per_cell: dict[str, int]
    on_insufficient: str
    raters_per_item: int
    assignment_seed: int
    annotators: tuple[str, ...]
    max_items_per_annotator: int | None
    raw: dict[str, Any]

    def public_summary(self) -> dict[str, Any]:
        """Configuration recorded with the frozen study (no secrets in it)."""
        return {
            "config_file": self.path.name,
            "study_id": self.study_id,
            "protocol_version": self.protocol_version,
            "allowed_years": list(self.allowed_years),
            "k": self.k,
            "exception_options": [o.__dict__ for o in self.exception_options],
            "retrieval_rule": self.retrieval_rule,
            "embedding_model": self.embedding_model,
            "taxonomy_version": self.taxonomy_version,
            "sampling": {
                "seed": self.sampling_seed,
                "default_n_per_cell": self.default_n_per_cell,
                "n_per_cell": dict(self.n_per_cell),
                "on_insufficient": self.on_insufficient,
            },
            "assignment": {
                "raters_per_item": self.raters_per_item,
                "seed": self.assignment_seed,
                "annotators": list(self.annotators),
                "max_items_per_annotator": self.max_items_per_annotator,
            },
        }


def _req(table: dict[str, Any], key: str, where: str) -> Any:
    if key not in table:
        raise ConfigError(f"missing required parameter [{where}] {key}")
    return table[key]


def _int(value: Any, name: str, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer, got {value!r}")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be a non-empty string")
    return value.strip()


def load_config(path: str | Path, *, allow_wording_change: bool = False) -> StudyConfig:
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"configuration file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc

    study = _req(raw, "study", "root")
    study_id = _text(_req(study, "study_id", "study"), "study.study_id")
    if not STUDY_ID_RE.match(study_id):
        raise ConfigError("study.study_id must match ^[a-z0-9][a-z0-9_-]{2,63}$")
    title = _text(_req(study, "title", "study"), "study.title")
    protocol_version = _text(_req(study, "protocol_version", "study"), "study.protocol_version")
    if len(protocol_version) > 64:
        raise ConfigError("study.protocol_version must be at most 64 characters")
    years = _req(study, "allowed_years", "study")
    if not isinstance(years, list) or not years:
        raise ConfigError("study.allowed_years must be a non-empty list of years")
    allowed_years = tuple(sorted({_int(y, "study.allowed_years[]", 1990) for y in years}))

    questions = raw.get("questions", {})
    q1 = questions.get("q1", Q1_TEXT)
    q2 = questions.get("q2", Q2_TEXT)
    if (q1 != Q1_TEXT or q2 != Q2_TEXT) and not allow_wording_change:
        raise ConfigError(
            "question wording differs from the canonical protocol wording "
            "(atlas_annotation/protocol.py). Re-run with --allow-wording-change "
            "only if the protocol change is approved and protocol_version is new."
        )
    q1, q2 = _text(q1, "questions.q1"), _text(q2, "questions.q2")

    cand = _req(raw, "candidates", "root")
    k = _int(_req(cand, "k", "candidates"), "candidates.k", 2)
    if k > 20:
        raise ConfigError("candidates.k must be <= 20")
    retrieval_rule = _text(cand.get("retrieval_rule", RETRIEVAL_RULE), "candidates.retrieval_rule")
    embedding_model = _text(_req(cand, "embedding_model", "candidates"), "candidates.embedding_model")
    taxonomy_version = _text(_req(cand, "taxonomy_version", "candidates"), "candidates.taxonomy_version")
    exc_raw = _req(cand, "exception_options", "candidates")
    if not isinstance(exc_raw, list):
        raise ConfigError("candidates.exception_options must be a list (use [] for none)")
    exceptions: list[ExceptionOption] = []
    for i, item in enumerate(exc_raw):
        if not isinstance(item, dict):
            raise ConfigError(f"candidates.exception_options[{i}] must be a table with code and label")
        code = _text(item.get("code"), f"candidates.exception_options[{i}].code")
        if not EXCEPTION_CODE_RE.match(code):
            raise ConfigError(f"exception code {code!r} must match ^[a-z][a-z0-9_]{{1,40}}$")
        exceptions.append(ExceptionOption(code, _text(item.get("label"), f"candidates.exception_options[{i}].label")))
    codes = [e.code for e in exceptions]
    if len(codes) != len(set(codes)):
        raise ConfigError("duplicate exception option codes")

    sampling = _req(raw, "sampling", "root")
    sampling_seed = _int(_req(sampling, "seed", "sampling"), "sampling.seed", 0)
    default_n = sampling.get("default_n_per_cell")
    if default_n is not None:
        default_n = _int(default_n, "sampling.default_n_per_cell", 0)
    n_per_cell_raw = sampling.get("n_per_cell", {})
    if not isinstance(n_per_cell_raw, dict):
        raise ConfigError("sampling.n_per_cell must be a table of \"YEAR|STRATUM\" = n")
    n_per_cell: dict[str, int] = {}
    for key, value in n_per_cell_raw.items():
        if "|" not in key:
            raise ConfigError(f"sampling.n_per_cell key {key!r} must look like \"2021|Stratum name\"")
        year_s, stratum = key.split("|", 1)
        try:
            year = int(year_s)
        except ValueError as exc:
            raise ConfigError(f"sampling.n_per_cell key {key!r}: year is not an integer") from exc
        n_per_cell[f"{year}|{stratum}"] = _int(value, f"sampling.n_per_cell[{key!r}]", 0)
    if default_n is None and not n_per_cell:
        raise ConfigError("set sampling.default_n_per_cell and/or sampling.n_per_cell")
    on_insufficient = sampling.get("on_insufficient", "error")
    if on_insufficient not in ("error", "census"):
        raise ConfigError("sampling.on_insufficient must be 'error' or 'census'")

    assign = _req(raw, "assignment", "root")
    raters = _int(_req(assign, "raters_per_item", "assignment"), "assignment.raters_per_item", 1)
    assignment_seed = _int(_req(assign, "seed", "assignment"), "assignment.seed", 0)
    annotators = _req(assign, "annotators", "assignment")
    if not isinstance(annotators, list) or not annotators:
        raise ConfigError("assignment.annotators must be a non-empty list of pseudonyms")
    for a in annotators:
        if not isinstance(a, str) or not PSEUDONYM_RE.match(a):
            raise ConfigError(f"annotator pseudonym {a!r} must match ^[A-Za-z0-9_-]{{1,32}}$ (never use emails or names)")
    if len(set(annotators)) != len(annotators):
        raise ConfigError("assignment.annotators contains duplicates")
    max_items = assign.get("max_items_per_annotator")
    if max_items is not None:
        max_items = _int(max_items, "assignment.max_items_per_annotator", 1)

    return StudyConfig(
        path=path,
        study_id=study_id,
        title=title,
        protocol_version=protocol_version,
        allowed_years=allowed_years,
        q1_text=q1,
        q2_text=q2,
        k=k,
        exception_options=tuple(exceptions),
        retrieval_rule=retrieval_rule,
        embedding_model=embedding_model,
        taxonomy_version=taxonomy_version,
        sampling_seed=sampling_seed,
        default_n_per_cell=default_n,
        n_per_cell=n_per_cell,
        on_insufficient=on_insufficient,
        raters_per_item=raters,
        assignment_seed=assignment_seed,
        annotators=tuple(annotators),
        max_items_per_annotator=max_items,
        raw=raw,
    )
