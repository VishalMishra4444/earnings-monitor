"""Provider-neutral persistence interface for pipeline state.

`StateStore` is a Protocol so the rest of the application never depends on
SQLite directly. `SqliteStateStore` is the only implementation shipped today,
but a Postgres/DynamoDB-backed implementation could be dropped in without
touching any caller.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional, Protocol

from src.models import DeliveryStatus, EarningsEvent, EarningsEventStatus, Filing

# Reserved issuer_id used for the application-wide polling-cadence
# checkpoint (see scheduler.py), which isn't tied to any one issuer.
GLOBAL_SCHEDULER_ISSUER_ID = "__global__"
GLOBAL_SCHEDULER_SOURCE = "scheduler"


class StateStore(Protocol):
    def has_seen_filing(self, dedupe_key: str) -> bool: ...

    def record_filing_seen(self, filing: Filing) -> None: ...

    def get_filing_by_accession(self, accession_number: str) -> Optional[Filing]: ...

    def has_seen_content_hash(self, sha256_hash: str) -> bool: ...

    def record_content_hash(self, sha256_hash: str, issuer_id: str, url: str) -> None: ...

    def get_event(self, issuer_id: str, period_end_date_iso: str) -> Optional[EarningsEvent]: ...

    def get_event_by_key(self, event_key: str) -> Optional[EarningsEvent]: ...

    def upsert_event(self, event: EarningsEvent) -> None: ...

    def list_events_by_status(self, statuses: list[EarningsEventStatus]) -> list[EarningsEvent]: ...

    def list_events_by_delivery_status(self, statuses: list[DeliveryStatus]) -> list[EarningsEvent]: ...

    def list_all_events(self) -> list[EarningsEvent]: ...

    def get_last_checked(self, issuer_id: str, source: str) -> Optional[str]: ...

    def set_last_checked(self, issuer_id: str, source: str, timestamp_iso: str) -> None: ...

    def record_digest(self, digest_id: str, sent_at: str, event_count: int, digest_status: str) -> None: ...

    def list_digest_history(self) -> list[tuple[str, str, int, str]]: ...

    def close(self) -> None: ...


_SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_filings (
    dedupe_key TEXT PRIMARY KEY,
    issuer_id TEXT NOT NULL,
    source TEXT NOT NULL,
    url TEXT NOT NULL,
    accession_number TEXT,
    sha256_hash TEXT,
    payload_json TEXT NOT NULL,
    filed_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_seen_filings_accession ON seen_filings (accession_number);

CREATE TABLE IF NOT EXISTS content_hashes (
    sha256_hash TEXT PRIMARY KEY,
    issuer_id TEXT NOT NULL,
    url TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS earnings_events (
    issuer_id TEXT NOT NULL,
    period_end_date TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    delivery_status TEXT NOT NULL DEFAULT 'NEW',
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (issuer_id, period_end_date)
);
CREATE INDEX IF NOT EXISTS idx_earnings_events_delivery_status ON earnings_events (delivery_status);

CREATE TABLE IF NOT EXISTS source_checkpoints (
    issuer_id TEXT NOT NULL,
    source TEXT NOT NULL,
    last_checked_at TEXT NOT NULL,
    PRIMARY KEY (issuer_id, source)
);

-- Audit trail of every digest attempt (see main.maybe_send_digest). Events
-- themselves (via delivery_status/digest_id) are the source of truth for
-- exactly-once delivery; this table is a durable history/audit log only.
CREATE TABLE IF NOT EXISTS digests (
    digest_id TEXT PRIMARY KEY,
    sent_at TEXT NOT NULL,
    event_count INTEGER NOT NULL,
    digest_status TEXT NOT NULL
);
"""


