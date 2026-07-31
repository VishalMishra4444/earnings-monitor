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
`unresolved_tickers.yaml`, with a recorded reason.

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
  sec_client.py         SEC EDGAR submissions client (throttled, retried)
  foreign_filing_client.py  Generic SEDAR+/foreign-regulator filings-page client
  ir_monitor.py          Scans issuer IR pages for earnings press releases
  filing_classifier.py   Classifies documents and extracts fiscal period labels
  period_matcher.py      Groups filings into one EarningsEvent per (issuer, period)
  document_parser.py     HTML/PDF text, link, and table extraction
  transcript_monitor.py  Detects earnings-call transcript availability
  report_generator.py    Renders prompts/*.md into Markdown reports via an LLM
  report_validator.py    Fact-checks a report against its source documents
  notification_service.py  Sends reports by email (SMTP)
  state_manager.py       Provider-neutral persistence interface + SQLite impl
  main.py                 CLI orchestration entrypoint
tests/              Deterministic, offline unit tests (mocked HTTP/SMTP/LLM)
.github/workflows/  CI (lint/type-check/test) + scheduled monitor run
```

### Pipeline flow

1. `issuer_registry` loads the verified issuer universe.
2. For each monitored issuer, `sec_client` / `foreign_filing_client` /
   `ir_monitor` each check their respective source for new filings.
3. New filings (deduplicated against `state_manager`) are grouped by
   `period_matcher` into `EarningsEvent`s — keyed by canonical issuer ID and
   fiscal period, never by ticker or source, so aliased tickers and
   multi-source filings for the same event never produce duplicate reports.
4. `document_parser` fetches and extracts text from each filing's source
   document.
5. `report_generator` renders the appropriate `prompts/*.md` template
   (filing alert / earnings flash / full report) and calls the LLM.
6. `report_validator` fact-checks the draft against the same source
   documents (a numeric-grounding heuristic plus an LLM fact-check pass)
   before anything is sent.
7. `notification_service` emails the validated report; `state_manager`
   records the event as sent so it is never re-sent.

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
python -m src.main run              # check all issuers, send new reports
python -m src.main run --dry-run    # generate/validate reports but skip email
```

In production this is run on a schedule via
[`.github/workflows/monitor.yml`](.github/workflows/monitor.yml).

## Testing

```bash
pytest --cov=src --cov-report=term-missing
ruff check src tests
mypy src
```

Tests are fully deterministic and offline: HTTP calls are mocked with
`respx`, SMTP with a fake `smtplib.SMTP`, and the LLM client is a Protocol
(`LlmClient`) so tests inject a fixed fake implementation rather than
calling a real model.

## Re-running Phase 1 validation

The ticker universe is fixed in this repository's `config/companies.yaml`
and `config/unresolved_tickers.yaml`; there is no automated re-validation
job, since issuer identity (CIK, exchange, jurisdiction) changes slowly and
each change (renames, re-listings, ticker reuse) warrants a reviewed,
evidence-backed update rather than a silent automatic overwrite. To review
or challenge a classification, see the `evidence_urls` and `notes` fields
recorded for that ticker in the YAML files.
