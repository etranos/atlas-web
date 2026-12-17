"""HTTP-level tests against the LOCAL Supabase emulator (fictional data).

They check the request paths the browser uses (auth, RPC, errors, faults).
The emulator itself is only a stand-in: behaviour specific to hosted Supabase
must still be checked there (see README, "Verified vs. untested").
"""

from __future__ import annotations

import http.client
import time
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest

from conftest import Http, connect, make_study, set_password, user_email

pytestmark = pytest.mark.db
PW = "fictional-password-123"


@pytest.fixture
def env(db_url, servers):
    s = make_study(db_url, n_items=3, k=3, raters=2, n_annotators=2)
    srv = servers(s["study_id"])
    for uid in s["users"]:
        set_password(db_url, uid, PW)
    s["emails"] = [user_email(db_url, u) for u in s["users"]]
    return s, srv, Http(srv.api_base)


def get_no_redirect(url: str):
    parts = urlsplit(url)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
    conn.request("GET", parts.path + ("?" + parts.query if parts.query else ""))
    resp = conn.getresponse()
    loc = resp.getheader("Location")
    conn.close()
    return resp.status, loc


# ------------------------------------------------------------------ auth

def test_signup_disabled_and_generic_login_errors(env):
    s, _, h = env
    status, body, _ = h.request("POST", "/auth/v1/signup", {"email": "new@example.org", "password": PW})
    assert status == 422 and body["error_code"] == "signup_disabled"
    wrong_pw = h.request("POST", "/auth/v1/token?grant_type=password", {"email": s["emails"][0], "password": "nope"})
    unknown = h.request("POST", "/auth/v1/token?grant_type=password", {"email": "nobody@example.org", "password": "nope"})
    assert wrong_pw[0] == unknown[0] == 400
    assert wrong_pw[1] == unknown[1]  # no account enumeration


def test_api_key_required(env):
    s, srv, _ = env
    for key in ("", "sb_publishable_wrong"):
        status, body, _ = Http(srv.api_base, key=key).request("POST", "/rest/v1/rpc/annotation_get_task",
                                                              {"p_study_id": s["study_id"]})
        assert status == 401, body


def test_anon_and_bad_tokens_are_rejected(env):
    s, srv, h = env
    status, body = h.rpc(None, "annotation_get_task", p_study_id=s["study_id"])
    assert status == 401 and body["code"] == "42501"
    status, body = h.rpc("not.a.jwt", "annotation_get_task", p_study_id=s["study_id"])
    assert status == 401 and body["code"] == "PGRST301"
    from fake_supabase import sign_jwt

    claims = {"sub": s["users"][0], "role": "authenticated", "aud": "authenticated", "exp": int(time.time()) - 10}
    status, body = h.rpc(sign_jwt(claims, srv.emulator.jwt_secret), "annotation_get_task", p_study_id=s["study_id"])
    assert status == 401 and body["code"] == "PGRST303"
    claims["exp"] = int(time.time()) + 600
    status, body = h.rpc(sign_jwt(claims, "some-other-secret"), "annotation_get_task", p_study_id=s["study_id"])
    assert status == 401 and body["code"] == "PGRST301"  # forged token


def test_service_role_has_no_access_to_the_study_api(env):
    from fake_supabase import DEMO_SECRET_KEY

    s, srv, _ = env
    admin = Http(srv.api_base, key=DEMO_SECRET_KEY)
    status, body = admin.rpc(DEMO_SECRET_KEY, "annotation_get_task", p_study_id=s["study_id"])
    assert status == 403 and body["code"] == "42501"


def test_tables_are_not_exposed_over_rest(env):
    s, _, h = env
    token = h.login(s["emails"][0], PW)["access_token"]
    for path in ("/rest/v1/responses", "/rest/v1/annotation_responses", "/rest/v1/observations?select=*"):
        status, body, _ = h.request("GET", path, token=token)
        assert status == 404 and body["code"] == "PGRST205"
        status, body, _ = h.request("GET", path, token=token, headers={"Accept-Profile": "annotation"})
        assert status == 406 and body["code"] == "PGRST106"


def test_session_refresh_rotation_and_global_logout(env):
    s, _, h = env
    sess = h.login(s["emails"][0], PW)
    status, new, _ = h.request("POST", "/auth/v1/token?grant_type=refresh_token", {"refresh_token": sess["refresh_token"]})
    assert status == 200 and new["refresh_token"] != sess["refresh_token"]
    status, _, _ = h.request("POST", "/auth/v1/token?grant_type=refresh_token", {"refresh_token": sess["refresh_token"]})
    assert status == 400  # old refresh token is single-use
    status, _, _ = h.request("POST", "/auth/v1/logout?scope=global", token=new["access_token"])
    assert status == 204
    status, _, _ = h.request("POST", "/auth/v1/token?grant_type=refresh_token", {"refresh_token": new["refresh_token"]})
    assert status == 400


