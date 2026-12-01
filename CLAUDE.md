# JobHunter
Scheduled Python service: fetch India jobs from several sources, dedupe, score, email a digest.

## Stack
Python 3.12, SQLAlchemy 2 + Alembic, PostgreSQL (Supabase, session pooler), httpx,
pydantic-settings, pytest, ruff. Email via Resend. Web app (Google sign-in via Firebase): FastAPI on Render.
Daily run: GitHub Actions. LLM via an LLMClient interface (Gemini default).

## Rules
- Every job source is a class in src/jobhunter/sources/ implementing SourceAdapter and returning RawJob. Never put source-specific code in pipeline.py.
- One failing source or LLM call must never stop a run. Catch, log to the runs table, continue.
- No network in tests. Use saved fixtures in tests/fixtures/.
- User settings (titles, experience range, cities, Gmail) live in the database, per user, and are edited in the web UI. Never hard-code them or read them from files.
- Users sign in with Google (Firebase ID tokens checked in web/firebase_auth.py). Who may sign in and who is admin come from OWNER_EMAIL, ALLOWED_EMAILS and ADMIN_EMAILS (accounts.Access); never hard-code email addresses. Every query on a per-user table (search_profiles, user_settings, mail_accounts, job_scores, job_status, job_owners, drafts, draft_usage, interview_prep, prep_usage, referrals, referral_usage) filters by user_id; jobs are shared, except private ones from a user's Gmail (pipeline.visible_to).
- Never commit secrets. Read them from env via settings.py. Never print them.
- Never automate a logged-in LinkedIn or Naukri account, and never scrape their sites
  (no browser impersonation). Their jobs come only from alert emails read from the user's
  own Gmail over IMAP with an app password.
- The Chrome extension (extension/) may read the one job page the user has open in their
  own browser. It never clicks, scrolls, navigates, searches, polls faster than once a
  second, or sends anything to LinkedIn, Naukri or Indeed. Only its service worker holds
  the token and talks to the JobHunter API (/api/v1, bearer token, hashed in the database).
- Extension tests: `npm test` in extension/ (Node 22, linkedom). No network in tests.
- Resumes: store only cleaned text (profile.clean_text: no emails, phones, links); never
  store or log the uploaded PDF. Gemini (llm/) reviews only users who turned it on, at most
  10 jobs in one call per user per run, never with the profile's first line; job text is
  untrusted and replies are validated (llm.client.parse_reviews).
- Email action links (actions.py) are signed with a key derived from SETTINGS_KEY, expire
  after 30 days and act on one job for one user; GET /a/{token} never changes data (the page
  POSTs). Avoid lists (avoid.py) are per user and always visible and removable on Settings.
- Drafts (drafts.py: cover letter, resume summary, tips) are made only when the user
  clicks Write draft or Redo, at most 10
  per user per IST day (failures count), from profile.for_llm text; replies are validated
  (llm.client.parse_draft), shown only as plain text, and a failure keeps the old draft.
- Interview prep (prep.py) works like drafts but has its own limit: at most 5 per user per
  IST day (prep_usage, failures count); replies validated by llm.client.parse_prep.
- Referral messages (referral.py) are only copied by the user, never sent; the relation is
  one of llm.client.RELATIONS, names stay [Name]/[Your name], 5 per user per IST day
  (referral_usage); replies validated by llm.client.parse_referral.
- The Gmail app password is stored only encrypted (crypto.py, SETTINGS_KEY) and is never
  shown on a page, logged, or included in an error message.
- Respect rate limits: Adzuna max 250 calls/day, Resend max 100 emails/day, Gmail SMTP max 50
  digests/day. Count calls in the database.
- A user's digest goes from their own Gmail (notify/email_gmail.py, the saved app password)
  only when they tick "Send my daily digest from this Gmail" (user setting digest_via_gmail,
  off by default). Send errors never include the password or the server's reply.
- Tracker stages after applied (pipeline.APPLIED_STAGES) live in job_status.status, notes in
  job_status.notes. Email links and the extension never move a job back to an earlier stage
  (set_status(backwards=False)); follow-up reminders go out on India days 7 and 14.
- job_status.applied_at is set once, when a job first reaches an applied stage. The weekly
  progress email (progress.py) goes on Sundays (IST) to users who get the digest, once a
  week (user setting last_progress), unless they untick weekly_progress on Settings.
- Followed companies (follow.py, user setting followed_companies, max 50) are compared with
  normalize.company_key; their passing jobs are pinned first in select_digest, ignoring
  digest_fit but never the filters. Listed and removable on Settings.
- Run `ruff check` and `pytest` before saying a task is done.
- Keep functions small; add type hints; dedupe via jobs.dedupe_key.

## Commands
- python -m jobhunter migrate | run | test-email
- pytest -q
