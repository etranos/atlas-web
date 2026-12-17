"""Browser tests: the real page (docs/annotation.html, as deployed) in Google Chrome via Playwright,
against the LOCAL Supabase emulator and fictional data.

The API must listen on 127.0.0.1:54341 because the page's Content-Security-Policy
only allows that local port (plus 54321 for `supabase start`); the CSP is therefore
enforced in these tests too. Set ATLAS_TEST_API_PORT=54321 to run them while
local_demo.py is using 54341.
"""

from __future__ import annotations

import os
import re
import socket
import uuid
from urllib.parse import urlsplit

import pytest

from conftest import Http, connect, create_user, make_study, set_password, user_email

pytestmark = [pytest.mark.db, pytest.mark.browser]

API_PORT = int(os.environ.get("ATLAS_TEST_API_PORT", "54341"))
assert API_PORT in (54341, 54321), "the page CSP only allows local API ports 54341 and 54321"
PW = "fictional-password-123"
UI_VERSION = "atlas-annotation-ui/1.1.0"
sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"Google Chrome is not available to Playwright: {exc}")
        yield b
        b.close()


@pytest.fixture
def ui(db_url, servers, browser):
    """Factory: (study kwargs) -> UI bound to a fresh study, emulator and browser context."""
    with socket.socket() as sock:
        if sock.connect_ex(("127.0.0.1", API_PORT)) == 0:
            pytest.skip(f"port {API_PORT} is in use (is local_demo.py running? try ATLAS_TEST_API_PORT=54321)")
    contexts = []

    def make(study=None, *, viewport=None, **srv_kw):
        s = study or make_study(db_url, n_items=2, k=3, raters=1, n_annotators=1)
        srv = servers(s["study_id"], api_port=API_PORT, **srv_kw)
        for uid in s["users"]:
            set_password(db_url, uid, PW)
        ctx = browser.new_context(viewport=viewport or {"width": 1280, "height": 900})
        contexts.append(ctx)
        return UI(ctx.new_page(), srv, s, db_url)

    yield make
    for ctx in contexts:
        ctx.close()


def label_text(study, label_id):
    return f"Fictional label {int(label_id[1:]):02d} {study['study_id']}"


class UI:
    def __init__(self, page, srv, study, db_url):
        self.page, self.srv, self.study, self.db_url = page, srv, study, db_url
        self.requests, self.console_errors = [], []
        page.on("request", lambda r: self.requests.append(r.url))
        page.on("console", lambda m: m.type == "error" and self.console_errors.append(m.text))
        page.on("pageerror", lambda e: self.console_errors.append(str(e)))
        self.http = Http(srv.api_base)

    @property
    def url(self):
        return self.srv.site_origin + "/annotation.html"

    def open(self):
        self.page.goto(self.url)
        return self

    def login(self, idx=0, email=None):
        email = email or user_email(self.db_url, self.study["users"][idx])
        self.page.fill("#login-email", email)
        self.page.fill("#login-password", PW)
        self.page.click("#login-submit")

    def q1(self, value):
        self.page.check(f'#q1-form input[name="q1"][value="{value}"]')
        self.page.click("#q1-submit")

    def q2_labels(self):
        return self.page.locator("#q2-options label.choice span").all_inner_texts()

    def responses(self, uid=None):
        uid = uid or self.study["users"][0]
        with connect(self.db_url) as conn:
            return conn.execute(
                "select a.queue_position, r.q1_accept, r.q2_label_id, r.q2_exception_code, r.q1_ui_version"
                " from annotation.responses r join annotation.assignments a using (assignment_id)"
                " where a.user_id = %s order by a.queue_position", (uid,)).fetchall()

    def fault(self, mode, fn, **extra):
        self.http.request("POST", "/__dev/faults", {"mode": mode, "match": fn, **extra})

    def foreign_requests(self):
        allowed = {urlsplit(self.srv.site_origin).netloc, urlsplit(self.srv.api_base).netloc}
        return [u for u in self.requests if urlsplit(u).netloc not in allowed and not u.startswith("data:")]


# ------------------------------------------------------------------ anonymous / configuration

