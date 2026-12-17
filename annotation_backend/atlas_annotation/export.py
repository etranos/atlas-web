"""Admin-only export: one row per assignment (including incomplete ones).

The analysis file contains a pseudonymous annotator ID (never an email), the
design variables (year, stratum, inclusion probability, weight), the frozen
candidate set and displayed order, both answers with server timestamps, the
protocol version and a completion status. Item text and identifiers (URL,
Common Crawl address, summary) go to a separate file only on request.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any

EXPORT_COLUMNS = [
    "study_id", "protocol_version", "assignment_id", "annotator", "queue_position",
    "item_id", "year", "stratum", "inclusion_probability", "sampling_weight",
    "atlas_label_id", "candidate_label_ids", "displayed_order", "atlas_display_position",
    "status", "q1_accept", "q1_submitted_at", "q2_label_id", "q2_exception_code",
    "q2_chose_atlas", "q2_submitted_at", "q1_ui_version", "q2_ui_version",
]
ITEM_COLUMNS = ["item_id", "year", "stratum", "url", "cc_address", "summary", "atlas_label_id", "atlas_label",
                "provenance"]
CANDIDATE_COLUMNS = ["item_id", "label_id", "label", "is_atlas_label", "retrieval_rank", "similarity"]

EXPORT_SQL = """
select a.study_id, coalesce(r.protocol_version, s.protocol_version) as protocol_version,
       a.assignment_id::text, n.pseudonym, a.queue_position,
       o.item_id, o.year, o.stratum, o.inclusion_probability, o.sampling_weight, o.atlas_label_id,
       (select array_agg(c.label_id order by c.label_id) from annotation.candidates c
         where c.study_id = o.study_id and c.item_id = o.item_id) as candidate_label_ids,
       a.candidate_order,
       r.q1_accept, r.q1_submitted_at, r.q2_label_id, r.q2_exception_code, r.q2_submitted_at,
       r.q1_ui_version, r.q2_ui_version
  from annotation.assignments a
  join annotation.studies s on s.study_id = a.study_id
  join annotation.observations o on o.study_id = a.study_id and o.item_id = a.item_id
  join annotation.annotators n on n.user_id = a.user_id
  left join annotation.responses r on r.assignment_id = a.assignment_id
 where a.study_id = %s
 order by n.pseudonym, a.queue_position