def test_full_task_flow_and_error_mapping(env, db_url):
    s, _, h = env
    token_a = h.login(s["emails"][0], PW)["access_token"]
    token_b = h.login(s["emails"][1], PW)["access_token"]
    asg = s["assignments"][s["users"][0]][0]
    status, task = h.rpc(token_a, "annotation_get_task", p_study_id=s["study_id"])
    assert status == 200 and task["stage"] == "q1" and task["assignment_id"] == asg["assignment_id"]
    status, body = h.rpc(token_a, "annotation_submit_q2", p_assignment_id=asg["assignment_id"], p_label_id=asg["order"][0])
    assert status == 400 and body["message"] == "q1_required"
    status, body = h.rpc(token_b, "annotation_submit_q1", p_assignment_id=asg["assignment_id"], p_accept=True)
    assert status == 400 and body["message"] == "assignment_not_found"  # B cannot touch A's assignment
    assert h.rpc(token_a, "annotation_submit_q1", p_assignment_id=asg["assignment_id"], p_accept=True)[0] == 200
    status, body = h.rpc(token_a, "annotation_submit_q1", p_assignment_id=asg["assignment_id"], p_accept=False)
    assert status == 400 and body["message"] == "q1_conflict"
    status, body = h.rpc(token_a, "annotation_submit_q1", p_assignment_id="not-a-uuid", p_accept=True)
    assert status == 400 and body["code"] == "22P02"
    status, body = h.rpc(token_a, "annotation_no_such_function")
    assert status == 404 and body["code"] == "PGRST202"
    with connect(db_url) as conn:
        conn.execute("update annotation.annotators set active = false where user_id = %s", (s["users"][1],))
        conn.commit()
    status, body = h.rpc(token_b, "annotation_get_task", p_study_id=s["study_id"])
    assert status == 403 and body["message"] == "annotator_inactive"


# ------------------------------------------------------------------ faults and retries

def _post_expect_drop(h: Http, token: str, fn: str, **args):
    with pytest.raises((OSError, http.client.HTTPException)):
        h.rpc(token, fn, **args)


def test_retry_after_commit_then_drop_is_idempotent(env, db_url):
    s, _, h = env
    token = h.login(s["emails"][0], PW)["access_token"]
    asg = s["assignments"][s["users"][0]][0]
    h.request("POST", "/__dev/faults", {"mode": "commit_then_drop", "match": "annotation_submit_q1"})
    _post_expect_drop(h, token, "annotation_submit_q1", p_assignment_id=asg["assignment_id"], p_accept=True)
    status, body = h.rpc(token, "annotation_submit_q1", p_assignment_id=asg["assignment_id"], p_accept=True)
    assert status == 200 and body["result"] == "already_saved"
    h.request("POST", "/__dev/faults", {"mode": "network", "match": "annotation_submit_q2"})
    _post_expect_drop(h, token, "annotation_submit_q2", p_assignment_id=asg["assignment_id"], p_label_id=asg["order"][1])
    status, body = h.rpc(token, "annotation_submit_q2", p_assignment_id=asg["assignment_id"], p_label_id=asg["order"][1])
    assert status == 200 and body["result"] == "saved"  # the dropped request never reached the database
    h.request("POST", "/__dev/faults", {"mode": "http503", "match": "annotation_get_task"})
    assert h.rpc(token, "annotation_get_task", p_study_id=s["study_id"])[0] == 503
    with connect(db_url) as conn:
        assert conn.execute("select count(*) from annotation.responses where assignment_id = %s",
                            (asg["assignment_id"],)).fetchone()[0] == 1


# ------------------------------------------------------------------ invitations / recovery

def test_invite_link_flow_and_redirect_allowlist(env, db_url):
    from fake_supabase import DEMO_SECRET_KEY

    s, srv, h = env
    admin = Http(srv.api_base, key=DEMO_SECRET_KEY)
    assert Http(srv.api_base).request("POST", "/auth/v1/invite", {"email": "x@example.org"})[0] == 403
    email = f"invitee-{uuid.uuid4().hex[:6]}@example.org"
    status, link, _ = admin.request("POST", "/auth/v1/admin/generate_link",
                                    {"type": "invite", "email": email,
                                     "redirect_to": "https://evil.example/annotation.html"}, token=DEMO_SECRET_KEY)
    assert status == 200, link
    status, loc = get_no_redirect(link["action_link"])
    assert status == 303 and loc.startswith(srv.site_origin + "/annotation.html#")  # not evil.example
    frag = parse_qs(urlsplit(loc).fragment)
    assert frag["type"] == ["invite"] and frag["access_token"][0]
    status, user, _ = h.request("PUT", "/auth/v1/user", {"password": "new-fictional-pw-1"}, token=frag["access_token"][0])
    assert status == 200 and user["email"] == email
    assert h.login(email, "new-fictional-pw-1")["access_token"]
    status, loc = get_no_redirect(link["action_link"])  # links are single-use
    assert status == 303 and "error_code=otp_expired" in loc and "access_token" not in loc
    status, body, _ = admin.request("POST", "/auth/v1/admin/generate_link", {"type": "invite", "email": email},
                                    token=DEMO_SECRET_KEY)
    assert status == 422 and body["error_code"] == "email_exists"


def test_password_recovery_is_neutral(env):
    s, srv, h = env
    before = len(h.request("GET", "/__dev/outbox")[1])
    assert h.request("POST", "/auth/v1/recover", {"email": s["emails"][0]})[0] == 200
    assert h.request("POST", "/auth/v1/recover", {"email": "nobody@example.org"})[0] == 200
    outbox = h.request("GET", "/__dev/outbox")[1]
    assert len(outbox) == before + 1 and outbox[-1]["to"] == s["emails"][0]


def test_cors_only_for_site_origin(env):
    s, srv, _ = env
    parts = urlsplit(srv.api_base)
    for origin, allowed in ((srv.site_origin, True), ("https://evil.example", False)):
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
        conn.request("OPTIONS", "/rest/v1/rpc/annotation_get_task",
                     headers={"Origin": origin, "Access-Control-Request-Method": "POST"})
        resp = conn.getresponse()
        assert (resp.getheader("Access-Control-Allow-Origin") == origin) is allowed
        conn.close()