def test_anonymous_visitor_sees_only_the_sign_in_form(ui):
    u = ui().open()
    expect(u.page.locator("#view-login")).to_be_visible()
    expect(u.page.locator("#env-banner")).to_contain_text("FICTIONAL LOCAL DEMO")
    for hidden in ("#view-task", "#view-done", "#view-set-password", "#session-bar"):
        expect(u.page.locator(hidden)).to_be_hidden()
    html = u.page.content()
    for item in u.study["items"]:
        assert f"Fictional summary {item['item_id'][1:]}" not in html
    assert u.page.evaluate("Object.keys(localStorage)") == []
    assert u.foreign_requests() == [] and not any("googletagmanager" in r for r in u.requests)
    assert u.page.locator('meta[name="robots"]').get_attribute("content").startswith("noindex")
    assert u.console_errors == []


@pytest.mark.parametrize("config, message", [
    ('{"supabaseUrl":"","supabasePublishableKey":"","studyId":"","environment":"production"}',
     "missing or invalid"),
    ('{"supabaseUrl":"http://127.0.0.1:54341","supabasePublishableKey":"sb_secret_abc","studyId":"atlas-demo",'
     '"environment":"local-demo"}', "secret/service-role key must never be used"),
    ('{"supabaseUrl":"http://example.supabase.co","supabasePublishableKey":"sb_publishable_x","studyId":"atlas-demo",'
     '"environment":"production"}', "must use HTTPS"),
])
def test_bad_configuration_is_refused(ui, config, message):
    u = ui()
    u.page.route("**/annotation/annotation-config.js", lambda route: route.fulfill(
        status=200, content_type="text/javascript", body=f"window.ATLAS_ANNOTATION_CONFIG = Object.freeze({config});"))
    u.open()
    expect(u.page.locator("#view-config-error")).to_be_visible()
    expect(u.page.locator("#config-error-text")).to_contain_text(message)
    expect(u.page.locator("#view-login")).to_be_hidden()
    assert not any(r.startswith(u.srv.api_base) for r in u.requests)  # never calls the API


def test_wrong_password_and_not_enrolled(ui, db_url):
    u = ui().open()
    u.page.fill("#login-email", user_email(db_url, u.study["users"][0]))
    u.page.fill("#login-password", "wrong-password")
    u.page.click("#login-submit")
    expect(u.page.locator("#alert-text")).to_contain_text("Sign-in failed. Please check your email address and password.")
    with connect(db_url) as conn:
        outsider = create_user(conn, f"outsider-{uuid.uuid4().hex[:6]}@example.org")
        conn.commit()
    set_password(db_url, outsider, PW)
    u.login(email=user_email(db_url, outsider))
    expect(u.page.locator("#view-done")).to_be_visible()
    expect(u.page.locator("#done-text")).to_contain_text("not enrolled in this study")


# ------------------------------------------------------------------ the annotation flow

def test_annotate_resume_and_complete(ui):
    u = ui().open()
    s, uid = u.study, u.study["users"][0]
    a1, a2 = s["assignments"][uid]
    u.login()
    expect(u.page.locator("#q1-form")).to_be_visible()
    expect(u.page.locator("#session-bar")).to_be_visible()
    expect(u.page.locator("#q1-label")).to_have_text(label_text(s, a1["item"]["atlas"]))
    expect(u.page.locator("#progress-text")).to_have_text("Item 1 of 2 · 0 completed")
    expect(u.page.locator("#q2-form")).to_be_hidden()
    expect(u.page.locator("#q1-submit")).to_be_disabled()  # no answer chosen yet
    assert u.page.locator("#q2-options label").count() == 0  # candidates are not even in the DOM at Q1
    u.q1("no")
    expect(u.page.locator("#q2-form")).to_be_visible()
    expect(u.page.locator("#q1-form")).to_be_hidden()
    expect(u.page.locator("#status")).to_have_text("Answer saved.")
    assert u.q2_labels() == [label_text(s, lid) for lid in a1["order"]]
    expect(u.page.locator("#q2-submit")).to_be_disabled()

    u.page.reload()  # resume: same stage, same frozen order, no new login needed
    expect(u.page.locator("#q2-form")).to_be_visible()
    assert u.q2_labels() == [label_text(s, lid) for lid in a1["order"]]
    expect(u.page.locator("#q1-label")).not_to_be_visible()

    u.page.check(f'#q2-form input[value="label:{a1["order"][1]}"]')
    u.page.click("#q2-submit")
    expect(u.page.locator("#progress-text")).to_have_text("Item 2 of 2 · 1 completed")
    expect(u.page.locator("#q1-label")).to_have_text(label_text(s, a2["item"]["atlas"]))
    u.q1("yes")
    expect(u.page.locator("#q2-form")).to_be_visible()
    u.page.check('#q2-form input[value="exception:none_of_these"]')
    u.page.click("#q2-submit")
    expect(u.page.locator("#view-done")).to_be_visible()
    expect(u.page.locator("#done-heading")).to_have_text("All assigned items are complete")
    expect(u.page.locator("#done-heading")).to_be_focused()

    assert u.responses() == [(1, False, a1["order"][1], None, UI_VERSION),
                             (2, True, None, "none_of_these", UI_VERSION)]
    assert u.foreign_requests() == [] and u.console_errors == []
    u.page.reload()
    expect(u.page.locator("#view-done")).to_be_visible()


