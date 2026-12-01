"""My jobs queries and status changes (real Postgres)."""

from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import sessionmaker

from jobhunter.accounts import Identity, sign_in
from jobhunter.pipeline import run_pipeline
from jobhunter.web.forms import ProfileForm
from jobhunter.web.jobs_store import JobsStore
from jobhunter.web.store import UserStore
from tests.test_pipeline import FakeAdapter, raw

NOW = datetime.now(UTC)


def user(db_session, n: int, titles=("Backend Engineer",)) -> int:
    uid = sign_in(db_session, Identity(f"uid{n}", f"u{n}@gmail.com", None), "", NOW).user_id
    UserStore(sessionmaker(bind=db_session.get_bind()), uid).save(ProfileForm(
        titles=list(titles), cities=[], work_modes=["onsite", "hybrid", "remote"], min_years=0,
        max_years=2, exclude_words=[], digest_to=[], max_jobs=25, max_age_days=14))
    return uid


def store(db_session) -> JobsStore:
    return JobsStore(sessionmaker(bind=db_session.get_bind()))


def test_matches_best_first(db_session):
    a = user(db_session, 1)
    jobs = [raw(company="NoExp", description="Build APIs.", days_ago=1),  # lower score
            raw(company="Old", days_ago=3), raw(company="New", days_ago=1),
            raw(title="Java Developer", company="Miss")]
    run_pipeline(db_session, [FakeAdapter("fake", jobs)], [], now=NOW)
    cards = store(db_session).list(a, "matches")
    assert [c.company for c in cards] == ["New", "Old", "NoExp"]
    assert cards[0].status == "new" and cards[0].url.startswith("https://")


def test_hidden_and_applied_leave_matches(db_session):
    a = user(db_session, 1)
    run_pipeline(db_session, [FakeAdapter("fake", [raw(company=c) for c in "ABC"])], [], now=NOW)
    s = store(db_session)
    ids = {c.company: c.job_id for c in s.list(a, "matches")}
    assert s.set_status(a, ids["A"], "hidden") and s.set_status(a, ids["B"], "applied")
    assert [c.company for c in s.list(a, "matches")] == ["C"]
    assert [c.company for c in s.list(a, "applied")] == ["B"]


def test_saved_tab(db_session):
    a = user(db_session, 1)
    run_pipeline(db_session, [FakeAdapter("fake", [raw(company=c) for c in "AB"])], [], now=NOW)
    s = store(db_session)
    first = s.list(a, "matches")[0]
    assert s.set_status(a, first.job_id, "saved")
    assert [c.job_id for c in s.list(a, "saved")] == [first.job_id]
    assert {c.status for c in s.list(a, "matches")} == {"saved", "new"}  # saved stays listed


def test_emailed_job_still_listed(db_session):
    from jobhunter.pipeline import mark_emailed

    a = user(db_session, 1)
    summary = run_pipeline(db_session, [FakeAdapter("fake", [raw()])], [], now=NOW)
    mark_emailed(db_session, a, [d.job_id for d in summary.users[a].digest], NOW)
    assert len(store(db_session).list(a, "matches")) == 1


def test_other_users_matches_not_listed(db_session):
    a = user(db_session, 1)
    b = user(db_session, 2, titles=("Python Developer",))
    run_pipeline(db_session, [FakeAdapter("fake", [raw()])], [], now=NOW)
    assert len(store(db_session).list(a, "matches")) == 1
    assert store(db_session).list(b, "matches") == []


def test_status_on_someone_elses_private_job_is_refused(db_session):
    a, b = user(db_session, 1), user(db_session, 2)
    run_pipeline(db_session, [], [(a, FakeAdapter("gmail_alerts", [raw()]))], now=NOW)
    job_id = store(db_session).list(a, "matches")[0].job_id
    assert store(db_session).set_status(b, job_id, "saved") is False
    assert store(db_session).list(b, "saved") == []


def test_status_on_missing_job_is_refused(db_session):
    a = user(db_session, 1)
    assert store(db_session).set_status(a, 999999, "saved") is False


def test_invalid_status_refused(db_session):
    a = user(db_session, 1)
    run_pipeline(db_session, [FakeAdapter("fake", [raw()])], [], now=NOW)
    job_id = store(db_session).list(a, "matches")[0].job_id
    assert store(db_session).set_status(a, job_id, "deleted") is False


def test_old_jobs_drop_out_of_matches(db_session):
    a = user(db_session, 1)
    run_pipeline(db_session, [FakeAdapter("fake", [raw()])], [], now=NOW - timedelta(days=20))
    assert store(db_session).list(a, "matches") == []


# ---- fit filter, tab counts and when a job was saved / applied

