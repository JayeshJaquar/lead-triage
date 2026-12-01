# Project: Messy Lead Intake & Triage Pipeline (internship assignment)
Full spec: docs/private/PROBLEM.pdf. Deadline Thu 3 Dec. Read it before planning.

## Stack
Python 3.13 · FastAPI on Vercel (zero-config Python runtime, single deployment for UI + API)
Jinja2 + HTMX + Pico CSS (CDN, no build step) · Pydantic v2 · Neon Postgres via
SQLAlchemy 2.0 + psycopg3 · Groq (primary LLM) + Gemini (fallback) · dnspython · httpx · pytest

## Layout
main.py (exports `app`, /api/* routes) · triage/{config,constants,db,models,schemas,security,web}.py ·
triage/pipeline/{extract,enrich,route,deliver,process,review,responses}.py · triage/templates/ (+ partials/) ·
scripts/init_db.py · tests/

## Non-negotiable rules
- The LLM ONLY extracts fields. Final status is decided by a pure function route() in code.
- Never trust LLM output: validate with Pydantic, retry once, else fallback -> NEEDS_REVIEW.
- Save the lead to the DB BEFORE calling the LLM so nothing is ever dropped.
- Enrichment is real and live (MX lookup + HTTP fetch, 5s timeout). Never mock it.
- SSRF guard: resolve the host, block private/loopback/link-local IPs before any outbound request.
- Serverless: no work after the response is sent. Long jobs = chunked, resumable steps.
- No login/auth anywhere. Secrets only in env vars (.env locally, Vercel settings in prod).
- Every pipeline step writes a row to lead_events (audit trace).

## How to work with me (I'm a student and must understand every line)
- Small steps. One step at a time; stop and wait for me when done.
- After each change, explain WHAT and WHY in simple words.
- Simple, readable code; type hints; no unnecessary libraries.
- Give me exact commands to test (curl or UI clicks) and pytest where it makes sense.
- Do NOT commit; I review and commit myself.
