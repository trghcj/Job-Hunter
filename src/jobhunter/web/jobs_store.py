"""My jobs: a user's matches, saved and applied jobs, and status changes."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from sqlalchemy import Select, and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from jobhunter.db import Job, JobScore, JobStatus
from jobhunter.matching.fit import LEVEL_MIN, level_of
from jobhunter.pipeline import APPLIED_STAGES, ist_day_start, status_join, visible_to
from jobhunter.user_settings import get_user_setting

Tab = Literal["matches", "saved", "applied"]
TABS: tuple[str, ...] = ("matches", "saved", "applied")
STATUSES = ("new", "saved", "hidden", *APPLIED_STAGES)
MAX_NOTE = 500
EARLY_STAGES = ("new", "saved", "applied")
LATER_STAGES = ("interviewing", "offer", "rejected")
DEFAULT_MAX_AGE_DAYS = 14


@dataclass(frozen=True)
class JobCard:
    job_id: int
    title: str
    company: str
    location_text: str | None
    work_mode: str
    source: str
    posted_at: datetime | None
    url: str
    status: str
    score: float | None
    level: str | None = None  # strong / good / weak, once the user has a profile
    reason: str | None = None  # why it fits
    status_at: datetime | None = None  # when the user saved / applied / hid it
    ai_fit: int | None = None  # Gemini's 1-5 rating, when it reviewed this job
    note: str | None = None  # the user's own note (tracker)
    followed: bool = False  # the user follows this company (set by the web layer)
    salary_text: str | None = None  # as the job lists it


# Matches can show only jobs at a level or better, or only the ones Gemini reviewed.
FIT_FILTERS = ("strong", "good", "ai")


# Sort choices per tab; the first is the default (best fit / most recently changed).
SORTS = {"matches": ("best", "newest", "company"),
         "saved": ("recent", "newest", "company"),
         "applied": ("recent", "newest", "company")}
MAX_QUERY = 100
MAX_WORDS = 5


def search_words(q: str | None) -> list[str]:
    """At most MAX_WORDS words from the search box (MAX_QUERY characters)."""
    return (q or "")[:MAX_QUERY].split()[:MAX_WORDS]


def _like(word: str) -> str:
    """An ILIKE pattern that matches `word` literally anywhere (% and _ are not wildcards)."""
    escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _matches_word(word: str):
    pattern = _like(word)
    return or_(Job.title.ilike(pattern, escape="\\"), Job.company.ilike(pattern, escape="\\"),
               Job.location_text.ilike(pattern, escape="\\"),
               func.array_to_string(Job.skills, " ").ilike(pattern, escape="\\"))


def _search_and_sort(stmt: Select, q: str | None, sort: str | None) -> Select:
    for word in search_words(q):
        stmt = stmt.where(_matches_word(word))
    if sort == "newest":
        return stmt.order_by(None).order_by(Job.posted_at.desc().nulls_last(),
                                             Job.first_seen_at.desc(), Job.id.desc())
    if sort == "company":
        return stmt.order_by(None).order_by(func.lower(Job.company), func.lower(Job.title),
                                             Job.id)
    return stmt


SkillLists = list[list[str] | None]  # each match's skills (inside the classes, `list` is a method)
SalaryRows = list[tuple[str, str | None, str]]  # (title, city, salary text) per job


class JobsView(Protocol):
    def list(self, user_id: int, tab: str, limit: int = 100, fit: str | None = None,
             q: str | None = None, sort: str | None = None) -> list[JobCard]: ...
    def counts(self, user_id: int) -> dict[str, int]: ...
    def new_today(self, user_id: int, now: datetime | None = None) -> int: ...
    def match_skills(self, user_id: int) -> SkillLists: ...
    def match_salaries(self, user_id: int) -> SalaryRows: ...
    def set_status(self, user_id: int, job_id: int, status: str,
                   backwards: bool = True) -> bool: ...
    def set_note(self, user_id: int, job_id: int, note: str) -> bool: ...


def _card(job: Job, status: str | None, score: float | None, reason: str | None,
          status_at: datetime | None, ai_fit: int | None, note: str | None) -> JobCard:
    level = level_of(score) if reason and score is not None else None
    return JobCard(job.id, job.title, job.company, job.location_text, job.work_mode or "unknown",
                   job.source, job.posted_at, job.url, status or "new", score, level, reason,
                   status_at, ai_fit, note, salary_text=job.salary_text)


COLUMNS = (Job, JobStatus.status, JobScore.final_score, JobScore.fit_reason,
           JobStatus.updated_at, JobScore.llm_fit, JobStatus.notes)


def _tab_query(session: Session, user_id: int, tab: str, fit: str | None = None) -> Select:
    """The jobs on one tab, best first (Matches) or most recent first (Saved, Applied)."""
    if tab in ("saved", "applied"):
        return (select(*COLUMNS)
                .join(JobStatus, status_join(user_id))
                .outerjoin(JobScore, and_(JobScore.job_id == Job.id,
                                          JobScore.user_id == user_id))
                .where(JobStatus.status.in_(APPLIED_STAGES if tab == "applied" else (tab,)),
                       visible_to(user_id))
                .order_by(JobStatus.updated_at.desc().nulls_last(), Job.id.desc()))
    max_age = int(get_user_setting(session, user_id, "max_age_days", DEFAULT_MAX_AGE_DAYS))
    cutoff = datetime.now(UTC) - timedelta(days=max_age)
    stmt = (select(*COLUMNS)
            .join(JobScore, and_(JobScore.job_id == Job.id, JobScore.user_id == user_id))
            .outerjoin(JobStatus, status_join(user_id))
            .where(JobScore.passed_filters.is_(True), visible_to(user_id),
                   Job.first_seen_at >= cutoff,
                   or_(JobStatus.status.is_(None),
                       JobStatus.status.not_in(("hidden", *APPLIED_STAGES))))
            .order_by(JobScore.final_score.desc().nulls_last(),
                      Job.posted_at.desc().nulls_last(), Job.id))
    if fit == "ai":
        stmt = stmt.where(JobScore.llm_fit.is_not(None))
    elif fit in FIT_FILTERS:  # a level exists only once the fit has a reason
        stmt = stmt.where(JobScore.fit_reason.is_not(None),
                          JobScore.final_score >= LEVEL_MIN[fit])
    return stmt

class JobsStore:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sessions = session_factory

    def list(self, user_id: int, tab: str, limit: int = 100, fit: str | None = None,
             q: str | None = None, sort: str | None = None) -> list[JobCard]:
        """One tab's jobs; `q` keeps jobs whose title, company, place or skills contain
        every word, and `sort` is one of SORTS[tab] (anything else keeps the default)."""
        with self._sessions() as session:
            stmt = _search_and_sort(_tab_query(session, user_id, tab, fit), q, sort)
            stmt = stmt.limit(limit)
            return [_card(*row) for row in session.execute(stmt)]

    def counts(self, user_id: int) -> dict[str, int]:
        """How many jobs each tab holds (Matches counts every level)."""
        with self._sessions() as session:
            return {tab: session.scalar(select(func.count()).select_from(
                        _tab_query(session, user_id, tab).order_by(None).subquery())) or 0
                    for tab in TABS}

    def match_skills(self, user_id: int) -> SkillLists:
        """The skills of every job on this user's Matches tab (for skill-gap insights)."""
        with self._sessions() as session:
            matches = _tab_query(session, user_id, "matches").order_by(None).subquery()
            return [skills for skills in session.scalars(
                select(Job.skills).join(matches, Job.id == matches.c.id))]

    def match_salaries(self, user_id: int) -> SalaryRows:
        """Every job that passed this user's filters and lists a salary, whatever its age
        or tracker stage, except the ones they hid (for the salary view)."""
        with self._sessions() as session:
            stmt = (select(Job.title, Job.city, Job.salary_text)
                    .join(JobScore, and_(JobScore.job_id == Job.id,
                                         JobScore.user_id == user_id))
                    .outerjoin(JobStatus, status_join(user_id))
                    .where(JobScore.passed_filters.is_(True), visible_to(user_id),
                           Job.salary_text.is_not(None),
                           or_(JobStatus.status.is_(None), JobStatus.status != "hidden")))
            return [tuple(row) for row in session.execute(stmt)]

    def new_today(self, user_id: int, now: datetime | None = None) -> int:
        """Matches first seen since midnight India time (the greeting on My jobs);
        `now` defaults to the current time."""
        with self._sessions() as session:
            today = _tab_query(session, user_id, "matches").where(
                Job.first_seen_at >= ist_day_start(now or datetime.now(UTC)))
            return session.scalar(select(func.count()).select_from(
                today.order_by(None).subquery())) or 0

    def set_status(self, user_id: int, job_id: int, status: str,
                   backwards: bool = True) -> bool:
        """False (nothing changed) for an unknown status or a job this user cannot see.
        With backwards=False (email links, the extension), a job already interviewing, with
        an offer or rejected is not set back to new / saved / applied; that counts as done."""
        if status not in STATUSES:
            return False
        with self._sessions() as session:
            visible = session.scalar(select(Job.id).where(Job.id == job_id, visible_to(user_id)))
            if visible is None:
                return False
            if not backwards and status in EARLY_STAGES:
                current = session.scalar(select(JobStatus.status).where(
                    JobStatus.user_id == user_id, JobStatus.job_id == job_id))
                if current in LATER_STAGES:
                    return True
            now = datetime.now(UTC)
            applied = now if status in APPLIED_STAGES else None
            ins = insert(JobStatus).values(user_id=user_id, job_id=job_id, status=status,
                                           updated_at=now, applied_at=applied)
            changes = {"status": status, "updated_at": now}
            if applied:  # the first time only (weekly progress counts applications)
                changes["applied_at"] = func.coalesce(JobStatus.applied_at, applied)
            session.execute(ins.on_conflict_do_update(
                index_elements=[JobStatus.user_id, JobStatus.job_id], set_=changes))
            session.commit()
            return True

    def set_note(self, user_id: int, job_id: int, note: str) -> bool:
        """The user's note on a job they track (blank clears it); False if not tracked."""
        clean = note.strip()[:MAX_NOTE] or None
        with self._sessions() as session:
            result = session.execute(
                update(JobStatus)
                .where(JobStatus.user_id == user_id, JobStatus.job_id == job_id,
                       JobStatus.status.in_(APPLIED_STAGES))
                .values(notes=clean))
            session.commit()
            return result.rowcount == 1
