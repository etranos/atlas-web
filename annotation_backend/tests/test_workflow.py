"""End-to-end workflow on FICTIONAL data, through the same paths operators and annotators use:

sampling -> candidates -> assignments -> provisioning -> upload/freeze (admin CLIs)
-> annotation over the emulated Supabase HTTP API (as supabase-js does)
-> export CLI -> exported rows compared with the answers that were given.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys

import pytest

from conftest import REPO, Http, connect, free_port

pytestmark = pytest.mark.db

EXAMPLES = REPO / "annotation_backend" / "examples"
PASSWORD = "atlas-demo-password"


@pytest.fixture(scope="module")
def demo(db_url, tmp_path_factory):
    from fake_supabase import Servers
    from local_demo import run_demo_pipeline

    srv = Servers(db_url, api_port=free_port(), site_port=free_port(), site_root=REPO / "docs",
                  study_id="atlas-demo", dev_endpoints=True).start()
    out = tmp_path_factory.mktemp("demo")
    try:
        run_demo_pipeline(db_url, srv.api_base, out, python=sys.executable, quiet=True)
        yield srv, out
    finally:
        srv.stop()


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def plan_answer(pseudonym: str, position: int, n: int, k: int):
    """Deterministic fictional answers: R01 completes all, R02 stops part-way, R03 uses exceptions."""
    if pseudonym == "R02" and position > 3:
        return None if position > 4 else ("q1_only", position % 2 == 0, None, None)
    accept = position % 3 != 0
    if pseudonym == "R03" and position % 3 == 1:
        return ("complete", accept, None, "insufficient_information" if position % 2 else "none_of_these")
    return ("complete", accept, (position * 2) % k, None)


def test_full_workflow(db_url, demo, tmp_path):
    srv, out = demo
    http = Http(srv.api_base)
    sample = {r["item_id"]: r for r in read_csv(out / "sample_with_candidates.csv")}
    planned = read_csv(out / "assignments.csv")
    roster = {r["pseudonym"]: r["email"] for r in read_csv(EXAMPLES / "roster_demo.csv")}
    taxonomy = {r["label_id"]: r["label"] for r in read_csv(EXAMPLES / "taxonomy_demo.csv")}
    k = 5

    assert len(sample) == 17  # 7 cells x 2 + 1 extra for 2021|Manufacturing, census for Health 2024 (n<=N)
    expected = {}
    for pseud, email in roster.items():
        token = http.login(email, PASSWORD)["access_token"]
        queue = sorted((p for p in planned if p["annotator"] == pseud), key=lambda p: int(p["queue_position"]))
        assert queue, pseud
        for p in queue:
            pos, item = int(p["queue_position"]), sample[p["item_id"]]
            order = json.loads(p["candidate_order"])
            plan = plan_answer(pseud, pos, len(queue), k)
            status, task = http.rpc(token, "annotation_get_task", p_study_id="atlas-demo")
            assert status == 200, task
            if plan is None:
                # The annotator stopped after Q1 of the previous item: the queue stays on that
                # item's Q2 and never advances past an unfinished assignment.
                assert task["stage"] == "q2" and task["position"] == pos - 1
                break
            # What the annotator sees for Q1: the right item, the Atlas label, no candidates.
            assert task["stage"] == "q1" and task["position"] == pos
            assert task["item"]["url"] == item["url"] and task["item"]["summary"] == item["summary"]
            assert task["atlas_label"] == taxonomy[item["atlas_label_id"]]
            assert "candidates" not in task and "item_id" not in json.dumps(task)
            kind, accept, choice_idx, exc = plan
            status, res = http.rpc(token, "annotation_submit_q1", p_assignment_id=task["assignment_id"],
                                   p_accept=accept, p_ui_version="workflow-test")
            assert status == 200 and res["result"] == "saved", res
            if kind == "q1_only":
                expected[(pseud, p["item_id"])] = {"status": "q1_only", "q1": accept, "order": order}
                status, prog = http.rpc(token, "annotation_get_progress", p_study_id="atlas-demo")
                assert prog["in_progress"] == 1
                continue
            status, task2 = http.rpc(token, "annotation_get_task", p_study_id="atlas-demo")
            assert task2["stage"] == "q2" and task2["assignment_id"] == task["assignment_id"]
            assert [c["label_id"] for c in task2["candidates"]] == order  # frozen display order
            assert {c["code"] for c in task2["exception_options"]} == {"none_of_these", "insufficient_information"}
            label = order[choice_idx] if choice_idx is not None else None
            status, res = http.rpc(token, "annotation_submit_q2", p_assignment_id=task["assignment_id"],
                                   p_label_id=label, p_exception_code=exc, p_ui_version="workflow-test")
            assert status == 200 and res["result"] == "saved", res
            expected[(pseud, p["item_id"])] = {"status": "complete", "q1": accept, "label": label, "exc": exc,
                                               "order": order}
        if pseud == "R02":
            continue
        status, final = http.rpc(token, "annotation_get_task", p_study_id="atlas-demo")
        assert final["stage"] == "complete" and final["progress"]["completed"] == len(queue)

    # ---- export, exactly as an operator would
    export_dir = tmp_path / "export"
    env = dict(os.environ, ATLAS_ANNOTATION_DB_URL=db_url, ATLAS_ANNOTATION_ENV_FILE=str(tmp_path / "none.env"))
    res = subprocess.run([sys.executable, str(REPO / "annotation_backend" / "export_results.py"),
                          "--study-id", "atlas-demo", "--out-dir", str(export_dir)],
                         env=env, capture_output=True, text=True, cwd=REPO)
    assert res.returncode == 0, res.stderr
    rows = read_csv(export_dir / "assignments.csv")
    assert len(rows) == len(planned)
    seen = 0
    for r in rows:
        key = (r["annotator"], r["item_id"])
        item = sample[r["item_id"]]
        assert r["study_id"] == "atlas-demo" and r["protocol_version"] == "demo-2026-12-08"
        assert r["year"] == item["year"] and r["stratum"] == item["stratum"]
        assert float(r["sampling_weight"]) == pytest.approx(float(item["sampling_weight"]))
        assert float(r["inclusion_probability"]) == pytest.approx(float(item["inclusion_probability"]))
        assert r["atlas_label_id"] == item["atlas_label_id"]
        assert sorted(json.loads(r["candidate_label_ids"])) == sorted(c["label_id"] for c in json.loads(item["candidates"]))
        order = json.loads(r["displayed_order"])
        assert int(r["atlas_display_position"]) == order.index(item["atlas_label_id"]) + 1
        exp = expected.get(key, {"status": "not_started"})
        assert r["status"] == exp["status"], key
        if exp["status"] == "not_started":
            assert r["q1_accept"] == r["q2_label_id"] == r["q2_exception_code"] == r["q1_submitted_at"] == ""
            continue
        seen += 1
        assert order == exp["order"]
        assert r["q1_accept"] == ("yes" if exp["q1"] else "no") and r["q1_submitted_at"]
        assert r["q1_ui_version"] == "workflow-test"
        if exp["status"] == "complete":
            assert r["q2_label_id"] == (exp["label"] or "") and r["q2_exception_code"] == (exp["exc"] or "")
            assert r["q2_chose_atlas"] == ("" if not exp["label"] else
                                           ("yes" if exp["label"] == item["atlas_label_id"] else "no"))
            assert r["q2_submitted_at"] >= r["q1_submitted_at"]
        else:
            assert r["q2_label_id"] == r["q2_exception_code"] == r["q2_submitted_at"] == ""
    assert seen == sum(1 for e in expected.values() if e["status"] != "not_started")

    summary = json.loads((export_dir / "summary.json").read_text())
    c = summary["completion"]
    n_complete = sum(e["status"] == "complete" for e in expected.values())
    assert (c["assignments"], c["complete"], c["q1_only"]) == (len(planned), n_complete, 1)
    assert c["not_started"] == len(planned) - n_complete - 1
    for year, rates in summary["descriptive_rates_by_year"].items():
        yr = [r for r in rows if r["year"] == year]
        labels = [r for r in yr if r["q2_label_id"]]
        assert rates["q2_atlas_chosen"]["denominator"] == len(labels)  # exceptions excluded
        assert rates["q2_exceptions"]["count"] == sum(1 for r in yr if r["q2_exception_code"])

    # ---- privacy of the export: pseudonyms only, no emails or auth ids; no item text by default
    with connect(db_url) as conn:
        user_ids = [str(u[0]) for u in conn.execute("select user_id from annotation.annotators")]
    blob = "".join(p.read_text() for p in export_dir.iterdir())
    assert "@" not in blob and not any(u in blob for u in user_ids)
    assert not (export_dir / "items.csv").exists()
    assert all(item["url"] not in blob for item in sample.values())
    assert not any(e["status"] >= 500 for e in srv.emulator.rpc_log if "status" in e)
