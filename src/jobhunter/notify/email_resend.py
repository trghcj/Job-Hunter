"""Digest email: build plain HTML + text, send through Resend, then mark jobs as emailed.

Jobs are marked only after Resend accepts the email, so a failed send is retried by the
next run. Error messages never contain the API key.
"""

import html
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

import httpx

from jobhunter.pipeline import DigestJob, Followup
from jobhunter.usage import CallBudget, Limits

log = logging.getLogger(__name__)

PROVIDER = "resend"
LIMITS = Limits(daily=100, monthly=3000, per_run=5)
RESEND_URL = "https://api.resend.com/emails"
DEFAULT_FROM = "JobHunter <onboarding@resend.dev>"
IST = timezone(timedelta(hours=5, minutes=30))
LIMIT_REACHED = {PROVIDER: "Resend email limit reached for today",
                 "gmail_smtp": "Gmail sending limit reached for today"}
MODE_LABELS = {"onsite": "On-site", "hybrid": "Hybrid", "remote": "Remote"}


class SendError(RuntimeError):
    """Sending failed (any sender). The message is safe to log and store."""


class ResendError(SendError):
    """Sending through Resend failed. Message is safe to log and store."""


class EmailSender(Protocol):
    def send(self, to: list[str], subject: str, html_body: str, text_body: str) -> str: ...


# ------------------------------------------------------------------ building

def _ago(posted: datetime | None, now: datetime) -> str | None:
    if posted is None:
        return None
    days = (now - posted).days
    return "today" if days <= 0 else f"{days}d ago"


def _safe_url(url: str) -> str | None:
    return url if url.startswith(("https://", "http://")) else None


def _details(job: DigestJob, now: datetime) -> list[str]:
    parts = [job.location_text, MODE_LABELS.get(job.work_mode), job.salary_text,
             _ago(job.posted_at, now)]
    return [p for p in parts if p]


FIT_COLOURS = {"strong": ("#E3EFE2", "#2F6B2C"), "good": ("#FBEBD2", "#7A4A0C"),
               "weak": ("#EEEAE4", "#5F574D")}


def _fit_label(job: DigestJob) -> str | None:
    return f"{job.level.capitalize()} fit" if job.level and job.reason else None


def _ai_label(job: DigestJob) -> str | None:
    """"Gemini 4/5" for jobs Gemini reviewed (its reason is the one shown)."""
    return f"Gemini {job.ai_fit}/5" if job.ai_fit and _fit_label(job) else None


def _fit_html(job: DigestJob) -> str:
    label = _fit_label(job)
    if not label:
        return ""
    bg, fg = FIT_COLOURS.get(job.level, FIT_COLOURS["weak"])
    return (f'<div style="font-size:13px;color:#111827;margin-top:4px">'
            f'<span style="background:{bg};color:{fg};font-weight:700;border-radius:999px;'
            f'padding:1px 8px;font-size:12px">{html.escape(label)}</span> '
            f"{_ai_html(job)}{html.escape(job.reason)}</div>")


def _ai_html(job: DigestJob) -> str:
    ai = _ai_label(job)
    if not ai:
        return ""
    return ('<span style="border:1px solid #E09F3E;color:#8F5A12;font-weight:700;'
            'border-radius:999px;padding:1px 8px;font-size:12px">'
            f'✦ {html.escape(ai)}</span> ')


ActionLinks = Callable[[int], dict[str, str]]  # job id -> {"save"|"applied"|"not_interested": url}
LINK_LABELS = (("save", "Save"), ("applied", "Applied"), ("not_interested", "Not interested"))


def _links_html(urls: dict[str, str] | None) -> str:
    if not urls:
        return ""
    links = " · ".join(
        f'<a href="{html.escape(urls[key])}" style="color:#8F5A12">{label}</a>'
        for key, label in LINK_LABELS if key in urls)
    return f'<div style="font-size:13px;margin-top:6px">{links}</div>'


FOLLOWED = "★ You follow this company"


def _followed_html(job: DigestJob) -> str:
    if not job.followed:
        return ""
    return ('<div style="font-size:12px;font-weight:700;color:#8F5A12;margin-bottom:2px">'
            f"{FOLLOWED}</div>")


def _job_html(job: DigestJob, now: datetime, urls: dict[str, str] | None = None) -> str:
    e = html.escape
    title = e(job.title)
    url = _safe_url(job.url)
    title_html = f'<a href="{e(url)}" style="color:#1a56db;text-decoration:none">{title}</a>' \
        if url else title
    details = " · ".join(e(d) for d in _details(job, now))
    return (
        '<tr><td style="padding:12px 0;border-bottom:1px solid #e5e7eb">'
        f"{_followed_html(job)}"
        f'<div style="font-size:16px;font-weight:600">{title_html}</div>'
        f'<div style="font-size:14px;color:#111827;margin-top:2px">{e(job.company)}</div>'
        f'<div style="font-size:13px;color:#6b7280;margin-top:2px">{details}</div>'
        f"{_fit_html(job)}"
        f'<div style="font-size:12px;color:#9ca3af;margin-top:2px">'
        f"{'' if _fit_label(job) else f'score {job.score:.2f} · '}via {e(job.source)}</div>"
        f"{_links_html(urls)}"
        "</td></tr>"
    )


def _job_text(job: DigestJob, now: datetime, urls: dict[str, str] | None = None) -> str:
    lines = [f"{job.title} — {job.company}", "  " + " · ".join(_details(job, now))]
    if job.followed:
        lines.append(f"  {FOLLOWED}")
    if label := _fit_label(job):
        ai = _ai_label(job)
        lines.append(f"  {label} · {ai + ' · ' if ai else ''}{job.reason}")
    if url := _safe_url(job.url):
        lines.append(f"  {url}")
    for key, label in LINK_LABELS:
        if urls and key in urls:
            lines.append(f"  {label}: {urls[key]}")
    return "\n".join(lines)


