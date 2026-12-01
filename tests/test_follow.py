"""Followed companies: the per-user list (Postgres) and pinning in the daily digest."""

from datetime import UTC, datetime

from sqlalchemy import select, update

from jobhunter import profile
from jobhunter.db import Job, JobScore
from jobhunter.follow import (
    MAX_FOLLOWED,
    MAX_NAME,
    follow,
    is_followed,
    load_followed,
    unfollow,
)
from jobhunter.pipeline import run_pipeline, select_digest
from jobhunter.user_settings import set_user_setting
from tests.test_pipeline import FakeAdapter, raw
from tests.test_pipeline_users import user

NOW = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)


# ---- the list

def test_follow_and_unfollow(db_session):
    uid = user(db_session, 1)
    assert load_followed(db_session, uid) == ()
    assert follow(db_session, uid, "  Acme   Pvt Ltd ") is True
    assert follow(db_session, uid, "acme") is False  # same company
    assert follow(db_session, uid, "Zeta Labs") is True
    assert load_followed(db_session, uid) == ("Acme Pvt Ltd", "Zeta Labs")
    assert unfollow(db_session, uid, "ACME") is True
    assert unfollow(db_session, uid, "ACME") is False
    assert load_followed(db_session, uid) == ("Zeta Labs",)


def test_blank_long_and_too_many(db_session):
    uid = user(db_session, 1)
    assert follow(db_session, uid, "   ") is False and follow(db_session, uid, "!!!") is False
    follow(db_session, uid, "x" * 300)
    assert len(load_followed(db_session, uid)[0]) == MAX_NAME == 100
    for i in range(MAX_FOLLOWED + 5):
        follow(db_session, uid, f"Company {i}")
    assert len(load_followed(db_session, uid)) == MAX_FOLLOWED == 50


def test_per_user(db_session):
    a, b = user(db_session, 1), user(db_session, 2)
    follow(db_session, a, "Acme")
    assert load_followed(db_session, b) == ()


def test_bad_stored_value_ignored(db_session):
    uid = user(db_session, 1)
    set_user_setting(db_session, uid, "followed_companies", {"evil": 1})
    assert load_followed(db_session, uid) == ()
    set_user_setting(db_session, uid, "followed_companies", ["Acme", 5, ""])
    assert load_followed(db_session, uid) == ("Acme",)


def test_is_followed_matches_like_avoid_lists():
    followed = ("Acme Pvt. Ltd.", "Zeta")
    assert is_followed(followed, "ACME") and is_followed(followed, "acme private limited")
    assert not is_followed(followed, "Acme Labs") and not is_followed(followed, "")


# ---- the digest

def scored(db, uid, scores: dict[str, float]) -> None:
    run_pipeline(db, [FakeAdapter("fake", [raw(company=c) for c in scores])], now=NOW)
    for job in db.scalars(select(Job)):
        db.execute(update(JobScore).where(JobScore.user_id == uid, JobScore.job_id == job.id)
                   .values(final_score=scores[job.company], fit_reason="fits"))
    db.commit()


def test_followed_jobs_pinned_first(db_session):
    uid = user(db_session, 1)
    scored(db_session, uid, {"Big": 0.9, "Mid": 0.7, "Small Co": 0.5})
    follow(db_session, uid, "small co")
    digest = select_digest(db_session, uid, NOW, 14, 25)
    assert [d.company for d in digest] == ["Small Co", "Big", "Mid"]
    assert [d.followed for d in digest] == [True, False, False]


def test_followed_jobs_skip_the_fit_level_but_not_the_limit(db_session):
    uid = user(db_session, 1)
    profile.save_profile(db_session, uid, "Asha\nPython", NOW)
    set_user_setting(db_session, uid, "digest_fit", "strong")
    scored(db_session, uid, {"Big": 0.9, "Weak": 0.2, "Other": 0.3})
    assert [d.company for d in select_digest(db_session, uid, NOW, 14, 25)] == ["Big"]
    follow(db_session, uid, "Weak")
    assert [d.company for d in select_digest(db_session, uid, NOW, 14, 25)] == ["Weak", "Big"]
    assert [d.company for d in select_digest(db_session, uid, NOW, 14, 1)] == ["Weak"]


def test_following_does_not_skip_filters(db_session):
    uid = user(db_session, 1)
    scored(db_session, uid, {"Acme": 0.9})
    db_session.execute(update(JobScore).values(passed_filters=False))
    db_session.commit()
    follow(db_session, uid, "Acme")
    assert select_digest(db_session, uid, NOW, 14, 25) == []
