"""The interview prep page, with fake stores and a fake AI client."""

import pytest
from markupsafe import escape

pytest.importorskip("fastapi")

from jobhunter.drafts import NO_PROFILE, DraftError, JobNotFound  # noqa: E402
from jobhunter.prep import FAILED, LIMIT_REACHED  # noqa: E402
from tests.test_web_drafts import AI, REMINDER, make_client, store  # noqa: E402,F401
from tests.web_fakes import page_csrf, sign_in  # noqa: E402


@pytest.fixture
def client(store):  # noqa: F811
    return make_client(store)


def write(client, job_id=1):
    return client.post(f"/jobs/{job_id}/prep", data={"csrf": page_csrf(client, "/")},
                       follow_redirects=False)


def test_page_without_profile(client, store):  # noqa: F811
    from dataclasses import replace

    store.profile = replace(store.profile, text="")
    sign_in(client)
    page = client.get("/jobs/1/prep").text
    assert NO_PROFILE in page and 'href="/settings#profile"' in page
    assert 'action="/jobs/1/prep"' not in page


def test_page_without_prep(client):
    sign_in(client)
    page = client.get("/jobs/1/prep").text
    assert "Interview prep" in page and "Backend Engineer" in page
    assert 'action="/jobs/1/prep"' in page and "Write prep" in page
    assert REMINDER in page and "5 a day" in page


def test_write_then_page_groups_questions(client, store):  # noqa: F811
    sign_in(client)
    r = write(client)
    assert r.status_code == 303 and r.headers["location"] == "/jobs/1/prep"
    assert store.prep_calls == [(1, AI)]
    page = client.get("/jobs/1/prep").text
    tech, proj, hr = (page.index(h) for h in ("Technical", "Your projects", "Behavioural and HR"))
    assert tech < proj < hr
    assert "Walk me through JobHunter" in page and "Postgres" in page
    assert "Not on your resume" in page and "Redo" in page and "data-confirm=" in page
    assert 'data-copy="prep-all"' in page and '<script src="/static/draft.js"' in page
    assert "13 Nov 2026, 11:30 AM IST" in page


def test_questions_html_escaped(client):
    sign_in(client)
    write(client)
    page = client.get("/jobs/1/prep").text
    assert "What is &lt;b&gt;an index&lt;/b&gt;?" in page and "<b>an index</b>" not in page


@pytest.mark.parametrize("message", [LIMIT_REACHED, FAILED])
def test_error_shown(client, store, message):  # noqa: F811
    sign_in(client)
    store.prep_error = DraftError(message)
    r = write(client)
    assert r.status_code == 200 and str(escape(message)) in r.text


def test_no_ai_client(store):  # noqa: F811
    client = make_client(store, draft_client=lambda: None)
    sign_in(client)
    r = write(client)
    assert r.status_code == 200 and str(escape(FAILED)) in r.text and store.prep_calls == []


def test_unknown_job_404(client, store):  # noqa: F811
    sign_in(client)
    assert client.get("/jobs/99/prep").status_code == 404
    assert write(client, 99).status_code == 404
    store.prep_error = JobNotFound("Job not found.")
    assert write(client, 1).status_code == 404


def test_needs_sign_in_and_csrf(client, store):  # noqa: F811
    r = client.get("/jobs/1/prep", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = client.post("/jobs/1/prep", data={"csrf": "x"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    sign_in(client)
    assert client.post("/jobs/1/prep", data={"csrf": "wrong"}).status_code == 403
    assert store.prep_calls == []


def test_draft_page_links_to_prep(client):
    sign_in(client)
    assert 'href="/jobs/1/prep"' in client.get("/jobs/1/draft").text
