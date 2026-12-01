"""fetch -> normalize -> dedupe -> filter -> score -> pick digest.

No source-specific code lives here. Each adapter runs inside its own try/except and gets
one row in `runs`; a failing source never stops the others.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, Select, and_, func, literal_column, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobhunter.avoid import Avoid, load_avoid
from jobhunter.db import Job, JobOwner, JobScore, JobStatus, Run
from jobhunter.follow import is_followed, load_followed
from jobhunter.matching.filters import (
    DEFAULT_MAX_AGE_DAYS,
    FilterResult,
    apply_filters,
    title_score,
)
from jobhunter.matching.fit import LEVEL_MIN, blend, level_of, local_fit
from jobhunter.matching.skills import extract_skills
from jobhunter.models import RawJob
from jobhunter.normalize import NormalizedJob, normalize_job
from jobhunter.profile import digest_fit, load_profile
from jobhunter.sources.base import Search, SourceAdapter
from jobhunter.user_settings import active_user_searches, get_setting, get_user_setting

if TYPE_CHECKING:
    from jobhunter.llm.client import LLMClient

log = logging.getLogger(__name__)

BATCH = 200
BACKFILL_BATCH = 500
DEFAULT_MAX_JOBS = 25
EXPERIENCE_UNSTATED_PENALTY = 0.1
REMOTE_UNCONFIRMED_PENALTY = 0.1


@dataclass
class SourceResult:
    source: str
    fetched: int = 0
    inserted: int = 0
    ok: bool = True
    error: str | None = None


@dataclass(frozen=True)
class DigestJob:
    job_id: int
    title: str
    company: str
    location_text: str | None
    work_mode: str
    url: str
    salary_text: str | None
    posted_at: datetime | None
    source: str
    score: float
    reason: str | None = None  # why it fits (None until the user has a profile)
    level: str | None = None  # strong / good / weak
    ai_fit: int | None = None  # Gemini's 1-5 rating, when it reviewed this job
    followed: bool = False  # from a company the user follows (pinned to the top)


@dataclass
class UserResult:
    scored: int = 0
    passed: int = 0
    digest: list[DigestJob] = field(default_factory=list)


@dataclass
class RunSummary:
    sources: list[SourceResult] = field(default_factory=list)
    users: dict[int, UserResult] = field(default_factory=dict)


def _batches(items: list, size: int = BATCH):
    for i in range(0, len(items), size):
        yield items[i : i + size]


# ------------------------------------------------------------------ ingest

def _job_row(j: NormalizedJob, now: datetime, private: bool) -> dict:
    return {
        "dedupe_key": j.dedupe_key,
        "source": j.raw.source,
        "source_job_id": j.raw.source_job_id,
        "url": j.raw.url,
        "title": j.raw.title,
        "company": j.raw.company,
        "location_text": j.raw.location_text,
        "city": j.city,
        "country": j.country,
        "work_mode": j.work_mode,
        "description": j.raw.description,
        "salary_text": j.raw.salary_text,
        "posted_at": j.raw.posted_at,
        "first_seen_at": now,
        "last_seen_at": now,
        "private": private,
        **job_skill_columns(j.raw.title, j.raw.description),
    }


def job_skill_columns(title: str, description: str | None) -> dict[str, list[str]]:
    """The skills a job names (title + description), and those in its title."""
    title_skills = extract_skills(title)
    return {"skills": sorted(title_skills | extract_skills(description)),
            "title_skills": sorted(title_skills)}


def backfill_job_skills(session: Session) -> int:
    """Fill skills for jobs saved before they were recorded. Returns how many."""
    done = 0
    while True:
        rows = session.scalars(select(Job).where(Job.skills.is_(None)).limit(BACKFILL_BATCH)).all()
        if not rows:
            return done
        for job in rows:
            cols = job_skill_columns(job.title, job.description)
            job.skills, job.title_skills = cols["skills"], cols["title_skills"]
        session.commit()
        done += len(rows)


def upsert_jobs(session: Session, jobs: Sequence[NormalizedJob], now: datetime,
                private_to: int | None = None) -> int:
    """Insert new jobs, bump last_seen_at on known ones. Returns how many were new.

    Public sources make a job public. A job from someone's Gmail (private_to) is visible
    only to them (job_owners) until a public source also finds it; it never turns a public
    job private."""
    rows = [_job_row(j, now, private_to is not None) for j in jobs]
    inserted = 0
    for chunk in _batches(rows):
        ins = insert(Job).values(chunk)
        updates = {"last_seen_at": ins.excluded.last_seen_at,
                   "skills": func.coalesce(Job.skills, ins.excluded.skills),
                   "title_skills": func.coalesce(Job.title_skills, ins.excluded.title_skills)}
        if private_to is None:
            updates["private"] = False
        stmt = ins.on_conflict_do_update(index_elements=[Job.dedupe_key], set_=updates)
        stmt = stmt.returning(Job.id, literal_column("(xmax = 0)"))  # true when inserted
        result = session.execute(stmt).all()
        inserted += sum(1 for _, was_new in result if was_new)
        if private_to is not None and result:
            owners = insert(JobOwner).values(
                [{"job_id": job_id, "user_id": private_to} for job_id, _ in result])
            session.execute(owners.on_conflict_do_nothing())
    session.commit()
    return inserted


def ingest_source(
    session: Session, adapter: SourceAdapter, searches: list[Search], now: datetime,
    private_to: int | None = None,
) -> SourceResult:
    name = adapter.name if private_to is None else f"{adapter.name}:{private_to}"
    result = SourceResult(source=name)
    run = Run(source=name, started_at=now)
    session.add(run)
    session.commit()

    jobs: dict[str, NormalizedJob] = {}
    try:
        for search in searches:
            for raw in adapter.fetch(search):
                result.fetched += 1
                job = normalize_job(raw)
                jobs.setdefault(job.dedupe_key, job)
    except Exception as exc:  # one broken source must not stop the run
        result.ok, result.error = False, f"{type(exc).__name__}: {exc}"[:500]
        log.error("Source %s failed: %s", name, result.error)

    try:
        result.inserted = upsert_jobs(session, list(jobs.values()), now, private_to)
    except Exception as exc:
        session.rollback()
        result.ok = False
        result.error = result.error or f"saving jobs failed: {type(exc).__name__}"
        log.error("Saving jobs from %s failed: %s", name, type(exc).__name__)

    run.finished_at = datetime.now(UTC)
    run.ok, run.error = result.ok, result.error
    run.fetched, run.inserted = result.fetched, result.inserted
    session.commit()
    log.info("%s: fetched %d, new %d", name, result.fetched, result.inserted)
    return result


def combined_search(per_user: dict[int, list[Search]]) -> Search | None:
    """One search for the shared fetch: every user's titles (most common first), the widest
    experience range, all cities and work modes. Each user's own filters run afterwards."""
    counts: dict[str, int] = {}
    spelling: dict[str, str] = {}
    lows: list[int] = []
    highs: list[int] = []
    for searches in per_user.values():
        mine: set[str] = set()
        for search in searches:
            lows.append(search.min_years)
            highs.append(search.max_years)
            for title in search.titles:
                key = " ".join(title.lower().split())
                spelling.setdefault(key, " ".join(title.split()))
                mine.add(key)
        for key in mine:
            counts[key] = counts.get(key, 0) + 1
    if not counts:
        return None
    ordered = sorted(counts, key=lambda k: (-counts[k], k))
    return Search(titles=[spelling[k] for k in ordered], cities=[],
                  work_modes=["onsite", "hybrid", "remote"], min_years=min(lows),
                  max_years=max(highs), exclude_words=[])


