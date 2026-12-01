"""Reads and writes the web pages' values in PostgreSQL.

UserStore: one signed-in user's own settings, profile (resume), Gmail and run history.
AdminStore: the owner's shared settings (sources, company watchlist) and users.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from jobhunter import accounts, drafts, extension_tokens, follow, prep, profile, referral
from jobhunter import avoid as avoid_lists
from jobhunter.avoid import Avoid
from jobhunter.crypto import CryptoError
from jobhunter.db import Job, Run, SearchProfile
from jobhunter.drafts import SavedDraft
from jobhunter.extension_tokens import TokenRow
from jobhunter.llm.client import LLMClient
from jobhunter.mail_account import (
    MailView,
    delete_account,
    gmail_adapter,
    mail_view,
    save_account,
    set_send_digest,
)
from jobhunter.matching.fit import LEVEL_MIN
from jobhunter.pipeline import refilter_for_user, visible_to
from jobhunter.sources.catalog import SOURCE_LABELS, is_enabled
from jobhunter.sources.gmail_alerts import GmailError
from jobhunter.sources.watchlist import Company, companies_from_setting, companies_to_setting
from jobhunter.user_settings import (
    BUILTIN_PROFILE,
    get_setting,
    get_user_setting,
    load_active_searches,
    seed_user,
    set_setting,
    set_user_setting,
)
from jobhunter.web.forms import ProfileForm

DEFAULT_MAX_JOBS = 25
DEFAULT_MAX_AGE_DAYS = 14


def rescore_user(session: Session, user_id: int) -> None:
    """Re-filter and re-score one user's recent jobs now, so a change shows at once."""
    searches = load_active_searches(session, user_id)
    if any(s.titles for s in searches):
        max_age = int(get_user_setting(session, user_id, "max_age_days", DEFAULT_MAX_AGE_DAYS))
        refilter_for_user(session, user_id, searches, datetime.now(UTC), max_age)


@dataclass(frozen=True)
class JobBrief:
    title: str
    company: str


@dataclass(frozen=True)
class DraftView:
    """What the cover letter page shows for one job."""

    title: str
    company: str
    url: str | None
    has_profile: bool
    draft: SavedDraft | None


@dataclass(frozen=True)
class PrepView:
    """What the interview prep page shows for one job."""

    title: str
    company: str
    url: str | None
    has_profile: bool
    prep: prep.SavedPrep | None


@dataclass(frozen=True)
class ReferralView:
    """What the referral message page shows for one job."""

    title: str
    company: str
    url: str | None
    has_profile: bool
    referral: referral.SavedReferral | None


@dataclass(frozen=True)
class ProfileView:
    """What the My profile card shows."""

    text: str
    skills: tuple[str, ...]
    llm_review: bool
    digest_fit: str
    updated_at: str | None
    weekly_progress: bool = True  # the Sunday progress email (on unless turned off)


@dataclass(frozen=True)
class RunRow:
    source: str
    started_at: datetime | None
    ok: bool | None
    fetched: int | None
    inserted: int | None
    error: str | None


class SettingsStore(Protocol):
    def load(self) -> ProfileForm: ...
    def save(self, form: ProfileForm) -> None: ...
    def recent_runs(self, limit: int = 8) -> list[RunRow]: ...
    def load_mail(self) -> MailView: ...
    def save_mail(self, address: str, app_password: str | None, senders: list[str]) -> None: ...
    def delete_mail(self) -> None: ...
    def set_send_digest(self, on: bool) -> None: ...
    def test_mail(self) -> str: ...
    def tokens(self) -> list[TokenRow]: ...
    def create_token(self, label: str) -> str: ...
    def revoke_token(self, token_id: int) -> bool: ...
    def load_avoid(self) -> Avoid: ...
    def reasons_for(self, job_id: int) -> tuple[JobBrief | None, list[str]]: ...
    def add_reason(self, job_id: int, reason: str) -> bool: ...
    def remove_avoid(self, kind: str, value: str) -> bool: ...
    def load_profile(self) -> ProfileView: ...
    def save_profile_text(self, text: str) -> None: ...
    def upload_resume(self, data: bytes) -> None: ...
    def save_profile_options(self, llm_review: bool, digest_fit: str,
                             weekly_progress: bool = True) -> None: ...
    def load_draft(self, job_id: int) -> DraftView | None: ...
    def make_draft(self, job_id: int, client: LLMClient) -> None: ...
    def save_letter(self, job_id: int, letter: str, summary: str | None = None) -> bool: ...
    def load_prep(self, job_id: int) -> PrepView | None: ...
    def make_prep(self, job_id: int, client: LLMClient) -> None: ...
    def load_referral(self, job_id: int) -> ReferralView | None: ...
    def load_followed(self) -> tuple[str, ...]: ...
    def follow_company(self, name: str) -> bool: ...
    def unfollow_company(self, name: str) -> bool: ...
    def follow_job(self, job_id: int) -> bool | None: ...
    def make_referral(self, job_id: int, client: LLMClient, relation: str) -> None: ...
    def save_referral(self, job_id: int, note: str, message: str) -> bool: ...


