"""SQLite persistence for companies, filings, earnings events, and digests.

One connection per process, WAL mode for durability across restarts. Every
write that must be idempotent (recording a filing, upserting a company) uses
INSERT ... ON CONFLICT so re-running `check` never double-processes a filing
or double-creates an event.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

from src.config import Company

_SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    ticker TEXT PRIMARY KEY,
    legal_name TEXT NOT NULL,
    aliases TEXT NOT NULL DEFAULT '',
    exchange TEXT NOT NULL DEFAULT '',
    country TEXT NOT NULL DEFAULT '',
    sec_cik TEXT,
    ir_url TEXT,
    filings_url TEXT,
    issuer_type TEXT NOT NULL DEFAULT 'domestic',
    fiscal_year_end_month INTEGER NOT NULL DEFAULT 12,
    monitoring_enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS earnings_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL REFERENCES companies (ticker),
    fiscal_period_label TEXT NOT NULL,
    period_end_date TEXT,
    form_types TEXT NOT NULL DEFAULT '',
    first_detected_at TEXT NOT NULL,
    last_updated_at TEXT NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0,
    delivered_at TEXT,
    digest_id INTEGER,
    is_amendment INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT,
    summary_generated_at TEXT,
    UNIQUE (ticker, fiscal_period_label)
);
CREATE INDEX IF NOT EXISTS idx_events_delivered ON earnings_events (delivered);

CREATE TABLE IF NOT EXISTS filings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL REFERENCES earnings_events (id),
    ticker TEXT NOT NULL,
    source TEXT NOT NULL,           -- sec | foreign
    form_type TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    accession_number TEXT,
    filing_date TEXT,
    period_end_date TEXT,
    sha256_hash TEXT,
    dedupe_key TEXT NOT NULL UNIQUE,
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_filings_event ON filings (event_id);
CREATE INDEX IF NOT EXISTS idx_filings_hash ON filings (ticker, sha256_hash);

CREATE TABLE IF NOT EXISTS digests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scheduled_for TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    event_count INTEGER NOT NULL,
    subject TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoints (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Tracks every document identity we've ever evaluated (whether or not it
-- turned out to be earnings-related / became a filings row), so `check`
-- never re-fetches or re-classifies the same document twice.
CREATE TABLE IF NOT EXISTS seen_documents (
    dedupe_key TEXT PRIMARY KEY,
    ticker TEXT NOT NULL,
    sha256_hash TEXT,
    seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_seen_documents_hash ON seen_documents (ticker, sha256_hash);
"""


@dataclass
class FilingRecord:
    id: int
    event_id: int
    ticker: str
    source: str
    form_type: str
    title: str
    url: str
    accession_number: Optional[str]
    filing_date: Optional[str]
    period_end_date: Optional[str]
    sha256_hash: Optional[str]
    dedupe_key: str
    fetched_at: str


@dataclass
class EventRecord:
    id: int
    ticker: str
    fiscal_period_label: str
    period_end_date: Optional[str]
    form_types: str
    first_detected_at: str
    last_updated_at: str
    delivered: bool
    delivered_at: Optional[str]
    digest_id: Optional[int]
    is_amendment: bool
    summary_json: Optional[str]
    summary_generated_at: Optional[str]