# ------------------------------------------------------------------ filter + score

def provisional_score(result: FilterResult) -> float:
    """Phase 1 score until embeddings/LLM arrive in Phase 4: penalties only."""
    score = 1.0
    if result.experience_unstated:
        score -= EXPERIENCE_UNSTATED_PENALTY
    if result.remote_unconfirmed:
        score -= REMOTE_UNCONFIRMED_PENALTY
    return round(score, 4)


def _row_to_normalized(row: Job) -> NormalizedJob:
    raw = RawJob(
        source=row.source,
        source_job_id=row.source_job_id,
        url=row.url,
        title=row.title,
        company=row.company,
        location_text=row.location_text,
        description=row.description,
        posted_at=row.posted_at,
        salary_text=row.salary_text,
    )
    return NormalizedJob(raw, row.city, row.country, row.work_mode or "unknown", row.dedupe_key)


def best_result(
    job: NormalizedJob, searches: list[Search], now: datetime, max_age_days: int,
    avoid: Avoid | None = None,
) -> FilterResult:
    """A job passes if any active profile accepts it and the user does not avoid its company
    or city; otherwise report the closest miss."""
    results = [apply_filters(job, s, now=now, max_age_days=max_age_days) for s in searches]
    passed = [r for r in results if r.passed]
    if not passed:
        return max(results, key=lambda r: r.title_score)
    best = max(passed, key=provisional_score)
    if avoid and avoid.avoids_company(job.raw.company):
        return replace(best, passed=False, reason="you avoid this company")
    if avoid and (city := avoid.avoided_city(job.city, job.work_mode)):
        return replace(best, passed=False, reason=f"you avoid {city}")
    return best


