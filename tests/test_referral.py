"""Referral messages against Postgres: make, redo, edit, own 5-a-day limit, who sees what."""

import re
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from jobhunter import prep
from jobhunter.db import Job, ReferralRow
from jobhunter.drafts import NO_PROFILE, DraftError, JobNotFound
from jobhunter.llm.client import LLMError, Referral
from jobhunter.referral import (
    BAD_RELATION,
    DAILY_LIMIT,
    FAILED,
    LIMIT_REACHED,
    MAX_MESSAGE_EDIT,
    load_referral,
    make_referral,
    save_referral,
    used_today,
)
from tests.test_drafts import public_job, with_profile
from tests.test_pipeline import FakeAdapter, raw
from tests.test_pipeline_users import user
from tests.test_prep import FakeClient as PrepClient

NOW = datetime(2026, 11, 13, 6, 0, tzinfo=UTC)
GOOD = Referral("Hi [Name], applying for Backend Engineer at Acme.", "Hi [Name],\n\nI am...")


class FakeClient:
    provider = "fake"

    def __init__(self, referral=GOOD, fail=False):
        self.result, self.fail, self.calls = referral, fail, []

    def referral(self, profile_text, job, relation):
        self.calls.append((profile_text, job, relation))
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
    saved = make_referral(db_session, uid, job_id, client, "college", NOW)
    assert (saved.relation, saved.note, saved.message) == ("college", GOOD.note, GOOD.message)
    assert saved.created_at == saved.updated_at == NOW
    sent, job, relation = client.calls[0]
    assert "Asha Rao" not in sent and "Python" in sent
    assert job.title == "Backend Engineer" and relation == "college"
    assert load_referral(db_session, uid, job_id) == saved


def test_unknown_relation_not_counted(db_session):
    uid, job_id = ready(db_session)
    client = FakeClient()
    with pytest.raises(DraftError, match=BAD_RELATION):
        make_referral(db_session, uid, job_id, client, "boss", NOW)
    assert client.calls == [] and used_today(db_session, uid, NOW) == 0


def test_redo_replaces(db_session):
    uid, job_id = ready(db_session)
    make_referral(db_session, uid, job_id, FakeClient(), "none", NOW)
    later = NOW + timedelta(hours=1)
    make_referral(db_session, uid, job_id, FakeClient(Referral("N2", "M2")), "friend", later)
    assert len(db_session.scalars(select(ReferralRow)).all()) == 1
    saved = load_referral(db_session, uid, job_id)
    assert (saved.relation, saved.note, saved.message, saved.created_at) == (
        "friend", "N2", "M2", later)


def test_edits_kept_and_capped(db_session):
    uid, job_id = ready(db_session)
    assert save_referral(db_session, uid, job_id, "n", "m", NOW) is False
    make_referral(db_session, uid, job_id, FakeClient(), "none", NOW)
    later = NOW + timedelta(hours=1)
    assert save_referral(db_session, uid, job_id, "  My note  ", " My message ", later) is True
    saved = load_referral(db_session, uid, job_id)
    assert (saved.note, saved.message, saved.updated_at) == ("My note", "My message", later)
    save_referral(db_session, uid, job_id, "word " * 100, "m" * 5000, later)
    saved = load_referral(db_session, uid, job_id)
    assert len(saved.note) <= 300 and len(saved.message) == MAX_MESSAGE_EDIT


def test_no_profile(db_session):
    uid = user(db_session, 1)
    job_id, client = public_job(db_session), FakeClient()
    with pytest.raises(DraftError, match=NO_PROFILE):
        make_referral(db_session, uid, job_id, client, "none", NOW)
    assert client.calls == [] and used_today(db_session, uid, NOW) == 0


def test_job_not_visible(db_session):
    from jobhunter.pipeline import run_pipeline

    a, b = user(db_session, 1), user(db_session, 2)
    with_profile(db_session, b)
    run_pipeline(db_session, [], [(a, FakeAdapter("gmail_alerts", [raw()]))], now=NOW)
    private_id = db_session.scalars(select(Job.id)).one()
    for job_id in (private_id, 999999):
        with pytest.raises(JobNotFound):
            make_referral(db_session, b, job_id, FakeClient(), "none", NOW)
    assert used_today(db_session, b, NOW) == 0


def test_five_a_day_resets_on_ist_day(db_session):
    uid, job_id = ready(db_session)
    late = datetime(2026, 11, 13, 18, 0, tzinfo=UTC)  # 23:30 IST
    for _ in range(5):
        make_referral(db_session, uid, job_id, FakeClient(), "none", late)
    client = FakeClient()
    with pytest.raises(DraftError, match=re.escape(LIMIT_REACHED)):
        make_referral(db_session, uid, job_id, client, "none", late)
    assert client.calls == []
    next_day = datetime(2026, 11, 13, 18, 40, tzinfo=UTC)  # 00:10 IST
    make_referral(db_session, uid, job_id, client, "none", next_day)
    assert used_today(db_session, uid, next_day) == 1


def test_limit_separate_from_prep(db_session):
    uid, job_id = ready(db_session)
    for _ in range(prep.DAILY_LIMIT):
        prep.make_prep(db_session, uid, job_id, PrepClient(), NOW)
    make_referral(db_session, uid, job_id, FakeClient(), "none", NOW)
    assert used_today(db_session, uid, NOW) == 1


def test_failed_redo_keeps_old_and_counts(db_session):
    uid, job_id = ready(db_session)
    make_referral(db_session, uid, job_id, FakeClient(), "none", NOW)
    save_referral(db_session, uid, job_id, "Edited", "Edited msg", NOW)
    with pytest.raises(DraftError, match=FAILED):
        make_referral(db_session, uid, job_id, FakeClient(fail=True), "none", NOW)
    assert load_referral(db_session, uid, job_id).note == "Edited"
    assert used_today(db_session, uid, NOW) == 2


def test_other_user_cannot_see_or_edit(db_session):
    uid, job_id = ready(db_session)
    other = user(db_session, 2)
    make_referral(db_session, uid, job_id, FakeClient(), "none", NOW)
    assert load_referral(db_session, other, job_id) is None
    assert save_referral(db_session, other, job_id, "x", "y", NOW) is False
    assert load_referral(db_session, uid, job_id).note == GOOD.note
