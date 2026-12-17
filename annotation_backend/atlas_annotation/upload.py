"""Load a validated study (sample, candidates, assignments) into the database."""

from __future__ import annotations

import json
from typing import Any

from .config import StudyConfig
from .validation import Observation, label_table


class UploadError(RuntimeError):
    pass


def study_status(conn, study_id: str) -> str | None:
    row = conn.execute("select status from annotation.studies where study_id = %s", (study_id,)).fetchone()
    return row[0] if row else None


def upload_study(
    conn,
    cfg: StudyConfig,
    observations: list[Observation],
    assignments: list[dict],
    design: dict[str, Any],
    *,
    replace_draft: bool = False,
    freeze: bool = False,
) -> dict[str, Any]:
    """Insert everything inside the caller's transaction. Caller commits or rolls back."""
    status = study_status(conn, cfg.study_id)
    if status is not None:
        if status != "draft":
            raise UploadError(
                f"study {cfg.study_id} is {status}; frozen studies cannot be changed. "
                "Create a new study_id and protocol_version instead.")
        if not replace_draft:
            raise UploadError(f"draft study {cfg.study_id} already exists; use --replace-draft to reload it")
        conn.execute("delete from annotation.studies where study_id = %s", (cfg.study_id,))

    conn.execute(
        """insert into annotation.studies
             (study_id, title, protocol_version, status, k, q1_text, q2_text, exception_options, design)
           values (%s, %s, %s, 'draft', %s, %s, %s, %s::jsonb, %s::jsonb)""",
        (cfg.study_id, cfg.title, cfg.protocol_version, cfg.k, cfg.q1_text, cfg.q2_text,
         json.dumps([o.__dict__ for o in cfg.exception_options]), json.dumps(design)),
    )

    labels = label_table(observations)
    with conn.cursor() as cur:
        for label_id, text in sorted(labels.items()):
            cur.execute("insert into annotation.labels (study_id, label_id, label_text) values (%s, %s, %s)",
                        (cfg.study_id, label_id, text))
        for o in observations:
            cur.execute(
                """insert into annotation.observations
                     (study_id, item_id, year, url, summary, cc_address, atlas_label_id, stratum,
                      inclusion_probability, sampling_weight, provenance)
                   values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)""",
                (cfg.study_id, o.item_id, o.year, o.url, o.summary, o.cc_address, o.atlas_label_id,
                 o.stratum, o.inclusion_probability, o.sampling_weight, json.dumps(o.extra)),
            )
            for c in o.candidates or []:
                cur.execute(
                    """insert into annotation.candidates (study_id, item_id, label_id, retrieval_rank, similarity)
                       values (%s, %s, %s, %s, %s)""",
                    (cfg.study_id, o.item_id, c.label_id, c.rank, c.similarity),
                )

        pseudonyms = sorted({a["annotator"] for a in assignments})
        cur.execute("select pseudonym, user_id, active from annotation.annotators where pseudonym = any(%s)",
                    (pseudonyms,))
        registry = {p: (uid, active) for p, uid, active in cur.fetchall()}
        missing = [p for p in pseudonyms if p not in registry]
        if missing:
            raise UploadError(f"annotator pseudonym(s) not provisioned: {missing}. Run provision_annotators.py first.")
        inactive = [p for p in pseudonyms if not registry[p][1]]
        if inactive:
            raise UploadError(f"annotator(s) are deactivated: {inactive}")
        for a in assignments:
            cur.execute(
                """insert into annotation.assignments (study_id, item_id, user_id, queue_position, candidate_order)
                   values (%s, %s, %s, %s, %s)""",
                (cfg.study_id, a["item_id"], registry[a["annotator"]][0], a["queue_position"], a["candidate_order"]),
            )

    problems = [r[0] for r in conn.execute("select * from annotation.study_problems(%s)", (cfg.study_id,))]
    if problems:
        raise UploadError("study validation failed:\n  - " + "\n  - ".join(problems))
    frozen_at = None
    if freeze:
        frozen_at = conn.execute("select annotation.freeze_study(%s)", (cfg.study_id,)).fetchone()[0]
    return {
        "study_id": cfg.study_id,
        "labels": len(labels),
        "observations": len(observations),
        "candidates": sum(len(o.candidates or []) for o in observations),
        "annotators": len(pseudonyms),
        "assignments": len(assignments),
        "status": "frozen" if frozen_at else "draft",
        "frozen_at": frozen_at.isoformat() if frozen_at else None,
    }
