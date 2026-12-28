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
    try:
        yield store
    finally:
        # Make the suite rerunnable against one long-lived database: every test
        # starts from empty tables (the SQLite fixtures get this for free).
        with store._read() as conn:
            tables = [
                row[0]
                for row in conn.exec_driver_sql(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'schema_migrations'"
                ).fetchall()
            ]
        if tables:
            quoted = ", ".join(f'"{t}"' for t in tables)
            with store.write_tx() as conn:
                conn.exec_driver_sql(f"TRUNCATE {quoted} RESTART IDENTITY CASCADE")  # type: ignore[attr-defined]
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


# --- dep-review on PostgreSQL (the production backend for this deployment) ---

from dataclasses import replace as _replace

from steward.config import AgentConfig, Config, DependencyGroupConfig, DependencyReviewConfig, EgressProxyConfig, LabelConfig, ProviderConfig, RepoConfig, RetroConfig, SecurityConfig, ServerConfig, StorageConfig  # noqa: E402
from steward.models import ChangeRequest, ChangedFile, DiffResult, ProviderUser, RepoRef  # noqa: E402
from steward.providers.base import SCMProvider, ProviderUnsupported  # noqa: E402
from steward.providers.registry import build_repo_ref  # noqa: E402
from steward.publish import PublishOutcome, Publisher  # noqa: E402
from steward.sandbox import ProcessRunner  # noqa: E402
from steward.scan import scan_dependency_reviews  # noqa: E402
from steward.state import make_work_key  # noqa: E402


class _DepProvider(SCMProvider):
    type_name = "github"
    capabilities = frozenset({"server_enforced_review_head"})

    def __init__(self) -> None:
        super().__init__(name="p", url="https://github.com", token="scm-token-canary")
        self.calls: list[tuple] = []

    @classmethod
    def parse_repo_url(cls, url: str):
        return "github.com", "o/r"

    def check_auth(self):
        return ProviderUser(login="steward-bot")

    def list_open_change_requests(self, repo):
        return [ChangeRequest(7, "bump", "", "open", False, "dependabot/k8s", "main", "h7", is_fork=False, author="dependabot[bot]")]

    def get_change_request(self, repo, number):
        return ChangeRequest(7, "bump", "", "open", False, "dependabot/k8s", "main", "h7", is_fork=False, author="dependabot[bot]")

    def list_change_request_reviews(self, repo, number):
        return []

    def get_change_request_files(self, repo, number):
        return [ChangedFile(path="go.mod", additions=1, deletions=1)]

    def get_change_request_diff(self, repo, number, *, max_bytes=60000):
        return DiffResult("diff --git a/go.mod b/go.mod\n", truncated=False)

    def submit_change_request_review(self, repo, number, *, body, expected_head_sha, event="comment", comments=()):
        self.calls.append(("submit", number, body, expected_head_sha))

    def post_change_request_comment(self, repo, number, body):
        self.calls.append(("note", number, body))


def _dep_config(tmp_path) -> Config:
    provider = ProviderConfig(name="p", type="github", url="https://github.com", token="scm-token-canary")
    repo = RepoConfig(
        url="https://github.com/o/r", provider="p", language="go", mode="draft-pr", review=True,
        required_checks=("test",), allowed_authors=("alice",), security=SecurityConfig(ecosystem="go"),
        labels=LabelConfig(),
        dependency_review=DependencyReviewConfig(
            authors="upgrade-bots", bot_logins=("dependabot[bot]",), post_comment=False,
            groups=(DependencyGroupConfig(name="kubernetes-client", packages=("k8s.io/api", "k8s.io/apimachinery")),),
        ),
    )
    return Config(
        version=1, server=ServerConfig(state_dir=str(tmp_path)), storage=StorageConfig(sqlite_path=str(tmp_path / "unused.db")),
        providers=(provider,), agent=AgentConfig(image="img@sha256:" + "a" * 64),
        egress_proxy=EgressProxyConfig(socket_path=str(tmp_path / "e.sock"), model_upstream_url="https://api.openai.com", model_upstream_token="model-secret-canary"),
        retro=RetroConfig(), repos=(repo,),
    )


