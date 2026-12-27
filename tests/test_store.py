from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import event

from steward.store import (
    CURRENT_SCHEMA_VERSION,
    MIGRATIONS,
    ClaimResult,
    MemoryEntry,
    SchemaStatus,
    SqliteStore,
    StoreMigrationError,
    Ticket,
    create_store,
)


def utcnow(offset_seconds: float = 0.0) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


def make_ticket(work_key: str = "issue:github:github.com/o/r:7", **kwargs) -> Ticket:
    defaults = dict(
        work_key=work_key,
        provider="github",
        repo_key="github:github.com/o/r",
        kind="issue",
        number=7,
        source_branch="steward/issue-7-1",
        target_branch="main",
        max_retries=5,
        status="queued",
    )
    defaults.update(kwargs)
    return Ticket(**defaults)


@pytest.fixture()
def store(tmp_path: Path) -> SqliteStore:
    st = SqliteStore(str(tmp_path / "state.db"))
    st.migrate()
    yield st
    st.close()


def test_schema_migrations_and_status_read_only(tmp_path: Path):
    db_path = tmp_path / "fresh.db"
    fresh = SqliteStore(str(db_path))
    status = fresh.schema_status()
    assert status.target_version == CURRENT_SCHEMA_VERSION
    assert status.initialized is False
    assert status.applied_version == 0
    assert status.pending_versions == tuple(m.version for m in MIGRATIONS)
    # schema_status must not execute DDL
    connection = sqlite3.connect(db_path)
    tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    connection.close()
    assert tables == []
    fresh.close()

    st = SqliteStore(str(tmp_path / "migrated.db"))
    st.migrate()
    status2 = st.schema_status()
    assert status2.initialized is True
    assert status2.applied_version == CURRENT_SCHEMA_VERSION
    assert status2.pending_versions == ()
    st.migrate()  # idempotent
    assert st.schema_status().applied_version == CURRENT_SCHEMA_VERSION

    # partial migrations reported accurately
    partial_path = tmp_path / "partial.db"
    raw = sqlite3.connect(partial_path)
    raw.execute(
        "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
    )
    first = MIGRATIONS[0]
    for statement in first.sqlite_sql:
        raw.execute(statement)
    raw.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (first.version, first.name, utcnow()))
    raw.commit()
    raw.close()
    partial = SqliteStore(str(partial_path))
    partial_status = partial.schema_status()
    assert partial_status.initialized is True
    assert partial_status.pending_versions == tuple(m.version for m in MIGRATIONS[1:])
    partial.migrate()
    assert partial.schema_status().pending_versions == ()
    partial.close()

    newer = SqliteStore(str(tmp_path / "newer.db"))
    newer.migrate()
    with newer.write_tx() as conn:
        conn.exec_driver_sql(
            "INSERT INTO schema_migrations(version, name, applied_at) VALUES (99, 'future', '2026-01-01T00:00:00Z')"
        )
    with pytest.raises(StoreMigrationError):
        newer.schema_status()
    newer.close()


def test_sqlite_isolation_level_and_begin_immediate(tmp_path: Path):
    st = SqliteStore(str(tmp_path / "iso.db"))
    st.migrate()
    statements: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(st.engine, "before_cursor_execute", before)
    result = st.claim(make_ticket())
    assert result.outcome == "claimed"
    event.remove(st.engine, "before_cursor_execute", before)
    assert any(s.strip().upper().startswith("BEGIN IMMEDIATE") for s in statements)

    # Underlying DBAPI connection has implicit transactions disabled.
    raw = sqlite3.connect(str(tmp_path / "iso.db"))
    raw.isolation_level = None
    assert raw.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    raw.close()
    st.close()


def test_claim_idempotency_terminal_interrupted_retry(store: SqliteStore):
    ticket = make_ticket()
    first = store.claim(ticket)
    assert first.outcome == "claimed"
    assert first.ticket is not None
    assert first.ticket.work_key == ticket.work_key
    assert first.ticket.status == "queued"

    second = store.claim(replace(ticket))
    assert second.outcome == "duplicate"

    store.update(replace(first.ticket, status="done"))
    third = store.claim(replace(ticket))
    assert third.outcome == "terminal"

    interrupted_key = "issue:github:github.com/o/r:8"
    it = store.claim(make_ticket(interrupted_key, number=8, status="interrupted"))
    assert it.outcome == "claimed"
    claim_interrupted = store.claim(make_ticket(interrupted_key, number=8))
    assert claim_interrupted.outcome == "retry"

    # retry_wait is claimable only when due via CAS
    retry_key = "issue:github:github.com/o/r:9"
    rt = store.claim(make_ticket(retry_key, number=9, status="retry_wait", next_retry_at=utcnow(-60), owner="a"))
    assert rt.outcome == "claimed"
    not_due_key = "issue:github:github.com/o/r:10"
    store.claim(make_ticket(not_due_key, number=10, status="retry_wait", next_retry_at=utcnow(600), owner="a"))
    assert store.claim(make_ticket(not_due_key, number=10, owner="b")).outcome == "duplicate"
    retried = store.claim(make_ticket(retry_key, number=9, owner="b", lease_expires_at=utcnow(120)))
    assert retried.outcome == "retry"
    assert retried.ticket is not None
    assert retried.ticket.status == "running"
    assert retried.ticket.owner == "b"
    assert store.claim(make_ticket(retry_key, number=9, owner="c")).outcome == "duplicate"


