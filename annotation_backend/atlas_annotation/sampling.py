"""Stratified sampling without replacement within year x stratum cells.

For each cell h with N_h frame observations, n_h observations are drawn by
simple random sampling without replacement, so every observation in the cell
has inclusion probability pi = n_h / N_h and design weight 1 / pi = N_h / n_h.
Each cell uses its own random stream derived from (seed, year, stratum), so
changing one cell's allocation never changes the draws in other cells.
"""

from __future__ import annotations

import platform
import random
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone

from .validation import Observation, ValidationError


def cell_key(year: int, stratum: str) -> str:
    return f"{year}|{stratum}"


def stratified_sample(
    observations: list[Observation],
    *,
    seed: int,
    default_n: int | None,
    n_per_cell: dict[str, int],
    on_insufficient: str = "error",
    allowed_years: tuple[int, ...] = (),
) -> tuple[list[Observation], dict]:
    cells: dict[str, list[Observation]] = defaultdict(list)
    for o in observations:
        cells[cell_key(o.year, o.stratum)].append(o)

    problems: list[str] = []
    unknown = sorted(set(n_per_cell) - set(cells))
    if unknown:
        problems.append(f"sampling.n_per_cell refers to cells absent from the frame: {unknown}")

    report_cells = []
    sample: list[Observation] = []
    warnings: list[str] = []
    for key in sorted(cells, key=lambda k: (int(k.split("|", 1)[0]), k.split("|", 1)[1])):
        members = sorted(cells[key], key=lambda o: o.item_id)
        big_n = len(members)
        n = n_per_cell.get(key, default_n)
        note = ""
        if n is None:
            problems.append(f"cell {key}: no allocation (set sampling.default_n_per_cell or n_per_cell)")
            continue
        if n > big_n:
            if on_insufficient == "census":
                note = f"requested {n} > N_h = {big_n}; census taken (p = 1)"
                warnings.append(f"cell {key}: {note}")
                n = big_n
            else:
                problems.append(f"cell {key}: requested n_h = {n} but only N_h = {big_n} observations in the frame")
                continue
        year_s, stratum = key.split("|", 1)
        entry = {"year": int(year_s), "stratum": stratum, "N_h": big_n, "n_h": n}
        if n == 0:
            entry.update(inclusion_probability=0.0, sampling_weight=None, note="cell excluded (n_h = 0)")
            warnings.append(f"cell {key}: excluded from the sample (n_h = 0); estimates do not cover it")
            report_cells.append(entry)
            continue
        rng = random.Random(f"{seed}|{key}")
        chosen = sorted(rng.sample(members, n), key=lambda o: o.item_id)
        p = n / big_n
        w = big_n / n
        for o in chosen:
            extra = dict(o.extra)
            extra["sampling_cell_N"] = str(big_n)
            extra["sampling_cell_n"] = str(n)
            sample.append(replace(o, inclusion_probability=p, sampling_weight=w, extra=extra))
        entry.update(inclusion_probability=p, sampling_weight=w)
        if note:
            entry["note"] = note
        report_cells.append(entry)

    if problems:
        raise ValidationError(problems)

    frame_years = sorted({o.year for o in observations})
    sample_years = sorted({o.year for o in sample})
    for y in allowed_years:
        if y not in frame_years:
            warnings.append(f"year {y} has no observations in the frame")
        elif y not in sample_years:
            warnings.append(f"year {y} is in the frame but not represented in the sample")

    report = {
        "method": "stratified simple random sampling without replacement within year x stratum cells",
        "seed": seed,
        "random_streams": "random.Random(f'{seed}|{year}|{stratum}') per cell; members sorted by item_id",
        "python_version": platform.python_version(),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "frame_total_N": len(observations),
        "sample_total_n": len(sample),
        "years_in_frame": frame_years,
        "years_in_sample": sample_years,
        "cells": report_cells,
        "warnings": warnings,
    }
    return sample, report