def _subject(jobs: Sequence[DigestJob], followups: Sequence[Followup], now: datetime) -> str:
    today = now.astimezone(IST)
    if jobs:
        noun = "job" if len(jobs) == 1 else "jobs"
        return f"JobHunter: {len(jobs)} new {noun} · {today.day} {today:%b}"
    noun = "application" if len(followups) == 1 else "applications"
    return f"JobHunter: follow up on {len(followups)} {noun} · {today.day} {today:%b}"


def _followup_line(f: Followup) -> str:
    return f"{f.title} · {f.company}, applied {f.days} days ago"


def _followups_html(followups: Sequence[Followup]) -> str:
    if not followups:
        return ""
    items = "".join(f'<li style="margin:4px 0">{html.escape(_followup_line(f))}</li>'
                    for f in followups)
    return ('<div style="margin-top:20px;padding:12px 14px;border:1px solid #E09F3E;'
            'border-radius:10px"><h3 style="font-size:16px;margin:0 0 6px">Follow up?</h3>'
            '<p style="font-size:13px;color:#6b7280;margin:0 0 6px">No update since you '
            'applied. A short, polite note to the recruiter often helps.</p>'
            f'<ul style="font-size:14px;margin:0;padding-left:18px">{items}</ul></div>')


def _followups_text(followups: Sequence[Followup]) -> str:
    if not followups:
        return ""
    lines = "\n".join(f"  - {_followup_line(f)}" for f in followups)
    return ("\n\nFollow up?\nNo update since you applied. A short, polite note to the "
            f"recruiter often helps.\n{lines}")


def build_digest(jobs: Sequence[DigestJob], now: datetime,
                 links: ActionLinks | None = None,
                 followups: Sequence[Followup] = ()) -> tuple[str, str, str]:
    """(subject, html, text). With `links`, each job gets Save / Applied / Not interested;
    applied jobs due a follow-up are listed after the new jobs."""
    urls = {j.job_id: links(j.job_id) for j in jobs} if links else {}
    subject = _subject(jobs, followups, now)
    rows = "".join(_job_html(j, now, urls.get(j.job_id)) for j in jobs)
    table = (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">'
             f"{rows}</table>") if jobs else ""
    lede = '<p style="font-size:13px;color:#6b7280;margin:0 0 8px">Best matches first.</p>' \
        if jobs else ""
    html_body = (
        '<div style="font-family:Arial,Helvetica,sans-serif;max-width:640px;margin:0 auto;'
        'color:#111827">'
        f'<h2 style="font-size:20px;margin:0 0 4px">{html.escape(subject)}</h2>'
        f"{lede}{table}{_followups_html(followups)}"
        "</div>"
    )
    text_body = subject + "\n\n" + "\n\n".join(_job_text(j, now, urls.get(j.job_id))
                                              for j in jobs) + _followups_text(followups)
    return subject, html_body, text_body


# ------------------------------------------------------------------ sending

class ResendSender:
    def __init__(self, api_key: str, from_addr: str = DEFAULT_FROM,
                 client: httpx.Client | None = None) -> None:
        self._api_key = api_key
        self.from_addr = from_addr
        self.client = client or httpx.Client(timeout=30)

    def send(self, to: list[str], subject: str, html_body: str, text_body: str) -> str:
        payload = {"from": self.from_addr, "to": to, "subject": subject,
                   "html": html_body, "text": text_body}
        try:
            resp = self.client.post(
                RESEND_URL, json=payload, headers={"Authorization": f"Bearer {self._api_key}"}
            )
        except httpx.HTTPError as exc:
            raise ResendError(f"network error: {type(exc).__name__}") from None
        if resp.status_code >= 300:
            try:
                message = str(resp.json().get("message", ""))
            except ValueError:
                message = resp.text
            message = message.replace(self._api_key, "***")[:300]
            raise ResendError(f"HTTP {resp.status_code}: {message}") from None
        return str(resp.json().get("id", ""))


# ------------------------------------------------------------------ delivery

@dataclass(frozen=True)
class DeliveryResult:
    sent: bool
    count: int = 0
    error: str | None = None
    message_id: str | None = None


def deliver_digest(
    jobs: Sequence[DigestJob],
    sender: EmailSender,
    to: list[str],
    budget: CallBudget,
    now: datetime,
    mark: Callable[[list[int]], None] | None,
    links: ActionLinks | None = None,
    followups: Sequence[Followup] = (),
) -> DeliveryResult:
    """Send the digest if there is anything new or a follow-up is due; mark jobs emailed
    only on success."""
    if not jobs and not followups:
        return DeliveryResult(sent=False)
    if not to:
        return DeliveryResult(False, error="no digest recipient; run "
                              "`python -m jobhunter set-email you@example.com`")
    provider = getattr(sender, "provider", PROVIDER)
    if not budget.try_spend(provider):
        return DeliveryResult(False, error=LIMIT_REACHED.get(provider, LIMIT_REACHED[PROVIDER]))
    subject, html_body, text_body = build_digest(jobs, now, links, followups)
    try:
        message_id = sender.send(to, subject, html_body, text_body)
    except SendError as exc:
        log.error("Digest email failed: %s", exc)
        return DeliveryResult(False, error=str(exc))
    if mark is not None and jobs:
        mark([j.job_id for j in jobs])
    log.info("Digest sent with %d jobs", len(jobs))
    return DeliveryResult(True, len(jobs), message_id=message_id)