def test_postgres_dep_review_payload_roundtrip_and_finalization(pg_store, tmp_path):
    cfg = _dep_config(tmp_path)
    repo = cfg.repos[0]
    ref = build_repo_ref(cfg.providers[0], repo.url)
    provider = _DepProvider()
    items = scan_dependency_reviews(cfg, {repo.key: provider}, pg_store, {repo.key: ref}, repo).items
    assert len(items) == 1 and items[0].kind == "dep-review"
    item = items[0]
    assert item.work_key == make_work_key("dep-review", repo.key, 7, head_sha="h7")
    claimed = pg_store.claim(Ticket(
        work_key=item.work_key, provider="p", repo_key=repo.key, kind="dep-review", number=7, cr_number=7,
        source_branch="dependabot/k8s", target_branch="main", head_sha="h7", status="queued",
        max_retries=5, payload=dict(item.finding),
    ))
    assert claimed.outcome == "claimed"
    # The orchestrator persists nested deterministic facts before the worker runs.
    nested = {
        "classification": "dependency", "manifest_paths": ["go.mod"],
        "check_results": [{"group": "kubernetes-client", "check": "alignment", "status": "fail",
                           "detail": "split", "versions": {"k8s.io/api": ["v0.37.3", "v0.37.4"], "k8s.io/apimachinery": ["v0.37.3"]}}],
        "read_errors": [], "diff_truncated": False,
    }
    ticket = pg_store.get(item.work_key)
    ticket = pg_store.update(_replace(ticket, status="running", payload={**(ticket.payload or {}), **nested})) or ticket
    reread = pg_store.get(item.work_key)
    assert reread.payload["check_results"][0]["versions"]["k8s.io/api"] == ["v0.37.3", "v0.37.4"]
    assert reread.payload["manifest_paths"] == ["go.mod"]
    run_id = pg_store.add_run(ticket.work_key, kind="dep-review", detail="run")
    publisher = Publisher(config=cfg, provider=provider, repo=repo, ref=ref, store=pg_store, runner=ProcessRunner())
    result = publisher.finalize_dep_review(reread, verdict="incompatible", body="k8s.io/api split from the aligned set")
    assert result.outcome == PublishOutcome.done, result.reason
    final = pg_store.get(item.work_key)
    assert final.payload["verdict"] == "incompatible"
    assert final.payload["posted"] is False
    assert "steward:dep-review head=h7 verdict=incompatible" in final.payload["dep_review_body"]
    assert provider.calls == []  # post_comment: false -> no provider write
    # CAS on the notification flag: a stale expected status is refused (the
    # claim/reset guard relies on this), the current status is applied.
    current = pg_store.get(item.work_key)
    assert current.status == "running"
    refused = pg_store.update_cas(_replace(current, notification_pending=True), "done")
    assert refused is None
    assert pg_store.get(item.work_key).notification_pending is False
    applied = pg_store.update_cas(_replace(current, notification_pending=True), current.status)
    assert applied is not None and applied.notification_pending is True
    assert pg_store.get(item.work_key).notification_pending is True
    pg_store.update_cas(_replace(pg_store.get(item.work_key), notification_pending=False), "running")
    assert pg_store.get(item.work_key).notification_pending is False
    # Suppression semantics: a done verdict never blocks a later head of the
    # same CR; only needs_human / non-retryable failed suppress future automation.
    pg_store.update(_replace(pg_store.get(item.work_key), status="done"))
    assert pg_store.has_terminal_for_cr(repo.key, 7) is False
    pg_store.update(_replace(pg_store.get(item.work_key), status="needs_human"))
    assert pg_store.has_terminal_for_cr(repo.key, 7) is True
    pg_store.update(_replace(pg_store.get(item.work_key), status="done"))
    assert pg_store.current_reset_generation(repo.key, "cr", "7") == 0
    assert pg_store.has_work_key(item.work_key) is True
    assert [t.kind for t in pg_store.list_tickets(repo_key=repo.key, kind="dep-review", status="done")] == ["dep-review"]
    pg_store.finish_run(run_id, outcome="done", exit_code=0)
