"""Phase 1 and Phase 2 of the status report spec: overview and tracking writes."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from steward.config import (
    AgentConfig,
    Config,
    EgressProxyConfig,
    ProviderConfig,
    RepoConfig,
    RetroConfig,
    SecurityConfig,
    ServerConfig,
    StatusReportConfig,
    StorageConfig,
    repo_key_for,
)
from steward.models import Issue
from steward.orchestrator import StewardDaemon
from steward.providers.base import ProviderUser, SCMProvider
from steward.providers.registry import build_repo_ref
from steward.publish import Publisher
from steward.reconcile import run_due_retry_wait
from steward.scan import ScanResult
from steward.state import PublishOutcome
from steward.store import SqliteStore, Ticket, utcnow
from steward.validation import ValidationContext, validate_write

STATUS_URL = "https://github.com/drycc/steward-status"
TARGET_URL = "https://github.com/drycc/builder"
STATUS_KEY = repo_key_for("p", STATUS_URL)
TARGET_KEY = repo_key_for("p", TARGET_URL)


def utc(offset: float = 0.0) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=offset)
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


class StatusProvider(SCMProvider):
    type_name = "github"

    def __init__(self) -> None:
        super().__init__(name="p", url="https://github.com", token="scm-token")
        self.issues: dict[int, Issue] = {}
        self.issue_writes: list[tuple] = []

    @classmethod
    def parse_repo_url(cls, url: str) -> tuple[str, str]:
        return "github.com", "drycc/steward-status"

    def check_auth(self):
        return ProviderUser("steward-bot")

    def can_actor_write(self, repo, actor):
        return False

    def get_default_branch(self, repo):
        return "main"

    def list_open_change_requests(self, repo):
        return []

    def list_checks(self, repo, ref, **kwargs):
        from steward.models import CheckSet

        return CheckSet(checks=(), complete=True, required=(), approval_gated=(), non_blocking=())

    def list_open_issues(self, repo, *, label=None, state="open"):
        rows = [i for i in self.issues.values() if not i.is_pull_request]
        if state == "open":
            rows = [i for i in rows if i.state == "open"]
        return sorted(rows, key=lambda i: i.number)

    def get_issue(self, repo, number):
        if number not in self.issues:
            from steward.providers.base import ProviderError

            raise ProviderError("404 not found")
        return self.issues[number]

    def create_issue(self, repo, *, title, body):
        number = max(self.issues, default=0) + 1
        issue = Issue(number=number, title=title, body=body, state="open", labels=(), author="steward-bot")
        self.issues[number] = issue
        self.issue_writes.append(("create", number))
        return issue

    def update_issue_body(self, repo, number, body):
        self.issues[number] = replace(self.issues[number], body=body)
        self.issue_writes.append(("update", number))

    def close_issue(self, repo, number):
        self.issues[number] = replace(self.issues[number], state="closed")
        self.issue_writes.append(("close", number))


def make_config(tmp_path: Path, *, min_interval: int = 0) -> Config:
    provider = ProviderConfig(name="p", type="github", url="https://github.com", token="scm-token")
    return Config(
        version=1,
        server=ServerConfig(state_dir=str(tmp_path / "state")),
        storage=StorageConfig(sqlite_path=str(tmp_path / "state" / "state.db")),
        providers=(provider,),
        agent=AgentConfig(
            image="img@sha256:" + "a" * 64,
            sandbox="podman",
            container_uid=10001,
            container_gid=10001,
        ),
        egress_proxy=EgressProxyConfig(
            socket_path=str(tmp_path / "state" / "run" / "egress.sock"),
            model_upstream_url="https://api.openai.com",
            model_upstream_token="model-secret-token",
        ),
        retro=RetroConfig(enabled=False, target_repo="", interval_days=7),
        repos=(
            RepoConfig(url=STATUS_URL, provider="p", language="", mode="draft-pr", is_status_repo=True),
            RepoConfig(
                url=TARGET_URL,
                provider="p",
                language="python",
                mode="observe",
                status_report="drycc",
                security=SecurityConfig(ecosystem="pypi"),
            ),
        ),
        status_reports=(
            StatusReportConfig(
                alias="drycc",
                provider="p",
                repo=STATUS_URL,
                min_interval_seconds=min_interval,
            ),
        ),
    )


def setup(tmp_path: Path, *, min_interval: int = 0):
    config = make_config(tmp_path, min_interval=min_interval)
    store = SqliteStore(config.storage.sqlite_path)
    store.migrate()
    provider = StatusProvider()
    daemon = StewardDaemon(
        config,
        store=store,
        providers={"p": provider},
        publisher_factory=lambda **kwargs: Publisher(**kwargs, podman_bin="podman"),
    )
    return config, store, provider, daemon


def add_ticket(store: SqliteStore, *, status: str = "needs_human", kind: str = "issue", number: int = 7, retryable: bool = False) -> Ticket:
    ticket = Ticket(
        work_key=f"{kind}:{TARGET_KEY}:{number}",
        provider="p",
        repo_key=TARGET_KEY,
        kind=kind,
        number=number,
        status=status,
        retryable=retryable,
        payload={"repo_url": TARGET_URL},
    )
    return store.insert_ticket(ticket)


def _overview(provider: StatusProvider) -> list[Issue]:
    return [i for i in provider.issues.values() if "steward:status-report alias=drycc" in (i.body or "")]


def _tracking(provider: StatusProvider) -> list[Issue]:
    return [i for i in provider.issues.values() if "steward:status-track" in (i.body or "")]


# ---------------------------------------------------------------- overview


def test_overview_issue_created_then_updated_in_place(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        ref = build_repo_ref(config.providers[0], config.repos[0].url)
        publisher = daemon._publisher(config.repos[0], provider, ref)
        first = store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="a" * 64, snapshot="first body"
        )
        assert first is not None
        result = publisher.finalize_status_report(first)
        assert str(getattr(result.outcome, "value", result.outcome)) == "done"
        overviews = _overview(provider)
        assert len(overviews) == 1
        created = overviews[0]
        assert created.title == "Steward status"
        assert "first body" in (created.body or "")
        assert "seq=1" in (created.body or "")
        state = store.get_status_report_state("drycc")
        assert state["overview_issue_number"] == created.number
        assert state["last_written_fingerprint"] == "a" * 64
        assert store.get(first.work_key).status == "done"

        second = store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="b" * 64, snapshot="second body"
        )
        assert second is not None
        result = publisher.finalize_status_report(second)
        assert str(getattr(result.outcome, "value", result.outcome)) == "done"
        overviews = _overview(provider)
        assert len(overviews) == 1
        assert overviews[0].number == created.number
        assert "second body" in (overviews[0].body or "")
        assert "seq=2" in (overviews[0].body or "")
        assert provider.issue_writes == [("create", created.number), ("update", created.number)]
    finally:
        store.close()


def test_status_pass_writes_only_when_fingerprint_changes(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        add_ticket(store, status="needs_human")
        summary = ScanResult()
        from steward.state import RunSummary

        daemon._run_status_reports(summary, RunSummary(), now=1_000.0)
        assert len(_overview(provider)) == 1
        writes = list(provider.issue_writes)
        # Same state, later time: no new overview write.
        daemon._run_status_reports(summary, RunSummary(), now=2_000.0)
        assert [w for w in provider.issue_writes if w[0] in {"create", "update"}] == [
            w for w in writes if w[0] in {"create", "update"}
        ]
        assert len(_overview(provider)) == 1
    finally:
        store.close()


def test_overview_interval_blocks_until_elapsed(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path, min_interval=300)
    try:
        add_ticket(store, status="needs_human")
        from steward.state import RunSummary

        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_000.0)
        assert len(_overview(provider)) == 1
        # A new needs-human ticket changes the fingerprint, but the interval blocks.
        add_ticket(store, status="needs_human", number=8)
        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_100.0)
        overviews = _overview(provider)
        assert len(overviews) == 1
        assert "seq=2" not in (overviews[0].body or "")
        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_400.0)
        overviews = _overview(provider)
        assert "seq=2" in (overviews[0].body or "")
    finally:
        store.close()


# ---------------------------------------------------------------- tracking


def test_tracking_issue_opens_then_closes_when_resolved(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        ticket = add_ticket(store, status="needs_human")
        from steward.state import RunSummary

        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_000.0)
        tracks = _tracking(provider)
        assert len(tracks) == 1
        assert "[needs human]" in tracks[0].title
        assert "drycc/builder/issues/7" in (tracks[0].body or "")
        assert "steward:status-track ticket=" in (tracks[0].body or "")
        row = store.get_status_track_state(ticket.work_key, "drycc")
        assert row["state"] == "open"
        assert row["issue_number"] == tracks[0].number

        # Resolving the ticket schedules a close; the next pass closes the issue.
        store.update_cas(replace(store.get(ticket.work_key), status="done"), "needs_human")
        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_100.0)
        assert provider.issues[tracks[0].number].state == "closed"
        row = store.get_status_track_state(ticket.work_key, "drycc")
        assert row["state"] == "closed"
        status_tickets = store.list_tickets(kind="status-track")
        assert [t.status for t in status_tickets] == ["done", "done"]
        assert store.list_tickets(kind="status-report")[0].status == "done"
    finally:
        store.close()


def test_tracking_issue_closed_by_human_is_not_reopened(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path, min_interval=0)
    try:
        ticket = add_ticket(store, status="needs_human")
        from steward.state import RunSummary

        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_000.0)
        tracks = _tracking(provider)
        assert len(tracks) == 1
        number = tracks[0].number
        provider.issues[number] = replace(provider.issues[number], state="closed")
        # Throttle avoids rechecking within the same stamp; go past min interval.
        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_100.0)
        row = store.get_status_track_state(ticket.work_key, "drycc")
        assert row["state"] == "closed_by_human"
        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_200.0)
        assert len(_tracking(provider)) == 1
        assert store.get_status_track_state(ticket.work_key, "drycc")["state"] == "closed_by_human"
    finally:
        store.close()


def test_retryable_failed_ticket_does_not_open_tracking(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        add_ticket(store, status="failed", retryable=True)
        from steward.state import RunSummary

        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_000.0)
        assert _tracking(provider) == []
    finally:
        store.close()


# ---------------------------------------------------------------- claims, currency, retarget


def test_claim_status_report_sequences_and_blocks_on_needs_human(tmp_path: Path):
    import steward.store as _store  # ensure module import side effects

    config, store, provider, daemon = setup(tmp_path)
    try:
        first = store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="a" * 64, snapshot="x"
        )
        assert first is not None and first.payload["seq"] == 1
        # Active ticket blocks the next claim.
        blocked = store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="b" * 64, snapshot="y"
        )
        assert blocked is None
        # needs_human terminal blocks too (still current), and reset_generation clears it.
        store.update_cas(replace(store.get(first.work_key), status="needs_human"), "running")
        assert (
            store.claim_status_report(
                alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="b" * 64, snapshot="y"
            )
            is None
        )
        store.next_reset_generation(STATUS_KEY, "status-report", first.work_key)
        second = store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="b" * 64, snapshot="y"
        )
        assert second is not None and second.payload["seq"] == 2
        # done tickets never block.
        store.update_cas(replace(store.get(second.work_key), status="done"), "running")
        third = store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="c" * 64, snapshot="z"
        )
        assert third is not None and third.payload["seq"] == 3
    finally:
        store.close()


def test_retarget_supersedes_old_tickets_and_resets_state(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        t = store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="a" * 64, snapshot="x"
        )
        store.complete_status_report(
            t.work_key, alias="drycc", overview_issue_number=5, fingerprint="a" * 64, written_at=utcnow()
        )
        new_key = repo_key_for("p", "https://github.com/drycc/other-status")
        old = store.retarget_status_alias("drycc", new_key)
        assert old == STATUS_KEY
        assert store.retarget_status_alias("drycc", new_key) is None
        state = store.get_status_report_state("drycc")
        assert state["status_repo_key"] == new_key
        assert state["overview_issue_number"] is None
        assert state["last_written_fingerprint"] is None
        assert state["write_sequence"] == 1
        ticket = store.get(t.work_key)
        assert ticket is not None and ticket.status == "done"
        active = store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="a" * 64, snapshot="x"
        )
        blocked = store.claim_status_report(
            alias="drycc", status_repo_key=new_key, provider="p", fingerprint="a" * 64, snapshot="x"
        )
        # new_key ticket is not blocked by the old repo's active ticket
        assert blocked is not None and blocked.payload["seq"] == 3
        # retarget back supersedes the active ticket on the intermediate repo
        store.retarget_status_alias("drycc", STATUS_KEY)
        assert store.get(blocked.work_key).status == "superseded"
        assert store.get(active.work_key).status == "running"
    finally:
        store.close()


def test_retarget_supersedes_active_ticket_on_old_repo(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        active = store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="a" * 64, snapshot="x"
        )
        new_key = repo_key_for("p", "https://github.com/drycc/other-status")
        store.retarget_status_alias("drycc", new_key)
        assert store.get(active.work_key).status == "superseded"
    finally:
        store.close()


def test_status_tickets_are_excluded_from_retry_and_notification_paths(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        ticket = Ticket(
            work_key=f"status-track:{STATUS_KEY}:drycc:token:open:s1",
            provider="p",
            repo_key=STATUS_KEY,
            kind="status-track",
            status="retry_wait",
            next_retry_at=utc(-10),
            notification_pending=True,
            payload={"alias": "drycc"},
        )
        store.insert_ticket(ticket)
        result = run_due_retry_wait(
            config,
            {"p": provider},
            store,
            build_repo_refs(config),
            publisher=daemon._publisher_for_ticket_factory(),
        )
        assert result.items == []
        errors = daemon._retry_pending_notifications()
        assert errors == []
        assert store.get(ticket.work_key).notification_pending is False
    finally:
        store.close()


def build_repo_refs(config: Config):
    from steward.scan import build_repo_refs as _build

    return _build(config)


# ---------------------------------------------------------------- validation


def test_validation_rejects_non_status_repo_and_stale_sequence(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        ticket = store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="a" * 64, snapshot="x"
        )
        status_repo = config.repos[0]
        target_repo = config.repos[1]
        ref = build_repo_ref(config.providers[0], status_repo.url)
        ok = validate_write(
            ValidationContext(
                operation="status-report",
                provider=provider,
                repo=status_repo,
                ref=ref,
                store=store,
                ticket=ticket,
                config=config,
                outbound_texts={"body": "body"},
            )
        )
        assert ok.ok, ok.reasons
        wrong_repo = validate_write(
            ValidationContext(
                operation="status-report",
                provider=provider,
                repo=target_repo,
                ref=ref,
                store=store,
                ticket=ticket,
                config=config,
                outbound_texts={"body": "body"},
            )
        )
        assert not wrong_repo.ok
        assert any("not a status repository" in r for r in wrong_repo.reasons)
        # Bump the sequence so the ticket goes stale.
        store.complete_status_report(
            ticket.work_key, alias="drycc", overview_issue_number=1, fingerprint="a" * 64, written_at=utcnow()
        )
        store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="b" * 64, snapshot="x"
        )
        stale = validate_write(
            ValidationContext(
                operation="status-report",
                provider=provider,
                repo=status_repo,
                ref=ref,
                store=store,
                ticket=ticket,
                config=config,
                outbound_texts={"body": "body"},
            )
        )
        assert not stale.ok
        assert any("stale status report sequence" in r for r in stale.reasons)
    finally:
        store.close()


def test_validation_track_open_requires_needy_current_ticket(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        ticket = add_ticket(store, status="needs_human")
        store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="a" * 64, snapshot="x"
        )
        track = store.claim_status_track(
            ticket_work_key=ticket.work_key,
            alias="drycc",
            status_repo_key=STATUS_KEY,
            provider="p",
            token="tok",
            operation="open",
            title="t",
            body="b",
        )
        status_repo = config.repos[0]
        ref = build_repo_ref(config.providers[0], status_repo.url)

        def ctx(track_ticket):
            return ValidationContext(
                operation="status-track",
                provider=provider,
                repo=status_repo,
                ref=ref,
                store=store,
                ticket=track_ticket,
                config=config,
                outbound_texts={"title": "t", "body": "b"},
            )

        assert validate_write(ctx(track)).ok
        # Underlying ticket no longer needy -> open rejected.
        store.update_cas(replace(store.get(ticket.work_key), status="done"), "needs_human")
        stale_ctx = ctx(track)
        assert not validate_write(stale_ctx).ok
    finally:
        store.close()


def test_run_once_executes_status_pass_for_configured_alias(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        add_ticket(store, status="needs_human")
        summary = daemon.run_once(now=1_000.0)
        assert summary.errors == []
        assert len(_overview(provider)) == 1
        assert len(_tracking(provider)) == 1
    finally:
        store.close()


def _recovery_ticket(
    store: SqliteStore,
    *,
    alias: str = "drycc",
    seq: int,
    fingerprint: str,
    snapshot: str = "rec body",
) -> Ticket:
    ticket = Ticket(
        work_key=f"status-report:{STATUS_KEY}:{alias}:s{seq}",
        provider="p",
        repo_key=STATUS_KEY,
        kind="status-report",
        status="running",
        owner="status-pass",
        payload={
            "alias": alias,
            "status_repo_key": STATUS_KEY,
            "seq": seq,
            "fingerprint": fingerprint,
            "snapshot": snapshot,
            "claimed_at": 1_000.0,
            "recovery": True,
        },
    )
    try:
        return store.insert_ticket(ticket)
    except Exception:
        return replace(store.get(ticket.work_key), payload=ticket.payload)


def test_overview_recovery_marker_cases(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        ref = build_repo_ref(config.providers[0], config.repos[1].url)  # dummy
        status_ref = build_repo_ref(config.providers[0], config.repos[0].url)
        publisher = daemon._publisher(config.repos[0], provider, status_ref)
        first = store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="a" * 64, snapshot="one", now=1_000.0
        )
        assert publisher.finalize_status_report(first).outcome in {PublishOutcome.done, "done"}
        # Same seq and digest: already written, no update.
        same = _recovery_ticket(store, seq=1, fingerprint="a" * 64)
        writes_before = list(provider.issue_writes)
        result = publisher.finalize_status_report(same)
        assert str(getattr(result.outcome, "value", result.outcome)) == "done"
        assert provider.issue_writes == writes_before
        # Lower remote seq: republish snapshot with the ticket's sequence.
        store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="c" * 64, snapshot="ignored", now=1_010.0
        )
        lower = _recovery_ticket(store, seq=2, fingerprint="c" * 64, snapshot="two")
        result = publisher.finalize_status_report(lower)
        assert str(getattr(result.outcome, "value", result.outcome)) == "done"
        assert "seq=2" in (provider.issues[1].body or "")
        # Higher remote seq: needs_human.
        store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="d" * 64, snapshot="x", now=1_020.0
        )
        ahead = _recovery_ticket(store, seq=3, fingerprint="d" * 64, snapshot="three")
        provider.issues[1] = replace(provider.issues[1], body="old\n<!-- steward:status-report alias=drycc seq=9 fp=ffffffffffffffff -->")
        result = publisher.finalize_status_report(ahead)
        assert str(getattr(result.outcome, "value", result.outcome)) == "needs_human"
        # Digest mismatch at the same sequence: needs_human.
        provider.issues[1] = replace(provider.issues[1], body="old\n<!-- steward:status-report alias=drycc seq=3 fp=1111111111111111 -->")
        result = publisher.finalize_status_report(ahead)
        assert str(getattr(result.outcome, "value", result.outcome)) == "needs_human"
    finally:
        store.close()


def test_overview_issue_closed_or_foreign_ends_needs_human(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        status_ref = build_repo_ref(config.providers[0], config.repos[0].url)
        publisher = daemon._publisher(config.repos[0], provider, status_ref)
        first = store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="a" * 64, snapshot="one", now=1_000.0
        )
        publisher.finalize_status_report(first)
        provider.issues[1] = replace(provider.issues[1], state="closed")
        second = store.claim_status_report(
            alias="drycc", status_repo_key=STATUS_KEY, provider="p", fingerprint="b" * 64, snapshot="two", now=1_010.0
        )
        result = publisher.finalize_status_report(second)
        assert str(getattr(result.outcome, "value", result.outcome)) == "needs_human"
        assert "seq=2" not in (provider.issues[1].body or "")
    finally:
        store.close()


def test_tracking_only_ci_wait_is_not_tracked(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        ticket = Ticket(
            work_key=f"ci-wait:{TARGET_KEY}:1:abc:r0",
            provider="p",
            repo_key=TARGET_KEY,
            kind="issue",
            number=7,
            cr_number=1,
            status="needs_human",
            tracking_only=True,
            payload={},
        )
        store.insert_ticket(ticket)
        from steward.state import RunSummary

        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_000.0)
        assert _tracking(provider) == []
        assert len(_overview(provider)) == 1
    finally:
        store.close()


def test_tracking_close_reason_reference_removed(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        ticket = add_ticket(store, status="needs_human")
        from steward.state import RunSummary

        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_000.0)
        tracks = _tracking(provider)
        assert len(tracks) == 1
        # Simulate the ticket's repository no longer referencing the alias: point
        # the underlying ticket at a repository key absent from config.
        stored = store.get(ticket.work_key)
        store.update_cas(replace(stored, repo_key="p:github.com/gone/repo"), "needs_human")
        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_010.0)
        row = store.get_status_track_state(ticket.work_key, "drycc")
        assert row["state"] == "closed"
        assert row["close_reason"] == "reference removed"
    finally:
        store.close()


def test_human_close_check_requires_ownership_and_marker(tmp_path: Path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        ticket = add_ticket(store, status="needs_human")
        from steward.state import RunSummary

        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_000.0)
        number = _tracking(provider)[0].number
        # Closed by a foreign author: not a human decision on Steward's issue.
        provider.issues[number] = replace(provider.issues[number], state="closed", author="eve")
        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_010.0)
        assert store.get_status_track_state(ticket.work_key, "drycc")["state"] == "open"
        # Bot-authored, marker stripped: still not our issue marker -> ignored.
        provider.issues[number] = replace(provider.issues[number], author="steward-bot", body="no marker")
        store.set_human_close_check_at("drycc", "1970-01-01T00:00:00.000000Z")
        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_020.0)
        assert store.get_status_track_state(ticket.work_key, "drycc")["state"] == "open"
        # Deleted issue (404) marks closed with reason deleted.
        provider.issues.pop(number)
        store.set_human_close_check_at("drycc", "1970-01-01T00:00:00.000000Z")
        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_030.0)
        row = store.get_status_track_state(ticket.work_key, "drycc")
        assert row["state"] == "closed"
        assert row["close_reason"] == "deleted"
    finally:
        store.close()


def test_doctor_lists_status_alias_overview_state(tmp_path: Path):
    from steward.cli import doctor_report

    config, store, provider, daemon = setup(tmp_path)
    try:
        add_ticket(store, status="needs_human")
        from steward.state import RunSummary

        daemon._run_status_reports(ScanResult(), RunSummary(), now=1_000.0)
        messages = doctor_report(
            config, providers={"p": provider}, store=store, runner=type("R", (), {"run": lambda *a, **k: None})()
        )[1]
        assert any("status report drycc: overview issue #1" in m for m in messages)
    finally:
        store.close()