def visible_to(user_id: int) -> ColumnElement[bool]:
    """SQL condition: the job is public, or private to this user."""
    mine = select(JobOwner.job_id).where(JobOwner.job_id == Job.id,
                                         JobOwner.user_id == user_id).exists()
    return or_(Job.private.is_(False), mine)


# After "applied" a user can move a job on through the tracker on My jobs → Applied.
APPLIED_STAGES = ("applied", "interviewing", "offer", "rejected")


def status_join(user_id: int) -> ColumnElement[bool]:
    return and_(JobStatus.job_id == Job.id, JobStatus.user_id == user_id)


def _open_for() -> ColumnElement[bool]:
    """Not yet emailed to the joined user and not hidden by them."""
    return and_(JobStatus.emailed_at.is_(None),
                or_(JobStatus.status.is_(None), JobStatus.status != "hidden"))


def visible_jobs(user_id: int) -> Select:
    """Jobs this user may see, with their own status row (if any) outer-joined."""
    return select(Job).outerjoin(JobStatus, status_join(user_id)).where(visible_to(user_id))


def _reviews(session: Session, user_id: int) -> dict[int, tuple[int, str | None]]:
    """Gemini's rating and reason for this user's reviewed jobs."""
    rows = session.execute(select(JobScore.job_id, JobScore.llm_fit, JobScore.llm_json).where(
        JobScore.user_id == user_id, JobScore.llm_fit.is_not(None)))
    return {job_id: (fit, (data or {}).get("reason")) for job_id, fit, data in rows}


def _scored(job: Job, result: FilterResult, profile_skills: set[str] | None,
            review: tuple[int, str | None] | None, avoid: Avoid) -> dict:
    """final_score, skill_score and fit_reason for a job that passed the filters."""
    if profile_skills is None:
        return {"final_score": provisional_score(result), "skill_score": None,
                "fit_reason": None}
    if job.skills is None:  # saved before skills were recorded
        cols = job_skill_columns(job.title, job.description)
        skills, title_skills = cols["skills"], cols["title_skills"]
    else:
        skills, title_skills = job.skills, job.title_skills or []
    rejected_role = bool(avoid.titles) and title_score(job.title, list(avoid.titles)) == 1.0
    fit = local_fit(set(skills), set(title_skills), profile_skills, result.title_score,
                    result.experience_unstated, result.remote_unconfirmed,
                    avoid_skills=set(avoid.skills), rejected_role=rejected_role)
    if review is None:
        return {"final_score": fit.score, "skill_score": fit.skill, "fit_reason": fit.reason}
    llm_fit, llm_reason = review
    return {"final_score": blend(fit.score, llm_fit), "skill_score": fit.skill,
            "fit_reason": llm_reason or fit.reason}


