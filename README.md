# earnings-monitor

Monitors earnings announcements for a defined ticker universe and
automatically generates and emails investment-research reports, sourced
only from SEC EDGAR, SEDAR+/foreign regulator filings, and issuers' own
investor-relations pages.

## Phase 1: ticker universe validation

Before any monitoring logic runs, every ticker in the universe is validated
against authoritative sources (SEC EDGAR for US issuers; SEDAR+, official
IR pages, and other regulators for Canadian/foreign issuers) rather than
trusted at face value. The full methodology, evidence, and results are in:

- [`output/ticker_validation_report.md`](output/ticker_validation_report.md) — human-readable report, one row per raw ticker
- [`output/ticker_validation_report.csv`](output/ticker_validation_report.csv) — the same data, machine-readable
- [`config/companies.yaml`](config/companies.yaml) — the 44 verified, monitored issuers with evidence URLs
- [`config/unresolved_tickers.yaml`](config/unresolved_tickers.yaml) — the 5 tickers excluded from monitoring, with reasons

### Summary (51 raw tickers reviewed)

| Outcome | Count | Notes |
|---|---|---|
| Verified & monitored | 44 | Distinct canonical issuers |
| Duplicate listings | 2 | `DRTTF` folded into `DRT` (DIRTT Environmental Solutions); `JET` folded into `JETMF` (Global Crossing Airlines) — one issuer, one alert per earnings event |
| Non-common security | 1 | `NYRT.ESC` — an escrow/liquidation interest from New York REIT's 2016–2018 wind-down, not an operating company; excluded |
| Ambiguous | 2 | `BANQ` (only match is an unrelated Euronext Brussels fintech), `CGS` (ticker collision across LSE/ASX/OTC, no clean US match) |
| Not found | 2 | `BSGF`, `IFI` — no active security found under either symbol on any source checked |

Notable special cases handled explicitly:

