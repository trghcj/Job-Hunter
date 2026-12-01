"""My jobs page routes, with fake stores."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from jobhunter.web.app import create_app  # noqa: E402
from jobhunter.web.jobs_store import JobCard  # noqa: E402
from tests.test_web_app import FakeStore  # noqa: E402
from tests.web_fakes import FakeAccounts, FakeVerifier, app_settings, page_csrf, sign_in  # noqa: E402,E501


def card(job_id, title="Backend Engineer", status="new", url="https://jobs.example.com/1"):
    return JobCard(job_id, title, "Acme", "Pune", "hybrid", "adzuna",
                   datetime(2026, 11, 10, tzinfo=UTC), url, status, 1.0)


class FakeJobs:
    def __init__(self):
        self.cards = {"matches": [card(1), card(2, "AI Engineer")], "saved": [], "applied": []}
        self.changes = []
        self.asked = []
        self.fits = []

    searches: list = []

    def list(self, user_id, tab, limit=100, fit=None, q=None, sort=None):
        self.asked.append((user_id, tab))
        self.fits.append(fit)
        self.searches = self.searches + [(tab, q, sort)]
        return self.cards[tab]

    def counts(self, user_id):
        return {tab: len(cards) for tab, cards in self.cards.items()}

    today = 3

    def new_today(self, user_id):
        return self.today

    skills = [["Python", "AWS"], ["Python", "Docker"], ["AWS"]]

    def match_skills(self, user_id):
        return self.skills

    salaries: list = []

    def match_salaries(self, user_id):
        return self.salaries

    notes: list = []

    def set_note(self, user_id, job_id, note):
        if job_id not in (1, 2):
            return False
        self.notes = self.notes + [(user_id, job_id, note)]
        return True

    def set_status(self, user_id, job_id, status):
        allowed = ("new", "saved", "hidden", "applied", "interviewing", "offer", "rejected")
        if job_id not in (1, 2) or status not in allowed:
            return False
        self.changes.append((user_id, job_id, status))
        return True


@pytest.fixture
def jobs():
    return FakeJobs()


@pytest.fixture
def client(jobs):
    app = create_app(store_factory=lambda uid: FakeStore(), jobs_store=jobs,
                     verifier=FakeVerifier(), accounts=FakeAccounts(), settings=app_settings())
    return TestClient(app)


def test_my_jobs_lists_matches(client, jobs):
    sign_in(client)
    page = client.get("/").text
    assert "Backend Engineer" in page and "AI Engineer" in page and "Acme" in page
    assert jobs.asked[-1] == (1, "matches")


def test_tabs(client, jobs):
    sign_in(client)
    client.get("/?tab=saved")
    assert jobs.asked[-1] == (1, "saved")
    client.get("/?tab=bogus")
    assert jobs.asked[-1] == (1, "matches")


def test_set_status(client, jobs):
    sign_in(client)
    token = page_csrf(client, "/")
    r = client.post("/jobs/2/status", data={"csrf": token, "status": "saved", "tab": "matches"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/?tab=matches"
    assert jobs.changes == [(1, 2, "saved")]


def test_status_on_someone_elses_private_job_is_404(client, jobs):
    sign_in(client)
    token = page_csrf(client, "/")
    r = client.post("/jobs/77/status", data={"csrf": token, "status": "saved"})
    assert r.status_code == 404 and jobs.changes == []


def test_invalid_status_is_404(client, jobs):
    sign_in(client)
    token = page_csrf(client, "/")
    assert client.post("/jobs/1/status", data={"csrf": token, "status": "x"}).status_code == 404


def test_status_needs_csrf_and_sign_in(client, jobs):
    r = client.post("/jobs/1/status", data={"status": "saved"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    sign_in(client)
    assert client.post("/jobs/1/status", data={"csrf": "forged", "status": "saved"}
                       ).status_code == 403
    assert jobs.changes == []


def test_my_jobs_empty_state(client, jobs):
    jobs.cards["matches"] = []
    sign_in(client)
    page = client.get("/").text
    assert "Add the job titles you want on Settings" in page and 'href="/settings"' in page


def test_job_links_open_in_new_tab_with_noopener(client):
    sign_in(client)
    page = client.get("/").text
    assert 'href="https://jobs.example.com/1" target="_blank" rel="noopener noreferrer"' in page


def test_non_http_job_links_not_rendered_as_links(client, jobs):
    jobs.cards["matches"] = [card(1, url="javascript:alert(1)")]
    sign_in(client)
    assert 'href="javascript:' not in client.get("/").text


def test_matches_show_level_and_reason(jobs):
    from dataclasses import replace

    from jobhunter.web.store import ProfileView

    jobs.cards["matches"] = [replace(card(1), level="strong",
                                     reason="Matches <b>Python</b> · Missing AWS")]
    store = FakeStore()
    store.profile = ProfileView("Python", ("Python",), False, "good", None)
    app = create_app(store_factory=lambda uid: store, jobs_store=jobs,
                     verifier=FakeVerifier(), accounts=FakeAccounts(), settings=app_settings())
    client = TestClient(app)
    sign_in(client)
    page = client.get("/").text
    assert "Strong fit" in page and "fit-strong" in page
    assert "Matches &lt;b&gt;Python&lt;/b&gt; · Missing AWS" in page
    assert "Upload your resume to rank jobs by fit." not in page


def test_matches_hint_without_profile(client):
    sign_in(client)
    assert "Upload your resume to rank jobs by fit." in client.get("/").text


# ---- tab counts, fit chips and when you saved / applied

def test_tabs_show_counts(client, jobs):
    jobs.cards["saved"] = [card(3, status="saved")]
    sign_in(client)
    page = client.get("/").text
    assert '<span class="count">2</span>' in page and '<span class="count">1</span>' in page
    assert '<span class="count">0</span>' in page


def test_fit_chips_on_matches(client, jobs, monkeypatch):
    monkeypatch.setattr(FakeStore, "profile", replace(FakeStore.profile, text="Python"))
    sign_in(client)
    page = client.get("/").text
    assert 'href="/?tab=matches&amp;fit=strong"' in page
    assert 'href="/?tab=matches&amp;fit=good"' in page
    assert jobs.fits[-1] is None
    page = client.get("/?fit=strong").text
    assert jobs.fits[-1] == "strong" and 'aria-current="true"' in page
    client.get("/?fit=bogus")
    assert jobs.fits[-1] is None
    assert "fit=strong" not in client.get("/?tab=saved").text


def test_fit_chip_empty_state(client, jobs):
    jobs.cards["matches"] = []
    sign_in(client)
    page = client.get("/?fit=strong").text
    assert "No strong fits right now" in page and 'href="/?tab=matches"' in page


def test_saved_and_applied_show_when(client, jobs):
    now = datetime.now(UTC)
    jobs.cards["applied"] = [replace(card(1, status="applied"), status_at=now - timedelta(days=3))]
    jobs.cards["saved"] = [replace(card(2, status="saved"), status_at=now),
                           replace(card(4, status="saved"), status_at=now - timedelta(days=1))]
    sign_in(client)
    assert "Applied 3 days ago" in client.get("/?tab=applied").text
    page = client.get("/?tab=saved").text
    assert "Saved today" in page and "Saved yesterday" in page


def test_no_fit_chips_without_resume(client):
    sign_in(client)
    assert "fit=strong" not in client.get("/").text


def test_fit_chip_label_escaped_once(client, monkeypatch):
    monkeypatch.setattr(FakeStore, "profile", replace(FakeStore.profile, text="Python"))
    sign_in(client)
    page = client.get("/").text
    assert "Good fit &amp; up" in page and "&amp;amp;" not in page


def test_days_ago_uses_india_dates():
    from jobhunter.web.app import days_ago

    now = datetime(2026, 11, 14, 3, 0, tzinfo=UTC)                              # 8:30 AM IST
    assert days_ago(datetime(2026, 11, 13, 18, 40, tzinfo=UTC), now) == "today"      # 00:10 IST
    assert days_ago(datetime(2026, 11, 13, 18, 0, tzinfo=UTC), now) == "yesterday"   # 23:30 IST
    assert days_ago(datetime(2026, 11, 10, 6, 0, tzinfo=UTC), now) == "4 days ago"
    assert days_ago(None, now) == ""



# ---- the friendlier look: greeting, today's count, fit meter

def test_greeting_by_india_time():
    from jobhunter.web.app import greeting

    at = lambda h, m=0: datetime(2026, 11, 14, h, m, tzinfo=UTC)  # noqa: E731
    assert greeting(at(1, 30), "Divyansh Singh") == "Good morning, Divyansh"   # 07:00 IST
    assert greeting(at(7, 0), "Divyansh") == "Good afternoon, Divyansh"        # 12:30 IST
    assert greeting(at(12, 0), "Asha") == "Good evening, Asha"                 # 17:30 IST
    assert greeting(at(20, 0), None) == "Hello"                                # 01:30 IST


def test_my_jobs_greets_with_todays_count(client, jobs):
    sign_in(client)
    page = client.get("/").text
    assert ", Owner" in page and "3 new matches today" in page
    jobs.today = 1
    assert "1 new match today" in client.get("/").text
    jobs.today = 0
    assert "No new matches yet today" in client.get("/").text


def test_fit_meter_on_cards(client, jobs):
    jobs.cards["matches"] = [replace(card(1), level="strong", reason="Matches Python",
                                     score=0.823),
                             replace(card(2), level=None, score=1.0)]
    sign_in(client)
    page = client.get("/").text
    assert 'class="card job fit-strong"' in page
    assert 'style="width: 82%"' in page and "82% match" in page
    assert page.count('class="meter') == 1  # no meter without a fit level



# ---- Gemini's picks

def test_gemini_tag_and_ai_chip(client, jobs, monkeypatch):
    monkeypatch.setattr(FakeStore, "profile", replace(FakeStore.profile, text="Python"))
    jobs.cards["matches"] = [replace(card(1), level="strong", reason="Fits", score=0.8,
                                     ai_fit=4),
                             replace(card(2), level="good", reason="Ok", score=0.6)]
    sign_in(client)
    page = client.get("/").text
    assert page.count('class="badge ai"') == 1 and "Gemini 4/5" in page
    assert 'href="/?tab=matches&amp;fit=ai"' in page and "AI picks" in page
    client.get("/?fit=ai")
    assert jobs.fits[-1] == "ai"


def test_ai_picks_empty_state(client, jobs):
    jobs.cards["matches"] = []
    sign_in(client)
    page = client.get("/?fit=ai").text
    assert "No AI picks yet" in page and "Let Gemini review" in page



# ---- application tracker on the Applied tab

def _applied(jobs, status="applied", note=None):
    now = datetime.now(UTC)
    jobs.cards["applied"] = [replace(card(1, status=status), status_at=now - timedelta(days=3),
                                     note=note)]


def test_applied_tab_has_tracker_form(client, jobs):
    _applied(jobs, "interviewing", note="Round 2 <Friday>")
    sign_in(client)
    page = client.get("/?tab=applied").text
    assert 'action="/jobs/1/track"' in page
    assert '<option value="interviewing" selected>Interviewing</option>' in page
    assert '<option value="offer">Offer</option>' in page
    assert 'value="Round 2 &lt;Friday&gt;"' in page
    assert "Interviewing · updated 3 days ago" in page
    assert 'name="status" value="applied"' not in page  # no "Applied" button on this tab


def test_track_changes_stage_and_note(client, jobs):
    sign_in(client)
    csrf = page_csrf(client, "/")
    r = client.post("/jobs/1/track", data={"csrf": csrf, "stage": "interviewing",
                                           "current": "applied", "note": "HR call"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/?tab=applied"
    assert jobs.changes == [(1, 1, "interviewing")] and jobs.notes == [(1, 1, "HR call")]


def test_track_same_stage_saves_only_the_note(client, jobs):
    sign_in(client)
    client.post("/jobs/1/track", data={"csrf": page_csrf(client, "/"), "stage": "applied",
                                       "current": "applied", "note": "Sent a follow-up"})
    assert jobs.changes == [] and jobs.notes == [(1, 1, "Sent a follow-up")]


def test_track_rejects_unknown_stage_and_job(client, jobs):
    sign_in(client)
    csrf = page_csrf(client, "/")
    for job_id, stage in ((1, "hired!"), (1, "hidden"), (99, "offer")):
        r = client.post(f"/jobs/{job_id}/track", data={"csrf": csrf, "stage": stage,
                                                       "current": "applied", "note": ""})
        assert r.status_code == 404
    assert jobs.changes == [] and jobs.notes == []


def test_track_needs_sign_in_and_csrf(client, jobs):
    r = client.post("/jobs/1/track", data={"stage": "offer"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    sign_in(client)
    assert client.post("/jobs/1/track", data={"csrf": "x", "stage": "offer"}).status_code == 403


def test_applied_cards_link_to_interview_prep(client, jobs):
    sign_in(client)
    assert "/jobs/1/prep" not in client.get("/").text  # Matches: Draft only
    _applied(jobs, "applied")
    page = client.get("/?tab=applied").text
    assert 'href="/jobs/1/prep"' in page and "Interview prep" in page
    assert 'class="prep-hot"' not in page
    _applied(jobs, "interviewing")
    assert 'class="prep-hot"' in client.get("/?tab=applied").text


def test_saved_and_applied_cards_link_to_referral(client, jobs):
    sign_in(client)
    assert "/jobs/1/referral" not in client.get("/").text  # Matches: not yet
    jobs.cards["saved"] = [card(1, status="saved")]
    assert 'href="/jobs/1/referral"' in client.get("/?tab=saved").text
    _applied(jobs, "interviewing")
    page = client.get("/?tab=applied").text
    assert 'href="/jobs/1/referral"' in page and "Ask for a referral" in page


# ---- search and sort (feature 5)

def test_search_form_on_every_tab(client, jobs):
    sign_in(client)
    for tab, default in (("matches", "Best fit"), ("saved", "Recently updated"),
                         ("applied", "Recently updated")):
        page = client.get(f"/?tab={tab}").text
        assert '<form method="get" action="/" class="search"' in page
        assert f'name="tab" value="{tab}"' in page and 'name="q"' in page
        assert 'name="sort"' in page and default in page and "Newest" in page
        assert "Company A–Z" in page


def test_search_and_sort_reach_the_store(client, jobs):
    sign_in(client)
    client.get("/?tab=saved&q=python+pune&sort=company")
    client.get("/?tab=matches&sort=recent")  # not a Matches sort: default
    client.get("/?q=" + "x" * 300)
    assert jobs.searches[0] == ("saved", "python pune", "company")
    assert jobs.searches[1] == ("matches", "", None)
    assert jobs.searches[2] == ("matches", "x" * 100, None)


def test_search_kept_in_tab_and_chip_links(client, jobs, monkeypatch):
    monkeypatch.setattr(FakeStore, "profile", replace(FakeStore.profile, text="Python"))
    sign_in(client)
    page = client.get("/?tab=matches&q=data%20eng&sort=newest").text
    assert 'value="data eng"' in page
    assert 'href="/?tab=saved&amp;q=data+eng"' in page  # tabs keep the words, not the sort
    assert 'href="/?tab=matches&amp;fit=strong&amp;q=data+eng&amp;sort=newest"' in page
    assert '<option value="newest" selected>' in page
    assert 'href="/?tab=matches"' in page and "Clear" in page


def test_search_value_escaped(client, jobs):
    sign_in(client)
    page = client.get('/?q="><script>x</script>').text
    assert "<script>x</script>" not in page and "&#34;&gt;&lt;script&gt;" in page


def test_no_results_for_a_search(client, jobs):
    jobs.cards["matches"] = []
    sign_in(client)
    page = client.get("/?q=rust").text
    assert "No jobs match" in page and "rust" in page and "No matches yet" not in page


def test_card_shows_salary_when_listed(client, jobs):
    jobs.cards["matches"] = [replace(card(1), salary_text="₹4.2L–₹6.2L a year"), card(2)]
    sign_in(client)
    page = client.get("/").text
    assert page.count("₹4.2L–₹6.2L a year") == 1