def refilter_for_user(
    session: Session, user_id: int, searches: list[Search], now: datetime, max_age_days: int
) -> tuple[int, int]:
    """Re-run this user's filters on every recent job they can see and were not sent, and
    score the ones that pass by fit to their profile, so settings changes apply at once."""
    cutoff = now - timedelta(days=max_age_days)
    stmt = visible_jobs(user_id).where(Job.first_seen_at >= cutoff, _open_for())
    profile = load_profile(session, user_id)
    profile_skills = set(profile.skills) if profile else None
    reviews = _reviews(session, user_id) if profile else {}
    avoid = load_avoid(session, user_id)
    rows = []
    for job in session.scalars(stmt):
        result = best_result(_row_to_normalized(job), searches, now, max_age_days, avoid)
        scored = (_scored(job, result, profile_skills, reviews.get(job.id), avoid)
                  if result.passed
                  else {"final_score": None, "skill_score": None, "fit_reason": None})
        rows.append({
            "user_id": user_id,
            "job_id": job.id,
            "passed_filters": result.passed,
            "filter_reason": result.reason,
            "title_score": result.title_score,
            **scored,
            "scored_at": now,
        })
    for chunk in _batches(rows):
        ins = insert(JobScore).values(chunk)
        updates = ("passed_filters", "filter_reason", "title_score", "final_score",
                   "skill_score", "fit_reason", "scored_at")
        session.execute(ins.on_conflict_do_update(
            index_elements=[JobScore.user_id, JobScore.job_id],
            set_={k: ins.excluded[k] for k in updates},
        ))
    session.commit()
    return len(rows), sum(1 for r in rows if r["passed_filters"])


# ------------------------------------------------------------------ digest

def select_digest(
    session: Session, user_id: int, now: datetime, max_age_days: int, max_jobs: int
) -> list[DigestJob]:
    """The user's best new jobs; with a profile, only those at their chosen fit level.
    Jobs from companies the user follows come first, whatever their fit level."""
    cutoff = now - timedelta(days=max_age_days)
    has_profile = load_profile(session, user_id) is not None
    followed = load_followed(session, user_id)
    stmt = (
        select(Job, JobScore.final_score, JobScore.fit_reason, JobScore.llm_fit)
        .join(JobScore, and_(JobScore.job_id == Job.id, JobScore.user_id == user_id))
        .outerjoin(JobStatus, status_join(user_id))
        .where(
            JobScore.passed_filters.is_(True),
            _open_for(),
            or_(JobStatus.status.is_(None), JobStatus.status.not_in(APPLIED_STAGES)),
            visible_to(user_id),
            Job.first_seen_at >= cutoff,
        )
        .order_by(JobScore.final_score.desc(), Job.posted_at.desc().nulls_last(), Job.id)
    )
    min_score = LEVEL_MIN[digest_fit(session, user_id)] if has_profile else None
    picked = []
    for job, score, reason, ai_fit in session.execute(stmt):
        pinned = is_followed(followed, job.company)
        if not pinned and min_score is not None and (score or 0.0) < min_score:
            continue
        picked.append(DigestJob(
            job_id=job.id, title=job.title, company=job.company,
            location_text=job.location_text, work_mode=job.work_mode or "unknown",
            url=job.url, salary_text=job.salary_text, posted_at=job.posted_at,
            source=job.source, score=score or 0.0,
            reason=reason if has_profile else None,
            level=level_of(score or 0.0) if has_profile else None,
            ai_fit=ai_fit if has_profile else None, followed=pinned,
        ))
    picked.sort(key=lambda d: not d.followed)  # stable: best first within each group
    return picked[:max_jobs]


FOLLOW_UP_DAYS = (7, 14)  # India dates since you marked a job applied
MAX_FOLLOW_UPS = 5


@dataclass(frozen=True)
class Followup:
    job_id: int
    title: str
    company: str
    days: int  # since it was marked applied