def _scored(db_session, a, scores: dict[str, tuple[float, str | None]]) -> dict[str, int]:
    """Jobs from companies A, B, ... with the given (score, fit reason)."""
    from sqlalchemy import update

    from jobhunter.db import JobScore

    run_pipeline(db_session, [FakeAdapter("fake", [raw(company=c) for c in scores])], [],
                 now=NOW)
    ids = {c.company: c.job_id for c in store(db_session).list(a, "matches")}
    for company, (score, reason) in scores.items():
        db_session.execute(update(JobScore)
                           .where(JobScore.user_id == a, JobScore.job_id == ids[company])
                           .values(final_score=score, fit_reason=reason))
    db_session.commit()
    return ids


def test_fit_filter(db_session):
    a = user(db_session, 1)
    _scored(db_session, a, {"A": (0.8, "fits"), "B": (0.6, "fits"), "C": (0.3, "weak"),
                            "D": (0.9, None)})  # no reason: no level, so never "strong"
    s = store(db_session)
    assert [c.company for c in s.list(a, "matches", fit="strong")] == ["A"]
    assert [c.company for c in s.list(a, "matches", fit="good")] == ["A", "B"]
    assert len(s.list(a, "matches")) == 4


def test_counts(db_session):
    a = user(db_session, 1)
    ids = _scored(db_session, a, {"A": (0.8, "x"), "B": (0.6, "x"), "C": (0.3, "x")})
    s = store(db_session)
    assert s.counts(a) == {"matches": 3, "saved": 0, "applied": 0}
    s.set_status(a, ids["A"], "saved")    # saved jobs stay in Matches
    s.set_status(a, ids["B"], "applied")  # applied ones leave it
    assert s.counts(a) == {"matches": 2, "saved": 1, "applied": 1}
    b = user(db_session, 2, titles=("Python Developer",))
    assert s.counts(b) == {"matches": 0, "saved": 0, "applied": 0}


def test_status_at_on_cards(db_session):
    a = user(db_session, 1)
    ids = _scored(db_session, a, {"A": (0.8, "x"), "B": (0.6, "x")})
    s = store(db_session)
    assert all(c.status_at is None for c in s.list(a, "matches"))
    s.set_status(a, ids["A"], "saved")
    saved = s.list(a, "saved")[0]
    assert saved.status_at is not None and abs(saved.status_at - datetime.now(UTC)).seconds < 60


def test_new_today_counts_matches_first_seen_today(db_session):
    from sqlalchemy import update

    from jobhunter.db import Job

    a = user(db_session, 1)
    ids = _scored(db_session, a, {"A": (0.8, "x"), "B": (0.6, "x"), "C": (0.3, "x")})
    db_session.execute(update(Job).where(Job.id == ids["C"])
                       .values(first_seen_at=NOW - timedelta(days=2)))
    db_session.commit()
    s = store(db_session)
    assert s.new_today(a, now=NOW) == 2  # NOW: the jobs' own clock, even past midnight IST
    s.set_status(a, ids["A"], "hidden")  # hidden jobs are not news
    assert s.new_today(a, now=NOW) == 1



def test_ai_picks_filter_and_rating_on_cards(db_session):
    from sqlalchemy import update

    from jobhunter.db import JobScore

    a = user(db_session, 1)
    ids = _scored(db_session, a, {"A": (0.8, "x"), "B": (0.6, "x"), "C": (0.3, "x")})
    db_session.execute(update(JobScore).where(JobScore.user_id == a,
                                              JobScore.job_id == ids["B"]).values(llm_fit=4))
    db_session.commit()
    s = store(db_session)
    picks = s.list(a, "matches", fit="ai")
    assert [c.company for c in picks] == ["B"] and picks[0].ai_fit == 4
    assert {c.company: c.ai_fit for c in s.list(a, "matches")}["A"] is None


def test_match_skills_only_current_matches(db_session):
    from sqlalchemy import update

    from jobhunter.db import Job

    a = user(db_session, 1)
    ids = _scored(db_session, a, {"A": (0.8, "x"), "B": (0.6, "x"), "C": (0.3, "x")})
    for company, skills in {"A": ["Python", "AWS"], "B": ["Docker"], "C": ["Go"]}.items():
        db_session.execute(update(Job).where(Job.id == ids[company]).values(skills=skills))
    db_session.commit()
    s = store(db_session)
    s.set_status(a, ids["C"], "hidden")  # hidden and applied jobs are not current matches
    assert sorted(map(tuple, s.match_skills(a))) == [("Docker",), ("Python", "AWS")]
    b = user(db_session, 2, titles=("Python Developer",))
    assert s.match_skills(b) == []