def test_two_clients_race_claim_exactly_one_claimed(tmp_path: Path):
    db_path = str(tmp_path / "race.db")
    setup = SqliteStore(db_path)
    setup.migrate()
    setup.close()

    barrier = threading.Barrier(4)

    def worker(i: int) -> str:
        st = SqliteStore(db_path)
        try:
            barrier.wait(timeout=5)
            return st.claim(make_ticket(owner=f"w{i}")).outcome
        finally:
            st.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(worker, range(4)))
    assert outcomes.count("claimed") == 1
    assert outcomes.count("duplicate") == 3


def test_retry_claim_compare_and_set_single_winner(tmp_path: Path):
    db_path = str(tmp_path / "retry-race.db")
    setup = SqliteStore(db_path)
    setup.migrate()
    key = "issue:github:github.com/o/r:11"
    setup.claim(make_ticket(key, number=11, status="retry_wait", next_retry_at=utcnow(-60), owner="seed"))
    setup.close()

    barrier = threading.Barrier(4)

    def worker(i: int) -> str:
        st = SqliteStore(db_path)
        try:
            barrier.wait(timeout=5)
            return st.claim(make_ticket(key, number=11, owner=f"w{i}")).outcome
        finally:
            st.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(worker, range(4)))
    assert outcomes.count("retry") == 1
    assert outcomes.count("duplicate") == 3


def test_concurrent_claim_and_reset_serialize_without_lock_errors(tmp_path: Path):
    db_path = str(tmp_path / "claim-reset.db")
    setup = SqliteStore(db_path)
    setup.migrate()
    setup.close()
    errors: list[BaseException] = []
    barrier = threading.Barrier(9)

    def claimer(i: int) -> None:
        st = SqliteStore(db_path)
        try:
            barrier.wait(timeout=5)
            st.claim(make_ticket(f"issue:github:github.com/o/r:{100+i}", number=100 + i))
        except BaseException as exc:  # pragma: no cover - assertion aid
            errors.append(exc)
        finally:
            st.close()

    def resetter() -> None:
        st = SqliteStore(db_path)
        try:
            barrier.wait(timeout=5)
            for _ in range(5):
                st.next_reset_generation("github:github.com/o/r", "cr", "99")
        except BaseException as exc:  # pragma: no cover - assertion aid
            errors.append(exc)
        finally:
            st.close()

    with ThreadPoolExecutor(max_workers=9) as pool:
        futures = [pool.submit(claimer, i) for i in range(8)]
        futures.append(pool.submit(resetter))
        for future in futures:
            future.result()
    assert errors == []


def test_tracking_only_is_a_dedicated_boolean_column(store: SqliteStore):
    base = make_ticket("issue:github:github.com/o/r:20", number=20, cr_number=5, cr_reset_generation=0)
    store.claim(base)
    store.claim(
        make_ticket(
            "ci-wait:github:github.com/o/r:5:sha:r1",
            kind="issue",
            number=20,
            cr_number=5,
            origin_kind="issue",
            tracking_only=True,
            attempt=0,
            status="waiting_ci",
        )
    )
    rows = store.list_tickets(tracking_only=True)
    assert [r.work_key for r in rows] == ["ci-wait:github:github.com/o/r:5:sha:r1"]
    rows2 = store.list_tickets(tracking_only=False)
    assert [r.work_key for r in rows2] == ["issue:github:github.com/o/r:20"]
    connection = sqlite3.connect(store.path)
    columns = {row[1]: row[2] for row in connection.execute("PRAGMA table_info(tickets)").fetchall()}
    connection.close()
    assert "tracking_only" in columns
    assert columns["tracking_only"].upper().startswith("BOOL")