def followups(session: Session, user_id: int, now: datetime) -> list[Followup]:
    """Applied jobs with no news exactly 7 or 14 India days later: worth a follow-up.
    Moving a job on (interviewing, offer, rejected) stops the reminders."""
    today = now.astimezone(IST).date()
    stmt = (select(Job.id, Job.title, Job.company, JobStatus.updated_at)
            .join(JobStatus, status_join(user_id))
            .where(JobStatus.status == "applied", JobStatus.updated_at.is_not(None),
                   JobStatus.updated_at >= now - timedelta(days=max(FOLLOW_UP_DAYS) + 2),
                   visible_to(user_id))
            .order_by(JobStatus.updated_at, Job.id))
    due = []
    for job_id, title, company, updated in session.execute(stmt):
        days = (today - updated.astimezone(IST).date()).days
        if days in FOLLOW_UP_DAYS:
            due.append(Followup(job_id, title, company, days))
    return due[:MAX_FOLLOW_UPS]


def mark_emailed(session: Session, user_id: int, job_ids: Sequence[int], now: datetime) -> None:
    if not job_ids:
        return
    ins = insert(JobStatus).values(
        [{"user_id": user_id, "job_id": i, "emailed_at": now, "updated_at": now}
         for i in job_ids]
    )
    session.execute(ins.on_conflict_do_update(
        index_elements=[JobStatus.user_id, JobStatus.job_id],
        set_={"emailed_at": ins.excluded.emailed_at, "updated_at": ins.excluded.updated_at},
    ))
    session.commit()


# ------------------------------------------------------------------ once per day

IST = timezone(timedelta(hours=5, minutes=30))


def ist_day_start(now: datetime) -> datetime:
    """Midnight IST of `now`'s IST date, as a UTC datetime."""
    local = now.astimezone(IST)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(UTC)


def ran_successfully_today(session: Session, now: datetime) -> bool:
    """True if a run already finished its email step without error today (IST).
    Backup schedule times use this so you never get two digests in a day."""
    stmt = select(Run.id).where(
        Run.source == "email",
        Run.ok.is_(True),
        Run.started_at >= ist_day_start(now),
        Run.started_at < ist_day_start(now) + timedelta(days=1),
    )
    return session.scalars(stmt.limit(1)).first() is not None


# ------------------------------------------------------------------ whole run

def _user_limits(session: Session, user_id: int) -> tuple[int, int]:
    digest = get_user_setting(session, user_id, "digest", {}) or {}
    max_age = get_user_setting(session, user_id, "max_age_days", DEFAULT_MAX_AGE_DAYS)
    return int(max_age), int(digest.get("max_jobs", DEFAULT_MAX_JOBS))


def run_pipeline(
    session: Session,
    shared_adapters: Sequence[SourceAdapter],
    gmail: Sequence[tuple[int, SourceAdapter]] = (),
    now: datetime | None = None,
    llm: "LLMClient | None" = None,
) -> RunSummary:
    """Fetch once for everyone, read each user's Gmail, then filter and pick a digest per
    user. Users without job titles (or blocked) are skipped."""
    now = now or datetime.now(UTC)
    summary = RunSummary()
    per_user = active_user_searches(session)
    combined = combined_search(per_user)
    if combined is None:
        log.warning("No user has job titles; nothing to search for")
        return summary

    for adapter in shared_adapters:
        summary.sources.append(ingest_source(session, adapter, [combined], now))
    for user_id, adapter in gmail:
        if user_id in per_user:
            summary.sources.append(
                ingest_source(session, adapter, [combined], now, private_to=user_id))

    from jobhunter.review import DEFAULT_MAX_CALLS, CallBudget, review_top_jobs

    llm_settings = get_setting(session, "llm", {}) or {}
    budget = CallBudget(int(llm_settings.get("max_calls_per_run", DEFAULT_MAX_CALLS)))
    for user_id, searches in per_user.items():
        max_age, max_jobs = _user_limits(session, user_id)
        scored, passed = refilter_for_user(session, user_id, searches, now, max_age)
        review_top_jobs(session, user_id, llm, now, budget)
        digest = select_digest(session, user_id, now, max_age, max_jobs)
        summary.users[user_id] = UserResult(scored, passed, digest)
    return summary


def rescore_all(session: Session, now: datetime) -> int:
    """Re-filter and re-score every active user's recent jobs. Returns users rescored."""
    per_user = active_user_searches(session)
    for user_id, searches in per_user.items():
        max_age, _ = _user_limits(session, user_id)
        refilter_for_user(session, user_id, searches, now, max_age)
    return len(per_user)
