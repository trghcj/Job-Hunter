"""The referral message page, with fake stores and a fake AI client."""

from dataclasses import replace

import pytest
from markupsafe import escape

pytest.importorskip("fastapi")

from jobhunter.drafts import NO_PROFILE, DraftError, JobNotFound  # noqa: E402
from jobhunter.referral import BAD_RELATION, FAILED, LIMIT_REACHED  # noqa: E402
from tests.test_web_drafts import AI, REMINDER, make_client, store  # noqa: E402,F401
from tests.web_fakes import page_csrf, sign_in  # noqa: E402


@pytest.fixture
def client(store):  # noqa: F811
    return make_client(store)


def write(client, job_id=1, relation="college"):
    return client.post(f"/jobs/{job_id}/referral",
                       data={"csrf": page_csrf(client, "/"), "relation": relation},
                       follow_redirects=False)


def test_page_without_profile(client, store):  # noqa: F811
    store.profile = replace(store.profile, text="")
    sign_in(client)
    page = client.get("/jobs/1/referral").text
    assert NO_PROFILE in page and 'action="/jobs/1/referral"' not in page


def test_page_without_message_offers_relations(client):
    sign_in(client)
    page = client.get("/jobs/1/referral").text
    assert "Ask for a referral" in page and 'action="/jobs/1/referral"' in page
    for value, label in (("none", "No connection"), ("college", "Same college"),
                         ("colleague", "Former colleague"),
                         ("friend", "Friend or acquaintance")):
        assert f'value="{value}"' in page and label in page
    assert "Write message" in page and REMINDER in page and "5 a day" in page
    assert "never sends anything on LinkedIn" in page


def test_write_then_page_shows_note_and_message(client, store):  # noqa: F811
    sign_in(client)
    r = write(client)
    assert r.status_code == 303 and r.headers["location"] == "/jobs/1/referral"
    assert store.referral_calls == [(1, AI, "college")]
    page = client.get("/jobs/1/referral").text
    assert 'id="note" name="note" maxlength="300"' in page
    assert "Hi [Name], &lt;b&gt;hello&lt;/b&gt;" in page and "<b>hello</b>" not in page
    assert 'id="message" name="message"' in page and "Would you refer me?" in page
    assert 'data-copy="note"' in page and 'data-copy="message"' in page
    assert 'data-count-for="note"' in page and "Same college" in page
    assert "data-confirm=" in page and '<script src="/static/draft.js"' in page


def test_redo_keeps_chosen_relation_selected(client, store):  # noqa: F811
    sign_in(client)
    write(client, relation="friend")
    page = client.get("/jobs/1/referral").text
    assert '<option value="friend" selected>' in page


@pytest.mark.parametrize("message", [LIMIT_REACHED, FAILED, BAD_RELATION])
def test_error_shown(client, store, message):  # noqa: F811
    sign_in(client)
    store.referral_error = DraftError(message)
    r = write(client)
    assert r.status_code == 200 and str(escape(message)) in r.text


def test_no_ai_client(store):  # noqa: F811
    client = make_client(store, draft_client=lambda: None)
    sign_in(client)
    r = write(client)
    assert r.status_code == 200 and str(escape(FAILED)) in r.text
    assert store.referral_calls == []


def test_save_edits(client, store):  # noqa: F811
    sign_in(client)
    csrf = page_csrf(client, "/")
    data = {"csrf": csrf, "note": "N", "message": "M"}
    assert client.post("/jobs/1/referral/edit", data=data,
                       follow_redirects=False).status_code == 404
    write(client)
    r = client.post("/jobs/1/referral/edit", data=data, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/jobs/1/referral"
    assert store.referral_edits == [(1, "N", "M")]


def test_unknown_job_404(client, store):  # noqa: F811
    sign_in(client)
    assert client.get("/jobs/99/referral").status_code == 404
    assert write(client, 99).status_code == 404
    store.referral_error = JobNotFound("Job not found.")
    assert write(client, 1).status_code == 404


def test_needs_sign_in_and_csrf(client, store):  # noqa: F811
    r = client.get("/jobs/1/referral", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    routes = (("/jobs/1/referral", {"relation": "none"}),
              ("/jobs/1/referral/edit", {"note": "x", "message": "y"}))
    for path, data in routes:
        r = client.post(path, data={"csrf": "x", **data}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
    sign_in(client)
    for path, data in routes:
        assert client.post(path, data={"csrf": "wrong", **data}).status_code == 403
    assert store.referral_calls == [] and store.referral_edits == []


def test_draft_and_prep_pages_link_here(client):
    sign_in(client)
    for path in ("/jobs/1/draft", "/jobs/1/prep"):
        assert 'href="/jobs/1/referral"' in client.get(path).text
