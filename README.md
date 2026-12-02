# Lead Triage

A messy-lead intake and triage pipeline. Paste an email, form fill, DM or call transcript (or send it to
a webhook, or upload a CSV). An LLM extracts structured fields, live DNS/website checks verify the sender,
fixed rules route the lead, and qualified leads are POSTed to a webhook you choose.

- **Live app:** https://lead-triage-nu.vercel.app (no login, by design)
- **Stack:** Python 3.13 · FastAPI on Vercel · Jinja2 + HTMX + Pico CSS · Neon Postgres (SQLAlchemy 2 + psycopg 3) · Groq / Gemini · dnspython · httpx
- Design reasoning: [DECISIONS.md](DECISIONS.md)

## Try it

```bash
curl -i -X POST https://lead-triage-nu.vercel.app/api/ingest \
  -H 'content-type: application/json' \
  -d '{"source":"email","raw_text":"Hey team, I am Rohan from Acme Logistics (rohan@acmelogistics.io). Looking to automate our invoice processing ASAP. Budget around $8k, need something live next month."}'
```

The response has exactly the spec's shape (`lead_id`, `status`, `extracted`, `enrichment`, `routing_reason`).
Send the same text again (any capitalisation or spacing) and you get `200` with `"duplicate": true` and the
original result, and the LLM is not called again.

| Status | When |
|---|---|
| `201` | new lead processed |
| `200` + `X-Duplicate: true` | same text was seen before; the original lead is returned with `"duplicate": true` |
| `202` + `X-Duplicate: true` | an identical lead is still being processed by another request |
| `400` `{"error": …}` | body isn't JSON or an object; `raw_text` is missing, not a string, empty, or over 20,000 chars; bad `source`/`external_id` |
| `503` | the database was unreachable and the lead was **not** saved (retry) |

## What it does

1. **Ingest** from the dashboard form (with 3 sample presets), `POST /api/ingest`, or a CSV upload.
2. **Save first:** the lead is stored as `RECEIVED` before any LLM call, so it can never be lost.
3. **Extract:** Groq (`openai/gpt-oss-20b`, JSON mode), then a Gemini (`gemini-3.5-flash-lite`) fallback, then a regex fallback.
   - Every reply is validated with Pydantic and retried once with the error.
   - Code guards remove emails or domains that don't appear in the text, drop free-mail domains,
     derive the domain from a business email, and cap confidence after a hallucination.
   - `missing_fields` is computed by code, not by the model.
4. **Enrich (live):** an MX lookup and a website fetch (https, then http, 5 s, 3 redirects, 200 KB, `<title>`) run concurrently,
   behind an SSRF guard. A redirect to a different domain (a parked or for-sale page) doesn't count as live.
5. **Route:** a pure, deterministic `route()` decides `REJECTED` / `AUTO_QUALIFIED` / `NEEDS_REVIEW`, and
   `routing_reason` lists every rule that fired.
6. **Review:** the dashboard has filter tabs, a full execution trace per lead, editable fields, and Approve / Reject.
7. **Deliver:** `AUTO_QUALIFIED` and `APPROVED` leads are POSTed to the configured webhook. Discord and Slack URLs get a chat
   message; any other URL gets the lead JSON. Every attempt is logged, and failed ones can be retried.
8. **Export** the current filtered view as CSV: the whole set, streamed.

## API

| Method & path | Purpose |
|---|---|
| `POST /api/ingest` | one lead (JSON: `source`, `raw_text`, optional `external_id`) |
| `POST /api/batches` | upload a CSV (multipart field `file`; columns `source,raw_text[,external_id]`; max 100 rows, 1 MB) |
| `POST /api/batches/{id}/tick` | process the next slice of a batch (returns the HTML progress panel; the dashboard calls this every 2 s) |
| `GET /api/batches/{id}` | batch progress + per-row status as JSON |
| `GET /api/leads/export?status=ALL\|AUTO_QUALIFIED\|NEEDS_REVIEW\|APPROVED\|REJECTED` | CSV download |
| `GET /api/health` | `{"ok": true}` |

A whole CSV batch can be run from the command line:

```bash
BATCH=$(curl -s -F "file=@leads.csv;type=text/csv" https://lead-triage-nu.vercel.app/api/batches | python3 -c 'import json,sys; print(json.load(sys.stdin)["batch_id"])')
until curl -s https://lead-triage-nu.vercel.app/api/batches/$BATCH | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin)["status"] != "DONE")'; do
  curl -s -o /dev/null -X POST https://lead-triage-nu.vercel.app/api/batches/$BATCH/tick; sleep 2
done
curl -s https://lead-triage-nu.vercel.app/api/batches/$BATCH
```

## Run locally

```bash
python3.13 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env        # then fill in DATABASE_URL (Neon, pooled) and GEMINI_API_KEY and/or GROQ_API_KEY
python -m scripts.init_db   # creates the tables (safe to re-run)
uvicorn main:app --reload   # http://127.0.0.1:8000
```

**Environment variables:**
- **Required:** `DATABASE_URL` (Neon *pooled* connection string), and at least one of `GEMINI_API_KEY` / `GROQ_API_KEY`.
- **Optional:** `GROQ_MODEL`, `GEMINI_MODEL`, `TICK_SIZE` (rows per tick, default 6), `BATCH_CONCURRENCY` (leads at once, default 3).

On Vercel, set the same variables under Project → Settings → Environment Variables. `main.py` (which exports `app`) is
detected automatically, so no `vercel.json` is needed.

## Tests

```bash
pytest -q                                  # 221 tests, no network or database needed (all APIs faked)
RUN_DB_TESTS=1 pytest -q                   # + real-Postgres tests: row locks, SKIP LOCKED races, takeovers
bash tests/attack.sh https://lead-triage-nu.vercel.app   # 20 hostile checks against a live deployment
python -m scripts.make_load_csv load.csv   # 50-row load test file; scripts/batch_report.py <batch_id> summarises a run
```

On the live URL, `tests/attack.sh` passed **20/20**: prompt injection, malformed bodies, a 1 MB payload, non-English text,
multiple emails, a dead domain, `localhost` / `169.254.169.254` / `127.0.0.1.nip.io` SSRF bait, duplicates, and malformed CSVs.

## Project layout

```
main.py                     FastAPI app: /api/health, /api/ingest; includes the dashboard router
triage/
  config.py                 env settings (DB URL, LLM keys/models, timeouts, batch knobs)
  constants.py              FREE_EMAIL_DOMAINS (shared by extraction and enrichment)
  db.py                     engine (NullPool, prepared statements off for Neon's pooler) + sessions
  models.py                 leads, lead_events, batches, batch_rows, webhook_deliveries, settings
  schemas.py                Pydantic ExtractedLead / Enrichment + ingest validation
  security.py               SSRF guard: public-IP check, pinned connections, safe_get / safe_post
  web.py                    dashboard routes, batch routes, CSV export
  pipeline/
    extract.py              LLM chain, validation, guards, backoff
    enrich.py               MX + website checks (concurrent, cached 10 min)
    route.py                pure routing rules
    process.py              save -> extract -> enrich -> route -> deliver, dedup, takeover
    deliver.py              outbound webhook with row lock + retry
    review.py               approve / reject (atomic)
    batch.py                CSV parsing, row claiming, ticks
    responses.py            the /api/ingest response shape
  templates/                Jinja2 pages and HTMX partials
scripts/                    init_db, try_extract, try_enrich, make_load_csv, batch_report
tests/                      pytest suites + attack.sh
```

## Known limitations

- **Gemini's free tier is the bottleneck.** In three live 50-row runs, 9, 3 and 6 leads hit rate limits or "503 high demand" and fell back to
  `NEEDS_REVIEW` with the reason in the trace. Nothing is dropped, but those leads need a human. Lower `BATCH_CONCURRENCY` or add a
  Groq key (a second free quota) to reduce this.
- **An injected email that really appears in the text can't be caught by the guard.** The domain checks and routing still keep such
  a lead out of `AUTO_QUALIFIED` unless the domain is real and verified.
- **The dashboard and webhook settings are public,** because the spec requires no login. Webhook URLs are shown masked, but anyone can change them.