def _active_profile(session: Session, user_id: int) -> SearchProfile:
    def find() -> SearchProfile | None:
        return session.scalars(
            select(SearchProfile)
            .where(SearchProfile.user_id == user_id, SearchProfile.active.is_(True))
            .order_by(SearchProfile.id)
        ).first()

    profile = find()
    if profile is None:
        seed_user(session, user_id)
        profile = find()
    assert profile is not None
    return profile


class UserStore:
    """Everything here is scoped to one user id, fixed at construction."""

    def __init__(self, session_factory: sessionmaker[Session], user_id: int,
                 settings_key: str = "") -> None:
        self._sessions = session_factory
        self.user_id = user_id
        self._key = settings_key

    # ---- profile (resume text); saving it re-scores this user's jobs at once

    def _rescore(self, session: Session) -> None:
        rescore_user(session, self.user_id)

    # ---- avoid lists ("Not interested" reasons); each change re-scores at once

    def _visible_job(self, session: Session, job_id: int) -> Job | None:
        return session.scalar(select(Job).where(Job.id == job_id, visible_to(self.user_id)))

    def _profile_skills(self, session: Session) -> set[str]:
        saved = profile.load_profile(session, self.user_id)
        return set(saved.skills) if saved else set()

    def load_avoid(self) -> Avoid:
        with self._sessions() as session:
            return avoid_lists.load_avoid(session, self.user_id)

    def reasons_for(self, job_id: int) -> tuple[JobBrief | None, list[str]]:
        with self._sessions() as session:
            job = self._visible_job(session, job_id)
            if job is None:
                return None, []
            return (JobBrief(job.title, job.company),
                    avoid_lists.reason_options(job, self._profile_skills(session)))

    def add_reason(self, job_id: int, reason: str) -> bool:
        with self._sessions() as session:
            job = self._visible_job(session, job_id)
            added = job is not None and avoid_lists.add_reason(
                session, self.user_id, job, reason, self._profile_skills(session))
            if added:
                self._rescore(session)
            return added

    def remove_avoid(self, kind: str, value: str) -> bool:
        with self._sessions() as session:
            removed = avoid_lists.remove_entry(session, self.user_id, kind, value)
            if removed:
                self._rescore(session)
            return removed

    # ---- cover letter and resume tips (drafts.py)

    def load_draft(self, job_id: int) -> DraftView | None:
        """None when the job does not exist or this user may not see it."""
        with self._sessions() as session:
            job = self._visible_job(session, job_id)
            if job is None:
                return None
            return DraftView(job.title, job.company, job.url,
                             profile.load_profile(session, self.user_id) is not None,
                             drafts.load_draft(session, self.user_id, job_id))

    def make_draft(self, job_id: int, client: LLMClient) -> None:
        with self._sessions() as session:
            drafts.make_draft(session, self.user_id, job_id, client, datetime.now(UTC))

    def save_letter(self, job_id: int, letter: str, summary: str | None = None) -> bool:
        with self._sessions() as session:
            return drafts.save_letter(session, self.user_id, job_id, letter, datetime.now(UTC),
                                      summary)

    # ---- interview prep (prep.py)

    def load_prep(self, job_id: int) -> PrepView | None:
        """None when the job does not exist or this user may not see it."""
        with self._sessions() as session:
            job = self._visible_job(session, job_id)
            if job is None:
                return None
            return PrepView(job.title, job.company, job.url,
                            profile.load_profile(session, self.user_id) is not None,
                            prep.load_prep(session, self.user_id, job_id))

    def make_prep(self, job_id: int, client: LLMClient) -> None:
        with self._sessions() as session:
            prep.make_prep(session, self.user_id, job_id, client, datetime.now(UTC))

    # ---- followed companies (follow.py)

    def load_followed(self) -> tuple[str, ...]:
        with self._sessions() as session:
            return follow.load_followed(session, self.user_id)

    def follow_company(self, name: str) -> bool:
        with self._sessions() as session:
            return follow.follow(session, self.user_id, name)

    def unfollow_company(self, name: str) -> bool:
        with self._sessions() as session:
            return follow.unfollow(session, self.user_id, name)

    def follow_job(self, job_id: int) -> bool | None:
        """Follow or unfollow this job's company: the new state, or None if not visible."""
        with self._sessions() as session:
            job = self._visible_job(session, job_id)
            if job is None:
                return None
            if follow.unfollow(session, self.user_id, job.company):
                return False
            return follow.follow(session, self.user_id, job.company)

    # ---- referral message (referral.py)

    def load_referral(self, job_id: int) -> ReferralView | None:
        """None when the job does not exist or this user may not see it."""
        with self._sessions() as session:
            job = self._visible_job(session, job_id)
            if job is None:
                return None
            return ReferralView(job.title, job.company, job.url,
                                profile.load_profile(session, self.user_id) is not None,
                                referral.load_referral(session, self.user_id, job_id))

    def make_referral(self, job_id: int, client: LLMClient, relation: str) -> None:
        with self._sessions() as session:
            referral.make_referral(session, self.user_id, job_id, client, relation,
                                   datetime.now(UTC))

    def save_referral(self, job_id: int, note: str, message: str) -> bool:
        with self._sessions() as session:
            return referral.save_referral(session, self.user_id, job_id, note, message,
                                          datetime.now(UTC))

    def load_profile(self) -> ProfileView:
        with self._sessions() as session:
            saved = profile.load_profile(session, self.user_id)
            return ProfileView(saved.text if saved else "", saved.skills if saved else (),
                               profile.get_flag(session, self.user_id),
                               profile.digest_fit(session, self.user_id),
                               saved.updated_at if saved else None,
                               bool(get_user_setting(session, self.user_id,
                                                     "weekly_progress", True)))

    def save_profile_text(self, text: str) -> None:
        with self._sessions() as session:
            profile.save_profile(session, self.user_id, text, datetime.now(UTC))
            self._rescore(session)

    def upload_resume(self, data: bytes) -> None:
        """Raises profile.ProfileError with a message for the user. The PDF is not kept."""
        self.save_profile_text(profile.pdf_text(data))

    def save_profile_options(self, llm_review: bool, digest_fit: str,
                             weekly_progress: bool = True) -> None:
        if digest_fit not in LEVEL_MIN:
            raise ValueError("Pick how many jobs to email you.")
        with self._sessions() as session:
            set_user_setting(session, self.user_id, "llm_review", bool(llm_review))
            set_user_setting(session, self.user_id, "digest_fit", digest_fit)
            set_user_setting(session, self.user_id, "weekly_progress", bool(weekly_progress))

    # ---- Gmail account (password is write-only from the page's point of view)

    def load_mail(self) -> MailView:
        with self._sessions() as session:
            return mail_view(session, self.user_id)

    def save_mail(self, address: str, app_password: str | None, senders: list[str]) -> None:
        with self._sessions() as session:
            save_account(session, self.user_id, address, app_password, senders, self._key)

    def delete_mail(self) -> None:
        with self._sessions() as session:
            delete_account(session, self.user_id)

    def set_send_digest(self, on: bool) -> None:
        with self._sessions() as session:
            set_send_digest(session, self.user_id, on)

    def test_mail(self) -> str:
        with self._sessions() as session:
            try:
                adapter = gmail_adapter(session, self.user_id, self._key)
                if adapter is None:
                    return "Save a Gmail account first."
                waiting = adapter.count_waiting()
            except (CryptoError, GmailError) as exc:
                return f"Not connected: {exc}"
        return f"Connected. {waiting} job-alert emails are waiting to be read."

    # ---- connected browsers (the extension); the raw token is returned once, never stored

    def tokens(self) -> list[TokenRow]:
        with self._sessions() as session:
            return extension_tokens.list_tokens(session, self.user_id)

    def create_token(self, label: str) -> str:
        with self._sessions() as session:
            return extension_tokens.create_token(session, self.user_id, label)

    def revoke_token(self, token_id: int) -> bool:
        with self._sessions() as session:
            return extension_tokens.revoke_token(session, self.user_id, token_id)

    # ---- search profile and personal settings

    def load(self) -> ProfileForm:
        with self._sessions() as session:
            profile = _active_profile(session, self.user_id)
            digest = get_user_setting(session, self.user_id, "digest", {}) or {}
            to = get_user_setting(session, self.user_id, "digest_to", []) or []
            max_age = get_user_setting(session, self.user_id, "max_age_days", DEFAULT_MAX_AGE_DAYS)
            return ProfileForm(
                titles=list(profile.titles or []),
                cities=list(profile.cities or []),
                work_modes=list(profile.work_modes or BUILTIN_PROFILE["work_modes"]),
                min_years=profile.min_years,
                max_years=profile.max_years,
                exclude_words=list(profile.exclude_words or []),
                digest_to=[to] if isinstance(to, str) else list(to),
                max_jobs=int(digest.get("max_jobs", DEFAULT_MAX_JOBS)),
                max_age_days=int(max_age),
            )

    def save(self, form: ProfileForm) -> None:
        with self._sessions() as session:
            profile = _active_profile(session, self.user_id)
            profile.titles = form.titles
            profile.cities = form.cities
            profile.work_modes = form.work_modes
            profile.min_years = form.min_years
            profile.max_years = form.max_years
            profile.exclude_words = form.exclude_words
            session.commit()

            digest = dict(get_user_setting(session, self.user_id, "digest", {}) or {})
            digest["max_jobs"] = form.max_jobs
            set_user_setting(session, self.user_id, "digest", digest)
            set_user_setting(session, self.user_id, "digest_to", form.digest_to)
            set_user_setting(session, self.user_id, "max_age_days", form.max_age_days)
            self._rescore(session)

    def recent_runs(self, limit: int = 8) -> list[RunRow]:
        """Shared runs plus this user's own Gmail, email and AI review runs; never other
        users'."""
        with self._sessions() as session:
            prefixes = ("gmail_alerts", "email", "llm")
            personal = or_(*(Run.source.like(f"{p}:%") for p in prefixes))
            mine = Run.source.in_(tuple(f"{p}:{self.user_id}" for p in prefixes))
            stmt = (select(Run).where(or_(~personal, mine))
                    .order_by(Run.id.desc()).limit(limit))
            return [RunRow(r.source, r.started_at, r.ok, r.fetched, r.inserted, r.error)
                    for r in session.scalars(stmt)]


class AdminStore:
    """The owner's page: shared sources and watchlist, and the users list."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sessions = session_factory

    def load_sources(self) -> dict[str, bool]:
        with self._sessions() as session:
            sources = get_setting(session, "sources", {}) or {}
            return {name: is_enabled(sources, name) for name in SOURCE_LABELS}

    def load_watchlist(self) -> list[Company]:
        with self._sessions() as session:
            return companies_from_setting(get_setting(session, "company_watchlist", []))

    def save_sources_and_watchlist(self, enabled: dict[str, bool],
                                   watchlist: list[Company]) -> None:
        with self._sessions() as session:
            sources = dict(get_setting(session, "sources", {}) or {})  # keeps unknown keys
            for name, on in enabled.items():
                sources[name] = {**(sources.get(name) or {}), "enabled": on}
            set_setting(session, "sources", sources)
            set_setting(session, "company_watchlist", companies_to_setting(watchlist))

    def users(self) -> list[accounts.UserRow]:
        with self._sessions() as session:
            return accounts.list_users(session)

    def set_blocked(self, user_id: int, blocked: bool) -> None:
        with self._sessions() as session:
            accounts.set_blocked(session, user_id, blocked)
