from __future__ import annotations

import os

import pytest

from steward.store import PostgresStore, Ticket

DSN = os.environ.get("STEWARD_TEST_POSTGRES_DSN")


@pytest.fixture()
def pg_store():
    if not DSN:
        pytest.skip("STEWARD_TEST_POSTGRES_DSN not set")
    store = PostgresStore(DSN)
    store.migrate()
    yield store
    store.close()


def test_postgres_migrations_schema_and_unique_work_key(pg_store):
    status = pg_store.schema_status()
    assert status.initialized is True
    assert status.pending_versions == ()
    ticket = Ticket(
        work_key="issue:postgres:test:1",
        provider="github",
        repo_key="github:github.com/o/r",
        kind="issue",
        number=1,
    )
    first = pg_store.claim(ticket)
    assert first.outcome == "claimed"
    second = pg_store.claim(ticket)
    assert second.outcome == "duplicate"


def test_postgres_tracking_only_search_tsv_and_run_ids(pg_store):
    base = Ticket(
        work_key="issue:postgres:test:2",
        provider="github",
        repo_key="github:github.com/o/r",
        kind="issue",
        number=2,
        tracking_only=False,
    )
    tracking = Ticket(
        work_key="ci-wait:postgres:test:2",
        provider="github",
        repo_key="github:github.com/o/r",
        kind="issue",
        number=2,
        tracking_only=True,
    )
    pg_store.claim(base)
    pg_store.claim(tracking)
    assert [t.work_key for t in pg_store.list_tickets(tracking_only=True)] == [tracking.work_key]

    entry = pg_store.memory_add(scope="global", content="postgres searchable memory", approved=True)
    assert entry.id
    with pg_store._read() as conn:
        row = conn.exec_driver_sql(
            "SELECT count(*) FROM memory_entries WHERE search_tsv @@ plainto_tsquery('simple', 'searchable')"
        ).fetchone()
    assert row[0] == 1

    r1 = pg_store.add_run("k", kind="issue", detail="a")
    r2 = pg_store.add_run("k", kind="issue", detail="b")
    assert r2 > r1
