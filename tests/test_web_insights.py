"""The Insights page: skill gaps from your current matches."""

from dataclasses import replace

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from jobhunter.web.app import create_app  # noqa: E402
from tests.test_web_app import FakeStore  # noqa: E402
from tests.test_web_jobs import FakeJobs  # noqa: E402
from tests.web_fakes import FakeAccounts, FakeVerifier, app_settings, sign_in  # noqa: E402


@pytest.fixture
def store():
    s = FakeStore()
    s.profile = replace(s.profile, text="Python, SQL", skills=("Python", "SQL"))
    return s


@pytest.fixture
def jobs():
    return FakeJobs()


@pytest.fixture
def client(store, jobs):
    app = create_app(store_factory=lambda uid: store, jobs_store=jobs, verifier=FakeVerifier(),
                     accounts=FakeAccounts(), settings=app_settings())
    return TestClient(app)


def test_nav_has_insights(client):
    sign_in(client)
    assert '<a href="/insights"' in client.get("/").text
    assert 'href="/insights" aria-current="page"' in client.get("/insights").text


def test_skill_gaps_and_strengths(client):
    sign_in(client)
    page = client.get("/insights").text
    assert "Skills to add or learn" in page and "Your strongest skills" in page
    assert "AWS" in page and "in 2 of 3 matches" in page and "67%" in page
    assert "Docker" in page and "in 1 of 3 matches" in page
    assert page.index("AWS") < page.index("Docker")
    gaps = page[page.index("Skills to add or learn"):page.index("Your strongest skills")]
    assert 'style="width: 100%"' in gaps and 'style="width: 50%"' in gaps  # scaled to the top
    strong = page[page.index("Your strongest skills"):]
    assert "Python" in strong and "in 2 of 3 matches" in strong


def test_needs_a_resume(client, store):
    store.profile = replace(store.profile, text="", skills=())
    sign_in(client)
    page = client.get("/insights").text
    assert "Upload your resume" in page and 'href="/settings#profile"' in page
    assert "Skills to add or learn" not in page


def test_no_matches_with_skills(client, jobs):
    jobs.skills = [None, []]
    sign_in(client)
    page = client.get("/insights").text
    assert "No matches with listed skills yet" in page


def test_nothing_missing(client, jobs):
    jobs.skills = [["Python"], ["SQL", "python"]]
    sign_in(client)
    assert "Your resume covers every skill your matches ask for" in client.get("/insights").text


def test_skill_names_escaped(client, jobs):
    jobs.skills = [["<b>Rust</b>"]]
    sign_in(client)
    page = client.get("/insights").text
    assert "&lt;b&gt;Rust&lt;/b&gt;" in page and "<b>Rust</b>" not in page


def test_insights_needs_sign_in(client):
    r = client.get("/insights", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


# ---- what these jobs pay (salary view)

PAY = [("Python Developer", "Pune", f"₹{n}L a year") for n in (4, 6, 8, 10)] + [
    ("Backend Engineer", "Bengaluru", "₹12L a year"), ("Dev", None, "$5k/month")]


def test_salary_card(client, store, jobs):
    store.form = replace(store.form, titles=["Python Developer"])
    jobs.salaries = PAY
    sign_in(client)
    page = client.get("/insights").text
    assert "What these jobs pay" in page
    assert "All your matching jobs" in page and "median ₹8L" in page
    assert "₹6L–₹10L" in page and "from 5 jobs" in page  # middle half of 4, 6, 8, 10, 12
    assert "Python Developer" in page and "Pune" in page
    assert "5 of 6 listed salaries" in page  # the dollar one is left out


def test_salary_card_without_enough_data(client, jobs):
    jobs.salaries = PAY[:2]
    sign_in(client)
    page = client.get("/insights").text
    assert "What these jobs pay" in page and "Not enough salaries yet" in page


def test_salary_card_shown_without_a_resume(client, store, jobs):
    store.profile = replace(store.profile, text="", skills=())
    jobs.salaries = PAY
    sign_in(client)
    page = client.get("/insights").text
    assert "Upload your resume first" in page and "median ₹8L" in page