def test_logout_and_login_again_resumes(ui):
    u = ui().open()
    a1 = u.study["assignments"][u.study["users"][0]][0]
    u.login()
    u.q1("yes")
    expect(u.page.locator("#q2-form")).to_be_visible()
    u.page.click("#logout-btn")
    expect(u.page.locator("#view-login")).to_be_visible()
    expect(u.page.locator("#status")).to_contain_text("You have signed out")
    expect(u.page.locator("#view-task")).to_be_hidden()
    assert not [k for k in u.page.evaluate("Object.keys(localStorage)") if "auth-token" in k]
    u.login()
    expect(u.page.locator("#q2-form")).to_be_visible()
    assert u.q2_labels() == [label_text(u.study, lid) for lid in a1["order"]]


# ------------------------------------------------------------------ failures and retries

def test_network_failure_keeps_selection_and_retry_saves_once(ui):
    u = ui().open()
    u.login()
    expect(u.page.locator("#q1-form")).to_be_visible()
    u.fault("network", "annotation_submit_q1")
    u.q1("yes")
    expect(u.page.locator("#alert-text")).to_contain_text("could not be saved because the connection to the server failed")
    expect(u.page.locator('#q1-form input[value="yes"]')).to_be_checked()
    expect(u.page.locator("#q1-submit")).to_be_enabled()
    u.page.click("#q1-submit")
    expect(u.page.locator("#q2-form")).to_be_visible()
    expect(u.page.locator("#alert")).to_be_hidden()

    # The server commits, then the connection drops before the browser sees the reply.
    a1 = u.study["assignments"][u.study["users"][0]][0]
    u.fault("commit_then_drop", "annotation_submit_q2")
    u.page.check(f'#q2-form input[value="label:{a1["order"][0]}"]')
    u.page.click("#q2-submit")
    expect(u.page.locator("#alert-text")).to_contain_text("could not be saved")
    expect(u.page.locator(f'#q2-form input[value="label:{a1["order"][0]}"]')).to_be_checked()
    u.page.click("#q2-submit")
    expect(u.page.locator("#status")).to_have_text("This answer had already been saved.")
    expect(u.page.locator("#progress-text")).to_have_text("Item 2 of 2 · 1 completed")
    assert u.responses() == [(1, True, a1["order"][0], None, UI_VERSION)]


def test_server_error_while_loading_offers_reload(ui):
    u = ui().open()
    u.fault("http503", "annotation_get_task")
    u.login()
    expect(u.page.locator("#alert-text")).to_contain_text("could not be loaded")
    expect(u.page.locator("#alert-reload")).to_be_visible()
    u.page.click("#alert-reload")
    expect(u.page.locator("#q1-form")).to_be_visible()


def test_double_submission_creates_one_response(ui):
    u = ui().open()
    u.login()
    expect(u.page.locator("#q1-form")).to_be_visible()
    u.fault("delay", "annotation_submit_q1", delay_ms=1500)
    u.page.check('#q1-form input[value="no"]')
    u.page.dblclick("#q1-submit")
    u.page.dispatch_event("#q1-form", "submit")  # e.g. Enter pressed while saving
    expect(u.page.locator("#q1-submit")).to_be_disabled()
    expect(u.page.locator("#q2-form")).to_be_visible(timeout=10000)
    calls = [e for e in u.srv.emulator.rpc_log if e["fn"] == "annotation_submit_q1"]
    assert len(calls) == 1, calls
    assert [r[:2] for r in u.responses()] == [(1, False)]