class Database:
    def __init__(self, database_path: Path) -> None:
        database_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(database_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    @contextmanager
    def _cursor(self) -> Iterator[sqlite3.Cursor]:
        cur = self._conn.cursor()
        try:
            yield cur
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        finally:
            cur.close()

    # --- companies ----------------------------------------------------

    def upsert_company(self, company: Company) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO companies
                    (ticker, legal_name, aliases, exchange, country, sec_cik,
                     ir_url, filings_url, issuer_type, fiscal_year_end_month, monitoring_enabled)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (ticker) DO UPDATE SET
                    legal_name = excluded.legal_name,
                    aliases = excluded.aliases,
                    exchange = excluded.exchange,
                    country = excluded.country,
                    sec_cik = excluded.sec_cik,
                    ir_url = excluded.ir_url,
                    filings_url = excluded.filings_url,
                    issuer_type = excluded.issuer_type,
                    fiscal_year_end_month = excluded.fiscal_year_end_month,
                    monitoring_enabled = excluded.monitoring_enabled
                """,
                (
                    company.ticker,
                    company.legal_name,
                    ",".join(company.aliases),
                    company.exchange,
                    company.country,
                    company.sec_cik,
                    company.ir_url,
                    company.filings_url,
                    company.issuer_type,
                    company.fiscal_year_end_month,
                    int(company.monitoring_enabled),
                ),
            )

    # --- filings (source documents) ------------------------------------

    def has_seen_document(self, dedupe_key: str) -> bool:
        with self._cursor() as cur:
            cur.execute("SELECT 1 FROM seen_documents WHERE dedupe_key = ?", (dedupe_key,))
            return cur.fetchone() is not None

    def has_content_hash(self, ticker: str, sha256_hash: str) -> bool:
        with self._cursor() as cur:
            cur.execute(
                "SELECT 1 FROM seen_documents WHERE ticker = ? AND sha256_hash = ?", (ticker, sha256_hash)
            )
            return cur.fetchone() is not None

    def record_seen_document(
        self, dedupe_key: str, ticker: str, sha256_hash: Optional[str], now_iso: str
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT OR IGNORE INTO seen_documents (dedupe_key, ticker, sha256_hash, seen_at) VALUES (?, ?, ?, ?)",
                (dedupe_key, ticker, sha256_hash, now_iso),
            )

    def insert_filing(
        self,
        *,
        event_id: int,
        ticker: str,
        source: str,
        form_type: str,
        title: str,
        url: str,
        accession_number: Optional[str],
        filing_date: Optional[str],
        period_end_date: Optional[str],
        sha256_hash: Optional[str],
        dedupe_key: str,
        fetched_at: str,
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT OR IGNORE INTO filings
                    (event_id, ticker, source, form_type, title, url, accession_number,
                     filing_date, period_end_date, sha256_hash, dedupe_key, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id, ticker, source, form_type, title, url, accession_number,
                    filing_date, period_end_date, sha256_hash, dedupe_key, fetched_at,
                ),
            )

    def filings_for_event(self, event_id: int) -> list[FilingRecord]:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM filings WHERE event_id = ? ORDER BY fetched_at", (event_id,))
            return [FilingRecord(**dict(row)) for row in cur.fetchall()]

    # --- earnings events -------------------------------------------------

    def get_event(self, ticker: str, fiscal_period_label: str) -> Optional[EventRecord]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM earnings_events WHERE ticker = ? AND fiscal_period_label = ?",
                (ticker, fiscal_period_label),
            )
            row = cur.fetchone()
            return _row_to_event(row) if row else None

    def get_event_by_id(self, event_id: int) -> Optional[EventRecord]:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM earnings_events WHERE id = ?", (event_id,))
            row = cur.fetchone()
            return _row_to_event(row) if row else None

    def create_event(
        self, ticker: str, fiscal_period_label: str, period_end_date: Optional[str], now_iso: str
    ) -> int:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO earnings_events
                    (ticker, fiscal_period_label, period_end_date, first_detected_at, last_updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (ticker, fiscal_period_label, period_end_date, now_iso, now_iso),
            )
            return int(cur.lastrowid)

    def touch_event(self, event_id: int, now_iso: str, *, add_form_type: Optional[str] = None) -> None:
        with self._cursor() as cur:
            if add_form_type:
                cur.execute("SELECT form_types FROM earnings_events WHERE id = ?", (event_id,))
                row = cur.fetchone()
                existing = set(filter(None, (row["form_types"] if row else "").split(",")))
                existing.add(add_form_type)
                cur.execute(
                    "UPDATE earnings_events SET last_updated_at = ?, form_types = ? WHERE id = ?",
                    (now_iso, ",".join(sorted(existing)), event_id),
                )
            else:
                cur.execute(
                    "UPDATE earnings_events SET last_updated_at = ? WHERE id = ?", (now_iso, event_id)
                )

    def mark_amendment_pending(self, event_id: int, now_iso: str) -> None:
        """Re-open a previously delivered event so it reappears in the next
        digest, because a material amendment was filed."""
        with self._cursor() as cur:
            cur.execute(
                """
                UPDATE earnings_events
                SET delivered = 0, delivered_at = NULL, digest_id = NULL,
                    is_amendment = 1, last_updated_at = ?
                WHERE id = ?
                """,
                (now_iso, event_id),
            )

    def set_summary(self, event_id: int, summary_json: str, generated_at: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE earnings_events SET summary_json = ?, summary_generated_at = ? WHERE id = ?",
                (summary_json, generated_at, event_id),
            )

    def undelivered_events(self) -> list[EventRecord]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM earnings_events WHERE delivered = 0 ORDER BY first_detected_at"
            )
            return [_row_to_event(row) for row in cur.fetchall()]

    def mark_delivered(self, event_ids: list[int], digest_id: int, now_iso: str) -> None:
        if not event_ids:
            return
        placeholders = ",".join("?" for _ in event_ids)
        with self._cursor() as cur:
            cur.execute(
                f"""
                UPDATE earnings_events
                SET delivered = 1, delivered_at = ?, digest_id = ?
                WHERE id IN ({placeholders})
                """,
                (now_iso, digest_id, *event_ids),
            )

    # --- digests ----------------------------------------------------------

    def record_digest(self, scheduled_for: str, sent_at: str, event_count: int, subject: str) -> int:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO digests (scheduled_for, sent_at, event_count, subject) VALUES (?, ?, ?, ?)",
                (scheduled_for, sent_at, event_count, subject),
            )
            return int(cur.lastrowid)

    def last_digest_sent_at(self) -> Optional[str]:
        with self._cursor() as cur:
            cur.execute("SELECT sent_at FROM digests ORDER BY sent_at DESC LIMIT 1")
            row = cur.fetchone()
            return row["sent_at"] if row else None

    def digest_sent_for_slot(self, scheduled_for: str) -> bool:
        with self._cursor() as cur:
            cur.execute("SELECT 1 FROM digests WHERE scheduled_for = ?", (scheduled_for,))
            return cur.fetchone() is not None

    # --- checkpoints (last check time, etc.) -------------------------------

    def get_checkpoint(self, key: str) -> Optional[str]:
        with self._cursor() as cur:
            cur.execute("SELECT value FROM checkpoints WHERE key = ?", (key,))
            row = cur.fetchone()
            return row["value"] if row else None

    def set_checkpoint(self, key: str, value: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO checkpoints (key, value) VALUES (?, ?)
                ON CONFLICT (key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def close(self) -> None:
        self._conn.close()


def _row_to_event(row: sqlite3.Row) -> EventRecord:
    data = dict(row)
    data["delivered"] = bool(data["delivered"])
    data["is_amendment"] = bool(data["is_amendment"])
    return EventRecord(**data)
