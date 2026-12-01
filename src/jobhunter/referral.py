"""A LinkedIn referral request for one job, written by an AI when the user asks (feature 4).

The user copies the note and message and sends them on LinkedIn themselves; JobHunter never
opens, sends or automates anything there. Works like drafts.py: the latest message per user
per job is kept with the user's edits, the profile goes out without its first line, and
neither the user's nor the referrer's name is sent (the texts use [Name] / [Your name]).
How the user knows the person is one of llm.client.RELATIONS, never free text. Its own
limit: DAILY_LIMIT attempts per user per IST day, counted before the call.
"""

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobhunter.db import ReferralRow, ReferralUsage
from jobhunter.drafts import NO_PROFILE, DraftError, _visible_job, count_attempt, used_on_day
from jobhunter.llm.client import RELATIONS, JobForReview, LLMClient, LLMError, fit_note
from jobhunter.profile import for_llm, load_profile

log = logging.getLogger(__name__)

DAILY_LIMIT = 5
MAX_MESSAGE_EDIT = 2000
BAD_RELATION = "Pick how you know this person."
LIMIT_REACHED = "Daily referral message limit reached (5 a day), try again tomorrow."
FAILED = "Couldn't write a referral message right now, try again later."
RELATION_LABELS = {"none": "No connection", "college": "Same college",
                   "colleague": "Former colleague", "friend": "Friend or acquaintance"}


@dataclass(frozen=True)
class SavedReferral:
    relation: str
    note: str
    message: str
    created_at: datetime
    updated_at: datetime


def used_today(session: Session, user_id: int, now: datetime) -> int:
    return used_on_day(session, ReferralUsage, user_id, now)


def make_referral(session: Session, user_id: int, job_id: int, client: LLMClient,
                  relation: str, now: datetime) -> SavedReferral:
    """Write (or rewrite) this job's referral request. Raises DraftError with a message for
    the user; on failure the saved one is left as it was."""
    if relation not in RELATIONS:
        raise DraftError(BAD_RELATION)
    job = _visible_job(session, user_id, job_id)
    saved = load_profile(session, user_id)
    if saved is None:
        raise DraftError(NO_PROFILE)
    if used_today(session, user_id, now) >= DAILY_LIMIT:
        raise DraftError(LIMIT_REACHED)
    count_attempt(session, ReferralUsage, user_id, now)
    try:
        referral = client.referral(for_llm(saved.text), JobForReview(
            job.id, job.title, job.company, job.location_text, job.description or ""), relation)
    except LLMError as exc:
        log.warning("Referral message failed: %s: %s", type(exc).__name__, exc)
        raise DraftError(FAILED) from exc
    values = {"relation": relation, "note": referral.note, "message": referral.message,
              "created_at": now, "updated_at": now}
    stmt = insert(ReferralRow).values(user_id=user_id, job_id=job_id, **values)
    session.execute(stmt.on_conflict_do_update(
        index_elements=[ReferralRow.user_id, ReferralRow.job_id], set_=values))
    session.commit()
    return SavedReferral(relation, referral.note, referral.message, now, now)


def load_referral(session: Session, user_id: int, job_id: int) -> SavedReferral | None:
    row = session.scalar(select(ReferralRow).where(ReferralRow.user_id == user_id,
                                                   ReferralRow.job_id == job_id))
    if row is None:
        return None
    return SavedReferral(row.relation, row.note, row.message, row.created_at, row.updated_at)


def save_referral(session: Session, user_id: int, job_id: int, note: str, message: str,
                  now: datetime) -> bool:
    """Keep the user's edits (the note stays within LinkedIn's 300 characters); False when
    there is no saved message to edit."""
    result = session.execute(
        update(ReferralRow)
        .where(ReferralRow.user_id == user_id, ReferralRow.job_id == job_id)
        .values(note=fit_note(note), message=message.strip()[:MAX_MESSAGE_EDIT],
                updated_at=now))
    session.commit()
    return result.rowcount == 1