def test_expired_session_returns_to_sign_in_and_keeps_selection(ui):
    u = ui().open()
    u.login()
    expect(u.page.locator("#q1-form")).to_be_visible()
    u.page.check('#q1-form input[value="yes"]')
    # Invalidate the session server-side: refresh tokens revoked, access token no longer verifiable.
    u.srv.emulator.revoke_user_sessions(u.study["users"][0])
    u.srv.emulator.jwt_secret = "rotated-" + uuid.uuid4().hex
    u.page.click("#q1-submit")
    expect(u.page.locator("#view-login")).to_be_visible()
    expect(u.page.locator("#status")).to_contain_text(re.compile("session has (expired|ended)"))
    assert u.responses() == []
    u.login()
    expect(u.page.locator("#q1-form")).to_be_visible()
    expect(u.page.locator('#q1-form input[value="yes"]')).to_be_checked()  # unsaved choice restored
    u.page.click("#q1-submit")
    expect(u.page.locator("#q2-form")).to_be_visible()
    assert [r[:2] for r in u.responses()] == [(1, True)]


def test_answer_from_another_window_is_not_overwritten(ui, db_url):
    from conftest import Actor

    u = ui().open()
    u.login()
    expect(u.page.locator("#q1-form")).to_be_visible()
    a1 = u.study["assignments"][u.study["users"][0]][0]
    Actor(db_url, u.study["users"][0]).rpc("annotation_submit_q1", p_assignment_id=a1["assignment_id"], p_accept=False)
    u.q1("yes")  # this window still shows Q1
    expect(u.page.locator("#alert-text")).to_contain_text("A different answer to this question had already been saved")
    expect(u.page.locator("#q2-form")).to_be_visible()  # resynchronised to the current stage
    assert [r[:2] for r in u.responses()] == [(1, False)]


# ------------------------------------------------------------------ accessibility / devices / links

def test_keyboard_only_flow(ui):
    u = ui().open()
    page = u.page
    a1 = u.study["assignments"][u.study["users"][0]][0]

    def tab_to(predicate_js, limit=40):
        for _ in range(limit):
            page.keyboard.press("Tab")
            if page.evaluate(predicate_js):
                return
        raise AssertionError(f"could not reach element with Tab: {predicate_js}")

    tab_to("document.activeElement.id === 'login-email'")
    page.keyboard.type(user_email(u.db_url, u.study["users"][0]))
    page.keyboard.press("Tab")
    page.keyboard.type(PW)
    page.keyboard.press("Enter")
    expect(page.locator("#item-heading")).to_be_focused()
    tab_to("document.activeElement.name === 'q1'")
    page.keyboard.press("Space")
    tab_to("document.activeElement.id === 'q1-submit'")
    page.keyboard.press("Enter")
    expect(page.locator("#q2-form")).to_be_visible()
    assert page.evaluate("document.activeElement.name") == "q2"  # focus moved to the first option
    page.keyboard.press("ArrowDown")
    tab_to("document.activeElement.id === 'q2-submit'")
    page.keyboard.press("Enter")
    expect(page.locator("#progress-text")).to_have_text("Item 2 of 2 · 1 completed")
    # Space on the first radio of the Yes/No group selects "Yes"; ArrowDown selects the 2nd candidate.
    assert u.responses() == [(1, True, a1["order"][1], None, UI_VERSION)]


def test_small_screen_has_no_horizontal_scrolling(ui):
    u = ui(viewport={"width": 360, "height": 740}).open()
    no_overflow = "document.documentElement.scrollWidth <= window.innerWidth"
    expect(u.page.locator("#view-login")).to_be_visible()
    assert u.page.evaluate(no_overflow)
    u.login()
    u.q1("no")
    expect(u.page.locator("#q2-form")).to_be_visible()
    assert u.page.evaluate(no_overflow)


