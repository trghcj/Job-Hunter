"""Follow-up reminders for applied jobs, and tracked jobs kept out of the digest (Postgres)."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from jobhunter.db import Job, JobStatus
from jobhunter.pipeline import Followup, followups, run_pipeline, select_digest
from tests.test_pipeline import FakeAdapter, raw
from tests.test_pipeline_users import user

NOW = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)  # 8:30 AM IST


def jobs(db, companies) -> dict[str, int]:
    run_pipeline(db, [FakeAdapter("fake", [raw(company=c) for c in companies])], now=NOW)
    return {j.company: j.id for j in db.scalars(select(Job))}


def track(db, uid, job_id, status, days_ago, hours=0):
    db.add(JobStatus(user_id=uid, job_id=job_id, status=status,
                     updated_at=NOW - timedelta(days=days_ago, hours=hours)))
    db.commit()


def test_reminded_on_day_7_and_14_only(db_session):
    uid = user(db_session, 1)
    ids = jobs(db_session, ["A", "B", "C", "D", "E"])
    track(db_session, uid, ids["A"], "applied", 7)
    track(db_session, uid, ids["B"], "applied", 14)
    track(db_session, uid, ids["C"], "applied", 8)          # between reminders
    track(db_session, uid, ids["D"], "interviewing", 7)     # already moving: no nudge
    track(db_session, uid, ids["E"], "applied", 3)
    due = followups(db_session, uid, NOW)
    assert due == [Followup(ids["B"], "Backend Engineer", "B", 14),
                   Followup(ids["A"], "Backend Engineer", "A", 7)]


def test_days_counted_in_india_dates(db_session):
    uid = user(db_session, 1)
    ids = jobs(db_session, ["A"])
    # 24 Nov 17:30 UTC is 24 Nov 23:00 IST: only 6.4 days ago, but 7 India dates before 1 Dec
    track(db_session, uid, ids["A"], "applied", 6, hours=9.5)
    assert [f.days for f in followups(db_session, uid, NOW)] == [7]


def test_only_own_jobs(db_session):
    a, b = user(db_session, 1), user(db_session, 2)
    ids = jobs(db_session, ["A"])
    track(db_session, a, ids["A"], "applied", 7)
    assert followups(db_session, b, NOW) == []


def test_at_most_five(db_session):
    uid = user(db_session, 1)
    ids = jobs(db_session, [f"C{i}" for i in range(7)])
    for job_id in ids.values():
        track(db_session, uid, job_id, "applied", 7)
    assert len(followups(db_session, uid, NOW)) == 5


def test_tracked_jobs_not_emailed_as_new(db_session):
    uid = user(db_session, 1)
    ids = jobs(db_session, ["A", "B", "C"])
    track(db_session, uid, ids["A"], "applied", 0)
    track(db_session, uid, ids["B"], "offer", 0)
    assert [d.company for d in select_digest(db_session, uid, NOW, 14, 25)] == ["C"]


def test_daily_run_emails_the_reminder(db_session, monkeypatch):
    import jobhunter.__main__ as cli
    from jobhunter.settings import Settings

    class Capture:
        def __init__(self):
            self.texts = []

        def send(self, to, subject, html_body, text_body):
            self.texts.append(text_body)
            return "id"

    owner = user(db_session, 9, owner=True)
    ids = jobs(db_session, ["A"])
    track(db_session, owner, ids["A"], "applied", 7)
    sender = Capture()
    monkeypatch.setattr(cli, "_email_sender", lambda session: sender)
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))
    summary = run_pipeline(db_session, [FakeAdapter("fake", [])], now=NOW)  # nothing new
    assert cli.deliver_digests(db_session, summary, NOW) == []
    assert len(sender.texts) == 1 and "Follow up?" in sender.texts[0]
    assert "Backend Engineer · A, applied 7 days ago" in sender.texts[0]