class SqliteStateStore:
    """SQLite-backed implementation of `StateStore`."""

    def __init__(self, database_path: Path) -> None:
        database_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(database_path))
        self._conn.execute("PRAGMA journal_mode=WAL")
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

    def has_seen_filing(self, dedupe_key: str) -> bool:
        with self._cursor() as cur:
            cur.execute("SELECT 1 FROM seen_filings WHERE dedupe_key = ?", (dedupe_key,))
            return cur.fetchone() is not None

    def record_filing_seen(self, filing: Filing) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT OR IGNORE INTO seen_filings
                    (dedupe_key, issuer_id, source, url, accession_number, sha256_hash, payload_json, filed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    filing.dedupe_key(),
                    filing.issuer_id,
                    filing.source,
                    filing.url,
                    filing.accession_number,
                    filing.sha256_hash,
                    filing.model_dump_json(),
                    filing.filed_at.isoformat(),
                ),
            )

    def get_filing_by_accession(self, accession_number: str) -> Optional[Filing]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT payload_json FROM seen_filings WHERE accession_number = ? ORDER BY recorded_at LIMIT 1",
                (accession_number,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return Filing.model_validate_json(row[0])

    def has_seen_content_hash(self, sha256_hash: str) -> bool:
        with self._cursor() as cur:
            cur.execute("SELECT 1 FROM content_hashes WHERE sha256_hash = ?", (sha256_hash,))
            return cur.fetchone() is not None

    def record_content_hash(self, sha256_hash: str, issuer_id: str, url: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT OR IGNORE INTO content_hashes (sha256_hash, issuer_id, url) VALUES (?, ?, ?)",
                (sha256_hash, issuer_id, url),
            )

    def get_event(self, issuer_id: str, period_end_date_iso: str) -> Optional[EarningsEvent]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT payload_json FROM earnings_events WHERE issuer_id = ? AND period_end_date = ?",
                (issuer_id, period_end_date_iso),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return EarningsEvent.model_validate_json(row[0])

    def get_event_by_key(self, event_key: str) -> Optional[EarningsEvent]:
        issuer_id, _, period_end_date_iso = event_key.partition(":")
        if not period_end_date_iso:
            return None
        return self.get_event(issuer_id, period_end_date_iso)

    def upsert_event(self, event: EarningsEvent) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO earnings_events (issuer_id, period_end_date, payload_json, status, delivery_status, updated_at)
                VALUES (?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT (issuer_id, period_end_date)
                DO UPDATE SET payload_json = excluded.payload_json, status = excluded.status,
                    delivery_status = excluded.delivery_status, updated_at = excluded.updated_at
                """,
                (
                    event.issuer_id,
                    event.period_end_date.isoformat(),
                    event.model_dump_json(),
                    event.status.value if isinstance(event.status, EarningsEventStatus) else event.status,
                    event.delivery_status.value if isinstance(event.delivery_status, DeliveryStatus) else event.delivery_status,
                ),
            )

    def list_events_by_status(self, statuses: list[EarningsEventStatus]) -> list[EarningsEvent]:
        if not statuses:
            return []
        placeholders = ",".join("?" for _ in statuses)
        values = [s.value if isinstance(s, EarningsEventStatus) else s for s in statuses]
        with self._cursor() as cur:
            cur.execute(
                f"SELECT payload_json FROM earnings_events WHERE status IN ({placeholders}) ORDER BY updated_at",
                values,
            )
            return [EarningsEvent.model_validate_json(row[0]) for row in cur.fetchall()]

    def list_events_by_delivery_status(self, statuses: list[DeliveryStatus]) -> list[EarningsEvent]:
        if not statuses:
            return []
        placeholders = ",".join("?" for _ in statuses)
        values = [s.value if isinstance(s, DeliveryStatus) else s for s in statuses]
        with self._cursor() as cur:
            cur.execute(
                f"SELECT payload_json FROM earnings_events WHERE delivery_status IN ({placeholders}) ORDER BY updated_at",
                values,
            )
            return [EarningsEvent.model_validate_json(row[0]) for row in cur.fetchall()]

    def list_all_events(self) -> list[EarningsEvent]:
        with self._cursor() as cur:
            cur.execute("SELECT payload_json FROM earnings_events ORDER BY updated_at DESC")
            return [EarningsEvent.model_validate_json(row[0]) for row in cur.fetchall()]

    def get_last_checked(self, issuer_id: str, source: str) -> Optional[str]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT last_checked_at FROM source_checkpoints WHERE issuer_id = ? AND source = ?",
                (issuer_id, source),
            )
            row = cur.fetchone()
            return row[0] if row else None

    def set_last_checked(self, issuer_id: str, source: str, timestamp_iso: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO source_checkpoints (issuer_id, source, last_checked_at)
                VALUES (?, ?, ?)
                ON CONFLICT (issuer_id, source) DO UPDATE SET last_checked_at = excluded.last_checked_at
                """,
                (issuer_id, source, timestamp_iso),
            )

    def record_digest(self, digest_id: str, sent_at: str, event_count: int, digest_status: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO digests (digest_id, sent_at, event_count, digest_status)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (digest_id) DO UPDATE SET
                    sent_at = excluded.sent_at, event_count = excluded.event_count, digest_status = excluded.digest_status
                """,
                (digest_id, sent_at, event_count, digest_status),
            )

    def list_digest_history(self) -> list[tuple[str, str, int, str]]:
        with self._cursor() as cur:
            cur.execute("SELECT digest_id, sent_at, event_count, digest_status FROM digests ORDER BY sent_at")
            return list(cur.fetchall())

    def close(self) -> None:
        self._conn.close()
