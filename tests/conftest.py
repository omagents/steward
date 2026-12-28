"""Shared pytest fixtures.

Closing stores after every test keeps ResourceWarning (unclosed sqlite
connections) out of the suite; tests create SqliteStore/PostgresStore objects
directly and not all of them reach their ``finally: store.close()``.
"""

from __future__ import annotations

import pytest

from steward.store import PostgresStore, SqliteStore


@pytest.fixture(autouse=True)
def _close_stores_after_test(monkeypatch):
    opened: list = []

    def _track(cls):
        original = cls.__init__

        def __init__(self, *args, **kwargs):
            original(self, *args, **kwargs)
            opened.append(self)

        monkeypatch.setattr(cls, "__init__", __init__)

    _track(SqliteStore)
    _track(PostgresStore)
    yield
    for store in opened:
        try:
            store.close()
        except Exception:
            pass
    opened.clear()
