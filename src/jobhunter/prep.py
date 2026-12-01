"""Interview prep for one job: likely questions with talking points, written by an AI when
the user asks (feature 3).

Works like drafts.py: only the latest prep per user per job is kept, clicking Write or Redo
is the user's consent for that job, and the profile goes out without its first line. It has
its own limit, DAILY_LIMIT attempts per user per IST day, counted before the call so
failures count too. The reply is checked by llm.client.parse_prep and shown as plain text.
"""

import logging
from dataclasses import asdict, dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobhunter.db import InterviewPrep, PrepUsage
from jobhunter.drafts import NO_PROFILE, DraftError, _day, _visible_job
from jobhunter.llm.client import PREP_KINDS, JobForReview, LLMClient, LLMError, PrepQuestion
from jobhunter.profile import for_llm, load_profile

log = logging.getLogger(__name__)

DAILY_LIMIT = 5
LIMIT_REACHED = "Daily interview prep limit reached (5 a day), try again tomorrow."
FAILED = "Couldn't write interview prep right now, try again later."
KIND_LABELS = {"technical": "Technical", "projects": "Your projects",
               "behavioural": "Behavioural and HR"}
GAP_NOTE = " (not on your resume)"


@dataclass(frozen=True)
class SavedPrep:
    questions: tuple[PrepQuestion, ...]
    created_at: datetime

    def grouped(self) -> list[tuple[str, list[tuple[int, PrepQuestion]]]]:
        """(heading, [(number, question)]) per kind, in PREP_KINDS order, numbered 1..n."""
        groups, n = [], 0
        for kind in PREP_KINDS:
            items = []
            for question in (q for q in self.questions if q.kind == kind):
                n += 1
                items.append((n, question))
            if items:
                groups.append((KIND_LABELS[kind], items))
        return groups

    @property
    def text(self) -> str:
        """Every question and point as plain text, for Copy all."""
        blocks = []
        for heading, items in self.grouped():
            lines = [heading]
            for n, q in items:
                lines.append(f"{n}. {q.question}{GAP_NOTE if q.gap else ''}")
                lines.extend(f"   - {p}" for p in q.points)
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)


def used_today(session: Session, user_id: int, now: datetime) -> int:
    calls = session.scalar(select(PrepUsage.calls).where(
        PrepUsage.user_id == user_id, PrepUsage.day == _day(now)))
    return calls or 0


def _count_attempt(session: Session, user_id: int, now: datetime) -> None:
    stmt = insert(PrepUsage).values(user_id=user_id, day=_day(now), calls=1)
    session.execute(stmt.on_conflict_do_update(
        index_elements=[PrepUsage.user_id, PrepUsage.day],
        set_={"calls": PrepUsage.calls + 1}))
    session.commit()


def make_prep(session: Session, user_id: int, job_id: int, client: LLMClient,
              now: datetime) -> SavedPrep:
    """Write (or rewrite) this job's prep. Raises DraftError with a message for the user;
    on failure the existing prep is left as it was."""
    job = _visible_job(session, user_id, job_id)
    saved = load_profile(session, user_id)
    if saved is None:
        raise DraftError(NO_PROFILE)
    if used_today(session, user_id, now) >= DAILY_LIMIT:
        raise DraftError(LIMIT_REACHED)
    _count_attempt(session, user_id, now)
    try:
        questions = client.prep(for_llm(saved.text), JobForReview(
            job.id, job.title, job.company, job.location_text, job.description or ""))
    except LLMError as exc:
        log.warning("Interview prep failed: %s: %s", type(exc).__name__, exc)
        raise DraftError(FAILED) from exc
    values = {"questions": [asdict(q) for q in questions], "created_at": now}
    stmt = insert(InterviewPrep).values(user_id=user_id, job_id=job_id, **values)
    session.execute(stmt.on_conflict_do_update(
        index_elements=[InterviewPrep.user_id, InterviewPrep.job_id], set_=values))
    session.commit()
    return SavedPrep(tuple(questions), now)


def _question(item: dict) -> PrepQuestion:
    return PrepQuestion(item["kind"], item["question"], tuple(item["points"]),
                        bool(item.get("gap")))


def load_prep(session: Session, user_id: int, job_id: int) -> SavedPrep | None:
    row = session.scalar(select(InterviewPrep).where(InterviewPrep.user_id == user_id,
                                                     InterviewPrep.job_id == job_id))
    if row is None:
        return None
    return SavedPrep(tuple(_question(i) for i in row.questions or ()), row.created_at)
