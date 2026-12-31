from __future__ import annotations

import json
import time
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

MAX_MEMORY_CHARS = 8000

ACTIVE_STATUSES = ("queued", "running", "waiting_ci", "retry_wait", "interrupted")
TERMINAL_STATUSES = ("superseded", "needs_human", "done", "failed")


class StoreMigrationError(RuntimeError):
    pass


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _normalize_time(value: str | datetime | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    return str(value)


def _ts(value: str | None) -> float:
    if not value:
        return 0.0
    text_value = value.strip()
    if text_value.endswith("Z"):
        text_value = text_value[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text_value)
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


@dataclass
class Ticket:
    work_key: str = ""
    provider: str = ""
    repo_key: str = ""
    kind: str = ""
    number: int | None = None
    cr_number: int | None = None
    source_branch: str = ""
    target_branch: str = ""
    head_sha: str = ""
    published_head_sha: str | None = None
    published_at: str | None = None
    next_retry_at: str | None = None
    retry_count: int = 0
    max_retries: int = 5
    retryable: bool = True
    reset_generation: int = 0
    cr_reset_generation: int = 0
    origin_kind: str = ""
    tracking_only: bool = False
    authorized_by: str | None = None
    authorized_at: str | None = None
    authorization_event_id: str | None = None
    authorized_content_hash: str | None = None
    attempt: int = 0
    status: str = "queued"
    owner: str | None = None
    lease_expires_at: str | None = None
    checkpoint: str | None = None
    notification_pending: bool = False
    needs_human_reason: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    id: int | None = None
    created_at: str | None = None
    updated_at: str | None = None


@dataclass
class ClaimResult:
    outcome: str
    ticket: Ticket | None = None


@dataclass
class SchemaStatus:
    initialized: bool
    applied_version: int
    target_version: int
    pending_versions: tuple[int, ...]


@dataclass
class MemoryEntry:
    id: str
    scope: str
    provider: str
    repo_key: str
    kind: str
    content: str
    tags: tuple[str, ...]
    source_ticket: str | None
    confidence: float
    approved: bool
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sqlite_sql: tuple[str, ...]
    postgres_sql: tuple[str, ...]


_TICKET_COLUMNS = (
    "work_key",
    "provider",
    "repo_key",
    "kind",
    "number",
    "cr_number",
    "source_branch",
    "target_branch",
    "head_sha",
    "published_head_sha",
    "published_at",
    "next_retry_at",
    "retry_count",
    "max_retries",
    "retryable",
    "reset_generation",
    "cr_reset_generation",
    "origin_kind",
    "tracking_only",
    "authorized_by",
    "authorized_at",
    "authorization_event_id",
    "authorized_content_hash",
    "attempt",
    "status",
    "owner",
    "lease_expires_at",
    "checkpoint",
    "notification_pending",
    "needs_human_reason",
    "payload",
    "created_at",
    "updated_at",
)

_MEMORY_COLUMNS = (
    "id",
    "scope",
    "provider",
    "repo_key",
    "kind",
    "content",
    "tags",
    "source_ticket",
    "confidence",
    "approved",
    "created_at",
    "updated_at",
)


_MIGRATION_1_SQLITE = (
    """
    CREATE TABLE IF NOT EXISTS tickets (
        id INTEGER PRIMARY KEY,
        work_key TEXT NOT NULL UNIQUE,
        provider TEXT NOT NULL DEFAULT '',
        repo_key TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL DEFAULT '',
        number INTEGER,
        cr_number INTEGER,
        source_branch TEXT NOT NULL DEFAULT '',
        target_branch TEXT NOT NULL DEFAULT '',
        head_sha TEXT NOT NULL DEFAULT '',
        published_head_sha TEXT,
        published_at TEXT,
        next_retry_at TEXT,
        retry_count INTEGER NOT NULL DEFAULT 0,
        max_retries INTEGER NOT NULL DEFAULT 5,
        retryable BOOLEAN NOT NULL DEFAULT TRUE,
        reset_generation INTEGER NOT NULL DEFAULT 0,
        cr_reset_generation INTEGER NOT NULL DEFAULT 0,
        origin_kind TEXT NOT NULL DEFAULT '',
        tracking_only BOOLEAN NOT NULL DEFAULT FALSE,
        authorized_by TEXT,
        authorized_at TEXT,
        authorization_event_id TEXT,
        authorized_content_hash TEXT,
        attempt INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'queued',
        owner TEXT,
        lease_expires_at TEXT,
        checkpoint TEXT,
        notification_pending BOOLEAN NOT NULL DEFAULT FALSE,
        payload TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tickets_repo_cr_branch ON tickets(repo_key, cr_number, source_branch)",
    "CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status)",
    "CREATE INDEX IF NOT EXISTS idx_tickets_repo_kind ON tickets(repo_key, kind)",
    """
    CREATE TABLE IF NOT EXISTS head_adoptions (
        id INTEGER PRIMARY KEY,
        repo_key TEXT NOT NULL,
        cr_number INTEGER NOT NULL,
        previous_head_sha TEXT,
        adopted_head_sha TEXT NOT NULL,
        actor TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS resets (
        repo_key TEXT NOT NULL,
        kind TEXT NOT NULL,
        target_id TEXT NOT NULL,
        generation INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        PRIMARY KEY (repo_key, kind, target_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS discovery_state (
        repo_key TEXT NOT NULL,
        kind TEXT NOT NULL,
        last_discovery_at TEXT,
        last_outcome TEXT,
        pending_findings_json TEXT,
        PRIMARY KEY (repo_key, kind)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY,
        work_key TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL DEFAULT '',
        started_at TEXT NOT NULL,
        finished_at TEXT,
        outcome TEXT,
        exit_code INTEGER,
        detail TEXT
    )
    """,
)
_MIGRATION_1_POSTGRES = (
    """
    CREATE TABLE IF NOT EXISTS tickets (
        id BIGSERIAL PRIMARY KEY,
        work_key TEXT NOT NULL UNIQUE,
        provider TEXT NOT NULL DEFAULT '',
        repo_key TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL DEFAULT '',
        number INTEGER,
        cr_number INTEGER,
        source_branch TEXT NOT NULL DEFAULT '',
        target_branch TEXT NOT NULL DEFAULT '',
        head_sha TEXT NOT NULL DEFAULT '',
        published_head_sha TEXT,
        published_at TEXT,
        next_retry_at TEXT,
        retry_count INTEGER NOT NULL DEFAULT 0,
        max_retries INTEGER NOT NULL DEFAULT 5,
        retryable BOOLEAN NOT NULL DEFAULT TRUE,
        reset_generation INTEGER NOT NULL DEFAULT 0,
        cr_reset_generation INTEGER NOT NULL DEFAULT 0,
        origin_kind TEXT NOT NULL DEFAULT '',
        tracking_only BOOLEAN NOT NULL DEFAULT FALSE,
        authorized_by TEXT,
        authorized_at TEXT,
        authorization_event_id TEXT,
        authorized_content_hash TEXT,
        attempt INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'queued',
        owner TEXT,
        lease_expires_at TEXT,
        checkpoint TEXT,
        notification_pending BOOLEAN NOT NULL DEFAULT FALSE,
        payload TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tickets_repo_cr_branch ON tickets(repo_key, cr_number, source_branch)",
    "CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status)",
    "CREATE INDEX IF NOT EXISTS idx_tickets_repo_kind ON tickets(repo_key, kind)",
    """
    CREATE TABLE IF NOT EXISTS head_adoptions (
        id BIGSERIAL PRIMARY KEY,
        repo_key TEXT NOT NULL,
        cr_number INTEGER NOT NULL,
        previous_head_sha TEXT,
        adopted_head_sha TEXT NOT NULL,
        actor TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS resets (
        repo_key TEXT NOT NULL,
        kind TEXT NOT NULL,
        target_id TEXT NOT NULL,
        generation INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        PRIMARY KEY (repo_key, kind, target_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS discovery_state (
        repo_key TEXT NOT NULL,
        kind TEXT NOT NULL,
        last_discovery_at TEXT,
        last_outcome TEXT,
        pending_findings_json TEXT,
        PRIMARY KEY (repo_key, kind)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS runs (
        id BIGSERIAL PRIMARY KEY,
        work_key TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL DEFAULT '',
        started_at TEXT NOT NULL,
        finished_at TEXT,
        outcome TEXT,
        exit_code INTEGER,
        detail TEXT
    )
    """,
)
_MIGRATION_2_SQLITE = (
    """
    CREATE TABLE IF NOT EXISTS memory_entries (
        id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        provider TEXT NOT NULL DEFAULT '',
        repo_key TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL,
        tags TEXT NOT NULL DEFAULT '[]',
        source_ticket TEXT,
        confidence REAL NOT NULL DEFAULT 1.0,
        approved BOOLEAN NOT NULL DEFAULT FALSE,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
        id UNINDEXED,
        content,
        tags
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memory_entries_scope_repo ON memory_entries(scope, repo_key, approved)",
)
_MIGRATION_2_POSTGRES = (
    """
    CREATE TABLE IF NOT EXISTS memory_entries (
        id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        provider TEXT NOT NULL DEFAULT '',
        repo_key TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL,
        tags TEXT NOT NULL DEFAULT '[]',
        source_ticket TEXT,
        confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0,
        approved BOOLEAN NOT NULL DEFAULT FALSE,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        search_tsv tsvector GENERATED ALWAYS AS (
            to_tsvector('simple', coalesce(content, '') || ' ' || coalesce(tags, ''))
        ) STORED
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memory_entries_search_tsv ON memory_entries USING GIN(search_tsv)",
    "CREATE INDEX IF NOT EXISTS idx_memory_entries_scope_repo ON memory_entries(scope, repo_key, approved)",
)

# Migration 3: status report state (spec 2026-12-31 §5.1).
_MIGRATION_3_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS repo_scan_state (
        repo_key TEXT PRIMARY KEY,
        last_scan_at TEXT,
        last_ok_at TEXT,
        last_error TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS status_report_state (
        alias TEXT PRIMARY KEY,
        status_repo_key TEXT NOT NULL,
        overview_issue_number INTEGER,
        last_written_fingerprint TEXT,
        last_written_at TEXT,
        last_human_close_check_at TEXT,
        write_sequence INTEGER NOT NULL DEFAULT 0,
        retired_issues TEXT NOT NULL DEFAULT '[]'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS status_track_state (
        ticket_work_key TEXT NOT NULL,
        alias TEXT NOT NULL,
        status_repo_key TEXT NOT NULL,
        token TEXT NOT NULL,
        sequence INTEGER NOT NULL DEFAULT 0,
        issue_number INTEGER,
        state TEXT,
        close_reason TEXT,
        opened_at TEXT,
        closed_at TEXT,
        PRIMARY KEY (ticket_work_key, alias)
    )
    """,
    "ALTER TABLE tickets ADD COLUMN needs_human_reason TEXT",
)
_MIGRATION_3_SQLITE = _MIGRATION_3_TABLES
_MIGRATION_3_POSTGRES = _MIGRATION_3_TABLES

# Migration 4: status webhook delivery ledger (spec 2026-12-31 §6.8).
_MIGRATION_4_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS status_webhook_events (
        alias TEXT NOT NULL,
        event_key TEXT NOT NULL,
        event_type TEXT NOT NULL,
        status TEXT NOT NULL,
        http_status INTEGER,
        error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (alias, event_key)
    )
    """,
)
_MIGRATION_4_SQLITE = _MIGRATION_4_TABLES
_MIGRATION_4_POSTGRES = _MIGRATION_4_TABLES

MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "core_state", _MIGRATION_1_SQLITE, _MIGRATION_1_POSTGRES),
    Migration(2, "memory", _MIGRATION_2_SQLITE, _MIGRATION_2_POSTGRES),
    Migration(3, "status_report", _MIGRATION_3_SQLITE, _MIGRATION_3_POSTGRES),
    Migration(4, "status_webhook", _MIGRATION_4_SQLITE, _MIGRATION_4_POSTGRES),
)
CURRENT_SCHEMA_VERSION = max(migration.version for migration in MIGRATIONS)


class Store:
    dialect = "sqlite"
    path: str | None = None

    def __init__(self, *, writer: bool = False) -> None:
        self.writer = writer
        self.engine: Engine | None = None

    # --------------------------------------------------------------- connections
    @contextmanager
    def write_tx(self) -> Iterator[Any]:
        assert self.engine is not None
        conn = self.engine.connect()
        conn.info["write_mode"] = True
        try:
            with conn.begin():
                yield conn
        finally:
            conn.close()

    @contextmanager
    def _read(self) -> Iterator[Any]:
        assert self.engine is not None
        conn = self.engine.connect()
        try:
            with conn.begin():
                yield conn
        finally:
            conn.close()

    def _b(self, value: bool) -> Any:
        return bool(value) if self.dialect == "postgres" else int(bool(value))

    def close(self) -> None:
        if self.engine is not None:
            self.engine.dispose()
            self.engine = None

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ migrations
    def schema_status(self) -> SchemaStatus:
        assert self.engine is not None
        with self._read() as conn:
            if self.dialect == "sqlite":
                exists = conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
                ).fetchone()
            else:
                exists = conn.exec_driver_sql("SELECT to_regclass('schema_migrations')").fetchone()[0]
            if not exists:
                return SchemaStatus(
                    initialized=False,
                    applied_version=0,
                    target_version=CURRENT_SCHEMA_VERSION,
                    pending_versions=tuple(m.version for m in MIGRATIONS),
                )
            rows = conn.exec_driver_sql("SELECT version FROM schema_migrations ORDER BY version").fetchall()
            versions = {int(row[0]) for row in rows}
            if any(version > CURRENT_SCHEMA_VERSION for version in versions):
                raise StoreMigrationError(
                    f"database schema version {max(versions)} is newer than this binary ({CURRENT_SCHEMA_VERSION}); "
                    "downgrade refused"
                )
            applied = max(versions) if versions else 0
            pending = tuple(m.version for m in MIGRATIONS if m.version not in versions)
            return SchemaStatus(
                initialized=bool(versions),
                applied_version=applied,
                target_version=CURRENT_SCHEMA_VERSION,
                pending_versions=pending,
            )

    def _require_ready(self) -> None:
        status = self.schema_status()
        if not status.initialized or status.pending_versions:
            raise StoreMigrationError("database schema is not migrated; run `steward db migrate`")

    def migrate(self) -> None:
        assert self.engine is not None
        create_schema_table = (
            "CREATE TABLE IF NOT EXISTS schema_migrations("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        with self.write_tx() as conn:
            conn.exec_driver_sql(create_schema_table)
            versions = {
                int(row[0])
                for row in conn.exec_driver_sql("SELECT version FROM schema_migrations").fetchall()
            }
            if any(version > CURRENT_SCHEMA_VERSION for version in versions):
                raise StoreMigrationError(
                    f"database schema version {max(versions)} is newer than this binary ({CURRENT_SCHEMA_VERSION})"
                )
            for migration in MIGRATIONS:
                if migration.version in versions:
                    continue
                statements = (
                    migration.sqlite_sql if self.dialect == "sqlite" else migration.postgres_sql
                )
                for statement in statements:
                    conn.exec_driver_sql(statement)
                conn.execute(
                    text(
                        "INSERT INTO schema_migrations(version, name, applied_at) "
                        "VALUES (:version, :name, :applied_at)"
                    ),
                    {"version": migration.version, "name": migration.name, "applied_at": utcnow()},
                )

    # --------------------------------------------------------------------- tickets
    def _row_to_ticket(self, row: Any) -> Ticket:
        data = dict(row) if not hasattr(row, "_mapping") else dict(row._mapping)
        try:
            payload = json.loads(data.get("payload") or "{}")
        except (TypeError, json.JSONDecodeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        status = data.get("status") or "queued"
        return Ticket(
            id=data.get("id"),
            work_key=str(data.get("work_key") or ""),
            provider=str(data.get("provider") or ""),
            repo_key=str(data.get("repo_key") or ""),
            kind=str(data.get("kind") or ""),
            number=data.get("number"),
            cr_number=data.get("cr_number"),
            source_branch=str(data.get("source_branch") or ""),
            target_branch=str(data.get("target_branch") or ""),
            head_sha=str(data.get("head_sha") or ""),
            published_head_sha=data.get("published_head_sha"),
            published_at=data.get("published_at"),
            next_retry_at=data.get("next_retry_at"),
            retry_count=int(data.get("retry_count") or 0),
            max_retries=int(data.get("max_retries") if data.get("max_retries") is not None else 5),
            retryable=bool(data.get("retryable")),
            reset_generation=int(data.get("reset_generation") or 0),
            cr_reset_generation=int(data.get("cr_reset_generation") or 0),
            origin_kind=str(data.get("origin_kind") or ""),
            tracking_only=bool(data.get("tracking_only")),
            authorized_by=data.get("authorized_by"),
            authorized_at=data.get("authorized_at"),
            authorization_event_id=data.get("authorization_event_id"),
            authorized_content_hash=data.get("authorized_content_hash"),
            attempt=int(data.get("attempt") or 0),
            status=str(status),
            owner=data.get("owner"),
            lease_expires_at=data.get("lease_expires_at"),
            checkpoint=data.get("checkpoint"),
            notification_pending=bool(data.get("notification_pending")),
            needs_human_reason=data.get("needs_human_reason"),
            payload=payload,
            created_at=data.get("created_at"),
            updated_at=data.get("updated_at"),
        )

    def _fetch_ticket(self, conn: Any, work_key: str) -> Ticket | None:
        row = conn.execute(
            text("SELECT * FROM tickets WHERE work_key = :work_key"),
            {"work_key": work_key},
        ).mappings().first()
        return self._row_to_ticket(row) if row else None

    def _ticket_values(self, ticket: Ticket) -> dict[str, Any]:
        status = ticket.status.value if hasattr(ticket.status, "value") else str(ticket.status)
        return {
            "work_key": ticket.work_key,
            "provider": ticket.provider,
            "repo_key": ticket.repo_key,
            "kind": ticket.kind,
            "number": ticket.number,
            "cr_number": ticket.cr_number,
            "source_branch": ticket.source_branch,
            "target_branch": ticket.target_branch,
            "head_sha": ticket.head_sha,
            "published_head_sha": ticket.published_head_sha,
            "published_at": ticket.published_at,
            "next_retry_at": ticket.next_retry_at,
            "retry_count": ticket.retry_count,
            "max_retries": ticket.max_retries,
            "retryable": self._b(ticket.retryable),
            "reset_generation": ticket.reset_generation,
            "cr_reset_generation": ticket.cr_reset_generation,
            "origin_kind": ticket.origin_kind,
            "tracking_only": self._b(ticket.tracking_only),
            "authorized_by": ticket.authorized_by,
            "authorized_at": ticket.authorized_at,
            "authorization_event_id": ticket.authorization_event_id,
            "authorized_content_hash": ticket.authorized_content_hash,
            "attempt": ticket.attempt,
            "status": status,
            "owner": ticket.owner,
            "lease_expires_at": ticket.lease_expires_at,
            "checkpoint": ticket.checkpoint,
            "notification_pending": self._b(ticket.notification_pending),
            "needs_human_reason": ticket.needs_human_reason,
            "payload": json.dumps(ticket.payload or {}, sort_keys=True),
            "created_at": ticket.created_at,
            "updated_at": ticket.updated_at,
        }

    def _insert_ticket(self, conn: Any, ticket: Ticket) -> Ticket:
        values = self._ticket_values(ticket)
        columns = [c for c in _TICKET_COLUMNS if c != "created_at" or values.get("created_at")]
        placeholders = ", ".join(f":{c}" for c in columns)
        column_sql = ", ".join(columns)
        params = {c: values[c] for c in columns}
        sql = f"INSERT INTO tickets ({column_sql}) VALUES ({placeholders})"
        if self.dialect == "postgres":
            sql += " RETURNING id"
            new_id = conn.execute(text(sql), params).scalar()
        else:
            result = conn.execute(text(sql), params)
            new_id = result.lastrowid
        inserted = replace(ticket, id=int(new_id) if new_id is not None else ticket.id)
        return inserted

    def insert_ticket(self, ticket: Ticket) -> Ticket:
        """Insert a ticket directly (test and maintenance helper)."""
        self._require_ready()
        if not ticket.created_at:
            now = utcnow()
            ticket = replace(ticket, created_at=now, updated_at=ticket.updated_at or now)
        with self.write_tx() as conn:
            return self._insert_ticket(conn, ticket)

    def claim(self, ticket: Ticket) -> ClaimResult:
        self._require_ready()
        now = utcnow()
        candidate = replace(ticket)
        if not candidate.work_key:
            raise ValueError("ticket.work_key is required")
        if candidate.created_at is None:
            candidate.created_at = now
        candidate.updated_at = now
        with self.write_tx() as conn:
            existing = self._fetch_ticket(conn, candidate.work_key)
            if existing is not None:
                return self._claim_existing(conn, existing, candidate, now)

            # Serialize every new claim against the logical reset watermark.
            # SQLite's write transaction is BEGIN IMMEDIATE; PostgreSQL also
            # locks the resets row explicitly with FOR UPDATE.
            target_kind = "cr" if candidate.cr_number is not None else candidate.kind
            target_id = (
                str(candidate.cr_number)
                if candidate.cr_number is not None
                else str(candidate.number or candidate.work_key)
            )
            if self.dialect == "postgres":
                conn.execute(
                    text(
                        "INSERT INTO resets(repo_key, kind, target_id, generation, created_at) "
                        "VALUES (:repo_key, :kind, :target_id, 0, :created_at) "
                        "ON CONFLICT (repo_key, kind, target_id) DO NOTHING"
                    ),
                    {
                        "repo_key": candidate.repo_key,
                        "kind": target_kind,
                        "target_id": target_id,
                        "created_at": now,
                    },
                )
                row = conn.execute(
                    text(
                        "SELECT generation FROM resets WHERE repo_key = :repo_key "
                        "AND kind = :kind AND target_id = :target_id FOR UPDATE"
                    ),
                    {"repo_key": candidate.repo_key, "kind": target_kind, "target_id": target_id},
                ).fetchone()
                current_gen = int(row[0]) if row else 0
            else:
                current_gen = self._current_generation(
                    conn, candidate.repo_key, target_kind, target_id
                )
            if candidate.cr_number is not None:
                if candidate.cr_reset_generation not in {0, current_gen}:
                    return ClaimResult("duplicate", existing)
                candidate = replace(candidate, cr_reset_generation=current_gen)
            elif candidate.reset_generation != current_gen:
                return ClaimResult("duplicate", existing)

            if candidate.status == "queued" and candidate.cr_number is not None:
                if candidate.kind in {"ci-fix", "ready", "review"} and candidate.source_branch.startswith("steward/"):
                    last = self.get_last_published_ticket(
                        candidate.repo_key, candidate.cr_number, candidate.source_branch
                    )
                    if last is None or last.published_head_sha != candidate.head_sha:
                        return ClaimResult("duplicate", existing)
                if candidate.kind == "ci-fix":
                    active = conn.execute(
                        text(
                            "SELECT 1 FROM tickets WHERE repo_key = :repo_key AND cr_number = :cr_number "
                            "AND cr_reset_generation = :generation AND work_key != :work_key "
                            "AND status IN ('queued', 'running', 'waiting_ci', 'retry_wait', 'interrupted') "
                            "AND (kind IN ('ci-fix', 'ready', 'review') OR tracking_only = :true) LIMIT 1"
                        ),
                        {
                            "repo_key": candidate.repo_key,
                            "cr_number": candidate.cr_number,
                            "generation": current_gen,
                            "work_key": candidate.work_key,
                            "true": self._b(True),
                        },
                    ).fetchone()
                    if active is not None:
                        return ClaimResult("duplicate", existing)
            inserted = self._insert_ticket(conn, candidate)
            return ClaimResult("claimed", inserted)

    def _claim_existing(self, conn: Any, existing: Ticket, candidate: Ticket, now: str) -> ClaimResult:
        status = existing.status
        if status in {"done", "needs_human", "superseded"}:
            return ClaimResult("terminal", existing)
        if status == "failed":
            if not existing.retryable:
                return ClaimResult("terminal", existing)
            return ClaimResult("retry", existing)
        if status == "interrupted":
            return ClaimResult("retry", existing)
        if status == "retry_wait":
            due = existing.next_retry_at is None or _ts(existing.next_retry_at) <= _ts(now) or existing.next_retry_at <= now
            if not due:
                return ClaimResult("duplicate", existing)
            owner = candidate.owner if candidate.owner is not None else existing.owner
            lease = candidate.lease_expires_at if candidate.lease_expires_at is not None else existing.lease_expires_at
            result = conn.execute(
                text(
                    "UPDATE tickets SET status = 'running', owner = :owner, lease_expires_at = :lease, "
                    "updated_at = :now WHERE work_key = :work_key AND status = 'retry_wait' "
                    "AND (next_retry_at IS NULL OR next_retry_at <= :now)"
                ),
                {"owner": owner, "lease": lease, "now": now, "work_key": existing.work_key},
            )
            updated = self._fetch_ticket(conn, existing.work_key)
            if result.rowcount == 1 and updated is not None:
                return ClaimResult("retry", updated)
            return ClaimResult("duplicate", updated)
        return ClaimResult("duplicate", existing)

    def get(self, work_key: str) -> Ticket | None:
        self._require_ready()
        with self._read() as conn:
            return self._fetch_ticket(conn, work_key)

    def _supersede_cr_siblings(
        self,
        conn: Any,
        *,
        repo_key: str,
        cr_number: int | None,
        work_key: str,
        new_status: str,
        include_review_on_done: bool = False,
    ) -> None:
        if cr_number is None:
            return
        if new_status in {"needs_human", "superseded", "failed"}:
            kinds = ("ready", "review")
        elif new_status == "done" and include_review_on_done:
            kinds = ("ready", "review")
        elif new_status == "done":
            # Open non-draft completion only blocks further ready attempts;
            # same-head review remains eligible.
            kinds = ("ready",)
        else:
            return
        conn.execute(
            text(
                "UPDATE tickets SET status = 'superseded', updated_at = :now "
                "WHERE repo_key = :repo_key AND cr_number = :cr_number "
                "AND work_key != :work_key AND kind IN (:k0, :k1) "
                "AND status IN ('queued', 'retry_wait')"
            ),
            {
                "now": utcnow(),
                "repo_key": repo_key,
                "cr_number": cr_number,
                "work_key": work_key,
                "k0": kinds[0],
                "k1": kinds[1] if len(kinds) > 1 else kinds[0],
            },
        )

    def update(self, ticket: Ticket) -> Ticket | None:
        self._require_ready()
        now = utcnow()
        with self.write_tx() as conn:
            existing = self._fetch_ticket(conn, ticket.work_key)
            if existing is None:
                return None
            updated = replace(
                ticket,
                created_at=ticket.created_at or existing.created_at,
                updated_at=now,
            )
            values = self._ticket_values(updated)
            assignments = ", ".join(
                f"{column} = :{column}" for column in _TICKET_COLUMNS if column != "work_key"
            )
            params = {column: values[column] for column in _TICKET_COLUMNS}
            conn.execute(text(f"UPDATE tickets SET {assignments} WHERE work_key = :work_key"), params)
            self._supersede_cr_siblings(
                conn,
                repo_key=updated.repo_key,
                cr_number=updated.cr_number,
                work_key=updated.work_key,
                new_status=updated.status,
            )
            return self._fetch_ticket(conn, ticket.work_key)

    def update_cas(
        self,
        ticket: Ticket,
        expected_status: str,
        *,
        supersede_review_on_done: bool = False,
    ) -> Ticket | None:
        """Compare-and-set update conditional on the current status."""
        self._require_ready()
        now = utcnow()
        with self.write_tx() as conn:
            existing = self._fetch_ticket(conn, ticket.work_key)
            if existing is None:
                return None
            if existing.status != expected_status:
                return None
            updated = replace(
                ticket,
                created_at=ticket.created_at or existing.created_at,
                updated_at=now,
            )
            values = self._ticket_values(updated)
            assignments = ", ".join(
                f"{column} = :{column}" for column in _TICKET_COLUMNS if column != "work_key"
            )
            params = {column: values[column] for column in _TICKET_COLUMNS}
            params["expected_status"] = expected_status
            result = conn.execute(
                text(
                    f"UPDATE tickets SET {assignments} WHERE work_key = :work_key "
                    "AND status = :expected_status"
                ),
                params,
            )
            if result.rowcount != 1:
                return None
            self._supersede_cr_siblings(
                conn,
                repo_key=ticket.repo_key,
                cr_number=ticket.cr_number,
                work_key=ticket.work_key,
                new_status=ticket.status,
                include_review_on_done=supersede_review_on_done,
            )
            return self._fetch_ticket(conn, ticket.work_key)

    def list_tickets(
        self,
        *,
        repo_key: str | None = None,
        cr_number: int | None = None,
        status: str | None = None,
        kind: str | None = None,
        tracking_only: bool | None = None,
    ) -> list[Ticket]:
        self._require_ready()
        clauses: list[str] = []
        params: dict[str, Any] = {}
        if repo_key is not None:
            clauses.append("repo_key = :repo_key")
            params["repo_key"] = repo_key
        if cr_number is not None:
            clauses.append("cr_number = :cr_number")
            params["cr_number"] = cr_number
        if status is not None:
            clauses.append("status = :status")
            params["status"] = status
        if kind is not None:
            clauses.append("kind = :kind")
            params["kind"] = kind
        if tracking_only is not None:
            clauses.append("tracking_only = :tracking_only")
            params["tracking_only"] = self._b(tracking_only)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._read() as conn:
            rows = conn.execute(
                text(f"SELECT * FROM tickets{where} ORDER BY id ASC"), params
            ).mappings().all()
            return [self._row_to_ticket(row) for row in rows]

    def list_active(self) -> list[Ticket]:
        self._require_ready()
        placeholders = ", ".join(f":s{i}" for i in range(len(ACTIVE_STATUSES)))
        params = {f"s{i}": status for i, status in enumerate(ACTIVE_STATUSES)}
        with self._read() as conn:
            rows = conn.execute(
                text(f"SELECT * FROM tickets WHERE status IN ({placeholders}) ORDER BY id ASC"), params
            ).mappings().all()
            return [self._row_to_ticket(row) for row in rows]

    def list_terminal(self) -> list[Ticket]:
        self._require_ready()
        placeholders = ", ".join(f":s{i}" for i in range(len(TERMINAL_STATUSES)))
        params = {f"s{i}": status for i, status in enumerate(TERMINAL_STATUSES)}
        with self._read() as conn:
            rows = conn.execute(
                text(f"SELECT * FROM tickets WHERE status IN ({placeholders}) ORDER BY id ASC"), params
            ).mappings().all()
            return [self._row_to_ticket(row) for row in rows]

    def last_ticket_at(self, repo_key: str, kind: str | None = None) -> str | None:
        self._require_ready()
        with self._read() as conn:
            if kind is None:
                row = conn.execute(
                    text("SELECT MAX(created_at) FROM tickets WHERE repo_key = :repo_key"),
                    {"repo_key": repo_key},
                ).fetchone()
            else:
                row = conn.execute(
                    text(
                        "SELECT MAX(created_at) FROM tickets WHERE repo_key = :repo_key AND kind = :kind"
                    ),
                    {"repo_key": repo_key, "kind": kind},
                ).fetchone()
            return row[0] if row and row[0] else None

    def has_work_key(self, work_key: str) -> bool:
        self._require_ready()
        with self._read() as conn:
            row = conn.execute(
                text("SELECT 1 FROM tickets WHERE work_key = :work_key"),
                {"work_key": work_key},
            ).fetchone()
            return row is not None

    def _current_generation(self, conn: Any, repo_key: str, kind: str, target_id: str) -> int:
        row = conn.execute(
            text(
                "SELECT generation FROM resets WHERE repo_key = :repo_key AND kind = :kind "
                "AND target_id = :target_id"
            ),
            {"repo_key": repo_key, "kind": kind, "target_id": target_id},
        ).fetchone()
        return int(row[0]) if row else 0

    def current_reset_generation(self, repo_key: str, kind: str, target_id: str) -> int:
        self._require_ready()
        with self._read() as conn:
            return self._current_generation(conn, repo_key, kind, target_id)

    def next_reset_generation(self, repo_key: str, kind: str, target_id: str) -> int:
        self._require_ready()
        now = utcnow()
        with self.write_tx() as conn:
            if self.dialect == "postgres":
                row = conn.execute(
                    text(
                        "INSERT INTO resets(repo_key, kind, target_id, generation, created_at) "
                        "VALUES (:repo_key, :kind, :target_id, 1, :created_at) "
                        "ON CONFLICT (repo_key, kind, target_id) DO UPDATE SET "
                        "generation = resets.generation + 1, created_at = EXCLUDED.created_at "
                        "RETURNING generation"
                    ),
                    {
                        "repo_key": repo_key,
                        "kind": kind,
                        "target_id": target_id,
                        "created_at": now,
                    },
                )
                return int(row.scalar())
            result = conn.execute(
                text(
                    "UPDATE resets SET generation = generation + 1, created_at = :created_at "
                    "WHERE repo_key = :repo_key AND kind = :kind AND target_id = :target_id"
                ),
                {
                    "repo_key": repo_key,
                    "kind": kind,
                    "target_id": target_id,
                    "created_at": now,
                },
            )
            if result.rowcount == 0:
                conn.execute(
                    text(
                        "INSERT INTO resets(repo_key, kind, target_id, generation, created_at) "
                        "VALUES (:repo_key, :kind, :target_id, 1, :created_at)"
                    ),
                    {
                        "repo_key": repo_key,
                        "kind": kind,
                        "target_id": target_id,
                        "created_at": now,
                    },
                )
                return 1
            return self._current_generation(conn, repo_key, kind, target_id)

    def has_terminal_for_cr(
        self,
        repo_key: str,
        cr_number: int,
        *,
        reset_generation: int | None = None,
        include_tracking: bool = True,
    ) -> bool:
        self._require_ready()
        with self._read() as conn:
            generation = (
                reset_generation
                if reset_generation is not None
                else self._current_generation(conn, repo_key, "cr", str(cr_number))
            )
            sql = (
                "SELECT 1 FROM tickets WHERE repo_key = :repo_key AND cr_number = :cr_number "
                "AND cr_reset_generation = :generation "
                "AND (status = 'needs_human' OR (status = 'failed' AND retryable = :false))"
            )
            if not include_tracking:
                sql += " AND tracking_only = :false"
            sql += " LIMIT 1"
            row = conn.execute(
                text(sql),
                {
                    "repo_key": repo_key,
                    "cr_number": cr_number,
                    "generation": generation,
                    "false": self._b(False),
                },
            ).fetchone()
            return row is not None

    def next_attempt_for_cr(self, repo_key: str, cr_number: int, *, reset_generation: int | None = None) -> int:
        self._require_ready()
        with self._read() as conn:
            generation = (
                reset_generation
                if reset_generation is not None
                else self._current_generation(conn, repo_key, "cr", str(cr_number))
            )
            row = conn.execute(
                text(
                    "SELECT MAX(attempt) FROM tickets WHERE repo_key = :repo_key "
                    "AND cr_number = :cr_number AND kind = 'ci-fix' "
                    "AND cr_reset_generation = :generation AND tracking_only = :false"
                ),
                {
                    "repo_key": repo_key,
                    "cr_number": cr_number,
                    "generation": generation,
                    "false": self._b(False),
                },
            ).fetchone()
            return int(row[0]) if row and row[0] is not None else 0

    def get_last_published_ticket(
        self, repo_key: str, cr_number: int, source_branch: str
    ) -> Ticket | None:
        self._require_ready()
        with self._read() as conn:
            base_row = conn.execute(
                text(
                    "SELECT * FROM tickets WHERE repo_key = :repo_key AND cr_number = :cr_number "
                    "AND source_branch = :source_branch AND published_head_sha IS NOT NULL "
                    "ORDER BY published_at DESC, id DESC LIMIT 1"
                ),
                {"repo_key": repo_key, "cr_number": cr_number, "source_branch": source_branch},
            ).mappings().first()
            if base_row is None:
                return None
            base = self._row_to_ticket(base_row)
            adoption_row = conn.execute(
                text(
                    "SELECT * FROM head_adoptions WHERE repo_key = :repo_key AND cr_number = :cr_number "
                    "ORDER BY created_at DESC, id DESC LIMIT 1"
                ),
                {"repo_key": repo_key, "cr_number": cr_number},
            ).mappings().first()
            if adoption_row is None:
                return base
            adoption = dict(adoption_row)
            if _ts(adoption.get("created_at")) >= _ts(base.published_at):
                return replace(
                    base,
                    published_head_sha=str(adoption.get("adopted_head_sha") or ""),
                    published_at=adoption.get("created_at"),
                )
            return base

    def head_adoptions(
        self,
        repo_key: str,
        cr_number: int,
        previous_head_sha: str | None,
        adopted_head_sha: str,
        actor: str,
        created_at: str | None = None,
    ) -> int:
        self._require_ready()
        created = created_at or utcnow()
        with self.write_tx() as conn:
            sql = (
                "INSERT INTO head_adoptions(repo_key, cr_number, previous_head_sha, adopted_head_sha, actor, created_at) "
                "VALUES (:repo_key, :cr_number, :previous_head_sha, :adopted_head_sha, :actor, :created_at)"
            )
            params = {
                "repo_key": repo_key,
                "cr_number": cr_number,
                "previous_head_sha": previous_head_sha,
                "adopted_head_sha": adopted_head_sha,
                "actor": actor,
                "created_at": created,
            }
            if self.dialect == "postgres":
                return int(conn.execute(text(sql + " RETURNING id"), params).scalar())
            result = conn.execute(text(sql), params)
            return int(result.lastrowid)

    def list_head_adoptions(self, repo_key: str, cr_number: int) -> list[dict[str, Any]]:
        self._require_ready()
        with self._read() as conn:
            rows = conn.execute(
                text(
                    "SELECT * FROM head_adoptions WHERE repo_key = :repo_key AND cr_number = :cr_number "
                    "ORDER BY id ASC"
                ),
                {"repo_key": repo_key, "cr_number": cr_number},
            ).mappings().all()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------- heartbeats
    def heartbeat(self, work_key: str, owner: str, lease_seconds: int) -> bool:
        self._require_ready()
        now = datetime.now(timezone.utc)
        lease = _normalize_time(now + timedelta(seconds=lease_seconds))
        with self.write_tx() as conn:
            result = conn.execute(
                text(
                    "UPDATE tickets SET lease_expires_at = :lease, updated_at = :now "
                    "WHERE work_key = :work_key AND owner = :owner "
                    "AND status IN ('running', 'queued')"
                ),
                {"lease": lease, "now": _normalize_time(now), "work_key": work_key, "owner": owner},
            )
            return result.rowcount > 0

    def recover_expired(self, now: str | datetime | None = None) -> list[Ticket]:
        self._require_ready()
        now_iso = _normalize_time(now) if now is not None else utcnow()
        recovered: list[Ticket] = []
        with self.write_tx() as conn:
            rows = conn.execute(
                text(
                    "SELECT * FROM tickets WHERE status IN ('running', 'queued') "
                    "AND lease_expires_at IS NOT NULL AND lease_expires_at < :now ORDER BY id ASC"
                ),
                {"now": now_iso},
            ).mappings().all()
            for row in rows:
                ticket = self._row_to_ticket(row)
                conn.execute(
                    text(
                        "UPDATE tickets SET status = 'interrupted', lease_expires_at = NULL, "
                        "updated_at = :now WHERE work_key = :work_key"
                    ),
                    {"now": now_iso, "work_key": ticket.work_key},
                )
                updated = self._fetch_ticket(conn, ticket.work_key)
                if updated is not None:
                    recovered.append(updated)
        return recovered

    # ----------------------------------------------------------------------- runs
    STATUS_KINDS = ("status-report", "status-track")
    STATUS_ACTIVE = ("queued", "running", "retry_wait", "interrupted")

    def ticket_is_current(self, ticket: Ticket) -> bool:
        """Currency under this store's generation rules (spec 2026-12-31 §6.2)."""
        if ticket.kind in self.STATUS_KINDS:
            return ticket.reset_generation == self.current_reset_generation(
                ticket.repo_key, ticket.kind, ticket.work_key
            )
        if ticket.cr_number is not None:
            cr_gen = self.current_reset_generation(ticket.repo_key, "cr", str(ticket.cr_number))
            if ticket.cr_reset_generation != cr_gen:
                return False
            if not ticket.tracking_only and ticket.kind in {"issue", "janitor", "security"}:
                target = str(ticket.number or ticket.work_key)
                if ticket.reset_generation != self.current_reset_generation(ticket.repo_key, ticket.kind, target):
                    return False
            return True
        target = str(ticket.number or ticket.work_key)
        return ticket.reset_generation == self.current_reset_generation(ticket.repo_key, ticket.kind, target)

    def _status_blocking(self, ticket: Ticket) -> bool:
        if ticket.kind not in self.STATUS_KINDS:
            return False
        if ticket.status in self.STATUS_ACTIVE:
            return True
        if ticket.status == "needs_human":
            return self.ticket_is_current(ticket)
        if ticket.status == "failed" and not ticket.retryable:
            return self.ticket_is_current(ticket)
        return False

    def claim_status_report(
        self,
        *,
        alias: str,
        status_repo_key: str,
        provider: str,
        fingerprint: str,
        snapshot: str,
        now: float | None = None,
    ) -> Ticket | None:
        """Atomically sequence and claim one overview write; None when blocked."""
        self._require_ready()
        stamp_iso = utcnow()
        stamp = time.time() if now is None else float(now)
        lease = (datetime.now(timezone.utc) + timedelta(seconds=900)).isoformat(
            timespec="microseconds"
        ).replace("+00:00", "Z")
        with self.write_tx() as conn:
            row = conn.execute(
                text("SELECT write_sequence FROM status_report_state WHERE alias = :alias"),
                {"alias": alias},
            ).mappings().first()
            if row is None:
                conn.execute(
                    text(
                        "INSERT INTO status_report_state (alias, status_repo_key) VALUES (:alias, :repo)"
                    ),
                    {"alias": alias, "repo": status_repo_key},
                )
                seq = 0
            else:
                seq = int(row["write_sequence"] or 0)
            rows = conn.execute(
                text("SELECT * FROM tickets WHERE kind = 'status-report' AND repo_key = :repo"),
                {"repo": status_repo_key},
            ).mappings().all()
            for raw in rows:
                existing = self._row_to_ticket(raw)
                if (existing.payload or {}).get("alias") != alias:
                    continue
                if self._status_blocking(existing):
                    return None
            seq += 1
            conn.execute(
                text("UPDATE status_report_state SET write_sequence = :seq WHERE alias = :alias"),
                {"seq": seq, "alias": alias},
            )
            ticket = Ticket(
                work_key=f"status-report:{status_repo_key}:{alias}:s{seq}",
                provider=provider,
                repo_key=status_repo_key,
                kind="status-report",
                number=None,
                status="running",
                owner="status-pass",
                lease_expires_at=lease,
                payload={
                    "alias": alias,
                    "status_repo_key": status_repo_key,
                    "seq": seq,
                    "fingerprint": fingerprint,
                    "snapshot": snapshot,
                    "claimed_at": stamp,
                },
                created_at=stamp_iso,
                updated_at=stamp_iso,
            )
            inserted = self._insert_ticket(conn, ticket)
            return inserted

    def complete_status_report(
        self,
        work_key: str,
        *,
        alias: str,
        overview_issue_number: int | None,
        fingerprint: str,
        written_at: str,
    ) -> None:
        self._require_ready()
        with self.write_tx() as conn:
            conn.execute(
                text(
                    "UPDATE status_report_state SET overview_issue_number = :num, "
                    "last_written_fingerprint = :fp, last_written_at = :at WHERE alias = :alias"
                ),
                {"num": overview_issue_number, "fp": fingerprint, "at": written_at, "alias": alias},
            )
            conn.execute(
                text("UPDATE tickets SET status = 'done', updated_at = :at WHERE work_key = :wk"),
                {"at": utcnow(), "wk": work_key},
            )

    def claim_status_track(
        self,
        *,
        ticket_work_key: str,
        alias: str,
        status_repo_key: str,
        provider: str,
        token: str,
        operation: str,
        title: str = "",
        body: str = "",
        close_reason: str = "",
        repo_key: str = "",
        kind: str = "",
    ) -> Ticket | None:
        """Atomically sequence and claim one tracking open/close; None when blocked."""
        self._require_ready()
        now = utcnow()
        lease = (datetime.now(timezone.utc) + timedelta(seconds=900)).isoformat(
            timespec="microseconds"
        ).replace("+00:00", "Z")
        with self.write_tx() as conn:
            row = conn.execute(
                text(
                    "SELECT sequence FROM status_track_state WHERE ticket_work_key = :twk AND alias = :alias"
                ),
                {"twk": ticket_work_key, "alias": alias},
            ).mappings().first()
            if row is None:
                conn.execute(
                    text(
                        "INSERT INTO status_track_state (ticket_work_key, alias, status_repo_key, token, sequence) "
                        "VALUES (:twk, :alias, :repo, :token, 0)"
                    ),
                    {"twk": ticket_work_key, "alias": alias, "repo": status_repo_key, "token": token},
                )
                seq = 0
            else:
                seq = int(row["sequence"] or 0)
            rows = conn.execute(
                text(
                    "SELECT * FROM tickets WHERE kind = 'status-track' AND repo_key = :repo"
                ),
                {"repo": status_repo_key},
            ).mappings().all()
            for raw in rows:
                existing = self._row_to_ticket(raw)
                payload = existing.payload or {}
                if payload.get("alias") != alias or payload.get("ticket_work_key") != ticket_work_key:
                    continue
                if self._status_blocking(existing):
                    return None
            seq += 1
            conn.execute(
                text(
                    "UPDATE status_track_state SET sequence = :seq, status_repo_key = :repo "
                    "WHERE ticket_work_key = :twk AND alias = :alias"
                ),
                {"seq": seq, "repo": status_repo_key, "twk": ticket_work_key, "alias": alias},
            )
            ticket = Ticket(
                work_key=f"status-track:{status_repo_key}:{alias}:{token}:{operation}:s{seq}",
                provider=provider,
                repo_key=status_repo_key,
                kind="status-track",
                number=None,
                status="running",
                owner="status-pass",
                lease_expires_at=lease,
                payload={
                    "alias": alias,
                    "ticket_work_key": ticket_work_key,
                    "token": token,
                    "operation": operation,
                    "seq": seq,
                    "status_repo_key": status_repo_key,
                    "issue_number": None,
                    "title": title,
                    "body": body,
                    "close_reason": close_reason,
                    "repo_key": repo_key,
                    "kind": kind,
                    "claimed_at": time.time(),
                },
                created_at=now,
                updated_at=now,
            )
            return self._insert_ticket(conn, ticket)

    def complete_status_track(
        self,
        work_key: str,
        *,
        ticket_work_key: str,
        alias: str,
        status_repo_key: str,
        state: str,
        issue_number: int | None = None,
        close_reason: str | None = None,
        token: str = "",
        sequence: int = 0,
    ) -> None:
        self._require_ready()
        now = utcnow()
        with self.write_tx() as conn:
            if state == "open":
                conn.execute(
                    text(
                        "INSERT INTO status_track_state (ticket_work_key, alias, status_repo_key, token, "
                        "sequence, issue_number, state, opened_at) VALUES (:twk, :alias, :repo, :token, "
                        ":seq, :num, 'open', :at) "
                        "ON CONFLICT (ticket_work_key, alias) DO UPDATE SET status_repo_key = :repo, "
                        "token = CASE WHEN status_track_state.token = '' THEN :token ELSE status_track_state.token END, "
                        "sequence = CASE WHEN status_track_state.sequence < :seq THEN :seq ELSE status_track_state.sequence END, "
                        "issue_number = :num, state = 'open', opened_at = :at, closed_at = NULL, close_reason = NULL"
                    ),
                    {
                        "num": issue_number,
                        "repo": status_repo_key,
                        "at": now,
                        "twk": ticket_work_key,
                        "alias": alias,
                        "token": token,
                        "seq": sequence,
                    },
                )
            else:
                conn.execute(
                    text(
                        "INSERT INTO status_track_state (ticket_work_key, alias, status_repo_key, token, "
                        "sequence, issue_number, state, close_reason, closed_at) "
                        "VALUES (:twk, :alias, :repo, :token, :seq, :num, :state, :reason, :at) "
                        "ON CONFLICT (ticket_work_key, alias) DO UPDATE SET state = :state, "
                        "close_reason = :reason, closed_at = :at"
                    ),
                    {
                        "state": state,
                        "reason": close_reason,
                        "at": now,
                        "twk": ticket_work_key,
                        "alias": alias,
                        "repo": status_repo_key,
                        "token": token,
                        "seq": sequence,
                        "num": issue_number,
                    },
                )
            conn.execute(
                text("UPDATE tickets SET status = 'done', updated_at = :at WHERE work_key = :wk"),
                {"at": now, "wk": work_key},
            )

    def get_status_report_state(self, alias: str) -> dict[str, Any] | None:
        self._require_ready()
        with self._read() as conn:
            row = conn.execute(
                text("SELECT * FROM status_report_state WHERE alias = :alias"), {"alias": alias}
            ).mappings().first()
        if row is None:
            return None
        data = dict(row)
        try:
            data["retired_issues"] = json.loads(data.get("retired_issues") or "[]")
        except (TypeError, json.JSONDecodeError):
            data["retired_issues"] = []
        return data

    def get_status_track_state(self, ticket_work_key: str, alias: str) -> dict[str, Any] | None:
        self._require_ready()
        with self._read() as conn:
            row = conn.execute(
                text(
                    "SELECT * FROM status_track_state WHERE ticket_work_key = :twk AND alias = :alias"
                ),
                {"twk": ticket_work_key, "alias": alias},
            ).mappings().first()
        return dict(row) if row else None

    def list_all_status_track_state(self) -> list[dict[str, Any]]:
        self._require_ready()
        with self._read() as conn:
            rows = conn.execute(text("SELECT * FROM status_track_state ORDER BY alias, ticket_work_key")).mappings().all()
        return [dict(r) for r in rows]

    def list_status_track_state(self, alias: str) -> list[dict[str, Any]]:
        self._require_ready()
        with self._read() as conn:
            rows = conn.execute(
                text("SELECT * FROM status_track_state WHERE alias = :alias"), {"alias": alias}
            ).mappings().all()
        return [dict(r) for r in rows]

    def set_human_close_check_at(self, alias: str, at: str) -> None:
        self._require_ready()
        with self.write_tx() as conn:
            conn.execute(
                text("UPDATE status_report_state SET last_human_close_check_at = :at WHERE alias = :alias"),
                {"at": at, "alias": alias},
            )

    def mark_track_closed(
        self, ticket_work_key: str, alias: str, *, state: str, reason: str
    ) -> None:
        self._require_ready()
        with self.write_tx() as conn:
            conn.execute(
                text(
                    "UPDATE status_track_state SET state = :state, close_reason = :reason, closed_at = :at "
                    "WHERE ticket_work_key = :twk AND alias = :alias"
                ),
                {"state": state, "reason": reason, "at": utcnow(), "twk": ticket_work_key, "alias": alias},
            )

    def retarget_status_alias(self, alias: str, new_status_repo_key: str) -> str | None:
        """Reset state and supersede the alias's old-repository tickets in one transaction.

        Returns the old status repository key when a retarget happened.
        """
        self._require_ready()
        old = None
        with self.write_tx() as conn:
            row = conn.execute(
                text("SELECT status_repo_key, retired_issues FROM status_report_state WHERE alias = :alias"),
                {"alias": alias},
            ).mappings().first()
            if row is None:
                return None
            old = str(row["status_repo_key"] or "")
            if old == new_status_repo_key:
                return None
            retired = []
            try:
                retired = list(json.loads(row["retired_issues"] or "[]"))
            except (TypeError, json.JSONDecodeError):
                retired = []
            for raw in conn.execute(
                text("SELECT * FROM status_track_state WHERE alias = :alias"), {"alias": alias}
            ).mappings().all():
                if raw["issue_number"] is not None:
                    retired.append(int(raw["issue_number"]))
                conn.execute(
                    text(
                        "UPDATE status_track_state SET state = 'closed', close_reason = 'alias retargeted', "
                        "closed_at = :at WHERE ticket_work_key = :twk AND alias = :alias"
                    ),
                    {"at": utcnow(), "twk": raw["ticket_work_key"], "alias": alias},
                )
            conn.execute(
                text(
                    "UPDATE status_report_state SET status_repo_key = :new, overview_issue_number = NULL, "
                    "last_written_fingerprint = NULL, retired_issues = :retired WHERE alias = :alias"
                ),
                {"new": new_status_repo_key, "retired": json.dumps(retired), "alias": alias},
            )
            for raw in conn.execute(
                text(
                    "SELECT * FROM tickets WHERE kind IN ('status-report', 'status-track') "
                    "AND repo_key = :old AND status IN ('queued', 'running', 'retry_wait', 'interrupted', "
                    "'needs_human', 'failed')"
                ),
                {"old": old},
            ).mappings().all():
                ticket = self._row_to_ticket(raw)
                if (ticket.payload or {}).get("alias") != alias:
                    continue
                conn.execute(
                    text("UPDATE tickets SET status = 'superseded', updated_at = :at WHERE work_key = :wk"),
                    {"at": utcnow(), "wk": ticket.work_key},
                )
        return old

    def claim_status_webhook_event(self, *, alias: str, event_key: str, event_type: str) -> bool:
        """At-most-once claim: True when this event key has never been seen for the alias."""
        self._require_ready()
        now = utcnow()
        with self.write_tx() as conn:
            result = conn.execute(
                text(
                    "INSERT INTO status_webhook_events (alias, event_key, event_type, status, created_at, updated_at) "
                    "VALUES (:alias, :event_key, :event_type, 'claimed', :now, :now) "
                    "ON CONFLICT (alias, event_key) DO NOTHING"
                ),
                {"alias": alias, "event_key": event_key, "event_type": event_type, "now": now},
            )
            return result.rowcount == 1

    def finish_status_webhook_event(
        self,
        alias: str,
        event_key: str,
        *,
        delivered: bool,
        http_status: int | None,
        error: str | None,
    ) -> None:
        self._require_ready()
        with self.write_tx() as conn:
            conn.execute(
                text(
                    "UPDATE status_webhook_events SET status = :status, http_status = :http_status, "
                    "error = :error, updated_at = :now WHERE alias = :alias AND event_key = :event_key"
                ),
                {
                    "status": "delivered" if delivered else "failed",
                    "http_status": http_status,
                    "error": error,
                    "now": utcnow(),
                    "alias": alias,
                    "event_key": event_key,
                },
            )

    def list_status_webhook_events(self, alias: str, *, limit: int = 20) -> list[dict[str, Any]]:
        self._require_ready()
        with self._read() as conn:
            rows = conn.execute(
                text(
                    "SELECT * FROM status_webhook_events WHERE alias = :alias "
                    "ORDER BY created_at DESC, event_key DESC LIMIT :limit"
                ),
                {"alias": alias, "limit": limit},
            ).mappings().all()
        return [dict(row) for row in rows]

    def get_repo_scan_state(self, repo_key: str) -> dict[str, Any] | None:
        self._require_ready()
        with self._read() as conn:
            row = conn.execute(
                text(
                    "SELECT repo_key, last_scan_at, last_ok_at, last_error FROM repo_scan_state "
                    "WHERE repo_key = :repo_key"
                ),
                {"repo_key": repo_key},
            ).mappings().first()
        return dict(row) if row else None

    def set_repo_scan_state(
        self, repo_key: str, *, last_scan_at: str, last_ok_at: str | None, last_error: str | None
    ) -> None:
        """Written only by the writer-locked status pass (spec §5.1)."""
        self._require_ready()
        with self.write_tx() as conn:
            conn.execute(
                text(
                    "INSERT INTO repo_scan_state (repo_key, last_scan_at, last_ok_at, last_error) "
                    "VALUES (:repo_key, :last_scan_at, :last_ok_at, :last_error) "
                    "ON CONFLICT (repo_key) DO UPDATE SET last_scan_at = :last_scan_at, "
                    "last_ok_at = :last_ok_at, last_error = :last_error"
                ),
                {
                    "repo_key": repo_key,
                    "last_scan_at": last_scan_at,
                    "last_ok_at": last_ok_at,
                    "last_error": last_error,
                },
            )

    def add_run(self, work_key: str, *, kind: str = "", detail: str | None = None) -> int:
        self._require_ready()
        with self.write_tx() as conn:
            sql = (
                "INSERT INTO runs(work_key, kind, started_at, detail) "
                "VALUES (:work_key, :kind, :started_at, :detail)"
            )
            params = {"work_key": work_key, "kind": kind, "started_at": utcnow(), "detail": detail}
            if self.dialect == "postgres":
                return int(conn.execute(text(sql + " RETURNING id"), params).scalar())
            return int(conn.execute(text(sql), params).lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        outcome: str = "",
        exit_code: int | None = None,
        detail: str | None = None,
    ) -> None:
        self._require_ready()
        with self.write_tx() as conn:
            conn.execute(
                text(
                    "UPDATE runs SET finished_at = :finished_at, outcome = :outcome, "
                    "exit_code = :exit_code, detail = COALESCE(:detail, detail) WHERE id = :id"
                ),
                {
                    "finished_at": utcnow(),
                    "outcome": outcome,
                    "exit_code": exit_code,
                    "detail": detail,
                    "id": run_id,
                },
            )

    def get_run(self, run_id: int) -> dict[str, Any] | None:
        self._require_ready()
        with self._read() as conn:
            row = conn.execute(text("SELECT * FROM runs WHERE id = :id"), {"id": run_id}).mappings().first()
            return dict(row) if row else None

    # ------------------------------------------------------------ discovery state
    def get_discovery_state(self, repo_key: str, kind: str) -> dict[str, Any] | None:
        self._require_ready()
        with self._read() as conn:
            row = conn.execute(
                text(
                    "SELECT * FROM discovery_state WHERE repo_key = :repo_key AND kind = :kind"
                ),
                {"repo_key": repo_key, "kind": kind},
            ).mappings().first()
            if row is None:
                return None
            data = dict(row)
            raw = data.get("pending_findings_json")
            if raw:
                try:
                    data["pending_findings_json"] = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    data["pending_findings_json"] = []
            else:
                data["pending_findings_json"] = []
            return data

    def last_discovery_at(self, repo_key: str, kind: str) -> str | None:
        state = self.get_discovery_state(repo_key, kind)
        return state.get("last_discovery_at") if state else None

    def last_discovery_outcome(self, repo_key: str, kind: str) -> str | None:
        state = self.get_discovery_state(repo_key, kind)
        return state.get("last_outcome") if state else None

    def update_discovery_state(
        self,
        repo_key: str,
        kind: str,
        *,
        last_discovery_at: str | None = None,
        last_outcome: str | None = None,
        pending_findings_json: Any = None,
    ) -> None:
        self._require_ready()
        pending_text = None
        if pending_findings_json is not None:
            pending_text = (
                pending_findings_json
                if isinstance(pending_findings_json, str)
                else json.dumps(pending_findings_json, sort_keys=True)
            )
        with self.write_tx() as conn:
            existing = conn.execute(
                text(
                    "SELECT * FROM discovery_state WHERE repo_key = :repo_key AND kind = :kind"
                ),
                {"repo_key": repo_key, "kind": kind},
            ).mappings().first()
            if existing is None:
                conn.execute(
                    text(
                        "INSERT INTO discovery_state(repo_key, kind, last_discovery_at, last_outcome, "
                        "pending_findings_json) VALUES (:repo_key, :kind, :last_discovery_at, :last_outcome, "
                        ":pending_findings_json)"
                    ),
                    {
                        "repo_key": repo_key,
                        "kind": kind,
                        "last_discovery_at": last_discovery_at,
                        "last_outcome": last_outcome,
                        "pending_findings_json": pending_text,
                    },
                )
            else:
                data = dict(existing)
                conn.execute(
                    text(
                        "UPDATE discovery_state SET last_discovery_at = :last_discovery_at, "
                        "last_outcome = :last_outcome, pending_findings_json = :pending_findings_json "
                        "WHERE repo_key = :repo_key AND kind = :kind"
                    ),
                    {
                        "repo_key": repo_key,
                        "kind": kind,
                        "last_discovery_at": (
                            last_discovery_at
                            if last_discovery_at is not None
                            else data.get("last_discovery_at")
                        ),
                        "last_outcome": (
                            last_outcome if last_outcome is not None else data.get("last_outcome")
                        ),
                        "pending_findings_json": (
                            pending_text
                            if pending_text is not None
                            else data.get("pending_findings_json")
                        ),
                    },
                )

    # --------------------------------------------------------------------- memory
    def _row_to_memory(self, row: Any) -> MemoryEntry:
        data = dict(row) if not hasattr(row, "_mapping") else dict(row._mapping)
        try:
            tags_raw = json.loads(data.get("tags") or "[]")
        except (TypeError, json.JSONDecodeError):
            tags_raw = []
        tags = tuple(str(t) for t in tags_raw) if isinstance(tags_raw, list) else ()
        return MemoryEntry(
            id=str(data.get("id")),
            scope=str(data.get("scope") or ""),
            provider=str(data.get("provider") or ""),
            repo_key=str(data.get("repo_key") or ""),
            kind=str(data.get("kind") or ""),
            content=str(data.get("content") or ""),
            tags=tags,
            source_ticket=data.get("source_ticket"),
            confidence=float(data.get("confidence") if data.get("confidence") is not None else 1.0),
            approved=bool(data.get("approved")),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
        )

    def _fts_upsert(self, conn: Any, entry: MemoryEntry) -> None:
        if self.dialect != "sqlite":
            return
        conn.execute(text("DELETE FROM memory_fts WHERE id = :id"), {"id": entry.id})
        conn.execute(
            text("INSERT INTO memory_fts(id, content, tags) VALUES (:id, :content, :tags)"),
            {"id": entry.id, "content": entry.content, "tags": " ".join(entry.tags)},
        )

    def memory_add(
        self,
        *,
        scope: str,
        content: str,
        provider: str = "",
        repo_key: str = "",
        kind: str = "",
        tags: Sequence[str] = (),
        source_ticket: str | None = None,
        confidence: float = 1.0,
        approved: bool = False,
    ) -> MemoryEntry:
        self._require_ready()
        now = utcnow()
        entry_id = str(uuid.uuid4())
        tag_tuple = tuple(str(tag) for tag in (tags or ()))
        entry = MemoryEntry(
            id=entry_id,
            scope=scope,
            provider=provider,
            repo_key=repo_key,
            kind=kind,
            content=str(content or "")[:MAX_MEMORY_CHARS],
            tags=tag_tuple,
            source_ticket=source_ticket,
            confidence=float(confidence),
            approved=bool(approved),
            created_at=now,
            updated_at=now,
        )
        with self.write_tx() as conn:
            conn.execute(
                text(
                    "INSERT INTO memory_entries(id, scope, provider, repo_key, kind, content, tags, "
                    "source_ticket, confidence, approved, created_at, updated_at) VALUES "
                    "(:id, :scope, :provider, :repo_key, :kind, :content, :tags, :source_ticket, "
                    ":confidence, :approved, :created_at, :updated_at)"
                ),
                {
                    "id": entry.id,
                    "scope": entry.scope,
                    "provider": entry.provider,
                    "repo_key": entry.repo_key,
                    "kind": entry.kind,
                    "content": entry.content,
                    "tags": json.dumps(list(entry.tags)),
                    "source_ticket": entry.source_ticket,
                    "confidence": entry.confidence,
                    "approved": self._b(entry.approved),
                    "created_at": entry.created_at,
                    "updated_at": entry.updated_at,
                },
            )
            self._fts_upsert(conn, entry)
        return entry

    def memory_update(
        self,
        entry_id: str,
        *,
        content: str | None = None,
        tags: Sequence[str] | None = None,
        kind: str | None = None,
        scope: str | None = None,
        confidence: float | None = None,
        approved: bool | None = None,
    ) -> MemoryEntry | None:
        self._require_ready()
        with self.write_tx() as conn:
            row = conn.execute(
                text("SELECT * FROM memory_entries WHERE id = :id"), {"id": entry_id}
            ).mappings().first()
            if row is None:
                return None
            existing = self._row_to_memory(row)
            updated = replace(
                existing,
                content=(str(content)[:MAX_MEMORY_CHARS] if content is not None else existing.content),
                tags=tuple(str(t) for t in tags) if tags is not None else existing.tags,
                kind=kind if kind is not None else existing.kind,
                scope=scope if scope is not None else existing.scope,
                confidence=float(confidence) if confidence is not None else existing.confidence,
                approved=bool(approved) if approved is not None else existing.approved,
                updated_at=utcnow(),
            )
            conn.execute(
                text(
                    "UPDATE memory_entries SET scope = :scope, kind = :kind, content = :content, "
                    "tags = :tags, confidence = :confidence, approved = :approved, updated_at = :updated_at "
                    "WHERE id = :id"
                ),
                {
                    "scope": updated.scope,
                    "kind": updated.kind,
                    "content": updated.content,
                    "tags": json.dumps(list(updated.tags)),
                    "confidence": updated.confidence,
                    "approved": self._b(updated.approved),
                    "updated_at": updated.updated_at,
                    "id": entry_id,
                },
            )
            self._fts_upsert(conn, updated)
            return updated

    def memory_delete(self, entry_id: str) -> bool:
        self._require_ready()
        with self.write_tx() as conn:
            if self.dialect == "sqlite":
                conn.execute(text("DELETE FROM memory_fts WHERE id = :id"), {"id": entry_id})
            result = conn.execute(
                text("DELETE FROM memory_entries WHERE id = :id"), {"id": entry_id}
            )
            return result.rowcount > 0

    def memory_approve(self, entry_id: str) -> bool:
        self._require_ready()
        with self.write_tx() as conn:
            result = conn.execute(
                text(
                    "UPDATE memory_entries SET approved = :approved, updated_at = :updated_at WHERE id = :id"
                ),
                {"approved": self._b(True), "updated_at": utcnow(), "id": entry_id},
            )
            return result.rowcount > 0

    def memory_list(
        self,
        *,
        pending: bool | None = None,
        repo_key: str | None = None,
        scope: str | None = None,
    ) -> list[MemoryEntry]:
        self._require_ready()
        clauses: list[str] = []
        params: dict[str, Any] = {}
        if pending is not None:
            clauses.append("approved = :approved")
            params["approved"] = self._b(not pending)
        if repo_key is not None:
            clauses.append("repo_key = :repo_key")
            params["repo_key"] = repo_key
        if scope is not None:
            clauses.append("scope = :scope")
            params["scope"] = scope
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._read() as conn:
            rows = conn.execute(
                text(f"SELECT * FROM memory_entries{where} ORDER BY updated_at DESC, id ASC"),
                params,
            ).mappings().all()
            return [self._row_to_memory(row) for row in rows]

    @staticmethod
    def _like_escape(value: str) -> str:
        return value.replace("!", "!!").replace("%", "!%").replace("_", "!_")

    def memory_search(self, query: str, *, repo_key: str, limit: int = 5) -> list[MemoryEntry]:
        self._require_ready()
        query_text = str(query or "")
        with self._read() as conn:
            rows: list[Any] = []
            tokens = [token for token in re.findall(r"\w+", query_text, re.UNICODE) if token]
            if tokens and self.dialect == "sqlite":
                fts_query = " AND ".join('"' + token.replace('"', '""') + '"' for token in tokens)
                try:
                    rows = conn.execute(
                        text(
                            "SELECT m.* FROM memory_entries m JOIN memory_fts f ON f.id = m.id "
                            "WHERE memory_fts MATCH :fts AND m.approved = :approved "
                            "AND (m.scope = 'global' OR m.repo_key = :repo_key) "
                            "ORDER BY m.confidence DESC, m.updated_at DESC, m.id ASC LIMIT :limit"
                        ),
                        {
                            "fts": fts_query,
                            "approved": self._b(True),
                            "repo_key": repo_key,
                            "limit": int(limit),
                        },
                    ).mappings().all()
                except Exception:
                    rows = []
            elif tokens and self.dialect == "postgres":
                try:
                    rows = conn.execute(
                        text(
                            "SELECT m.* FROM memory_entries m WHERE m.approved = :approved "
                            "AND (m.scope = 'global' OR m.repo_key = :repo_key) "
                            "AND m.search_tsv @@ plainto_tsquery('simple', :query) "
                            "ORDER BY m.confidence DESC, m.updated_at DESC, m.id ASC LIMIT :limit"
                        ),
                        {
                            "approved": self._b(True),
                            "repo_key": repo_key,
                            "query": query_text,
                            "limit": int(limit),
                        },
                    ).mappings().all()
                except Exception:
                    rows = []
            if not rows:
                like = "%" + self._like_escape(query_text) + "%"
                rows = conn.execute(
                    text(
                        "SELECT * FROM memory_entries WHERE approved = :approved "
                        "AND (scope = 'global' OR repo_key = :repo_key) "
                        "AND (content LIKE :like ESCAPE '!' OR tags LIKE :like ESCAPE '!') "
                        "ORDER BY confidence DESC, updated_at DESC, id ASC LIMIT :limit"
                    ),
                    {
                        "approved": self._b(True),
                        "repo_key": repo_key,
                        "like": like,
                        "limit": int(limit),
                    },
                ).mappings().all()
            return [self._row_to_memory(row) for row in rows]

    def memory_render_markdown(self, entries: Sequence[MemoryEntry]) -> str:
        approved = [entry for entry in entries if entry.approved]
        pending = [entry for entry in entries if not entry.approved]
        lines: list[str] = []
        if approved:
            lines.append("## Approved memory")
            for entry in approved:
                lines.append(f"- [{entry.scope}] {entry.content}")
        if pending:
            if lines:
                lines.append("")
            lines.append("## Pending memory (not injected until approved)")
            for entry in pending:
                lines.append(f"- [{entry.scope}] {entry.content}")
        return "\n".join(lines)


def _sqlite_connect(dbapi_connection: Any, connection_record: Any) -> None:
    dbapi_connection.isolation_level = None
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def _sqlite_begin(conn: Any) -> None:
    statement = "BEGIN IMMEDIATE" if conn.info.get("write_mode") else "BEGIN DEFERRED"
    conn.exec_driver_sql(statement)


class SqliteStore(Store):
    dialect = "sqlite"

    def __init__(self, path: str | os.PathLike[str], *, writer: bool = False) -> None:
        super().__init__(writer=writer)
        self.path = str(Path(path).expanduser())
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(
            f"sqlite+pysqlite:///{self.path}",
            pool_pre_ping=False,
            future=True,
        )
        event.listen(self.engine, "connect", _sqlite_connect)
        event.listen(self.engine, "begin", _sqlite_begin)


class PostgresStore(Store):
    dialect = "postgres"

    def __init__(self, dsn: str, *, writer: bool = False) -> None:
        super().__init__(writer=writer)
        if dsn.startswith("postgres://"):
            dsn = "postgresql+psycopg://" + dsn[len("postgres://") :]
        elif dsn.startswith("postgresql://"):
            dsn = "postgresql+psycopg://" + dsn[len("postgresql://") :]
        self.path = None
        self.dsn = dsn
        self.engine = create_engine(dsn, pool_pre_ping=True, future=True)
        self._writer_lock_connection: Any = None

    def acquire_writer_lock(self) -> bool:
        if self._writer_lock_connection is not None:
            return True
        connection = self.engine.connect()
        try:
            with connection.begin():
                result = connection.execute(
                    text("SELECT pg_try_advisory_lock(hashtext('steward-writer'))")
                ).scalar()
            if not result:
                connection.close()
                return False
            connection.commit()
            self._writer_lock_connection = connection
            return True
        except Exception:
            connection.close()
            raise

    def release_writer_lock(self) -> None:
        connection = self._writer_lock_connection
        self._writer_lock_connection = None
        if connection is not None:
            try:
                connection.execute(text("SELECT pg_advisory_unlock(hashtext('steward-writer'))"))
                connection.commit()
            except Exception:
                connection.rollback()
            finally:
                connection.close()

    def check_writer_lock(self) -> bool:
        connection = self._writer_lock_connection
        if connection is None:
            return not self.writer
        try:
            connection.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    def close(self) -> None:
        self.release_writer_lock()
        super().close()


def create_store(config: Any, *, writer: bool = False) -> Store:
    storage = getattr(config, "storage", config)
    if storage.backend == "sqlite":
        return SqliteStore(storage.sqlite_path, writer=writer)
    if storage.backend == "postgres":
        if not storage.postgres_dsn:
            raise StoreMigrationError("postgres backend requires postgres_dsn")
        store = PostgresStore(storage.postgres_dsn, writer=writer)
        if writer and not store.acquire_writer_lock():
            store.close()
            raise StoreMigrationError("another PostgreSQL writer holds the advisory lock")
        return store
    raise StoreMigrationError(f"unsupported storage backend: {storage.backend}")


__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "MIGRATIONS",
    "ClaimResult",
    "MemoryEntry",
    "Store",
    "StoreMigrationError",
    "SchemaStatus",
    "SqliteStore",
    "PostgresStore",
    "Ticket",
    "create_store",
]
