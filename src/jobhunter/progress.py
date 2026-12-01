"""Weekly progress email (feature 6): one user's job-search week in numbers, on Sundays.

Applications are counted by job_status.applied_at (the first time a job reached an applied
stage), so moving a job on to Interviewing does not count it twice. Everything is per user.
"""

import html
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from jobhunter.db import Job, JobStatus
from jobhunter.insights import SkillCount, skill_gaps
from jobhunter.notify.email_resend import IST
from jobhunter.pipeline import APPLIED_STAGES
from jobhunter.profile import load_profile
from jobhunter.web.jobs_store import _tab_query

WEEK = timedelta(days=7)
FORWARD = ("interviewing", "offer")


@dataclass(frozen=True)
class WeekProgress:
    applied_week: int  # first applied in the last 7 days
    applied_total: int  # every job in an applied stage
    interviewing: int
    offers: int
    rejected: int
    moved_week: int  # reached interviewing or offer in the last 7 days
    new_matches: int  # matches first seen in the last 7 days
    saved: int
    top_gap: SkillCount | None  # the skill your matches ask for most that you lack

    @property
    def responses(self) -> int:
        return self.interviewing + self.offers + self.rejected

    @property
    def response_rate(self) -> int | None:
        """Percent of applications that heard back, once there is one."""
        return round(100 * self.responses / self.applied_total) if self.applied_total else None

    @property
    def empty(self) -> bool:
        return not (self.applied_total or self.new_matches or self.saved)


def _count(session: Session, user_id: int, *where) -> int:
    return session.scalar(select(func.count()).select_from(JobStatus).where(
        JobStatus.user_id == user_id, *where)) or 0


def _matches_this_week(session: Session, user_id: int, cutoff: datetime) -> int:
    week = _tab_query(session, user_id, "matches").where(Job.first_seen_at >= cutoff)
    return session.scalar(select(func.count()).select_from(week.order_by(None).subquery())) or 0


def _top_gap(session: Session, user_id: int) -> SkillCount | None:
    saved = load_profile(session, user_id)
    if saved is None:
        return None
    matches = _tab_query(session, user_id, "matches").order_by(None).subquery()
    skills = session.scalars(select(Job.skills).join(matches, Job.id == matches.c.id))
    report = skill_gaps(skills, saved.skills, top=1)
    return report.missing[0] if report.missing else None


def week_progress(session: Session, user_id: int, now: datetime) -> WeekProgress:
    cutoff = now - WEEK
    by_status = dict(session.execute(
        select(JobStatus.status, func.count()).where(JobStatus.user_id == user_id)
        .group_by(JobStatus.status)).all())
    return WeekProgress(
        applied_week=_count(session, user_id, JobStatus.applied_at >= cutoff),
        applied_total=sum(by_status.get(s, 0) for s in APPLIED_STAGES),
        interviewing=by_status.get("interviewing", 0),
        offers=by_status.get("offer", 0),
        rejected=by_status.get("rejected", 0),
        moved_week=_count(session, user_id, JobStatus.status.in_(FORWARD),
                          JobStatus.updated_at >= cutoff),
        new_matches=_matches_this_week(session, user_id, cutoff),
        saved=by_status.get("saved", 0),
        top_gap=_top_gap(session, user_id),
    )


# ------------------------------------------------------------------ the email

def _n(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def _subject(p: WeekProgress, now: datetime) -> str:
    day = now.astimezone(IST)
    parts = []
    if p.applied_week:
        parts.append(f"{p.applied_week} applied")
    if p.moved_week:
        parts.append(f"{p.moved_week} moved forward")
    if not parts and p.new_matches:
        parts.append(_n(p.new_matches, "new match", "new matches"))
    lead = f"Your JobHunter week: {', '.join(parts)}" if parts else "Your JobHunter week"
    return f"{lead} · {day.day} {day:%b}"


def _lines(p: WeekProgress) -> list[tuple[str, str]]:
    """(heading, line) pairs, in order."""
    week = [f"Applied to {_n(p.applied_week, 'job', 'jobs')}"]
    if p.moved_week:
        week.append(f"{p.moved_week} moved to interview or offer")
    week.append(_n(p.new_matches, "new match", "new matches"))
    lines = [("This week", " · ".join(week))]
    if p.applied_total:
        lines.append(("So far", " · ".join([
            _n(p.applied_total, "application", "applications"), f"{p.interviewing} interviewing",
            _n(p.offers, "offer", "offers"), f"{p.rejected} rejected"])))
        lines.append(("", f"Response rate {p.response_rate}% ({p.responses} of "
                          f"{p.applied_total} heard back)"))
    if p.top_gap:
        lines.append(("", f"Skill to learn next: {p.top_gap.skill}, asked for in "
                          f"{p.top_gap.percent}% of your matches"))
    if not p.applied_week:
        nudge = (f"You have {_n(p.saved, 'saved job', 'saved jobs')}. Pick one to apply to "
                 "this week." if p.saved else
                 "No applications this week. Your best matches are on My jobs.")
        lines.append(("", nudge))
    return lines


def build_progress(p: WeekProgress, now: datetime, site_url: str) -> tuple[str, str, str]:
    """(subject, html, text) for one user's weekly progress email."""
    subject = _subject(p, now)
    site = site_url.rstrip("/") + "/"
    e = html.escape
    rows = "".join(
        (f'<h3 style="font-size:15px;margin:16px 0 4px">{e(head)}</h3>' if head else "")
        + f'<p style="font-size:14px;margin:4px 0">{e(line)}</p>'
        for head, line in _lines(p))
    html_body = (
        '<div style="font-family:Arial,Helvetica,sans-serif;max-width:640px;margin:0 auto;'
        f'color:#111827"><h2 style="font-size:20px;margin:0 0 4px">{e(subject)}</h2>{rows}'
        f'<p style="margin-top:18px"><a href="{e(site)}" style="color:#8F5A12">Open My jobs</a>'
        "</p></div>")
    text = "\n".join([subject, ""] + [f"{head}\n{line}" if head else line
                                     for head, line in _lines(p)] + ["", f"Open My jobs: {site}"])
    return subject, html_body, text