"""


def _ts(value) -> str:
    if value is None:
        return ""
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def fetch_export(conn, study_id: str) -> list[dict[str, Any]]:
    rows = []
    for rec in conn.execute(EXPORT_SQL, (study_id,)):
        (sid, proto, aid, pseud, pos, item, year, stratum, p, w, atlas, cand_ids, order,
         q1, q1_at, q2_label, q2_exc, q2_at, ui1, ui2) = rec
        if q2_at is not None:
            status = "complete"
        elif q1 is not None:
            status = "q1_only"
        else:
            status = "not_started"
        rows.append({
            "study_id": sid,
            "protocol_version": proto,
            "assignment_id": aid,
            "annotator": pseud,
            "queue_position": pos,
            "item_id": item,
            "year": year,
            "stratum": stratum,
            "inclusion_probability": p,
            "sampling_weight": w,
            "atlas_label_id": atlas,
            "candidate_label_ids": json.dumps(list(cand_ids or []), ensure_ascii=False),
            "displayed_order": json.dumps(list(order), ensure_ascii=False),
            "atlas_display_position": list(order).index(atlas) + 1 if atlas in order else "",
            "status": status,
            "q1_accept": "" if q1 is None else ("yes" if q1 else "no"),
            "q1_submitted_at": _ts(q1_at),
            "q2_label_id": q2_label or "",
            "q2_exception_code": q2_exc or "",
            "q2_chose_atlas": "" if not q2_label else ("yes" if q2_label == atlas else "no"),
            "q2_submitted_at": _ts(q2_at),
            "q1_ui_version": ui1 or "",
            "q2_ui_version": ui2 or "",
        })
    return rows


def fetch_items(conn, study_id: str) -> list[dict[str, Any]]:
    sql = """select o.item_id, o.year, o.stratum, o.url, o.cc_address, o.summary, o.atlas_label_id, l.label_text,
                    o.provenance
               from annotation.observations o
               join annotation.labels l on l.study_id = o.study_id and l.label_id = o.atlas_label_id
              where o.study_id = %s order by o.item_id"""
    return [dict(zip(ITEM_COLUMNS, (*r[:8], json.dumps(r[8], ensure_ascii=False))))
            for r in conn.execute(sql, (study_id,))]


def fetch_candidates(conn, study_id: str) -> list[dict[str, Any]]:
    sql = """select c.item_id, c.label_id, l.label_text, (c.label_id = o.atlas_label_id), c.retrieval_rank, c.similarity
               from annotation.candidates c
               join annotation.labels l on l.study_id = c.study_id and l.label_id = c.label_id
               join annotation.observations o on o.study_id = c.study_id and o.item_id = c.item_id
              where c.study_id = %s order by c.item_id, c.label_id"""
    return [dict(zip(CANDIDATE_COLUMNS, (r[0], r[1], r[2], "yes" if r[3] else "no",
                                         "" if r[4] is None else r[4], "" if r[5] is None else r[5])))
            for r in conn.execute(sql, (study_id,))]


# ---------------------------------------------------------------------------
# Descriptive summaries (no inference; see notes in the output)
# ---------------------------------------------------------------------------

def _rate(num: int, den: int) -> float | None:
    return None if den == 0 else num / den


def fleiss_kappa(category_lists: list[list[str]]) -> float | None:
    """Fleiss' kappa for items with the same number (>= 2) of ratings each.

    For two ratings per item this equals Scott's pi. Returns None when
    undefined (no items, or every rating in the same category).
    """
    if not category_lists:
        return None
    m = len(category_lists[0])
    if m < 2 or any(len(c) != m for c in category_lists):
        raise ValueError("every item must have the same number (>= 2) of ratings")
    n_items = len(category_lists)
    totals: Counter = Counter()
    p_bar = 0.0
    for cats in category_lists:
        counts = Counter(cats)
        totals.update(counts)
        p_bar += sum(c * (c - 1) for c in counts.values()) / (m * (m - 1))
    p_bar /= n_items
    pe = sum((t / (n_items * m)) ** 2 for t in totals.values())
    if pe == 1:
        return None
    return (p_bar - pe) / (1 - pe)


def _weighted_item_rate(by_item: dict[str, list[bool]], weights: dict[str, float]) -> dict[str, Any]:
    items = [i for i, v in by_item.items() if v]
    if not items:
        return {"rate": None, "n_items": 0, "sum_weights": 0.0}
    sw = sum(weights[i] for i in items)
    est = sum(weights[i] * (sum(by_item[i]) / len(by_item[i])) for i in items) / sw
    return {"rate": est, "n_items": len(items), "sum_weights": sw}


def _agreement(groups: dict[str, list[str]]) -> dict[str, Any]:
    sizes = Counter(len(v) for v in groups.values() if len(v) >= 2)
    if not sizes:
        return {"items": 0, "ratings_per_item": None, "percent_agreement": None, "fleiss_kappa": None}
    m = sizes.most_common(1)[0][0]
    lists = [v for v in groups.values() if len(v) == m]
    agree = sum(1 for v in lists if len(set(v)) == 1)
    return {
        "items": len(lists),
        "ratings_per_item": m,
        "items_excluded_other_rating_counts": sum(n for s, n in sizes.items() if s != m),
        "percent_agreement": agree / len(lists),
        "fleiss_kappa": fleiss_kappa(lists),
    }


def summarise(rows: list[dict[str, Any]], study_id: str) -> dict[str, Any]:
    status_counts = Counter(r["status"] for r in rows)
    by_year: dict[str, Counter] = defaultdict(Counter)
    by_annotator: dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        by_year[str(r["year"])][r["status"]] += 1
        by_annotator[r["annotator"]][r["status"]] += 1

    rates: dict[str, Any] = {}
    for year in sorted(by_year):
        yr = [r for r in rows if str(r["year"]) == year]
        weights = {r["item_id"]: float(r["sampling_weight"]) for r in yr}
        q1_rows = [r for r in yr if r["q1_accept"] in ("yes", "no")]
        q1_yes = sum(r["q1_accept"] == "yes" for r in q1_rows)
        q2_label_rows = [r for r in yr if r["q2_label_id"]]
        q2_atlas = sum(r["q2_chose_atlas"] == "yes" for r in q2_label_rows)
        q2_exc_rows = [r for r in yr if r["q2_exception_code"]]
        q2_answers = len(q2_label_rows) + len(q2_exc_rows)
        q1_by_item: dict[str, list[bool]] = defaultdict(list)
        q2_by_item: dict[str, list[bool]] = defaultdict(list)
        for r in q1_rows:
            q1_by_item[r["item_id"]].append(r["q1_accept"] == "yes")
        for r in q2_label_rows:
            q2_by_item[r["item_id"]].append(r["q2_chose_atlas"] == "yes")
        rates[year] = {
            "q1_yes": {
                "numerator": q1_yes, "denominator": len(q1_rows), "rate": _rate(q1_yes, len(q1_rows)),
                "denominator_definition": "assignments with a saved Q1 answer (unweighted, rating level)",
            },
            "q1_yes_item_weighted": {
                **_weighted_item_rate(q1_by_item, weights),
                "definition": "per item: share of its Q1 ratings that are Yes; then sampling-weighted mean "
                              "over items with >= 1 Q1 rating",
            },
            "q2_atlas_chosen": {
                "numerator": q2_atlas, "denominator": len(q2_label_rows), "rate": _rate(q2_atlas, len(q2_label_rows)),
                "denominator_definition": "assignments whose Q2 answer is a label; exception answers are "
                                          "excluded from the denominator and reported separately",
            },
            "q2_atlas_chosen_item_weighted": {
                **_weighted_item_rate(q2_by_item, weights),
                "definition": "per item: share of its label-valued Q2 answers that chose the Atlas label; "
                              "then sampling-weighted mean over items with >= 1 such answer",
            },
            "q2_exceptions": {
                "count": len(q2_exc_rows),
                "by_code": dict(Counter(r["q2_exception_code"] for r in q2_exc_rows)),
                "share_of_q2_answers": _rate(len(q2_exc_rows), q2_answers),
            },
        }

    q1_groups: dict[str, list[str]] = defaultdict(list)
    q2_groups: dict[str, list[str]] = defaultdict(list)
    q2_atlas_groups: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        if r["q1_accept"]:
            q1_groups[r["item_id"]].append(r["q1_accept"])
        if r["status"] == "complete":
            q2_groups[r["item_id"]].append(r["q2_label_id"] or f"exception:{r['q2_exception_code']}")
            q2_atlas_groups[r["item_id"]].append(
                r["q2_chose_atlas"] if r["q2_label_id"] else f"exception:{r['q2_exception_code']}")

    return {
        "study_id": study_id,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "completion": {
            "assignments": len(rows),
            "complete": status_counts.get("complete", 0),
            "q1_only": status_counts.get("q1_only", 0),
            "not_started": status_counts.get("not_started", 0),
            "items": len({r["item_id"] for r in rows}),
            "items_fully_complete": sum(
                1 for item in {r["item_id"] for r in rows}
                if all(x["status"] == "complete" for x in rows if x["item_id"] == item)),
            "by_year": {y: dict(c) for y, c in sorted(by_year.items())},
            "by_annotator": {a: dict(c) for a, c in sorted(by_annotator.items())},
        },
        "missingness": {
            "q1_missing": status_counts.get("not_started", 0),
            "q2_missing_after_q1": status_counts.get("q1_only", 0),
        },
        "descriptive_rates_by_year": rates,
        "agreement": {
            "q1": _agreement(q1_groups),
            "q2_exact_choice": _agreement(q2_groups),
            "q2_atlas_vs_other": _agreement(q2_atlas_groups),
            "note": "Fleiss' kappa over items with the modal number of ratings (Scott's pi when 2). "
                    "Rater pairs rotate across items, so Cohen's kappa for two fixed raters is not appropriate.",
        },
        "notes": [
            "Descriptive only: no confidence intervals or design-based variance are computed here.",
            "Q2 measures preference among the retrieved candidate set (forced inclusion of the Atlas label); "
            "it is not open-ended classification accuracy.",
            "Q1 was answered before Q2 and may anchor Q2; randomised candidate order does not remove this.",
            "For publication: aggregate within items before applying sampling weights, account for "
            "stratification and repeated ratings, report agreement, uncertainty and missingness separately.",
        ],
    }