# ---- application tracker: stages after Applied, and a note per job

def test_stages_stay_on_the_applied_tab(db_session):
    a = user(db_session, 1)
    ids = _scored(db_session, a, {"A": (0.8, "x"), "B": (0.7, "x"), "C": (0.6, "x"),
                                  "D": (0.5, "x"), "E": (0.4, "x")})
    s = store(db_session)
    for company, stage in {"A": "applied", "B": "interviewing", "C": "offer",
                           "D": "rejected"}.items():
        assert s.set_status(a, ids[company], stage)
    applied = {c.company: c.status for c in s.list(a, "applied")}
    assert applied == {"A": "applied", "B": "interviewing", "C": "offer", "D": "rejected"}
    assert [c.company for c in s.list(a, "matches")] == ["E"]
    assert s.counts(a) == {"matches": 1, "saved": 0, "applied": 4}


def test_note_on_a_tracked_job(db_session):
    a = user(db_session, 1)
    b = user(db_session, 2)
    ids = _scored(db_session, a, {"A": (0.8, "x"), "B": (0.7, "x")})
    s = store(db_session)
    assert s.set_note(a, ids["A"], "HR call Friday") is False  # not tracked yet
    s.set_status(a, ids["A"], "interviewing")
    assert s.set_note(a, ids["A"], "  HR call Friday  ") is True
    assert s.list(a, "applied")[0].note == "HR call Friday"
    assert s.set_note(b, ids["A"], "mine") is False  # someone else's row is untouched
    s.set_note(a, ids["A"], "n" * 900)
    assert len(s.list(a, "applied")[0].note) == 500
    s.set_note(a, ids["A"], "   ")
    assert s.list(a, "applied")[0].note is None


def test_email_link_and_extension_never_move_a_job_backwards(db_session):
    from jobhunter.accounts import Access
    from jobhunter.web.actions_store import DbActions

    a = user(db_session, 1)
    ids = _scored(db_session, a, {"A": (0.8, "x")})
    s = store(db_session)
    s.set_status(a, ids["A"], "interviewing")
    assert s.set_status(a, ids["A"], "applied", backwards=False) is True
    assert s.list(a, "applied")[0].status == "interviewing"  # kept
    actions = DbActions(sessionmaker(bind=db_session.get_bind()), Access(owner_email=""))
    assert actions.apply(a, ids["A"], "applied") is not None  # an old "Applied" email link
    assert s.list(a, "applied")[0].status == "interviewing"
    assert s.set_status(a, ids["A"], "hidden", backwards=False)  # Not interested still works
    assert s.set_status(a, ids["A"], "applied")  # the tracker itself may move it back
    assert s.list(a, "applied")[0].status == "applied"


# ---- search and sort (feature 5)

def _searchable(db_session):
    a = user(db_session, 1)
    jobs = [raw(company="Zeta Labs", location="Pune", description="Python, Django. 0-1 years",
                days_ago=3),
            raw(company="Acme", location="Bengaluru", description="Java, Spring. 0-1 years",
                days_ago=1),
            raw(company="beta_corp", location="Hyderabad", description="Go. 0-1 years",
                days_ago=2)]
    run_pipeline(db_session, [FakeAdapter("fake", jobs)], [], now=NOW)
    return a, store(db_session)


def test_search_by_company_city_and_skill(db_session):
    a, s = _searchable(db_session)
    names = lambda **kw: sorted(c.company for c in s.list(a, "matches", **kw))  # noqa: E731
    assert names(q="zeta") == ["Zeta Labs"]
    assert names(q="bengaluru") == ["Acme"]
    assert names(q="DJANGO") == ["Zeta Labs"]  # a skill the job asks for
    assert names(q="backend") == ["Acme", "Zeta Labs", "beta_corp"]  # title
    assert names(q="  ") == ["Acme", "Zeta Labs", "beta_corp"]


def test_search_words_must_all_match(db_session):
    a, s = _searchable(db_session)
    assert [c.company for c in s.list(a, "matches", q="java pune")] == []
    assert [c.company for c in s.list(a, "matches", q="java acme")] == ["Acme"]


def test_search_wildcards_are_literal(db_session):
    a, s = _searchable(db_session)
    assert s.list(a, "matches", q="%") == []
    assert [c.company for c in s.list(a, "matches", q="a_c")] == ["beta_corp"]


def test_sort_newest_and_company(db_session):
    a, s = _searchable(db_session)
    assert [c.company for c in s.list(a, "matches", sort="newest")] == [
        "Acme", "beta_corp", "Zeta Labs"]
    assert [c.company for c in s.list(a, "matches", sort="company")] == [
        "Acme", "beta_corp", "Zeta Labs"]


