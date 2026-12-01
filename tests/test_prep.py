"""Interview prep against Postgres: make, redo, its own 5-a-day limit, who may see what."""

import re
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from jobhunter import drafts
from jobhunter.db import InterviewPrep, Job
from jobhunter.drafts import NO_PROFILE, DraftError, JobNotFound
from jobhunter.llm.client import LLMError, PrepQuestion
from jobhunter.prep import (
    DAILY_LIMIT,
    FAILED,
    LIMIT_REACHED,
    load_prep,
    make_prep,
    used_today,
)
from tests.test_drafts import FakeClient as DraftClient
from tests.test_drafts import public_job, with_profile
from tests.test_pipeline import FakeAdapter, raw
from tests.test_pipeline_users import user

NOW = datetime(2026, 11, 13, 6, 0, tzinfo=UTC)
GOOD = (PrepQuestion("technical", "What is an index?", ("B-tree", "Used in JobHunter")),
        PrepQuestion("behavioural", "Why Acme?", ("Product",), gap=True))


class FakeClient:
    provider = "fake"

    def __init__(self, questions=GOOD, fail=False):
        self.result, self.fail, self.calls = questions, fail, []

    def prep(self, profile_text, job):
        self.calls.append((profile_text, job))
        if self.fail:
            raise LLMError("boom")
        return self.result


def ready(db):
    uid = user(db, 1)
    with_profile(db, uid)
    return uid, public_job(db)


def test_limit_is_five():
    assert DAILY_LIMIT == 5


def test_make_then_load(db_session):
    uid, job_id = ready(db_session)
    client = FakeClient()
    saved = make_prep(db_session, uid, job_id, client, NOW)
    assert saved.questions == GOOD and saved.created_at == NOW
    sent, job = client.calls[0]
    assert "Asha Rao" not in sent and "Python" in sent and job.title == "Backend Engineer"
    assert load_prep(db_session, uid, job_id) == saved


def test_redo_replaces(db_session):
    uid, job_id = ready(db_session)
    make_prep(db_session, uid, job_id, FakeClient(), NOW)
    new = (PrepQuestion("projects", "Walk me through it", ("Pipeline",)),)
    make_prep(db_session, uid, job_id, FakeClient(new), NOW + timedelta(hours=1))
    assert len(db_session.scalars(select(InterviewPrep)).all()) == 1
    assert load_prep(db_session, uid, job_id).questions == new


def test_no_profile(db_session):
    uid = user(db_session, 1)
    job_id, client = public_job(db_session), FakeClient()
    with pytest.raises(DraftError, match=NO_PROFILE):
        make_prep(db_session, uid, job_id, client, NOW)
    assert client.calls == [] and used_today(db_session, uid, NOW) == 0


def test_job_not_visible(db_session):
    a, b = user(db_session, 1), user(db_session, 2)
    with_profile(db_session, b)
    run_pipeline_private(db_session, a)
    private_id = db_session.scalars(select(Job.id)).one()
    for job_id in (private_id, 999999):
        with pytest.raises(JobNotFound):
            make_prep(db_session, b, job_id, FakeClient(), NOW)
    assert used_today(db_session, b, NOW) == 0


def run_pipeline_private(db, owner):
    from jobhunter.pipeline import run_pipeline

    run_pipeline(db, [], [(owner, FakeAdapter("gmail_alerts", [raw()]))], now=NOW)


def test_five_a_day_resets_on_ist_day(db_session):
    uid, job_id = ready(db_session)
    late = datetime(2026, 11, 13, 18, 0, tzinfo=UTC)  # 23:30 IST
    for _ in range(5):
        make_prep(db_session, uid, job_id, FakeClient(), late)
    client = FakeClient()
    with pytest.raises(DraftError, match=re.escape(LIMIT_REACHED)):
        make_prep(db_session, uid, job_id, client, late)
    assert client.calls == []
    next_day = datetime(2026, 11, 13, 18, 40, tzinfo=UTC)  # 00:10 IST
    make_prep(db_session, uid, job_id, client, next_day)
    assert len(client.calls) == 1 and used_today(db_session, uid, next_day) == 1


def test_limit_separate_from_drafts_and_per_user(db_session):
    uid, job_id = ready(db_session)
    other = user(db_session, 2)
    with_profile(db_session, other)
    for _ in range(drafts.DAILY_LIMIT):
        drafts.make_draft(db_session, uid, job_id, DraftClient(), NOW)
    make_prep(db_session, uid, job_id, FakeClient(), NOW)  # drafts used up: prep still works
    assert drafts.used_today(db_session, uid, NOW) == drafts.DAILY_LIMIT
    for _ in range(4):
        make_prep(db_session, uid, job_id, FakeClient(), NOW)
    make_prep(db_session, other, job_id, FakeClient(), NOW)  # each user has their own five
    assert used_today(db_session, uid, NOW) == 5 and used_today(db_session, other, NOW) == 1


def test_failed_redo_keeps_old_prep_and_counts(db_session):
    uid, job_id = ready(db_session)
    make_prep(db_session, uid, job_id, FakeClient(), NOW)
    with pytest.raises(DraftError, match=FAILED):
        make_prep(db_session, uid, job_id, FakeClient(fail=True), NOW)
    assert load_prep(db_session, uid, job_id).questions == GOOD
    assert used_today(db_session, uid, NOW) == 2


def test_other_user_cannot_see(db_session):
    uid, job_id = ready(db_session)
    other = user(db_session, 2)
    make_prep(db_session, uid, job_id, FakeClient(), NOW)
    assert load_prep(db_session, other, job_id) is None


def test_plain_text_for_copy(db_session):
    uid, job_id = ready(db_session)
    saved = make_prep(db_session, uid, job_id, FakeClient(), NOW)
    assert saved.text == ("Technical\n1. What is an index?\n   - B-tree\n   - Used in JobHunter"
                          "\n\nBehavioural and HR\n2. Why Acme? (not on your resume)"
                          "\n   - Product")
