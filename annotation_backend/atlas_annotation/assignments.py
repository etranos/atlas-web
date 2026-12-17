"""Assignment of sampled observations to annotators.

Each observation receives exactly `raters_per_item` distinct annotators
(never silently fewer: infeasible designs raise InfeasibleAllocation). Items
are dealt to the least-loaded annotators with random tie-breaks, so workloads
differ by at most one item when no capacity limits are set. Every annotator's
queue is shuffled independently, and every assignment gets its own shuffled
candidate display order. All randomness derives from the configured seed.
"""

from __future__ import annotations

import itertools
import json
import platform
import random
from collections import Counter
from datetime import datetime, timezone

from .config import PSEUDONYM_RE

ASSIGNMENT_COLUMNS = ["study_id", "annotator", "item_id", "queue_position", "candidate_order"]


class InfeasibleAllocation(ValueError):
    """The requested overlap cannot be achieved with these annotators/capacities."""


def plan_assignments(
    *,
    study_id: str,
    candidate_ids: dict[str, list[str]],
    annotators: list[str],
    raters_per_item: int,
    seed: int,
    max_items_per_annotator: int | None = None,
) -> tuple[list[dict], dict]:
    if not annotators:
        raise InfeasibleAllocation("no annotators given")
    if len(set(annotators)) != len(annotators):
        raise InfeasibleAllocation("duplicate annotator pseudonyms")
    for a in annotators:
        if not PSEUDONYM_RE.match(a):
            raise InfeasibleAllocation(f"invalid pseudonym {a!r} (use pseudonyms, never emails or names)")
    n_items = len(candidate_ids)
    if n_items == 0:
        raise InfeasibleAllocation("no items to assign")
    if raters_per_item < 1:
        raise InfeasibleAllocation("raters_per_item must be >= 1")
    if raters_per_item > len(annotators):
        raise InfeasibleAllocation(
            f"each item needs {raters_per_item} distinct annotators but only {len(annotators)} are available")
    cap = max_items_per_annotator if max_items_per_annotator is not None else n_items
    cap = min(cap, n_items)
    needed = n_items * raters_per_item
    if needed > cap * len(annotators):
        raise InfeasibleAllocation(
            f"{n_items} items x {raters_per_item} raters = {needed} assignments exceed capacity "
            f"{len(annotators)} annotators x {cap} items; add annotators, raise capacity or reduce the sample")

    rng = random.Random(f"{seed}|items")
    items = sorted(candidate_ids)
    rng.shuffle(items)
    loads = {a: 0 for a in annotators}
    raters_of: dict[str, list[str]] = {}
    for item in items:
        eligible = [a for a in annotators if loads[a] < cap]
        if len(eligible) < raters_per_item:
            raise InfeasibleAllocation(f"ran out of annotator capacity at item {item}")
        rng.shuffle(eligible)
        eligible.sort(key=lambda a: loads[a])  # stable: random among equal loads
        chosen = eligible[:raters_per_item]
        raters_of[item] = sorted(chosen)
        for a in chosen:
            loads[a] += 1

    rows: list[dict] = []
    for a in annotators:
        queue = sorted(i for i, rs in raters_of.items() if a in rs)
        random.Random(f"{seed}|queue|{a}").shuffle(queue)
        for pos, item in enumerate(queue, start=1):
            order = sorted(candidate_ids[item])
            random.Random(f"{seed}|order|{a}|{item}").shuffle(order)
            rows.append({
                "study_id": study_id,
                "annotator": a,
                "item_id": item,
                "queue_position": pos,
                "candidate_order": json.dumps(order, ensure_ascii=False),
            })

    pairs = Counter("+".join(p) for rs in raters_of.values() for p in itertools.combinations(rs, 2))
    warnings = [f"annotator {a} received no items" for a, n in loads.items() if n == 0]
    report = {
        "method": "least-loaded dealing with random tie-breaks; independent per-annotator queue "
                  "shuffles; independent per-assignment candidate order shuffles",
        "seed": seed,
        "python_version": platform.python_version(),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "items": n_items,
        "raters_per_item": raters_per_item,
        "annotators": list(annotators),
        "max_items_per_annotator": max_items_per_annotator,
        "total_assignments": len(rows),
        "load_per_annotator": loads,
        "load_min": min(loads.values()),
        "load_max": max(loads.values()),
        "rater_pair_counts": dict(sorted(pairs.items())),
        "warnings": warnings,
    }
    return rows, report


def parse_assignment_rows(rows: list[dict[str, str]], study_id: str,
                          candidate_ids: dict[str, list[str]]) -> list[dict]:
    """Validate an assignments CSV against the sample (used before upload)."""
    from .validation import ValidationError

    problems: list[str] = []
    out = []
    seen_pair: set[tuple[str, str]] = set()
    seen_pos: set[tuple[str, int]] = set()
    for idx, r in enumerate(rows):
        where = f"assignments row {idx + 2}"
        try:
            ann = (r.get("annotator") or "").strip()
            item = (r.get("item_id") or "").strip()
            pos = int((r.get("queue_position") or "").strip())
            order = json.loads(r.get("candidate_order") or "")
        except (ValueError, json.JSONDecodeError):
            problems.append(f"{where}: malformed queue_position or candidate_order")
            continue
        if (r.get("study_id") or "").strip() != study_id:
            problems.append(f"{where}: study_id {r.get('study_id')!r} differs from configured {study_id!r}")
        if not PSEUDONYM_RE.match(ann):
            problems.append(f"{where}: invalid annotator pseudonym {ann!r}")
        if item not in candidate_ids:
            problems.append(f"{where}: item {item!r} is not in the sample")
            continue
        if pos < 1:
            problems.append(f"{where}: queue_position must be >= 1")
        if not isinstance(order, list) or sorted(map(str, order)) != sorted(candidate_ids[item]) \
                or len(set(order)) != len(order):
            problems.append(f"{where}: candidate_order is not a permutation of item {item}'s candidates")
        if (ann, item) in seen_pair:
            problems.append(f"{where}: annotator {ann} assigned item {item} twice")
        if (ann, pos) in seen_pos:
            problems.append(f"{where}: annotator {ann} has two items at queue position {pos}")
        seen_pair.add((ann, item))
        seen_pos.add((ann, pos))
        out.append({"annotator": ann, "item_id": item, "queue_position": pos, "candidate_order": [str(x) for x in order]})
    assigned_items = {r["item_id"] for r in out}
    unassigned = sorted(set(candidate_ids) - assigned_items)
    if unassigned:
        problems.append(f"{len(unassigned)} sampled item(s) have no assignment, e.g. {unassigned[:5]}")
    if problems:
        raise ValidationError(problems)
    return out
