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

from src.models import EarningsEvent, EarningsEventStatus, Filing


class StateStore(Protocol):
    def has_seen_filing(self, dedupe_key: str) -> bool: ...

    def record_filing_seen(self, filing: Filing) -> None: ...

    def get_event(self, issuer_id: str, fiscal_period_label: str) -> Optional[EarningsEvent]: ...

    def upsert_event(self, event: EarningsEvent) -> None: ...

    def get_last_checked(self, issuer_id: str, source: str) -> Optional[str]: ...

    def set_last_checked(self, issuer_id: str, source: str, timestamp_iso: str) -> None: ...

    def close(self) -> None: ...


_SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_filings (
    dedupe_key TEXT PRIMARY KEY,
    issuer_id TEXT NOT NULL,
    source TEXT NOT NULL,
    url TEXT NOT NULL,
    filed_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS earnings_events (
    issuer_id TEXT NOT NULL,
    fiscal_period_label TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (issuer_id, fiscal_period_label)
);

CREATE TABLE IF NOT EXISTS source_checkpoints (
    issuer_id TEXT NOT NULL,
    source TEXT NOT NULL,
    last_checked_at TEXT NOT NULL,
    PRIMARY KEY (issuer_id, source)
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
                INSERT OR IGNORE INTO seen_filings (dedupe_key, issuer_id, source, url, filed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (filing.dedupe_key(), filing.issuer_id, filing.source, filing.url, filing.filed_at.isoformat()),
            )

    def get_event(self, issuer_id: str, fiscal_period_label: str) -> Optional[EarningsEvent]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT payload_json FROM earnings_events WHERE issuer_id = ? AND fiscal_period_label = ?",
                (issuer_id, fiscal_period_label),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return EarningsEvent.model_validate_json(row[0])

    def upsert_event(self, event: EarningsEvent) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO earnings_events (issuer_id, fiscal_period_label, payload_json, status, updated_at)
                VALUES (?, ?, ?, ?, datetime('now'))
                ON CONFLICT (issuer_id, fiscal_period_label)
                DO UPDATE SET payload_json = excluded.payload_json, status = excluded.status, updated_at = excluded.updated_at
                """,
                (
                    event.issuer_id,
                    event.fiscal_period_label,
                    event.model_dump_json(),
                    event.status.value if isinstance(event.status, EarningsEventStatus) else event.status,
                ),
            )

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

    def close(self) -> None:
        self._conn.close()
