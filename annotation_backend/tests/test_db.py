"""Database security and protocol tests (RLS, grants, RPCs, triggers). Fictional data.

Run against a disposable local database: see conftest.py.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from conftest import Actor, connect, create_user, make_study

pytestmark = pytest.mark.db

TABLES = ["studies", "labels", "observations", "candidates", "annotators", "assignments", "responses"]
FORBIDDEN_KEYS = {"item_id", "stratum", "sampling_weight", "inclusion_probability", "retrieval_rank",
                  "similarity", "atlas_label_id", "user_id", "pseudonym", "q1_accept", "design", "provenance"}


def keys_deep(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from keys_deep(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from keys_deep(v)


def err(fn, *a, **kw) -> psycopg.Error:
    with pytest.raises(psycopg.Error) as exc:
        fn(*a, **kw)
    return exc.value


def admin_err(url, statement, params=None) -> psycopg.Error:
    """Run one admin (table-owner) statement that must fail; discard the aborted transaction.

    The connection is closed rather than committed: real PostgreSQL answers COMMIT
    on an aborted transaction with ROLLBACK, but the PGlite socket returns no result.
    """
    conn = connect(url)
    try:
        with pytest.raises(psycopg.Error) as exc:
            conn.execute(statement, params)
        return exc.value
    finally:
        conn.close()


@pytest.fixture
def study(db_url):
    return make_study(db_url, n_items=3, k=3, raters=2, n_annotators=2)


@pytest.fixture
def actors(db_url, study):
    a, b = study["users"]
    return Actor(db_url, a), Actor(db_url, b)


# ------------------------------------------------------------------ grants / RLS

@pytest.mark.parametrize("role", ["anon", "authenticated", "service_role"])
def test_api_roles_cannot_read_or_write_tables(db_url, study, role):
    actor = Actor(db_url, str(uuid.uuid4()) if role == "authenticated" else None, role=role)
    for t in TABLES:
        e = err(actor.sql, f"select * from annotation.{t}")
        assert e.sqlstate == "42501", (t, e)
    e = err(actor.sql, "update annotation.responses set q1_accept = true")
    assert e.sqlstate == "42501"
    e = err(actor.sql, "insert into annotation.responses (assignment_id, protocol_version, q1_accept) "
                       "values (gen_random_uuid(), 'x', true)")
    assert e.sqlstate == "42501"


def test_anon_cannot_execute_any_rpc(db_url, study):
    anon = Actor(db_url, None, role="anon")
    aid = study["assignments"][study["users"][0]][0]["assignment_id"]
    for fn, kwargs in [("annotation_get_task", {"p_study_id": study["study_id"]}),
                       ("annotation_get_progress", {"p_study_id": study["study_id"]}),
                       ("annotation_submit_q1", {"p_assignment_id": aid, "p_accept": True}),
                       ("annotation_submit_q2", {"p_assignment_id": aid, "p_label_id": "L00"})]:
        assert err(anon.rpc, fn, **kwargs).sqlstate == "42501"
    for impl in ["annotation_api.get_task('x')", "annotation_api.progress_of('x', gen_random_uuid())",
                 "annotation.freeze_study('x')"]:
        assert err(anon.sql, f"select {impl}").sqlstate == "42501"


def test_authenticated_cannot_call_internal_or_admin_functions(actors):
    a, _ = actors
    for impl in ["annotation_api.progress_of('x', gen_random_uuid())", "annotation_api.require_enrolled('x')",
                 "annotation_api.lock_own_assignment(gen_random_uuid())", "annotation.freeze_study('x')",
                 "annotation.close_study('x')", "annotation.study_problems('x')"]:
        assert err(a.sql, f"select * from {impl}").sqlstate == "42501", impl


def test_privilege_catalogue(db_url, study):
    with connect(db_url) as conn:
        for t in TABLES:
            rls = conn.execute("select relrowsecurity from pg_class where oid = %s::regclass",
                               (f"annotation.{t}",)).fetchone()[0]
            assert rls, t
            for role in ("anon", "authenticated", "service_role"):
                for priv in ("select", "insert", "update", "delete"):
                    assert not conn.execute("select has_table_privilege(%s, %s, %s)",
                                            (role, f"annotation.{t}", priv)).fetchone()[0], (t, role, priv)
        wrappers = conn.execute(
            "select p.oid::regprocedure::text, p.prosecdef, p.proconfig from pg_proc p "
            "where p.pronamespace = 'public'::regnamespace and p.proname like 'annotation\\_%'").fetchall()
        assert len(wrappers) == 4
        for sig, secdef, config in wrappers:
            assert not secdef, f"{sig} must be SECURITY INVOKER"
            assert config == ['search_path=""'], sig
            assert conn.execute("select has_function_privilege('authenticated', %s, 'execute')", (sig,)).fetchone()[0]
            for role in ("anon", "service_role", "public"):
                if role == "public":
                    acl = conn.execute("select proacl::text from pg_proc where oid = %s::regprocedure", (sig,)).fetchone()[0]
                    entries = acl.strip("{}").split(",") if acl else []
                    assert entries, f"{sig} has default ACL (PUBLIC can execute)"
                    assert not any(e.startswith("=") for e in entries), f"PUBLIC can execute {sig}: {acl}"
                    assert {e.split("=")[0] for e in entries} <= {"postgres", "authenticated"}, acl
                else:
                    assert not conn.execute("select has_function_privilege(%s, %s, 'execute')", (role, sig)).fetchone()[0]
        impls = conn.execute("select p.proname, p.prosecdef, p.proconfig from pg_proc p "
                             "where p.pronamespace = 'annotation_api'::regnamespace").fetchall()
        assert impls and all(secdef and cfg == ['search_path=""'] for _, secdef, cfg in impls)


# ------------------------------------------------------------------ task visibility

def test_q1_stage_reveals_no_candidates_or_private_fields(study, actors):
    a, _ = actors
    task = a.rpc("annotation_get_task", p_study_id=study["study_id"])
    assert task["stage"] == "q1"
    assert "candidates" not in task and "exception_options" not in task
    assert not (set(keys_deep(task)) & FORBIDDEN_KEYS), set(keys_deep(task)) & FORBIDDEN_KEYS
    first_assignment = study["assignments"][study["users"][0]][0]
    assert task["assignment_id"] == first_assignment["assignment_id"]
    assert task["atlas_label"].startswith("Fictional label")
    assert set(task["item"]) == {"year", "url", "cc_address", "summary"}
    assert task["study"]["q1_text"] == "Q1 text?"


def test_q2_stage_uses_frozen_order_and_hides_atlas_identity(study, actors):
    a, _ = actors
    asg = study["assignments"][study["users"][0]][0]
    a.rpc("annotation_submit_q1", p_assignment_id=asg["assignment_id"], p_accept=False)
    t1 = a.rpc("annotation_get_task", p_study_id=study["study_id"])
    t2 = a.rpc("annotation_get_task", p_study_id=study["study_id"])  # "refresh"
    assert t1["stage"] == "q2" and t1 == t2
    assert [c["label_id"] for c in t1["candidates"]] == asg["order"]
    assert all(set(c) == {"label_id", "label"} for c in t1["candidates"])
    assert "atlas_label" not in t1
    assert not (set(keys_deep(t1)) & FORBIDDEN_KEYS)
    assert t1["exception_options"] == [{"code": "none_of_these", "label": "None of these"}]


# ------------------------------------------------------------------ Q1 / Q2 rules

def test_q2_requires_q1_and_q1_is_required(study, actors):
    a, _ = actors
    aid = study["assignments"][study["users"][0]][0]["assignment_id"]
    assert err(a.rpc, "annotation_submit_q2", p_assignment_id=aid, p_label_id="L00").diag.message_primary == "q1_required"
    assert err(a.rpc, "annotation_submit_q1", p_assignment_id=aid, p_accept=None).diag.message_primary == "answer_required"


def test_q1_idempotent_retry_and_conflict(db_url, study, actors):
    a, _ = actors
    aid = study["assignments"][study["users"][0]][0]["assignment_id"]
    r1 = a.rpc("annotation_submit_q1", p_assignment_id=aid, p_accept=True, p_ui_version="test")
    r2 = a.rpc("annotation_submit_q1", p_assignment_id=aid, p_accept=True)
    assert r1["result"] == "saved" and r2["result"] == "already_saved"
    assert r1["q1_submitted_at"] == r2["q1_submitted_at"]
    assert err(a.rpc, "annotation_submit_q1", p_assignment_id=aid, p_accept=False).diag.message_primary == "q1_conflict"
    with connect(db_url) as conn:
        rows = conn.execute("select q1_accept, protocol_version, q1_ui_version from annotation.responses "
                            "where assignment_id = %s", (aid,)).fetchall()
    assert rows == [(True, "test-v1", "test")]


def test_q2_validation_idempotency_and_lock(db_url, study, actors):
    a, _ = actors
    asg = study["assignments"][study["users"][0]][0]
    aid = asg["assignment_id"]
    a.rpc("annotation_submit_q1", p_assignment_id=aid, p_accept=True)
    other_item_label = next(lid for lid in [f"L{i:02d}" for i in range(6)] if lid not in asg["order"])
    for kwargs, code in [({"p_label_id": "NOPE"}, "invalid_candidate"),
                         ({"p_label_id": other_item_label}, "invalid_candidate"),
                         ({"p_exception_code": "made_up"}, "invalid_exception_code"),
                         ({"p_label_id": asg["order"][0], "p_exception_code": "none_of_these"}, "answer_required"),
                         ({}, "answer_required")]:
        assert err(a.rpc, "annotation_submit_q2", p_assignment_id=aid, **kwargs).diag.message_primary == code
    choice = asg["order"][1]
    r1 = a.rpc("annotation_submit_q2", p_assignment_id=aid, p_label_id=choice)
    r2 = a.rpc("annotation_submit_q2", p_assignment_id=aid, p_label_id=choice)
    assert (r1["result"], r2["result"]) == ("saved", "already_saved")
    assert err(a.rpc, "annotation_submit_q2", p_assignment_id=aid,
               p_label_id=asg["order"][0]).diag.message_primary == "q2_conflict"
    assert err(a.rpc, "annotation_submit_q2", p_assignment_id=aid,
               p_exception_code="none_of_these").diag.message_primary == "q2_conflict"
    with connect(db_url) as conn:
        q1_at, q2_at, label = conn.execute("select q1_submitted_at, q2_submitted_at, q2_label_id from "
                                           "annotation.responses where assignment_id = %s", (aid,)).fetchone()
    assert label == choice and q2_at >= q1_at
    assert abs(datetime.now(timezone.utc) - q2_at) < timedelta(minutes=5)  # server clock, not client


def test_exception_answer_is_accepted(study, actors):
    a, _ = actors
    aid = study["assignments"][study["users"][0]][0]["assignment_id"]
    a.rpc("annotation_submit_q1", p_assignment_id=aid, p_accept=False)
    assert a.rpc("annotation_submit_q2", p_assignment_id=aid, p_exception_code="none_of_these")["result"] == "saved"


def test_out_of_order_submission_rejected(study, actors):
    a, _ = actors
    second = study["assignments"][study["users"][0]][1]["assignment_id"]
    assert err(a.rpc, "annotation_submit_q1", p_assignment_id=second, p_accept=True).diag.message_primary == "out_of_order"


def test_responses_are_immutable_even_for_the_owner(db_url, study, actors):
    a, _ = actors
    aid = study["assignments"][study["users"][0]][0]["assignment_id"]
    a.rpc("annotation_submit_q1", p_assignment_id=aid, p_accept=True)
    sql_and_code = [
        ("update annotation.responses set q1_accept = false where assignment_id = %(a)s", "q1_locked"),
        ("delete from annotation.responses where assignment_id = %(a)s", "responses_immutable"),
        ("truncate annotation.responses", "truncate_not_allowed"),
        ("update annotation.responses set q2_label_id = 'NOPE' where assignment_id = %(a)s", "invalid_candidate"),
        ("update annotation.responses set q1_submitted_at = now() - interval '1 day' where assignment_id = %(a)s",
         "q1_locked"),
    ]
    for statement, code in sql_and_code:
        assert admin_err(db_url, statement, {"a": aid}).diag.message_primary == code, statement


# ------------------------------------------------------------------ isolation between annotators

def test_cross_user_reads_and_writes_fail(db_url, study, actors):
    a, b = actors
    a_items = study["assignments"][study["users"][0]]
    b_items = study["assignments"][study["users"][1]]
    a_ids = {x["assignment_id"] for x in a_items}
    only_a = next(x for x in a_items if x["assignment_id"] not in {y["assignment_id"] for y in b_items})
    # B cannot submit A's assignment (same error as a non-existent one).
    assert err(b.rpc, "annotation_submit_q1", p_assignment_id=only_a["assignment_id"],
               p_accept=True).diag.message_primary == "assignment_not_found"
    assert err(b.rpc, "annotation_submit_q1", p_assignment_id=str(uuid.uuid4()),
               p_accept=True).diag.message_primary == "assignment_not_found"
    # A answers; B's view and progress are unaffected and never show A's answers.
    a.rpc("annotation_submit_q1", p_assignment_id=a_items[0]["assignment_id"], p_accept=True)
    tb = b.rpc("annotation_get_task", p_study_id=study["study_id"])
    assert tb["assignment_id"] not in a_ids or tb["assignment_id"] in {x["assignment_id"] for x in b_items}
    assert tb["stage"] == "q1" and tb["progress"]["in_progress"] == 0
    # Spoofed claims cannot impersonate: the role check is on the JWT `sub`.
    spoof = Actor(db_url, study["users"][1], claims={"sub": study["users"][1], "role": "authenticated",
                                                     "user_id": study["users"][0]})
    assert spoof.rpc("annotation_get_task", p_study_id=study["study_id"])["assignment_id"] == tb["assignment_id"]


def test_two_independent_raters_on_the_same_item(db_url, study, actors):
    a, b = actors
    shared_item = study["items"][1]["item_id"]  # item 1 -> users 1 and 0 with raters=2
    a_asg = next(x for x in study["assignments"][study["users"][0]] if x["item"]["item_id"] == shared_item)
    b_asg = next(x for x in study["assignments"][study["users"][1]] if x["item"]["item_id"] == shared_item)
    assert a_asg["assignment_id"] != b_asg["assignment_id"] and a_asg["order"] != b_asg["order"]


def test_not_authenticated_not_enrolled_inactive(db_url, study):
    no_sub = Actor(db_url, None, role="authenticated", claims={"role": "authenticated"})
    assert err(no_sub.rpc, "annotation_get_task", p_study_id=study["study_id"]).diag.message_primary == "not_authenticated"
    with connect(db_url) as conn:
        outsider = create_user(conn, f"outsider-{uuid.uuid4().hex[:6]}@example.org")
        conn.commit()
    assert err(Actor(db_url, outsider).rpc, "annotation_get_task",
               p_study_id=study["study_id"]).diag.message_primary == "not_enrolled"
    a = Actor(db_url, study["users"][0])
    assert err(a.rpc, "annotation_get_task", p_study_id="no-such-study").diag.message_primary == "not_enrolled"
    with connect(db_url) as conn:
        conn.execute("update annotation.annotators set active = false where user_id = %s", (study["users"][0],))
        conn.commit()
    assert err(a.rpc, "annotation_get_task", p_study_id=study["study_id"]).diag.message_primary == "annotator_inactive"
    aid = study["assignments"][study["users"][0]][0]["assignment_id"]
    assert err(a.rpc, "annotation_submit_q1", p_assignment_id=aid, p_accept=True).diag.message_primary == "annotator_inactive"


def test_invalid_uuid_is_rejected(study, actors):
    a, _ = actors
    assert err(a.rpc, "annotation_submit_q1", p_assignment_id="not-a-uuid", p_accept=True).sqlstate == "22P02"


# ------------------------------------------------------------------ lifecycle

def test_complete_queue_and_progress(study, actors):
    a, _ = actors
    for asg in study["assignments"][study["users"][0]]:
        a.rpc("annotation_submit_q1", p_assignment_id=asg["assignment_id"], p_accept=True)
        prog = a.rpc("annotation_get_progress", p_study_id=study["study_id"])
        assert prog["in_progress"] == 1
        a.rpc("annotation_submit_q2", p_assignment_id=asg["assignment_id"], p_label_id=asg["order"][-1])
    t = a.rpc("annotation_get_task", p_study_id=study["study_id"])
    n = len(study["assignments"][study["users"][0]])
    assert t["stage"] == "complete" and t["progress"] == {"total": n, "completed": n, "in_progress": 0}
    assert "assignment_id" not in t


def test_draft_and_closed_studies(db_url):
    s = make_study(db_url, freeze=False)
    a = Actor(db_url, s["users"][0])
    assert err(a.rpc, "annotation_get_task", p_study_id=s["study_id"]).diag.message_primary == "study_not_open"
    with connect(db_url) as conn:
        conn.execute("select annotation.freeze_study(%s)", (s["study_id"],))
        conn.execute("select annotation.close_study(%s)", (s["study_id"],))
        conn.commit()
    assert a.rpc("annotation_get_task", p_study_id=s["study_id"])["stage"] == "closed"
    aid = s["assignments"][s["users"][0]][0]["assignment_id"]
    assert err(a.rpc, "annotation_submit_q1", p_assignment_id=aid, p_accept=True).diag.message_primary == "study_not_open"


@pytest.mark.parametrize("statement", [
    "insert into annotation.labels values (%(s)s, 'LNEW', 'New fictional label')",
    "update annotation.observations set summary = 'changed' where study_id = %(s)s",
    "update annotation.candidates set retrieval_rank = 99 where study_id = %(s)s",
    "delete from annotation.assignments where study_id = %(s)s",
    "update annotation.assignments set candidate_order = array['x','y'] where study_id = %(s)s",
    "update annotation.studies set q1_text = 'changed' where study_id = %(s)s",
    "update annotation.studies set status = 'draft', frozen_at = null where study_id = %(s)s",
    "delete from annotation.studies where study_id = %(s)s",
    "truncate annotation.observations cascade",
])
def test_frozen_study_rejects_changes(db_url, study, statement):
    e = admin_err(db_url, statement, {"s": study["study_id"]})
    assert e.diag.message_primary in ("study_frozen", "truncate_not_allowed"), e


def test_freeze_validates_study(db_url):
    s = make_study(db_url, freeze=False, k=3)
    with connect(db_url) as conn:
        conn.execute("delete from annotation.candidates where study_id = %s and item_id = 'I000' "
                     "and label_id = (select atlas_label_id from annotation.observations "
                     "where study_id = %s and item_id = 'I000')", (s["study_id"], s["study_id"]))
        conn.commit()
    e = admin_err(db_url, "select annotation.freeze_study(%s)", (s["study_id"],))
    assert e.diag.message_primary == "study_invalid"
    assert "has 2 candidates but k = 3" in e.diag.message_detail
    assert "Atlas label" in e.diag.message_detail
    assert "not a permutation" in e.diag.message_detail
    with connect(db_url) as conn:
        assert conn.execute("select status from annotation.studies where study_id = %s",
                            (s["study_id"],)).fetchone()[0] == "draft"


def test_annotator_identity_is_immutable(db_url, study):
    e = admin_err(db_url, "update annotation.annotators set pseudonym = 'X' where user_id = %s",
                  (study["users"][0],))
    assert e.diag.message_primary == "annotator_identity_immutable"
    e = admin_err(db_url, "delete from annotation.annotators where user_id = %s", (study["users"][0],))
    assert e.sqlstate == "23503"  # referenced by assignments; deactivate instead


# ------------------------------------------------------------------ concurrency

def _race(fn, n):
    results, barrier = [None] * n, threading.Barrier(n)

    def worker(i):
        barrier.wait()
        try:
            results[i] = ("ok", fn(i))
        except psycopg.Error as e:  # noqa: PERF203
            results[i] = ("err", e.diag.message_primary)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return results


@pytest.mark.realpg
def test_concurrent_duplicate_and_conflicting_submissions(db_url, study):
    """Many simultaneous submissions for one assignment create exactly one response.

    On PGlite the server serialises transactions, so this checks idempotency
    under rapid concurrent calls; true parallel row locking is exercised only
    on real PostgreSQL (e.g. `supabase start`).
    """
    uid = study["users"][0]
    asg = study["assignments"][uid][0]
    actor = Actor(db_url, uid)
    res = _race(lambda i: actor.rpc("annotation_submit_q1", p_assignment_id=asg["assignment_id"],
                                    p_accept=(i % 2 == 0)), 8)
    oks = [r[1] for r in res if r[0] == "ok"]
    errs = [r[1] for r in res if r[0] == "err"]
    assert len(oks) >= 1 and all(e == "q1_conflict" for e in errs), res
    saved = [o for o in oks if o["result"] == "saved"]
    assert len(saved) == 1
    assert all(o["q1_accept"] == saved[0]["q1_accept"] for o in oks)
    res2 = _race(lambda i: actor.rpc("annotation_submit_q2", p_assignment_id=asg["assignment_id"],
                                     p_label_id=asg["order"][0]), 6)
    assert sorted(r[1]["result"] for r in res2) == ["already_saved"] * 5 + ["saved"]
    with connect(db_url) as conn:
        assert conn.execute("select count(*) from annotation.responses where assignment_id = %s",
                            (asg["assignment_id"],)).fetchone()[0] == 1


# ------------------------------------------------------------------ end-of-retention purge

def _study_rows(conn, study_id):
    return {t: conn.execute(f"select count(*) from annotation.{t} where study_id = %s", (study_id,)).fetchone()[0]
            for t in ("studies", "labels", "observations", "candidates", "assignments")}


def test_purge_deletes_one_closed_study_and_keeps_safeguards(db_url, monkeypatch, capsys):
    import study_admin

    keep = make_study(db_url)
    gone = make_study(db_url, n_annotators=2)
    for s in (keep, gone):
        uid = s["users"][0]
        Actor(db_url, uid).rpc("annotation_submit_q1", p_assignment_id=s["assignments"][uid][0]["assignment_id"],
                               p_accept=True)
    with connect(db_url) as conn:  # an open (frozen) study cannot be purged
        with pytest.raises(ValueError, match="close it first"):
            study_admin.purge_study(conn, gone["study_id"])
        conn.rollback()
    monkeypatch.setenv("ATLAS_ANNOTATION_DB_URL", db_url)
    with pytest.raises(SystemExit):  # the study id must be repeated
        study_admin.main(["purge", "--study-id", gone["study_id"], "--confirm", "wrong"])
    study_admin.main(["close", "--study-id", gone["study_id"]])
    study_admin.main(["purge", "--study-id", gone["study_id"], "--confirm", gone["study_id"],
                      "--remove-unused-annotators"])
    out = capsys.readouterr().out
    assert "purged study" in out and "1 responses" in out and "removed pseudonyms" in out
    with connect(db_url) as conn:
        assert set(_study_rows(conn, gone["study_id"]).values()) == {0}
        assert all(_study_rows(conn, keep["study_id"]).values())
        assert conn.execute("select count(*) from annotation.annotators where user_id = any(%s::uuid[])",
                            (gone["users"],)).fetchone()[0] == 0
        assert conn.execute("select count(*) from annotation.responses r join annotation.assignments a"
                            " using (assignment_id) where a.study_id = %s", (keep["study_id"],)).fetchone()[0] == 1
        enabled = conn.execute("select count(*) from pg_trigger where not tgisinternal and tgenabled = 'D'"
                               " and tgrelid::regclass::text like 'annotation.%%'").fetchone()[0]
        assert enabled == 0  # every integrity trigger is active again
    e = admin_err(db_url, "delete from annotation.responses r using annotation.assignments a"
                          " where a.assignment_id = r.assignment_id and a.study_id = %s", (keep["study_id"],))
    assert e.diag.message_primary == "responses_immutable"
