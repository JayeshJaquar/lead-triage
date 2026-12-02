# Design decisions

**Architecture.** One FastAPI app on Vercel (HTMX dashboard + JSON API) with Neon Postgres.
- Each lead runs `save → extract → enrich → route → deliver`, and every step writes a `lead_events` row (the trace).
- The LLM only extracts. A pure `route()` decides the status, so decisions are reproducible and unit-tested.
- Serverless: no work after a response, and long jobs are short, resumable requests.

**1. Batch concurrency and rate limits.** Every CSV row is validated and stored first, as `INVALID` (with a reason) or `PENDING`.
- The page calls `/tick` every 2 s. A tick claims up to 6 rows (`FOR UPDATE SKIP LOCKED`) and runs 3 at a time (both env-configurable).
- Progress lives in the database, so:
  - overlapping ticks get different rows
  - a crashed tick's rows are reclaimed after 2 minutes
  - a row is `FAILED` after 3 attempts
- A 429 or 5xx from the last provider gets jittered 1/2/4 s backoff within a 20 s budget.
- Live: 50 rows took about 90 s. When Gemini's quota ran out, 3–9 leads fell back to review, and none were dropped.

**2. Deduplication.** A SHA-256 of the lowercased, whitespace-collapsed text, under a UNIQUE constraint.
- Source and `external_id` are excluded, so the same lead via the UI, a CSV or the API is one lead.
- A duplicate returns the original (`200`, `"duplicate": true`) with no LLM call. A lead still being processed returns `202`.
- A lead stuck in `RECEIVED` for over 2 minutes is taken over by exactly one request, using an atomic conditional `UPDATE`.
- Batch rows link to their lead before the LLM call, so a retried row never mistakes its own lead for a duplicate.

**3. LLM reliability.** The chain is Groq (JSON mode) → Gemini → regex.
- Pydantic validates every reply. An invalid reply is retried once, with the error.
- A timeout, 429 or 5xx moves to the next provider. If all fail, the regex keeps the email and the lead goes to `NEEDS_REVIEW` with the reason.
- Code nulls any email or domain that isn't in the text and drops free-mail domains. `missing_fields` is computed by code.

**4. Security.**
- **Secrets:** env vars only. Webhook URLs are shown masked.
- **Input:** a clear `400` for bad input, and `raw_text` is capped at 20k characters. CSVs are checked for type, 1 MB, UTF-8, strict quoting, headers and 100 rows.
- **Prompt injection:** lead text goes inside `<lead_text>`, with such tags stripped from the input first, and is treated as data.
- **SSRF:**
  - Before every fetch and redirect, the host is refused if any resolved IP is non-public.
  - The connection is pinned to that IP, which blocks DNS rebinding; SNI keeps TLS verification working.
  - Only ports 80/443. Webhook POSTs never follow redirects. Reads stop at 200 KB.
- **Exports:** spreadsheet formulas are neutralised.

**5. Confidence and routing, decided deliberately.**
- `confidence_score` is the LLM's self-rating, not a measurement, so it is never the only gate.
  - It must be between 0 and 1.
  - It is capped at 0.5 when code removes a hallucinated email or domain.
- `AUTO_QUALIFIED` needs all five:
  - SALES or PARTNERSHIP intent
  - confidence ≥ 0.75
  - an email from the text
  - a business domain
  - MX records or a live same-site website

  Four of the five are facts checked in code, not the model's opinion.
- The two mistakes cost different amounts: a wrong reject loses revenue, while a wrong review costs a human one minute.
  - So `REJECTED` needs strong evidence: SPAM at ≥ 0.5, or no request and no contact.
  - A failed extraction is never rejected.
  - Everything else goes to `NEEDS_REVIEW`, with every failed rule listed.

**A real bug I hit and fixed.** The spec's sample domain `freightpulse.com` is parked: it redirects to `hugedomains.com`, which answers 403.
- My first rule, "status below 500 means live", would have **auto-qualified a company that doesn't exist**.
- The fix: a site is live only if the final page stays on the same domain or a subdomain.
- **Gemini's per-minute limit must be designed for.** On the free tier, the batch bottleneck is the per-minute quota, not the daily one.
  - 3 parallel leads exceed it quickly, so tick size, concurrency and backoff are tuned around it.
  - Groq is now the primary provider, so Gemini only absorbs overflow.
- Also fixed after live testing:
  - CSV parsing silently accepted an unclosed quote.
  - Approve's webhook read a stale status.
  - Gemini 503s weren't retried.

**With two more weeks.**
1. **A shared rate limiter in Postgres** (a token bucket per provider). It would pace all ticks to each provider's per-minute limit and
   re-queue rate-limited rows instead of sending them to review.
2. **A labelled test set of about 100 real leads.** It would compare Groq and Gemini labels and set the 0.75 threshold from data, not judgement.
