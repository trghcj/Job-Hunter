"""Following companies on My jobs and Settings, with fake stores."""

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from jobhunter.web.app import create_app  # noqa: E402
from tests.test_web_app import FakeStore  # noqa: E402
from tests.test_web_jobs import FakeJobs  # noqa: E402
from tests.web_fakes import FakeAccounts, FakeVerifier, app_settings, page_csrf, sign_in  # noqa: E402,E501


@pytest.fixture
def store():
    return FakeStore()


@pytest.fixture
def client(store):
    return TestClient(create_app(store_factory=lambda uid: store, jobs_store=FakeJobs(),
                                 verifier=FakeVerifier(), accounts=FakeAccounts(),
                                 settings=app_settings()))


def test_card_has_follow_button(client):
    sign_in(client)
    page = client.get("/").text
    assert 'action="/jobs/1/follow"' in page and "☆ Follow company" in page
    assert "★ Following" not in page


def test_follow_from_card_marks_every_card_of_that_company(client, store):
    sign_in(client)
    r = client.post("/jobs/1/follow", data={"csrf": page_csrf(client, "/"), "tab": "saved"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/?tab=saved"
    assert store.followed == ("Acme",)
    page = client.get("/").text  # both fake cards are Acme
    assert page.count('<span class="badge follow">★ Following</span>') == 2
    assert "★ Unfollow" in page
    client.post("/jobs/1/follow", data={"csrf": page_csrf(client, "/")})
    assert store.followed == ()


def test_follow_unknown_job_404(client):
    sign_in(client)
    r = client.post("/jobs/99/follow", data={"csrf": page_csrf(client, "/")})
    assert r.status_code == 404


def test_settings_lists_and_adds_and_removes(client, store):
    sign_in(client)
    page = client.get("/settings").text
    assert 'id="following"' in page and "You don't follow any companies yet." in page
    token = page_csrf(client)
    r = client.post("/companies/follow", data={"csrf": token, "name": "Zeta <Labs>"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings#following"
    page = client.get("/settings").text
    assert "Zeta &lt;Labs&gt;" in page and 'action="/companies/unfollow"' in page
    client.post("/companies/unfollow", data={"csrf": token, "name": "zeta <labs>"})
    assert store.followed == ()


def test_routes_need_sign_in_and_csrf(client, store):
    routes = (("/jobs/1/follow", {}), ("/companies/follow", {"name": "A"}),
              ("/companies/unfollow", {"name": "A"}))
    for path, data in routes:
        r = client.post(path, data={"csrf": "x", **data}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
    sign_in(client)
    for path, data in routes:
        assert client.post(path, data={"csrf": "wrong", **data}).status_code == 403
    assert store.followed == ()