def test_search_and_sort_on_saved_tab(db_session):
    a, s = _searchable(db_session)
    ids = {c.company: c.job_id for c in s.list(a, "matches")}
    for company in ("Zeta Labs", "Acme", "beta_corp"):  # Zeta saved first, beta_corp last
        s.set_status(a, ids[company], "saved")
    assert [c.company for c in s.list(a, "saved")] == ["beta_corp", "Acme", "Zeta Labs"]
    assert [c.company for c in s.list(a, "saved", sort="company")] == [
        "Acme", "beta_corp", "Zeta Labs"]
    assert [c.company for c in s.list(a, "saved", q="hyderabad")] == ["beta_corp"]


def test_unknown_sort_keeps_default_order(db_session):
    a, s = _searchable(db_session)
    assert [c.job_id for c in s.list(a, "matches", sort="evil;drop")] == [
        c.job_id for c in s.list(a, "matches")]


def test_search_backslash_is_literal(db_session):
    a, s = _searchable(db_session)
    assert s.list(a, "matches", q="\\") == []


# ---- when a job was first applied to (weekly progress)

def test_applied_at_set_once(db_session):
    from sqlalchemy import select

    from jobhunter.db import JobStatus

    a = user(db_session, 1)
    run_pipeline(db_session, [FakeAdapter("fake", [raw(company=c) for c in "AB"])], [], now=NOW)
    s = store(db_session)
    ids = {c.company: c.job_id for c in s.list(a, "matches")}
    applied_at = lambda job_id: db_session.scalar(  # noqa: E731
        select(JobStatus.applied_at).where(JobStatus.user_id == a, JobStatus.job_id == job_id))
    s.set_status(a, ids["A"], "saved")
    db_session.expire_all()
    assert applied_at(ids["A"]) is None
    s.set_status(a, ids["A"], "applied")
    db_session.expire_all()
    first = applied_at(ids["A"])
    assert first is not None
    s.set_status(a, ids["A"], "interviewing")
    s.set_status(a, ids["A"], "offer")
    db_session.expire_all()
    assert applied_at(ids["A"]) == first  # moving on keeps the first date
    s.set_status(a, ids["B"], "interviewing")  # straight to a later stage counts as applied
    db_session.expire_all()
    assert applied_at(ids["B"]) is not None


# ---- salaries of the user's matching jobs (salary view)

def test_match_salaries(db_session):
    from sqlalchemy import update

    from jobhunter.db import Job, JobScore

    a, b = user(db_session, 1), user(db_session, 2)
    jobs = [raw(company=c) for c in ("Paid", "Saved", "Hidden", "Failed", "NoPay")]
    run_pipeline(db_session, [FakeAdapter("fake", jobs)], [], now=NOW)
    s = store(db_session)
    ids = {c.company: c.job_id for c in s.list(a, "matches")}
    for company in ("Paid", "Saved", "Hidden", "Failed"):
        db_session.execute(update(Job).where(Job.id == ids[company])
                           .values(salary_text=f"₹5L a year {company}"))
    db_session.execute(update(JobScore).where(JobScore.user_id == a,
                                              JobScore.job_id == ids["Failed"])
                       .values(passed_filters=False))
    db_session.commit()
    s.set_status(a, ids["Saved"], "applied")  # tracked jobs still count
    s.set_status(a, ids["Hidden"], "hidden")
    got = sorted(s.match_salaries(a))
    assert got == [("Backend Engineer", "Pune", "₹5L a year Paid"),
                   ("Backend Engineer", "Pune", "₹5L a year Saved")]
    assert len(s.match_salaries(b)) == 4  # b hid nothing and all passed b's filters


def test_new_today_uses_the_given_clock(db_session):
    """Counted against the given time, so a run that crosses midnight IST is not flaky."""
    from sqlalchemy import update

    from jobhunter.db import Job
    from jobhunter.pipeline import ist_day_start

    a = user(db_session, 1)
    ids = _scored(db_session, a, {"A": (0.8, "x"), "B": (0.6, "x")})
    yesterday = ist_day_start(NOW) - timedelta(days=1)  # midnight IST, a day ago
    db_session.execute(update(Job).where(Job.id == ids["A"])
                       .values(first_seen_at=yesterday + timedelta(hours=1)))
    db_session.execute(update(Job).where(Job.id == ids["B"])
                       .values(first_seen_at=yesterday - timedelta(hours=1)))
    db_session.commit()
    s = store(db_session)
    assert s.new_today(a, now=yesterday + timedelta(hours=23, minutes=59)) == 1  # 11:59 PM
    assert s.new_today(a, now=yesterday + timedelta(days=1, minutes=10)) == 0  # 12:10 AM