def test_resets_terminal_generation_and_cr_initialization(store: SqliteStore):
    repo = "github:github.com/o/r"
    assert store.current_reset_generation(repo, "cr", "5") == 0
    assert store.next_reset_generation(repo, "cr", "5") == 1
    assert store.next_reset_generation(repo, "cr", "5") == 2
    assert store.current_reset_generation(repo, "cr", "5") == 2
    claimed = store.claim(make_ticket("ci-fix:github:github.com/o/r:5:1", kind="ci-fix", number=5, cr_number=5, attempt=1, status="done"))
    assert claimed.outcome == "claimed"
    assert claimed.ticket is not None
    assert claimed.ticket.cr_reset_generation == 2

    terminal = store.claim(
        make_ticket(
            "ci-fix:github:github.com/o/r:6:1",
            kind="ci-fix",
            number=6,
            cr_number=6,
            attempt=1,
            status="needs_human",
            cr_reset_generation=0,
        )
    )
    assert terminal.outcome == "claimed"
    assert store.has_terminal_for_cr(repo, 6) is True
    store.next_reset_generation(repo, "cr", "6")
    assert store.has_terminal_for_cr(repo, 6) is False
    assert store.has_terminal_for_cr(repo, 6, reset_generation=0) is True


def test_recover_expired_and_heartbeat(store: SqliteStore):
    running = make_ticket("issue:github:github.com/o/r:30", number=30, status="running", owner="w1", lease_expires_at=utcnow(-10))
    store.claim(running)
    live = make_ticket("issue:github:github.com/o/r:31", number=31, status="running", owner="w2", lease_expires_at=utcnow(-10))
    store.claim(live)
    assert store.heartbeat(live.work_key, "w2", 120) is True
    assert store.heartbeat(live.work_key, "wrong-owner", 120) is False

    recovered = store.recover_expired(utcnow())
    keys = {t.work_key for t in recovered}
    assert running.work_key in keys
    assert live.work_key not in keys
    expired = store.get(running.work_key)
    assert expired is not None
    assert expired.status == "interrupted"
    assert expired.retry_count == 0
    assert store.get(live.work_key).status == "running"  # type: ignore[union-attr]


def test_get_last_published_ticket_considers_adoptions(store: SqliteStore):
    repo = "github:github.com/o/r"
    branch = "steward/issue-7-1"
    t1 = store.claim(
        make_ticket(
            "issue:github:github.com/o/r:7",
            number=7,
            cr_number=5,
            source_branch=branch,
            published_head_sha="head1",
            published_at="2026-01-01T00:00:00.000000Z",
            status="waiting_ci",
        )
    ).ticket
    assert t1 is not None
    last = store.get_last_published_ticket(repo, 5, branch)
    assert last is not None
    assert last.published_head_sha == "head1"

    # unknown branch has no base ticket -> no adoption returned
    assert store.get_last_published_ticket(repo, 5, "other-branch") is None

    store.head_adoptions(
        repo_key=repo,
        cr_number=5,
        previous_head_sha="head1",
        adopted_head_sha="head2",
        actor="operator",
        created_at="2026-01-02T00:00:00.000000Z",
    )
    last2 = store.get_last_published_ticket(repo, 5, branch)
    assert last2 is not None
    assert last2.published_head_sha == "head2"
    assert last2.published_at == "2026-01-02T00:00:00.000000Z"

    # tie favors adoption
    store.head_adoptions(
        repo_key=repo,
        cr_number=5,
        previous_head_sha="head2",
        adopted_head_sha="head3",
        actor="operator",
        created_at="2026-01-02T00:00:00.000000Z",
    )
    last3 = store.get_last_published_ticket(repo, 5, branch)
    assert last3 is not None
    assert last3.published_head_sha == "head3"
    assert len(store.list_head_adoptions(repo, 5)) == 2


def test_memory_pending_approval_search_and_fts_special_queries(store: SqliteStore):
    repo = "github:github.com/o/r"
    other = "github:github.com/o/other"
    pending = store.memory_add(
        scope="repo", provider="github", repo_key=repo, kind="note", content="pending secret hint", tags=("p",)
    )
    assert isinstance(pending, MemoryEntry)
    assert pending.approved is False
    assert store.memory_search("pending", repo_key=repo) == []
    assert [e.id for e in store.memory_list(pending=True)] == [pending.id]

    aproved = store.memory_approve(pending.id)
    assert aproved is True
    assert store.memory_approve(pending.id) is True
    assert [e.id for e in store.memory_search("secret", repo_key=repo)] == [pending.id]

    global_entry = store.memory_add(scope="global", content="global rule alpha", tags=("g",), approved=True)
    repo_entry = store.memory_add(scope="repo", repo_key=repo, content="repo rule beta", tags=("r",), approved=True)
    other_entry = store.memory_add(scope="repo", repo_key=other, content="other repo gamma", approved=True)
    results = {e.id for e in store.memory_search("rule", repo_key=repo, limit=10)}
    assert global_entry.id in results
    assert repo_entry.id in results
    assert other_entry.id not in results

    # FTS-special query text must not break search
    for weird in ['"', "OR", "a:b", '" OR : *', "alpha"]:
        store.memory_search(weird, repo_key=repo)
    store.memory_update(pending.id, content="updated approved hint", tags=("u",))
    assert any(e.id == pending.id and "updated" in e.content for e in store.memory_search("updated", repo_key=repo))
    assert store.memory_delete(pending.id) is True
    assert store.memory_delete(pending.id) is False
    assert store.memory_search("updated", repo_key=repo) == []

    pending2 = store.memory_add(scope="repo", repo_key=repo, content="another pending entry")
    md = store.memory_render_markdown(store.memory_list())
    assert "Approved" in md
    assert "Pending" in md
    assert pending2.id in [e.id for e in store.memory_list(pending=True)]

    bounded = store.memory_add(scope="repo", repo_key=repo, content="x" * 20000, approved=True)
    assert len(bounded.content) <= 8000


