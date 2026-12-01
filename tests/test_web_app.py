from dataclasses import replace
from datetime import UTC, datetime

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from jobhunter.avoid import Avoid  # noqa: E402
from jobhunter.drafts import JobNotFound, SavedDraft  # noqa: E402
from jobhunter.llm.client import PrepQuestion  # noqa: E402
from jobhunter.mail_account import MailView  # noqa: E402
from jobhunter.prep import SavedPrep  # noqa: E402
from jobhunter.profile import ProfileError  # noqa: E402
from jobhunter.referral import SavedReferral  # noqa: E402
from jobhunter.web.actions_store import JobBrief  # noqa: E402
from jobhunter.web.app import create_app  # noqa: E402
from jobhunter.web.forms import ProfileForm  # noqa: E402
from jobhunter.web.store import (  # noqa: E402
    DraftView,
    PrepView,
    ProfileView,
    ReferralView,
    RunRow,
)
from tests.web_fakes import (  # noqa: E402
    FakeAccounts,
    FakeVerifier,
    NoJobs,
    app_settings,
    page_csrf,
    sign_in,
)


class FakeStore:
    def __init__(self):
        self.form = ProfileForm(
            titles=["Backend Engineer"], cities=[], work_modes=["onsite", "hybrid", "remote"],
            min_years=0, max_years=1, exclude_words=["unpaid"], digest_to=["me@example.com"],
            max_jobs=25, max_age_days=14,
        )
        self.saves = 0

    def load(self):
        return self.form

    def save(self, form):
        self.form = form
        self.saves += 1

    def recent_runs(self, limit=8):
        return [RunRow("adzuna", None, False, 50, 0, "AdzunaError: HTTP 503")]

    mail = MailView()
    saved_password = None
    test_result = "Connected. 3 job-alert emails are waiting to be read."

    def load_mail(self):
        return self.mail

    def save_mail(self, address, app_password, senders):
        if app_password is None and not self.mail.has_password:
            raise ValueError("Enter the Gmail app password the first time you save.")
        self.saved_password = app_password or self.saved_password
        self.mail = MailView(address, True, tuple(senders))

    def delete_mail(self):
        self.mail = MailView()

    def set_send_digest(self, on):
        self.mail = replace(self.mail, send_digest=on)

    # ---- extension tokens
    def tokens(self):
        return list(self._tokens.values()) if hasattr(self, "_tokens") else []

    def create_token(self, label):
        from datetime import UTC, datetime

        from jobhunter.extension_tokens import TokenRow

        self._tokens = getattr(self, "_tokens", {})
        token_id = len(self._tokens) + 1
        self._tokens[token_id] = TokenRow(token_id, label, datetime(2026, 11, 11, tzinfo=UTC),
                                          None)
        return f"raw-token-{token_id}-" + "x" * 30

    def revoke_token(self, token_id):
        return getattr(self, "_tokens", {}).pop(token_id, None) is not None

    def test_mail(self):
        return self.test_result

    # ---- profile (resume)
    profile = ProfileView("", (), False, "good", None)

    def load_profile(self):
        return self.profile

    def save_profile_text(self, text):
        self.profile = replace(self.profile, text=text)

    def upload_resume(self, data):
        self.uploads = getattr(self, "uploads", []) + [len(data)]
        if not data.startswith(b"%PDF-"):
            raise ProfileError("Upload a PDF file, or paste your resume text instead.")
        self.profile = replace(self.profile, text="Text from the PDF")

    # ---- avoid lists ("Not interested" reasons)
    avoid = Avoid()
    avoid_reasons: list = []

    def load_avoid(self):
        return self.avoid

    def reasons_for(self, job_id):
        if job_id not in (1, 2):
            return None, []
        return JobBrief("Backend Engineer", "Acme"), ["company", "skills", "role"]

    def add_reason(self, job_id, reason):
        self.avoid_reasons = self.avoid_reasons + [(job_id, reason)]
        return True

    def remove_avoid(self, kind, value):
        current = getattr(self.avoid, kind)
        self.avoid = replace(self.avoid, **{kind: tuple(v for v in current if v != value)})
        return True

    def save_profile_options(self, llm_review, digest_fit, weekly_progress=True):
        if digest_fit not in ("strong", "good", "all"):
            raise ValueError("Pick how many jobs to email you.")
        self.profile = replace(self.profile, llm_review=llm_review, digest_fit=digest_fit,
                               weekly_progress=weekly_progress)

    # ---- cover letter drafts (jobs 1 and 2 are visible)
    draft = None
    draft_error = None
    draft_calls: list = []
    letters: list = []

    def load_draft(self, job_id):
        if job_id not in (1, 2):
            return None
        return DraftView("Backend Engineer", "Acme", "https://jobs.example.com/1",
                         bool(self.profile.text), self.draft)

    def make_draft(self, job_id, client):
        self.draft_calls = self.draft_calls + [(job_id, client)]
        if job_id not in (1, 2):
            raise JobNotFound("Job not found.")
        if self.draft_error:
            raise self.draft_error
        now = datetime(2026, 11, 13, 6, 0, tzinfo=UTC)
        self.draft = SavedDraft("Dear <b>team</b>", ("Tip one",), now, now)

    summaries: list = []

    def save_letter(self, job_id, letter, summary=None):
        if job_id not in (1, 2) or self.draft is None:
            return False
        self.letters = self.letters + [(job_id, letter)]
        self.summaries = self.summaries + [(job_id, summary)]
        return True

    # ---- followed companies (job 1 is Acme, job 2 is Zeta; others are not visible)
    followed: tuple = ()

    def load_followed(self):
        return self.followed

    def follow_company(self, name):
        name = " ".join(name.split())
        if not name or name.lower() in (f.lower() for f in self.followed):
            return False
        self.followed = (*self.followed, name)
        return True

    def unfollow_company(self, name):
        kept = tuple(f for f in self.followed if f.lower() != name.strip().lower())
        changed = kept != self.followed
        self.followed = kept
        return changed

    def follow_job(self, job_id):
        company = {1: "Acme", 2: "Zeta"}.get(job_id)
        if company is None:
            return None
        if self.unfollow_company(company):
            return False
        return self.follow_company(company)

    # ---- referral messages (jobs 1 and 2 are visible)
    referral = None
    referral_error = None
    referral_calls: list = []
    referral_edits: list = []

    def load_referral(self, job_id):
        if job_id not in (1, 2):
            return None
        return ReferralView("Backend Engineer", "Acme", "https://jobs.example.com/1",
                            bool(self.profile.text), self.referral)

    def make_referral(self, job_id, client, relation):
        self.referral_calls = self.referral_calls + [(job_id, client, relation)]
        if job_id not in (1, 2):
            raise JobNotFound("Job not found.")
        if self.referral_error:
            raise self.referral_error
        now = datetime(2026, 11, 13, 6, 0, tzinfo=UTC)
        self.referral = SavedReferral(relation, "Hi [Name], <b>hello</b>",
                                      "Hi [Name],\n\nWould you refer me?\n[Your name]", now, now)

    def save_referral(self, job_id, note, message):
        if job_id not in (1, 2) or self.referral is None:
            return False
        self.referral_edits = self.referral_edits + [(job_id, note, message)]
        return True

    # ---- interview prep (jobs 1 and 2 are visible)
    prep = None
    prep_error = None
    prep_calls: list = []

    def load_prep(self, job_id):
        if job_id not in (1, 2):
            return None
        return PrepView("Backend Engineer", "Acme", "https://jobs.example.com/1",
                        bool(self.profile.text), self.prep)

    def make_prep(self, job_id, client):
        self.prep_calls = self.prep_calls + [(job_id, client)]
        if job_id not in (1, 2):
            raise JobNotFound("Job not found.")
        if self.prep_error:
            raise self.prep_error
        self.prep = SavedPrep((
            PrepQuestion("technical", "What is <b>an index</b>?", ("B-tree",)),
            PrepQuestion("projects", "Walk me through JobHunter", ("Daily run", "Postgres")),
            PrepQuestion("behavioural", "Why Kubernetes?", ("Docker basics",), gap=True)),
            datetime(2026, 11, 13, 6, 0, tzinfo=UTC))


