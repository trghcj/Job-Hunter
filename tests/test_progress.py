"""Weekly progress email: the numbers (Postgres), the email itself, and Sunday sending."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from jobhunter import profile
from jobhunter.db import Job, JobScore, JobStatus
from jobhunter.insights import SkillCount
from jobhunter.pipeline import run_pipeline
from jobhunter.progress import WeekProgress, build_progress, week_progress
from tests.test_pipeline import FakeAdapter, raw
from tests.test_pipeline_users import user

SUNDAY = datetime(2026, 12, 6, 3, 0, tzinfo=UTC)  # Sunday 8:30 AM IST
SITE = "https://jobhunter.example.com"


def jobs(db, companies, now=SUNDAY) -> dict[str, int]:
    run_pipeline(db, [FakeAdapter("fake", [raw(company=c, description="Python, Java. 0-1 years")
                                           for c in companies])], now=now)
    return {j.company: j.id for j in db.scalars(select(Job))}


def track(db, uid, job_id, status, days_ago, applied_days_ago=None):
    at = SUNDAY - timedelta(days=days_ago)
    applied = (SUNDAY - timedelta(days=applied_days_ago)) if applied_days_ago is not None \
        else (at if status != "saved" else None)
    db.add(JobStatus(user_id=uid, job_id=job_id, status=status, updated_at=at,
                     applied_at=applied))
    db.commit()


def progress(**kw) -> WeekProgress:
    base = dict(applied_week=0, applied_total=0, interviewing=0, offers=0, rejected=0,
                moved_week=0, new_matches=0, saved=0, top_gap=None)
    return WeekProgress(**{**base, **kw})


# ---- the numbers

def test_week_counts(db_session):
    uid = user(db_session, 1)
    ids = jobs(db_session, list("ABCDEFG"))
    track(db_session, uid, ids["A"], "applied", 2)                        # this week
    track(db_session, uid, ids["B"], "interviewing", 1, applied_days_ago=5)  # this week, moved
    track(db_session, uid, ids["C"], "offer", 20)                         # old
    track(db_session, uid, ids["D"], "rejected", 3, applied_days_ago=30)  # old application
    track(db_session, uid, ids["E"], "applied", 10)                       # old
    track(db_session, uid, ids["F"], "saved", 1)
    p = week_progress(db_session, uid, SUNDAY)
    assert (p.applied_week, p.applied_total) == (2, 5)
    assert (p.interviewing, p.offers, p.rejected, p.moved_week) == (1, 1, 1, 1)
    assert p.saved == 1
    assert p.responses == 3 and p.response_rate == 60
    assert p.new_matches == 2  # G and F are still matches (saved stays listed); others tracked


def test_new_matches_only_this_week(db_session):
    uid = user(db_session, 1)
    ids = jobs(db_session, ["Old", "New"])
    db_session.execute(update(Job).where(Job.id == ids["Old"])
                       .values(first_seen_at=SUNDAY - timedelta(days=9)))
    db_session.commit()
    assert week_progress(db_session, uid, SUNDAY).new_matches == 1


def test_only_own_activity(db_session):
    a, b = user(db_session, 1), user(db_session, 2)
    ids = jobs(db_session, ["A"])
    track(db_session, a, ids["A"], "applied", 1)
    p = week_progress(db_session, b, SUNDAY)
    assert (p.applied_week, p.applied_total) == (0, 0)


def test_top_missing_skill_from_profile(db_session):
    uid = user(db_session, 1)
    jobs(db_session, ["A", "B"])
    assert week_progress(db_session, uid, SUNDAY).top_gap is None  # no resume yet
    profile.save_profile(db_session, uid, "Asha\nPython developer", SUNDAY)
    gap = week_progress(db_session, uid, SUNDAY).top_gap
    assert gap is not None and gap.skill == "Java" and gap.jobs == 2


def test_response_rate_needs_applications():
    assert progress().response_rate is None
    assert progress(applied_total=3, interviewing=1).response_rate == 33


def test_empty_week():
    assert progress().empty
    assert not progress(new_matches=1).empty and not progress(applied_total=1).empty


def test_no_scores_means_no_matches(db_session):
    uid = user(db_session, 1)
    ids = jobs(db_session, ["A"])
    db_session.execute(update(JobScore).where(JobScore.job_id == ids["A"])
                       .values(passed_filters=False))
    db_session.commit()
    assert week_progress(db_session, uid, SUNDAY).new_matches == 0


# ---- the email

def test_subject_and_numbers():
    p = progress(applied_week=3, applied_total=12, interviewing=2, offers=1, rejected=3,
                 moved_week=1, new_matches=42, saved=4,
                 top_gap=SkillCount("Java", 115, 22))
    subject, html_body, text = build_progress(p, SUNDAY, SITE)
    assert subject == "Your JobHunter week: 3 applied, 1 moved forward · 6 Dec"
    for line in ("Applied to 3 jobs", "1 moved to interview or offer", "42 new matches",
                 "12 applications", "2 interviewing", "1 offer", "3 rejected",
                 "Response rate 50% (6 of 12 heard back)",
                 "Skill to learn next: Java, asked for in 22% of your matches"):
        assert line in text, line
    assert SITE in text and f'href="{SITE}/"' in html_body


def test_subject_quiet_week_and_nudge():
    subject, _, text = build_progress(progress(new_matches=5, saved=2), SUNDAY, SITE)
    assert subject == "Your JobHunter week: 5 new matches · 6 Dec"
    assert "You have 2 saved jobs. Pick one to apply to this week." in text
    assert "Response rate" not in text and "Skill to learn next" not in text


def test_nudge_without_saved_jobs():
    _, _, text = build_progress(progress(new_matches=5), SUNDAY, SITE)
    assert "No applications this week. Your best matches are on My jobs." in text


def test_html_escaped():
    p = progress(new_matches=1, top_gap=SkillCount("<C++>", 1, 50))
    _, html_body, _ = build_progress(p, SUNDAY, SITE)
    assert "&lt;C++&gt;" in html_body and "<C++>" not in html_body


# ---- sending on Sundays (once a week per user)

class Capture:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def send(self, to, subject, html_body, text_body):
        if self.fail:
            from jobhunter.notify.email_resend import SendError
            raise SendError("HTTP 500: busy")
        self.sent.append((tuple(to), subject))
        return "id"


def setup_send(db, monkeypatch, sender):
    import jobhunter.__main__ as cli
    from jobhunter.settings import Settings

    monkeypatch.setattr(cli, "_digest_sender", lambda session, uid: (sender, None))
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))
    owner = user(db, 9, owner=True)
    jobs(db, ["A"])
    return cli, owner


def test_sunday_sends_once(db_session, monkeypatch):
    sender = Capture()
    cli, owner = setup_send(db_session, monkeypatch, sender)
    assert cli.send_weekly_progress(db_session, SUNDAY) == []
    assert sender.sent == [(("owner@gmail.com",), "Your JobHunter week: 1 new match · 6 Dec")]
    assert cli.send_weekly_progress(db_session, SUNDAY + timedelta(hours=6)) == []
    assert len(sender.sent) == 1  # backup run the same day: not again


def test_not_on_other_days_unless_overdue(db_session, monkeypatch):
    from jobhunter.user_settings import set_user_setting

    sender = Capture()
    cli, owner = setup_send(db_session, monkeypatch, sender)
    monday = SUNDAY + timedelta(days=1)
    cli.send_weekly_progress(db_session, monday)
    assert sender.sent == []
    set_user_setting(db_session, owner, "last_progress", "2026-11-29")  # missed last Sunday
    cli.send_weekly_progress(db_session, SUNDAY + timedelta(days=2))  # 8 days later
    assert len(sender.sent) == 1


def test_opt_out_and_empty_week_skipped(db_session, monkeypatch):
    from jobhunter.user_settings import set_user_setting

    sender = Capture()
    cli, owner = setup_send(db_session, monkeypatch, sender)
    set_user_setting(db_session, owner, "weekly_progress", False)
    cli.send_weekly_progress(db_session, SUNDAY)
    assert sender.sent == []
    set_user_setting(db_session, owner, "weekly_progress", True)
    db_session.execute(update(JobScore).values(passed_filters=False))  # nothing at all
    db_session.commit()
    cli.send_weekly_progress(db_session, SUNDAY)
    assert sender.sent == []


def test_only_users_who_get_the_digest(db_session, monkeypatch):
    sender = Capture()
    cli, owner = setup_send(db_session, monkeypatch, sender)
    user(db_session, 2)  # no own Gmail and no sending domain: My jobs only
    jobs(db_session, ["B"])
    cli.send_weekly_progress(db_session, SUNDAY)
    assert [to for to, _ in sender.sent] == [("owner@gmail.com",)]


def test_send_error_reported_and_retried(db_session, monkeypatch):
    sender = Capture(fail=True)
    cli, owner = setup_send(db_session, monkeypatch, sender)
    problems = cli.send_weekly_progress(db_session, SUNDAY)
    assert problems == ["your weekly progress email: HTTP 500: busy"]
    sender.fail = False
    cli.send_weekly_progress(db_session, SUNDAY + timedelta(hours=6))  # backup run retries
    assert len(sender.sent) == 1


def test_force_sends_any_day(db_session, monkeypatch):
    sender = Capture()
    cli, owner = setup_send(db_session, monkeypatch, sender)
    cli.send_weekly_progress(db_session, SUNDAY + timedelta(days=3), force=True)
    assert len(sender.sent) == 1


def test_progress_command_sends_only_yours(db_session, monkeypatch):
    sender = Capture()
    cli, owner = setup_send(db_session, monkeypatch, sender)
    monkeypatch.setattr(cli, "_email_everyone", lambda session: True)  # friends get email too
    user(db_session, 2)
    cli.send_weekly_progress(db_session, SUNDAY + timedelta(days=3), force=True, only=owner)
    assert [to for to, _ in sender.sent] == [("owner@gmail.com",)]