- **`BRK.B`** — normalized to `BRK-B` (SEC EDGAR's dash convention) so the
  ticker-format difference doesn't cause a silent lookup failure; resolves
  unambiguously to Berkshire Hathaway Inc. (CIK 0001067983).
- **`BAM` vs `BN`** — confirmed as two *distinct* issuers (Brookfield Asset
  Management Ltd. and Brookfield Corporation), not duplicates, following
  Brookfield's December 2022 spin-off. Both are monitored independently.
- **`DRT` / `DRTTF`** — same issuer (DIRTT Environmental Solutions Ltd.);
  `DRT` (TSX, primary listing) is canonical, `DRTTF` (US OTC) is an alias.
- **`JET` / `JETMF`** — same issuer (Global Crossing Airlines Group Inc.);
  `JETMF` is canonical since that is the ticker under which its SEC filings
  are indexed, `JET` (NEO Exchange/Cboe Canada) is an alias.
- **`CSU`** (Constellation Software) — confirmed TSX-only; an EDGAR CIK
  exists only from a historical one-off Form F-7 exchange offer, not
  ongoing periodic reporting, so it's treated as a non-SEC foreign issuer
  monitored via its own statutory-filings page.
- **`NYRT.ESC`** — confirmed to be an escrow/liquidation security tied to
  New York REIT's liquidation, not an active operating company; excluded
  from monitoring rather than assumed active.

Every decision above carries evidence URLs in the YAML config files. No
ticker was silently dropped or replaced: every one of the 51 raw tickers
appears in either `companies.yaml` (as a primary ticker or alias) or
`unresolved_tickers.yaml`, with a recorded reason. Four issuers with a
non-calendar fiscal year end are annotated with `fiscal_year_end_month` so
period labeling comes out correct (see "Fiscal periods" below): `AIRT`
(March), `ALCO` (August), `PDEX` (June), `RMCF` (February).

## Architecture

```
config/            Phase 1 output: verified issuers + unresolved tickers
data/               Local SQLite state + cached source documents (gitignored)
output/             Generated reports, validation artifacts, logs
prompts/            Jinja2-templated LLM prompts for report generation/fact-checking
src/
  models.py             Pydantic domain models (Issuer, Filing, EarningsEvent, ...)
  configuration.py      Environment-variable-driven settings (pydantic-settings)
  issuer_registry.py    Loads config/*.yaml; resolves ticker -> canonical issuer
  sec_client.py         SEC EDGAR client: submissions, Item codes, reportDate, exhibits
  foreign_filing_client.py  Generic SEDAR+/foreign-regulator filings-page client
  ir_monitor.py          Scans issuer IR pages for earnings press releases
  filing_classifier.py   8-K/6-K earnings classification, fiscal text extraction
  period_matcher.py      Fiscal date math + groups filings into one EarningsEvent
                          per (issuer, period-end date); amendment/materiality checks
  document_parser.py     HTML/PDF text, link, and table extraction; malformed-content checks
  transcript_monitor.py  Detects earnings-call transcript availability
  scheduler.py            America/New_York, DST-aware polling-cadence rules
  report_generator.py    Renders prompts/*.md into Markdown reports via an LLM
  report_validator.py    Fact-checks a report against its source documents
  digest_builder.py      Renders the HTML+text digest email from a list of events
  notification_service.py  Sends one email over SMTP with retry (digest, test) --
                          has no knowledge of events, digests, or the database
  state_manager.py       Provider-neutral persistence interface + SQLite impl
  main.py                 CLI orchestration entrypoint (see Running below)
tests/              Deterministic, offline unit tests (mocked HTTP/SMTP/LLM)
.github/workflows/  CI (lint/type-check/test) + scheduled monitor run
```

### Detecting a genuine earnings announcement

Not every 8-K/6-K is an earnings announcement, and the pipeline never
assumes otherwise. `sec_client` pulls EDGAR's own per-filing metadata —
the checked Item numbers and `reportDate` (period end) — with no content
parsing required, and `filing_classifier.classify_eight_k` marks a filing
`is_earnings_related` only when at least one of these holds:

- **Item 2.02** ("Results of Operations and Financial Condition") is
  present in the filing's own Item list, or
- the filing title itself indicates results of operations/financial
  condition, or
- an **Exhibit 99.x** document attached to the filing (discovered via the
  accession's index and fetched once) contains quarterly/annual results
  language (revenue, net income, EPS, guidance, ...).

8-K/6-Ks with none of these signals (director changes, routine agreements,
etc.) are recorded as seen (so they're never re-evaluated) but never
surface as a document or trigger an event.

### Fiscal periods & event matching

Every `EarningsEvent` is keyed by `{canonical_issuer_id}:{period_end_date}`
— never by filed-on date, ticker, or source. Two filings landing on the
same calendar day are only merged if they share the same period end (e.g.
a same-day 8-K + 10-Q for the same quarter); an SEC filing's authoritative
`reportDate` is used whenever available, with title-based quarter/year
extraction as a fallback for IR-page and foreign-regulator documents.
`period_matcher` computes fiscal quarter/year from each issuer's
`fiscal_year_end_month` (default December), so an issuer like Pro-Dex
(FYE June 30) gets its quarters labeled correctly rather than assumed
calendar-aligned.

### Deduplication & corrections

`state_manager` dedupes on multiple keys so the same underlying event is
never reported twice: an exact regulator document identity (accession
number + document), a raw URL (when no accession exists), and a SHA-256
content hash (so a document re-hosted at a new URL with identical bytes —
e.g. a CMS migration — is recognized as the same document). Ticker aliases
(a primary/OTC pair like `DRT`/`DRTTF`) can never cause a duplicate event
in the first place, since `issuer_registry` resolves every alias to the
*same* canonical `Issuer` object before any filing is ever fetched.

An amendment (`10-Q/A`, `8-K/A`, ...) always updates its event's filing
list. A correction is only produced if the amendment's content, compared
against the original, **materially** changed a figure (a numeric-grounding
diff) *and* the original was already delivered in a past digest -- in that
case the event flips to `CORRECTED` so it goes out again, once, in the next
digest. If the original hasn't been delivered yet (still queued for the
next digest), a material amendment instead just regenerates the report
in place, before anything is ever emailed. A typo-only amendment always
updates silently, whether delivered yet or not. A transcript that shows up
after the full report was already generated attaches to the event with no
re-generation or re-delivery.

### Notifications: structured events in, one digest email out

No email is ever composed or queued at report-generation time, and no
rendered email is ever persisted. `report_generator` writes the AI summary
onto the `EarningsEvent` itself (`flash_report_markdown`/
`full_report_markdown`); `main._generate_validate_and_ready` then just
flips `event.delivery_status` to `READY_FOR_DIGEST` (see
`models.DeliveryStatus`: `NEW -> READY_FOR_DIGEST -> DELIVERED`, with
`CORRECTED` as a one-time detour back through delivery for a material
amendment). `check` evaluates, on every invocation (independent of the
15-minute/hourly polling-cadence gate above, so a slot is never skipped),
whether a digest slot — **6:00 a.m. or 6:00 p.m. America/New_York**,
DST-aware — is due; if so, `digest_builder` renders one HTML+text email
straight from every `READY_FOR_DIGEST`/`CORRECTED` event (or a **"No New
Updates"** email if there are none), `NotificationService` sends it, and
only *after* the send actually succeeds are those events marked
`DELIVERED` (with a `digest_id`/`digest_sent_at`) — so a `DELIVERED` event
can never be picked up by a later digest, and a failed send (or a crash
before it's retried) leaves the event pending rather than lost. `send-digest`
sends/evaluates the same digest on demand (`--force` to bypass the
due-check). `send-test-email` is the one notification that still sends
immediately, since its purpose is to confirm SMTP delivery itself works.

### Event lifecycle

Two independent state machines track each event. `EarningsEventStatus`
tracks document collection / report generation:

```
DETECTED -> SOURCES_PARTIAL -> FLASH_READY -> FLASH_SENT
   -> FILING_COMPLETE -> TRANSCRIPT_PENDING -> FULL_REPORT_READY -> FULL_REPORT_SENT
   -> VALIDATION_WARNING | VALIDATION_FAILED -> CORRECTED -> CLOSED
```

(`FLASH_SENT`/`FULL_REPORT_SENT` mean "generated," not "emailed" -- see
below.) `FULL_REPORT_SENT`, `VALIDATION_FAILED`, `CORRECTED`, and `CLOSED`
are terminal from the automatic pipeline's perspective — `regenerate`
clears a `VALIDATION_FAILED` event for a fresh attempt, and `check`
auto-closes a sent event after a few quiet days (still checking for a late
transcript the whole time).

`DeliveryStatus` separately tracks whether/when a digest actually emailed
it: `NEW -> READY_FOR_DIGEST -> DELIVERED`, with a material post-delivery
amendment taking it `DELIVERED -> CORRECTED -> DELIVERED` again. An event
only ever appears in a digest while its `delivery_status` is
`READY_FOR_DIGEST` or `CORRECTED`.

### Polling cadence

Per the requirements, `check` polls every 15 minutes from 6:00 a.m. to
11:45 p.m. America/New_York on weekdays, and hourly outside that window
and on weekends — computed with `zoneinfo` so it stays correct across
DST transitions rather than a fixed UTC offset. The GitHub Actions
schedule triggers unconditionally every 15 minutes; `src/scheduler.py`
decides, on each invocation, whether real work is actually due yet.

## Setup

Requires Python 3.12.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env   # fill in real credentials; .env is gitignored
```

All credentials (SEC contact email, SMTP, LLM API key) are read only from
environment variables — see `.env.example` for the full list. Nothing is
hard-coded or committed.

## Running

```bash
python -m src.main validate-tickers                        # re-derive the ticker validation report from config/
python -m src.main check                                   # poll all monitored issuers (cadence-gated)
python -m src.main check --ticker PDEX                      # check one ticker now, bypassing the cadence gate
python -m src.main check --issuer-id PDEX --dry-run          # generate/validate but don't send email
python -m src.main replay --ticker PDEX --accession ACCESSION_NUMBER  # reprocess a known filing
python -m src.main regenerate --event-id ACME:2026-03-31    # retry a VALIDATION_FAILED event
python -m src.main list-pending                             # show all non-closed events
python -m src.main health-check                             # verify config/prompts/db/env are sane
python -m src.main send-digest --force                      # send the digest now regardless of the 6am/6pm gate
python -m src.main send-test-email                          # confirm SMTP delivery works
```

In production this is run on a schedule via
[`.github/workflows/monitor.yml`](.github/workflows/monitor.yml), which
fires every 15 minutes and relies on `check`'s internal cadence gate.
State persistence there uses `actions/cache`, which is best-effort (subject
to GitHub's eviction policy) — for a real production deployment, point
`DATABASE_PATH` at a durable volume or swap in a different `StateStore`
implementation (the interface is provider-neutral for exactly this reason).

## Testing

```bash
pytest --cov=src --cov-report=term-missing
ruff check src tests
mypy src
```

Tests are fully deterministic and offline: HTTP calls are mocked with
`respx`, SMTP with a fake `smtplib.SMTP`, and the LLM client is a Protocol
(`LlmClient`) so tests inject a fixed fake implementation rather than
calling a real model. `tests/test_main_pipeline.py` covers the pipeline-
level dedup/state-machine guarantees end-to-end (duplicate workflow runs,
URL changes with identical content, amendment materiality gating -- both
pre- and post-delivery, delayed transcripts, ticker-alias dedup) against
fake source clients, plus digest delivery itself: exactly-once delivery,
recovery after a simulated SMTP failure, and recovery across a simulated
application restart (a fresh `PipelineContext` against the same SQLite
file). `tests/test_digest_builder.py` covers the rendered digest content
directly (companies with/without updates, event-type labeling, corrections,
the "No New Updates" variant).

## Re-running Phase 1 validation

The ticker universe is fixed in this repository's `config/companies.yaml`
and `config/unresolved_tickers.yaml`; there is no automated re-validation
job, since issuer identity (CIK, exchange, jurisdiction) changes slowly and
each change (renames, re-listings, ticker reuse) warrants a reviewed,
evidence-backed update rather than a silent automatic overwrite. To review
or challenge a classification, see the `evidence_urls` and `notes` fields
recorded for that ticker in the YAML files.