@pytest.fixture
def store():
    return FakeStore()


@pytest.fixture
def client(store):
    app = create_app(store_factory=lambda uid: store, jobs_store=NoJobs(), verifier=FakeVerifier(),
                     accounts=FakeAccounts(), settings=app_settings())
    return TestClient(app)


def login(client) -> str:
    assert sign_in(client).status_code == 200
    return page_csrf(client)


def valid_form(token: str, **overrides) -> dict:
    data = {
        "csrf": token, "titles": "Python Developer\nAI Engineer", "cities": "Pune",
        "work_modes": ["remote", "hybrid"], "min_years": "0", "max_years": "2",
        "exclude_words": "unpaid", "digest_to": "me@example.com", "max_jobs": "20",
        "max_age_days": "10",
    }
    data.update(overrides)
    return data


def test_login_shows_current_settings_and_runs(client):
    login(client)
    page = client.get("/settings").text
    assert "Backend Engineer" in page
    assert "me@example.com" in page
    assert "failed" in page and "HTTP 503" in page


def test_save_settings(client, store):
    token = login(client)
    r = client.post("/settings", data=valid_form(token), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings?saved=1"
    assert store.saves == 1
    assert store.form.titles == ["Python Developer", "AI Engineer"]
    assert store.form.work_modes == ["hybrid", "remote"]
    assert store.form.max_years == 2
    assert "Saved." in client.get("/settings?saved=1").text


def test_invalid_settings_not_saved_and_shown_back(client, store):
    token = login(client)
    r = client.post("/settings", data=valid_form(token, min_years="5", max_years="1"))
    assert r.status_code == 400
    assert "Minimum years cannot be more than maximum years." in r.text
    assert "Python Developer" in r.text  # what you typed is kept
    assert store.saves == 0


def test_gmail_save_never_shows_the_password(client, store):
    token = login(client)
    r = client.post("/gmail", data={"csrf": token, "gmail_address": "me@gmail.com",
                                    "app_password": "abcd efgh ijkl mnop",
                                    "senders": "naukri.com"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/settings?gmail=saved")
    assert store.saved_password == "abcdefghijklmnop"
    page = client.get("/settings?gmail=saved").text
    assert "Gmail saved" in page and "me@gmail.com" in page
    assert "abcdefghijklmnop" not in page and "abcd efgh" not in page
    assert "Leave blank to keep it" in page and "Test connection" in page


def test_gmail_first_save_needs_password(client, store):
    token = login(client)
    r = client.post("/gmail", data={"csrf": token, "gmail_address": "me@gmail.com"})
    assert r.status_code == 400 and "first time" in r.text


def test_gmail_bad_app_password_rejected(client, store):
    token = login(client)
    r = client.post("/gmail", data={"csrf": token, "gmail_address": "me@gmail.com",
                                    "app_password": "my password 123"})
    assert r.status_code == 400 and "16 letters" in r.text
    assert store.saved_password is None


def test_gmail_test_connection_and_remove(client, store):
    store.mail = MailView("me@gmail.com", True)
    token = login(client)
    r = client.post("/gmail/test", data={"csrf": token})
    assert "3 job-alert emails are waiting" in r.text
    client.post("/gmail/delete", data={"csrf": token})
    assert store.mail.has_password is False


def test_gmail_routes_need_login_and_csrf(client):
    r = client.post("/gmail/test", data={}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    login(client)
    assert client.post("/gmail/test", data={"csrf": "forged"}).status_code == 403


def test_save_without_csrf_rejected(client, store):
    login(client)
    r = client.post("/settings", data=valid_form("forged"))
    assert r.status_code == 403 and store.saves == 0


def test_titles_are_escaped(client, store):
    store.form.titles = ["<script>alert(1)</script>"]
    login(client)
    page = client.get("/settings").text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page


def test_settings_page_has_no_shared_sections(client):
    login(client)
    page = client.get("/settings").text
    assert "Company watchlist" not in page and 'name="sources"' not in page


def test_two_users_see_their_own_settings():
    stores = {}

    def factory(uid):
        return stores.setdefault(uid, FakeStore())

    app = create_app(store_factory=factory, jobs_store=NoJobs(), verifier=FakeVerifier(),
                     accounts=FakeAccounts(), settings=app_settings())
    alice, bob = TestClient(app), TestClient(app)
    sign_in(alice, "alice")
    sign_in(bob, "bob")
    token = page_csrf(alice)
    alice.post("/settings", data=valid_form(token, titles="Data Engineer"))
    assert "Data Engineer" in alice.get("/settings").text
    assert "Data Engineer" not in bob.get("/settings").text
    assert len(stores) == 2


def test_healthz_needs_no_login(client):
    assert client.get("/healthz").json() == {"ok": True}


def test_save_requires_sign_in(client, store):
    r = client.post("/settings", data={"titles": "x"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login" and store.saves == 0


def test_security_headers(client):
    r = client.get("/login")
    assert r.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]


# ---- sending the digest from your own Gmail

def test_send_digest_checkbox_hidden_without_gmail(client):
    login(client)
    assert 'action="/gmail/digest"' not in client.get("/settings").text


def test_send_digest_checkbox_off_by_default_then_saved(client, store):
    store.mail = MailView("me@gmail.com", True)
    token = login(client)
    page = client.get("/settings").text
    assert 'action="/gmail/digest"' in page and "Send my daily digest from this Gmail" in page
    assert 'name="send_digest" value="1" checked' not in page
    r = client.post("/gmail/digest", data={"csrf": token, "send_digest": "1"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings?gmail=digest#gmail"
    assert store.mail.send_digest is True
    page = client.get("/settings?gmail=digest").text
    assert 'name="send_digest" value="1" checked' in page and "from your Gmail" in page
    client.post("/gmail/digest", data={"csrf": token})
    assert store.mail.send_digest is False


def test_send_digest_needs_login_and_csrf(client, store):
    r = client.post("/gmail/digest", data={"send_digest": "1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    login(client)
    assert client.post("/gmail/digest", data={"csrf": "forged", "send_digest": "1"}
                       ).status_code == 403
    assert store.mail.send_digest is False