def test_recovery_link_sets_password_and_link_is_single_use(ui, db_url):
    from fake_supabase import DEMO_SECRET_KEY

    u = ui()
    email = user_email(db_url, u.study["users"][0])
    admin = Http(u.srv.api_base, key=DEMO_SECRET_KEY)
    status, link, _ = admin.request("POST", "/auth/v1/admin/generate_link",
                                    {"type": "recovery", "email": email, "redirect_to": u.url}, token=DEMO_SECRET_KEY)
    assert status == 200, link
    u.page.goto(link["action_link"])
    expect(u.page.locator("#view-set-password")).to_be_visible()
    assert "access_token" not in u.page.url  # supabase-js consumed and removed the fragment
    u.page.fill("#setpw-1", "short")
    u.page.fill("#setpw-2", "short")
    u.page.click("#setpw-submit")  # blocked by the browser's own minlength validation
    expect(u.page.locator("#view-set-password")).to_be_visible()
    assert u.page.evaluate("document.getElementById('setpw-1').validity.valid") is False
    u.page.fill("#setpw-1", "a-new-fictional-password")
    u.page.fill("#setpw-2", "a-different-fictional-pw")
    u.page.click("#setpw-submit")
    expect(u.page.locator("#alert-text")).to_contain_text("The two passwords do not match.")
    u.page.fill("#setpw-1", "a-new-fictional-password")
    u.page.fill("#setpw-2", "a-new-fictional-password")
    u.page.click("#setpw-submit")
    expect(u.page.locator("#q1-form")).to_be_visible()
    assert u.http.login(email, "a-new-fictional-password")["access_token"]

    u.page.click("#logout-btn")
    expect(u.page.locator("#view-login")).to_be_visible()
    u.page.goto(link["action_link"])  # the same link again
    expect(u.page.locator("#view-login")).to_be_visible()
    expect(u.page.locator("#status")).to_contain_text("link is invalid or has expired")


# ------------------------------------------------------------------ layout and wording
def test_instructions_open_above_item_and_summary_highlighted(ui):
    u = ui().open()
    page = u.page
    expect(page.locator("#instructions")).to_be_hidden()          # not shown before sign-in
    u.login()
    expect(page.locator("#q1-form")).to_be_visible()
    instructions = page.locator("#instructions")
    expect(instructions).to_be_visible()
    assert instructions.evaluate("el => el.open"), "instructions must be expanded by default"
    box = lambda sel: page.locator(sel).bounding_box()  # noqa: E731
    assert box("#instructions")["y"] + box("#instructions")["height"] <= box(".item-card")["y"]
    assert box("#instructions")["y"] < box(".question-panel")["y"]
    # First item: focus is on the item heading, but the page stays at the top with the instructions.
    expect(page.locator("#item-heading")).to_be_focused()
    assert page.evaluate("window.scrollY") == 0
    # The summary is a bold, tinted box, distinct from the label box.
    style = page.locator("#item-summary").evaluate(
        "el => { const s = getComputedStyle(el); return [s.fontWeight, s.backgroundColor]; }")
    label_bg = page.locator(".label-under-review").evaluate("el => getComputedStyle(el).backgroundColor")
    assert int(style[0]) >= 700 and style[1] not in ("rgba(0, 0, 0, 0)", "transparent", label_bg), (style, label_bg)
    # No instruction tells annotators not to open the URL; the note about change over time is there.
    text = page.locator("body").inner_text().lower()
    assert "not visit" not in text and "do not open" not in text
    assert "may look different today" in instructions.inner_text()
    # Collapsing persists while annotating and across reloads (one localStorage key).
    page.locator("#instructions > summary").click()
    assert not instructions.evaluate("el => el.open")
    u.q1("yes")
    expect(page.locator("#q2-form")).to_be_visible()
    assert not instructions.evaluate("el => el.open")
    page.reload()
    expect(page.locator("#q2-form")).to_be_visible()
    assert not instructions.evaluate("el => el.open")
    assert page.evaluate("localStorage.getItem('atlas-annotation.instructions')") == "collapsed"
    # Re-opening forgets the preference: open again after the next reload.
    page.locator("#instructions > summary").click()
    for _ in range(50):  # the page CSP blocks wait_for_function's eval, so poll instead
        if page.evaluate("localStorage.getItem('atlas-annotation.instructions')") is None:
            break
        page.wait_for_timeout(100)
    page.reload()
    expect(page.locator("#q2-form")).to_be_visible()
    assert instructions.evaluate("el => el.open")
    # The privacy notice mentions what the page keeps in the browser.
    assert "collapsed the instructions" in page.locator("#privacy").text_content()
