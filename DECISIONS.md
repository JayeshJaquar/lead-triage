# Design decisions

**Architecture.** One FastAPI app on Vercel (HTMX dashboard + JSON API) with Neon Postgres.
- Each lead runs `save → extract → enrich → route → deliver`, and every step writes a `lead_events` row (the trace).
- The LLM only extracts. A pure `route()` decides the status, so decisions are reproducible and unit-tested.
- Serverless rules: no work after a response, and long jobs split into short, resumable requests.

**1. Batch concurrency and rate limits.** Every CSV row is validated and stored first: `INVALID` with a reason, or `PENDING`.
- The page calls `/tick` every 2 s. A tick claims up to 6 rows (`FOR UPDATE SKIP LOCKED`) and processes 3 at a time (both env-configurable).
- Progress lives in the database, so overlapping ticks get different rows, a crashed tick's rows are reclaimed after 2 minutes,
  and after 3 attempts a row is visibly `FAILED`.
- A 429 or 5xx from the last LLM provider gets jittered 1/2/4 s backoff within a 20 s budget.
- Live: 50 rows in about 90 s. When Gemini's free quota ran out, 3–9 leads fell back to review, and none were dropped.

**2. Deduplication.** SHA-256 of the lowercased, whitespace-collapsed text, under a UNIQUE constraint.
- Source and `external_id` are excluded, so the same lead via the UI, a CSV or the webhook is one lead.
- A duplicate returns the original result (`200`, `"duplicate": true`) with no LLM call. A lead still mid-pipeline returns `202`.
- A lead stuck in `RECEIVED` for over 2 minutes is taken over by exactly one request (an atomic conditional `UPDATE`).
- Batch rows link to their lead before the LLM call, so a retried row never mistakes its own lead for a duplicate.

**3. LLM reliability.** The chain is Groq (JSON mode) → Gemini → regex.
- Pydantic validates every reply (enums, confidence 0–1), and an invalid one is retried once with the error.
- A timeout, 429 or 5xx moves to the next provider. If all fail, a regex keeps the email and the lead goes to `NEEDS_REVIEW` with the reason.
- Code guards null emails or domains not in the text, drop free-mail domains, and cap confidence at 0.5 after a hallucination.
  `missing_fields` is computed by code.

**4. Security and input hardening.**
- **Secrets** live only in env vars, and webhook URLs (which hold tokens) are shown masked.
- **Input:** hand validation returns a clear `400`. `raw_text` is capped at 20k characters, and CSVs are checked for type, 1 MB, UTF-8, strict quoting, headers and 100 rows.
- **Prompt injection:** lead text is wrapped in `<lead_text>` (any such tags in the input are stripped first) and treated as data.
- **SSRF:** before every fetch and redirect, the host is refused if any resolved IP is non-public. The connection is then pinned to that IP (SNI keeps TLS
  verification), which blocks DNS rebinding. Only ports 80/443 are allowed, webhook POSTs don't follow redirects, and reads stop at 200 KB.
- **Exports** neutralise spreadsheet formulas.

**A real bug I hit and fixed.** The spec's sample domain `freightpulse.com` is parked: it redirects to `hugedomains.com`, which answers 403.
- My first rule, "a status below 500 means live", counted it as a live company website, which would **auto-qualify a company that doesn't exist**.
- Fix: a site is live only if the final page stays on the same domain or a subdomain.
- Also found live and fixed:
  - `csv` silently accepted an unclosed quote (now strict).
  - Approve's webhook read a stale cached status (now re-read under the row lock).
  - Gemini "503 high demand" wasn't retried.

**With two more weeks.**
1. A shared rate limiter in Postgres that re-queues rate-limited rows.
2. Alembic migrations.
3. Light auth for review and settings, plus HMAC-signed webhooks.
4. Re-run enrichment after reviewer edits.
5. Fallback-rate monitoring with alerts.