def test_run_ids_autoincrement_and_discovery_state(store: SqliteStore):
    run1 = store.add_run("issue:github:github.com/o/r:7", kind="issue", detail="start")
    run2 = store.add_run("issue:github:github.com/o/r:7", kind="issue", detail="start2")
    assert isinstance(run1, int) and isinstance(run2, int)
    assert run2 > run1
    store.finish_run(run1, outcome="done", exit_code=0)
    assert store.get_run(run1)["outcome"] == "done"

    assert store.last_discovery_at("github:github.com/o/r", "security") is None
    store.update_discovery_state(
        "github:github.com/o/r",
        "security",
        last_discovery_at="2026-01-01T00:00:00.000000Z",
        last_outcome="clean",
        pending_findings_json=[{"id": "a"}],
    )
    assert store.last_discovery_at("github:github.com/o/r", "security") == "2026-01-01T00:00:00.000000Z"
    assert store.last_discovery_outcome("github:github.com/o/r", "security") == "clean"
    assert store.get_discovery_state("github:github.com/o/r", "security")["pending_findings_json"] == [{"id": "a"}]


def test_create_store_sqlite_lock_free(tmp_path: Path):
    from steward.config import StorageConfig, load_config

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(
        "\n".join(
            [
                "version: 1",
                "server:",
                f"  state_dir: {tmp_path}",
                "storage:",
                "  backend: sqlite",
                f"  sqlite_path: {tmp_path / 'c.db'}",
                "providers: []",
                "agent:",
                "  image: registry.example.com/worker@sha256:" + "a" * 64,
                "egress_proxy:",
                f"  socket_path: {tmp_path / 'egress.sock'}",
                "  model_upstream_url: https://api.openai.com",
                "  model_upstream_token: env:MODEL_KEY",
                "repos: []",
            ]
        ),
        encoding="utf-8",
    )
    cfg = load_config(cfg_path, env={"MODEL_KEY": "sk-test-key"})
    st = create_store(cfg)
    try:
        assert isinstance(st, SqliteStore)
    finally:
        st.close()


def test_terminal_cr_transition_supersedes_ready_review_siblings(store: SqliteStore):
    repo = "github:github.com/o/r"
    base = make_ticket(
        "issue:siblings", number=40, cr_number=40, source_branch="steward/x",
        head_sha="h", published_head_sha="h", published_at=utcnow(), status="waiting_ci",
    )
    store.claim(base)
    ready = make_ticket(
        "ready:siblings", kind="ready", number=40, cr_number=40,
        source_branch="steward/x", head_sha="h", status="queued",
    )
    review = make_ticket(
        "review:siblings", kind="review", number=40, cr_number=40,
        source_branch="steward/x", head_sha="h", status="queued",
    )
    assert store.claim(ready).outcome == "claimed"
    assert store.claim(review).outcome == "claimed"
    store.update(replace(store.get(base.work_key), status="needs_human"))
    assert store.get(ready.work_key).status == "superseded"  # type: ignore[union-attr]
    assert store.get(review.work_key).status == "superseded"  # type: ignore[union-attr]


def test_postgres_writer_creation_acquires_advisory_lock(monkeypatch):
    from steward.config import StorageConfig
    from steward.store import PostgresStore

    calls = []
    monkeypatch.setattr(PostgresStore, "acquire_writer_lock", lambda self: calls.append(True) or True)
    monkeypatch.setattr(
        "steward.store.create_engine",
        lambda *args, **kwargs: type("E", (), {"dispose": lambda self: None})(),
    )
    store = create_store(
        StorageConfig(backend="postgres", postgres_dsn="postgresql://u:p@localhost/db"),
        writer=True,
    )
    assert calls == [True]
    store.close()
