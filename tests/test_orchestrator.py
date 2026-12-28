from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

import pytest

from steward.cli import build_parser, doctor_report
from steward.config import (
    AgentConfig,
    Config,
    DependencyGroupConfig,
    DependencyReviewConfig,
    EgressProxyConfig,
    LabelConfig,
    ProviderConfig,
    RepoConfig,
    RetroConfig,
    SecurityConfig,
    ServerConfig,
    StorageConfig,
)
from steward.models import (
    ChangeRequest,
    ChangedFile,
    Check,
    DiffResult,
    CheckSet,
    Comment,
    EditProvenance,
    Issue,
    LabelEvent,
    ProviderUser,
    RepoRef,
    aggregate_checks,
)
from steward.orchestrator import StewardDaemon, WriterLockError, acquire_lock
from steward.pi_rpc import WorkerResult
from steward.providers.base import ProviderError, SCMProvider
from steward.providers.registry import build_repo_ref
from steward.publish import PublishResult
from steward.sandbox import CommandResult, PatchSet, parse_patch_text
from steward.state import PublishOutcome
from steward.store import SqliteStore, Ticket


def utc(offset: float = 0.0) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=offset)
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


def make_config(tmp_path: Path, *, mode: str = "draft-pr", repos: int = 1, sandbox: str = "podman", retro: bool = False) -> Config:
    provider = ProviderConfig(name="p", type="github", url="https://github.com", token="scm-token")
    repo_list = []
    for index in range(repos):
        name = "r" if index == 0 else f"r{index}"
        repo_list.append(
            RepoConfig(
                url=f"https://github.com/o/{name}",
                provider="p",
                language="python",
                mode=mode,
                required_checks=("test",) if mode == "draft-pr" else (),
                allowed_authors=("alice",),
                review=False,
                security=SecurityConfig(ecosystem="pypi"),
                labels=LabelConfig(),
                ready_grace_seconds=60,
                max_prompt_bytes=16000,
            )
        )
    return Config(
        version=1,
        server=ServerConfig(state_dir=str(tmp_path / "state")),
        storage=StorageConfig(sqlite_path=str(tmp_path / "state" / "state.db")),
        providers=(provider,),
        agent=AgentConfig(
            image="img@sha256:" + "a" * 64,
            sandbox=sandbox,
            container_uid=10001,
            container_gid=10001,
        ),
        egress_proxy=EgressProxyConfig(
            socket_path=str(tmp_path / "state" / "run" / "egress.sock"),
            model_upstream_url="https://api.openai.com",
            model_upstream_token="model-secret-token",
        ),
        retro=RetroConfig(
            enabled=retro,
            target_repo=repo_list[0].key if repo_list else "",
            interval_days=7,
        ),
        repos=tuple(repo_list),
    )


class FakeProvider(SCMProvider):
    type_name = "github"
    capabilities = frozenset({"server_enforced_review_head"})

    def __init__(self) -> None:
        super().__init__(name="p", url="https://github.com", token="scm-token")
        self.bot_login = "steward-bot"
        self.writers = {"alice"}
        self.issues: list[Issue] = []
        self.crs: dict[int, ChangeRequest] = {}
        self.label_events: dict[tuple[int, str], LabelEvent] = {}
        self.checks: dict[int, CheckSet] = {}
        self.comments: dict[int, list[Comment]] = {}
        self.reviews: dict[int, list[dict]] = {}
        self.cr_files: dict[int, list[str]] = {}
        self.cr_diff: dict[int, str] = {}
        self.files_at_ref: dict[tuple[str, str], bytes] = {}
        self.file_reads: list[tuple[str, str]] = []
        self.branch_heads: dict[str, str | None] = {}
        self.created_crs: list[ChangeRequest] = []
        self.fail_issue_read = False
        self.reconcile_read_failure = False
        self.logs: dict[str, str | None] = {}

    @classmethod
    def parse_repo_url(cls, url: str) -> tuple[str, str]:
        return "github.com", "o/r"

    def check_auth(self):
        return ProviderUser(self.bot_login)

    def can_actor_write(self, repo, actor):
        return bool(actor) and actor in self.writers and actor != self.bot_login

    def get_default_branch(self, repo):
        return "main"

    def list_open_issues(self, repo, *, label=None):
        return list(self.issues)

    def get_issue(self, repo, number):
        if self.fail_issue_read:
            raise ProviderError("issue read failed")
        for issue in self.issues:
            if issue.number == number:
                return issue
        raise ProviderError("missing issue")

    def get_issue_label_event(self, repo, number, label):
        return getattr(self, "label_events", {}).get((number, label))

    def get_issue_edit_provenance(self, repo, number, *, since):
        return EditProvenance(supported=True)

    def list_issue_comments(self, repo, number):
        return self.comments.get(number, [])

    def list_open_change_requests(self, repo):
        return [cr for cr in self.crs.values() if cr.state == "open"]

    def get_change_request(self, repo, number):
        if self.reconcile_read_failure and getattr(self, "reconcile_fail_number", None) in {None, number}:
            raise ProviderError("transient")
        return self.crs[number]

    def find_change_request_by_branch(self, repo, source_branch, *, state="all"):
        for cr in self.crs.values():
            if cr.source_branch == source_branch:
                return cr
        return None

    def get_branch_head(self, repo, branch):
        return self.branch_heads.get(branch)

    def list_checks(self, repo, ref, *, change_request_number=None, required_checks=(), approval_gated_checks=(), non_blocking_checks=()):
        return self.checks.get(change_request_number or 0, aggregate_checks([Check("test", "failure", "fail")], complete=True, required_checks=("test",)))

    def get_check_log(self, repo, check, *, max_lines=300):
        return self.logs.get(check.name)

    def list_change_request_comments(self, repo, number):
        return self.comments.get(number, [])

    def list_change_request_reviews(self, repo, number):
        return self.reviews.get(number, [])

    def get_change_request_files(self, repo, number):
        return [ChangedFile(path=p, additions=1, deletions=1) for p in self.cr_files.get(number, [])]

    def get_change_request_diff(self, repo, number, *, max_bytes=60000):
        return DiffResult(self.cr_diff.get(number, ""), truncated=False)

    def get_file_at_ref(self, repo, path, ref, *, max_bytes=1048576):
        self.file_reads.append((path, ref))
        data = self.files_at_ref.get((path, ref))
        if data is None or len(data) > max_bytes:
            return None
        return data

    def create_change_request(self, repo, *, source_branch, target_branch, title, body, draft=True):
        cr = ChangeRequest(len(self.created_crs) + 1, title, body, "open", draft, source_branch, target_branch, "newhead", is_fork=False)
        self.created_crs.append(cr)
        self.crs[cr.number] = cr
        return cr


class FakeWorkspaces:
    def __init__(self, patch: PatchSet | None = None) -> None:
        self.patch = patch or parse_patch_text(
            "diff --git a/fixed.py b/fixed.py\nnew file mode 100644\n--- /dev/null\n+++ b/fixed.py\n@@ -0,0 +1 @@\n+ok\n"
        )
        self.last_base_sha = "base"
        self.prepared = []
        self.cleaned = []

    def prepare_empty_workspace(self, work_key):
        path = Path("/tmp") / "fake-empty" / work_key.replace(":", "_")
        path.mkdir(parents=True, exist_ok=True)
        (path / "home").mkdir(exist_ok=True)
        return path

    def prepare_workspace(self, ticket, repo=None, branch=None, base_branch=None, checkout_ref=""):
        path = Path("/tmp") / "fake-ws" / ticket.work_key.replace(":", "_")
        for name in ("repo", "cache", "tmp", "home"):
            (path / name).mkdir(parents=True, exist_ok=True)
        self.prepared.append((ticket.work_key, branch, base_branch, checkout_ref))
        return path

    def extract_patch(self, workspace, base_sha, **kwargs):
        return self.patch

    def cleanup_workspace(self, workspace):
        self.cleaned.append(workspace)


class FakeWorker:
    def __init__(self, *, exit_code=0, budget_exceeded=False, text="worker result") -> None:
        self.calls = []
        self.exit_code = exit_code
        self.budget_exceeded = budget_exceeded
        self.text = text

    def run(self, workspace, prompt, artifact_dir, *, read_only=False, env=None, **kwargs):
        self.calls.append({"workspace": workspace, "prompt": prompt, "read_only": read_only, "env": dict(env or {})})
        artifact_dir = Path(artifact_dir)
        artifact_dir.mkdir(parents=True, exist_ok=True)
        stdout = artifact_dir / "stdout.log"
        stdout.write_text(self.text)
        return WorkerResult(
            exit_code=self.exit_code,
            timed_out=False,
            duration_seconds=0.0,
            stdout_path=stdout,
            stderr_path=artifact_dir / "stderr.log",
            budget_exceeded=self.budget_exceeded,
        )


class FakePublisher:
    def __init__(self, *, outcome: PublishOutcome = PublishOutcome.published, number=1, branch="steward/issue-7-1", head_sha="newhead") -> None:
        self.outcome = outcome
        self.number = number
        self.branch = branch
        self.head_sha = head_sha
        self.calls = []
        self.store = None

    def mark_in_progress(self, ticket):
        self.calls.append(("mark_in_progress", ticket.work_key))
        if self.store is not None:
            assert self.store.get(ticket.work_key) is not None
        return PublishResult(PublishOutcome.done, "in-progress")

    def finalize_primary(self, ticket, **kwargs):
        self.calls.append(("finalize_primary", ticket.work_key, kwargs))
        result_outcome = self.outcome
        return PublishResult(result_outcome, "", branch=ticket.source_branch or self.branch, number=self.number, head_sha=self.head_sha)

    def finalize_ci_fix(self, ticket, **kwargs):
        self.calls.append(("finalize_ci_fix", ticket.work_key, kwargs))
        return PublishResult(self.outcome, "", branch=ticket.source_branch, number=ticket.cr_number, head_sha=self.head_sha)

    def finalize_ready(self, ticket, **kwargs):
        self.calls.append(("finalize_ready", ticket.work_key))
        return PublishResult(self.outcome if self.outcome != PublishOutcome.published else PublishOutcome.done, "", number=ticket.cr_number)

    def finalize_issue_reply(self, ticket, **kwargs):
        self.calls.append(("finalize_issue_reply", ticket.work_key, kwargs))
        return PublishResult(PublishOutcome.done, "")

    def finalize_dep_review(self, ticket, **kwargs):
        self.calls.append(("finalize_dep_review", ticket.work_key, kwargs))
        return PublishResult(self.outcome if self.outcome != PublishOutcome.published else PublishOutcome.done, "", number=ticket.cr_number, head_sha=ticket.head_sha)

    def finalize_review(self, ticket, **kwargs):
        self.calls.append(("finalize_review", ticket.work_key, kwargs))
        return PublishResult(PublishOutcome.done, "")

    def finalize_exhausted(self, ticket, **kwargs):
        self.calls.append(("finalize_exhausted", ticket.work_key))
        return PublishResult(PublishOutcome.needs_human, "exhausted")

    def mark_needs_human(self, ticket, *, reason=""):
        self.calls.append(("mark_needs_human", ticket.work_key, reason))
        return PublishResult(PublishOutcome.needs_human, reason)

    def cleanup_terminal(self, ticket, *, reason=""):
        self.calls.append(("cleanup_terminal", ticket.work_key, reason))
        return PublishResult(PublishOutcome.done, reason)


class FakeProxy:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False
        self.issued = []
        self.revoked = []
        self.budgets = []

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def issue_token(self, *, routes, ttl_seconds=None, max_requests_per_task=None, max_total_tokens_per_task=None, max_response_bytes_per_task=None):
        token = f"scoped-{len(self.issued)+1}"
        self.issued.append(token)
        self.budgets.append((routes, ttl_seconds))
        return token

    def revoke_token(self, token):
        self.revoked.append(token)


def setup_store(config: Config) -> SqliteStore:
    store = SqliteStore(config.storage.sqlite_path)
    store.migrate()
    return store


def ready_issue_provider() -> FakeProvider:
    provider = FakeProvider()
    issue = Issue(
        number=7, title="Fix bug", body="Body", state="open",
        labels=("steward:ready",), author="alice", updated_at=utc(0),
    )
    provider.issues = [issue]
    provider.label_events[(7, "steward:ready")] = LabelEvent("evt1", "steward:ready", "alice", "2026-01-02T00:00:00Z")
    provider.crs[1] = ChangeRequest(1, "Draft", "", "open", True, "steward/issue-7-1", "main", "head1", is_fork=False)
    provider.branch_heads["steward/issue-7-1"] = None
    return provider


def test_observe_returns_planned_items_without_writes(tmp_path: Path):
    config = make_config(tmp_path, mode="observe", sandbox="process")
    store = setup_store(config)
    provider = ready_issue_provider()
    workspace = FakeWorkspaces()
    worker = FakeWorker()
    publisher = FakePublisher()
    daemon = StewardDaemon(
        config,
        store=store,
        providers={"p": provider},
        publisher_factory=lambda **kwargs: publisher,
        workspace_factory=lambda **kwargs: workspace,
        worker_factory=lambda **kwargs: worker,
    )
    try:
        summary = daemon.run_once()
        assert summary.observe == 1
        assert summary.claimed == 0
        assert store.list_tickets() == []
        assert worker.calls == []
        assert provider.created_crs == []
        assert publisher.calls == []
    finally:
        store.close()


def test_draft_pr_issue_claims_mark_in_progress_worker_and_publish(tmp_path: Path):
    config = make_config(tmp_path, mode="draft-pr", sandbox="podman")
    store = setup_store(config)
    provider = ready_issue_provider()
    workspace = FakeWorkspaces()
    worker = FakeWorker(text="implemented")
    publisher = FakePublisher(outcome=PublishOutcome.published)
    publisher.store = store
    proxy = FakeProxy()
    original_finalize = publisher.finalize_primary

    def finalize_after_revoke(ticket, **kwargs):
        # Scoped model token must already be revoked before publication.
        assert proxy.revoked == proxy.issued
        return original_finalize(ticket, **kwargs)

    publisher.finalize_primary = finalize_after_revoke  # type: ignore[method-assign]
    daemon = StewardDaemon(
        config,
        store=store,
        providers={"p": provider},
        publisher_factory=lambda **kwargs: publisher,
        workspace_factory=lambda **kwargs: workspace,
        worker_factory=lambda **kwargs: worker,
        proxy=proxy,
    )
    try:
        summary = daemon.run_once()
        assert summary.claimed == 1
        assert summary.completed == 1
        call_names = [c[0] for c in publisher.calls]
        assert call_names[0] == "mark_in_progress"
        assert "finalize_primary" in call_names
        assert worker.calls
        assert "STEWARD_MODEL_PROXY_TOKEN" in worker.calls[0]["env"]
        assert worker.calls[0]["env"]["STEWARD_MODEL_PROXY_TOKEN"].startswith("scoped-")
        assert proxy.issued and proxy.revoked
        tickets = store.list_tickets(kind="issue")
        assert len(tickets) == 1
        assert tickets[0].status == "waiting_ci"
        assert tickets[0].source_branch.startswith("steward/issue-7-")
        finalize_calls = [c for c in publisher.calls if c[0] == "finalize_primary"]
        assert finalize_calls
        assert finalize_calls[0][2].get("source_branch") == tickets[0].source_branch
        # provider direct write APIs for labels were not used
        assert all(not isinstance(c, tuple) for c in provider.label_events.values())
        # second run does not duplicate the work key
        summary2 = daemon.run_once()
        assert len(store.list_tickets(kind="issue")) == 1
    finally:
        daemon.close()


def test_ci_fix_missing_log_marks_needs_human_without_worker(tmp_path: Path):
    config = make_config(tmp_path, mode="draft-pr", sandbox="process")
    store = setup_store(config)
    provider = FakeProvider()
    issue = Issue(7, "Fix", "Body", "open", ("steward:ready",), "alice", updated_at=utc(0))
    provider.crs[1] = ChangeRequest(1, "Draft", "", "open", True, "steward/issue-7-1", "main", "base", is_fork=False)
    provider.checks[1] = aggregate_checks([Check("test", "failure", "fail")], complete=True, required_checks=("test",))
    provider.logs["test"] = None
    store.claim(Ticket(
        work_key="issue:parent", provider="p", repo_key=config.repos[0].key, kind="issue", number=7,
        cr_number=1, source_branch="steward/issue-7-1", target_branch="main", head_sha="base",
        published_head_sha="base", published_at=utc(-100), status="waiting_ci",
    ))
    worker = FakeWorker()
    publisher = FakePublisher()
    daemon = StewardDaemon(
        config,
        store=store,
        providers={"p": provider},
        publisher_factory=lambda **kwargs: publisher,
        workspace_factory=lambda **kwargs: FakeWorkspaces(),
        worker_factory=lambda **kwargs: worker,
    )
    try:
        summary = daemon.run_once()
        assert worker.calls == []
        assert summary.needs_human >= 1
        ci_tickets = store.list_tickets(kind="ci-fix")
        assert ci_tickets and ci_tickets[0].status == "needs_human"
    finally:
        daemon.close()


def test_provider_error_isolated_between_repos(tmp_path: Path):
    config = make_config(tmp_path, mode="draft-pr", sandbox="process", repos=2)
    store = setup_store(config)
    bad = FakeProvider()
    bad.fail_issue_read = True
    good = ready_issue_provider()
    workspace = FakeWorkspaces()
    worker = FakeWorker()
    publisher = FakePublisher()
    daemon = StewardDaemon(
        config,
        store=store,
        providers={
            config.repos[0].key: bad,
            config.repos[1].key: good,
        },
        publisher_factory=lambda **kwargs: publisher,
        workspace_factory=lambda **kwargs: workspace,
        worker_factory=lambda **kwargs: worker,
    )
    try:
        # bad repo has a ready issue but get_issue_label_event works; force failure on list_open_issues
        bad.list_open_issues = lambda repo, label=None: (_ for _ in ()).throw(ProviderError("bad repo failed"))  # type: ignore[assignment]
        summary = daemon.run_once(kinds={"issue"})
        assert any("bad repo failed" in error for error in summary.errors)
        # good repo still processed (its issue uses repo key r1 but provider issues ready)
        assert len(store.list_tickets(kind="issue")) == 1
    finally:
        daemon.close()


def test_lock_prevents_overlap_and_scan_is_read_only(tmp_path: Path):
    config = make_config(tmp_path, mode="draft-pr", sandbox="process")
    store = setup_store(config)
    lock = acquire_lock(config.server.state_dir)
    daemon = StewardDaemon(
        config,
        store=store,
        providers={"p": ready_issue_provider()},
        publisher_factory=lambda **kwargs: FakePublisher(),
        workspace_factory=lambda **kwargs: FakeWorkspaces(),
        worker_factory=lambda **kwargs: FakeWorker(),
    )
    try:
        with pytest.raises(WriterLockError):
            daemon.run_once()
        result = daemon.scan(kinds={"issue"})
        assert len(result.items) == 1
        assert store.list_tickets() == []
    finally:
        lock.release()
        daemon.close()


def test_reconcile_interrupted_recovers_remote_progress_and_no_progress(tmp_path: Path):
    config = make_config(tmp_path, mode="draft-pr", sandbox="process")
    store = setup_store(config)
    provider = FakeProvider()
    repo_key = config.repos[0].key
    # pre_push checkpoint with pushed branch but missing CR -> create CR, waiting_ci
    provider.branch_heads["steward/issue-7-1"] = "newhead"
    store.claim(Ticket(
        work_key="issue:recover", provider="p", repo_key=repo_key, kind="issue", number=7,
        source_branch="steward/issue-7-1", target_branch="main", head_sha="old",
        status="interrupted", checkpoint="pre_push",
        payload={"pre_push": {"title": "Recovered", "body": "B", "new_head": "newhead", "source_branch": "steward/issue-7-1", "base_branch": "main"}},
    ))
    # review already posted -> done
    provider.crs[2] = ChangeRequest(2, "MR", "", "open", True, "steward/issue-8-1", "main", "h2", is_fork=False)
    provider.cr_by_number = provider.crs  # type: ignore[attr-defined]
    provider.reviews[2] = [{"author": "steward-bot", "head": "h2", "body": "<!-- steward:review head=h2 -->"}]
    store.claim(Ticket(
        work_key="review:recover", provider="p", repo_key=repo_key, kind="review", number=2, cr_number=2,
        source_branch="steward/issue-8-1", target_branch="main", head_sha="h2", status="interrupted",
    ))
    # transient read failure keeps interrupted and retry_count=0
    store.claim(Ticket(
        work_key="issue:transient", provider="p", repo_key=repo_key, kind="issue", number=9,
        cr_number=3, source_branch="steward/issue-9-1", status="interrupted",
    ))
    provider.reconcile_read_failure = True
    provider.reconcile_fail_number = 3
    # no-remote-progress reply -> retry_wait retry_count 1
    provider.issues = [
        Issue(7, "Fix", "Body", "open", ("steward:ready",), "alice", updated_at=utc(0)),
        Issue(10, "Issue", "Body", "open", ("steward:reply",), "alice", updated_at=utc(0)),
    ]
    provider.label_events[(7, "steward:ready")] = LabelEvent("evt1", "steward:ready", "alice", "2026-01-02T00:00:00Z")
    store.claim(Ticket(
        work_key="reply:noprogress", provider="p", repo_key=repo_key, kind="reply", number=10,
        status="interrupted", payload={"request_id": "evt1"},
    ))
    daemon = StewardDaemon(
        config,
        store=store,
        providers={"p": provider},
        publisher_factory=lambda **kwargs: FakePublisher(),
        workspace_factory=lambda **kwargs: FakeWorkspaces(),
        worker_factory=lambda **kwargs: FakeWorker(),
    )
    try:
        summary = daemon.run_once()
        recovered = store.get("issue:recover")
        assert recovered is not None
        assert recovered.status in {"waiting_ci", "done"}
        assert recovered.cr_number == 1
        assert recovered.published_head_sha == "newhead"
        assert provider.created_crs
        assert store.get("review:recover").status == "done"  # type: ignore[union-attr]
        transient = store.get("issue:transient")
        assert transient is not None and transient.status == "interrupted" and transient.retry_count == 0
        noprogress = store.get("reply:noprogress")
        assert noprogress is not None and noprogress.status == "retry_wait" and noprogress.retry_count == 1
    finally:
        daemon.close()


def test_reap_orphan_containers_uses_state_dir_hash_labels(tmp_path: Path):
    config = make_config(tmp_path, repos=0, sandbox="podman")
    store = setup_store(config)
    runner = type(
        "R",
        (),
        {"calls": [], "run": lambda self, argv, **kw: (self.calls.append(list(argv)) or CommandResult(0, b"cid1\ncid2\n", b"", False, False))},
    )()
    daemon = StewardDaemon(
        config,
        store=store,
        providers={},
        runner=runner,
    )
    try:
        daemon.run_once()
        assert runner.calls[0][:3] == ["podman", "ps", "-aq"]
        joined = " ".join(runner.calls[0])
        assert "steward.managed=true" in joined
        assert "steward.state_dir_hash=" in joined
        assert runner.calls[1][:4] == ["podman", "rm", "-f", "cid1"]
        assert "cid2" in runner.calls[1]
    finally:
        daemon.close()


def test_doctor_reports_pending_migrations_probe_and_pi_flags(tmp_path: Path):
    config = make_config(tmp_path, mode="draft-pr", sandbox="podman")
    # unmigrated DB -> error mentions pending migrations and does not create tables
    code, messages = doctor_report(
        config,
        providers={"p": type("P", (), {"check_auth": lambda self: ProviderUser("bot"), "probe_repo_capabilities": lambda self, ref: {"ok": True}})(), "github": None},
        runner=None,
    )
    assert code == 1
    assert any("pending" in m for m in messages)

    store = setup_store(config)
    good_provider = type(
        "P",
        (),
        {
            "check_auth": lambda self: ProviderUser("bot"),
            "probe_repo_capabilities": lambda self, ref: {"ok": True, "warnings": ["workflow permissions unknown"]},
        },
    )()
    proxy_events = []

    class DoctorProxy:
        def __init__(self, cfg):
            self.cfg = cfg

        def start(self):
            proxy_events.append("start")

        def issue_token(self, routes):
            proxy_events.append("issue")
            return "token"

        def revoke_token(self, token):
            proxy_events.append("revoke")

        def stop(self):
            proxy_events.append("stop")

    class FlagRunner:
        def run(self, argv, **kwargs):
            return CommandResult(0, b"--mode --no-session --no-context-files --no-extensions --no-skills --tools\n", b"", False, False)

    code2, messages2 = doctor_report(
        config,
        providers={"p": good_provider},
        store=store,
        runner=FlagRunner(),
        proxy_factory=lambda cfg: DoctorProxy(cfg),
    )
    assert code2 == 0, messages2
    assert any("warning" in m for m in messages2)
    assert proxy_events == ["start", "issue", "revoke", "stop"]

    bad_provider = type(
        "P",
        (),
        {
            "check_auth": lambda self: ProviderUser("bot"),
            "probe_repo_capabilities": lambda self, ref: {"ok": False, "errors": ["check-runs HTTP 403"]},
        },
    )()
    code3, messages3 = doctor_report(
        config, providers={"p": bad_provider}, store=store, runner=FlagRunner(), proxy_factory=lambda cfg: DoctorProxy(cfg)
    )
    assert code3 == 1
    assert any("check-runs" in m for m in messages3)

    class MissingFlagRunner:
        def run(self, argv, **kwargs):
            return CommandResult(0, b"--mode --tools\n", b"", False, False)

    code4, messages4 = doctor_report(
        config, providers={"p": good_provider}, store=store, runner=MissingFlagRunner(), proxy_factory=lambda cfg: DoctorProxy(cfg)
    )
    assert code4 == 1
    assert any("mandatory CLI" in m for m in messages4)
    store.close()


def test_cli_parser_supports_config_after_subcommand():
    parser = build_parser()
    args = parser.parse_args(["validate-config", "--config", "config/steward.example.yaml"])
    assert args.config == "config/steward.example.yaml"
    assert args.command == "validate-config"
    # dep-review is a selectable scanner kind (spec §8).
    assert parser.parse_args(["scan", "--config", "x.yaml", "--kind", "dep-review"]).kind == "dep-review"


def test_retry_wait_result_sets_backoff_and_count(tmp_path: Path):
    config = make_config(tmp_path, mode="draft-pr", sandbox="process")
    store = setup_store(config)
    provider = ready_issue_provider()
    publisher = FakePublisher(outcome=PublishOutcome.retry_wait)
    daemon = StewardDaemon(
        config,
        store=store,
        providers={"p": provider},
        publisher_factory=lambda **kwargs: publisher,
        workspace_factory=lambda **kwargs: FakeWorkspaces(),
        worker_factory=lambda **kwargs: FakeWorker(),
    )
    try:
        daemon.run_once(kinds={"issue"})
        ticket = store.list_tickets(kind="issue")[0]
        assert ticket.status == "retry_wait"
        assert ticket.retry_count == 1
        assert ticket.next_retry_at is not None
        assert ticket.next_retry_at > utc(0)
    finally:
        daemon.close()


def test_recovery_finalize_reconciles_remote_without_rerunning_worker(tmp_path: Path):
    config = make_config(tmp_path, mode="draft-pr", sandbox="process")
    store = setup_store(config)
    provider = FakeProvider()
    provider.branch_heads["steward/issue-7-1"] = "newhead"
    provider.crs[1] = ChangeRequest(1, "Existing", "", "open", True, "steward/issue-7-1", "main", "newhead", is_fork=False)
    repo_key = config.repos[0].key
    store.claim(Ticket(
        work_key="issue:recovery-finalize", provider="p", repo_key=repo_key, kind="issue", number=7,
        source_branch="steward/issue-7-1", target_branch="main", head_sha="old",
        status="retry_wait", checkpoint="recovery_finalize", next_retry_at=utc(-10),
        payload={"pre_push": {"title": "Existing", "body": "B", "new_head": "newhead", "source_branch": "steward/issue-7-1", "base_branch": "main"}},
    ))
    worker = FakeWorker()
    daemon = StewardDaemon(
        config,
        store=store,
        providers={"p": provider},
        publisher_factory=lambda **kwargs: FakePublisher(),
        workspace_factory=lambda **kwargs: FakeWorkspaces(),
        worker_factory=lambda **kwargs: worker,
    )
    try:
        daemon.run_once(kinds={"issue"})
        assert worker.calls == []
        assert provider.created_crs == []
        ticket = store.get("issue:recovery-finalize")
        assert ticket is not None
        assert ticket.status in {"waiting_ci", "done"}
        assert ticket.cr_number == 1
        assert ticket.published_head_sha == "newhead"
    finally:
        daemon.close()


def test_retro_due_retry_is_executed_and_proxy_token_revoked(tmp_path: Path):
    config = make_config(tmp_path, mode="draft-pr", sandbox="process", retro=True)
    config = replace(config, agent=replace(config.agent, sandbox="podman"))
    store = setup_store(config)
    repo_key = config.repos[0].key
    store.claim(Ticket(
        work_key=f"retro:{repo_key}:1", provider="p", repo_key=repo_key, kind="retro",
        number=None, status="retry_wait", next_retry_at=utc(-10),
        payload={"period": "1"},
    ))
    worker = FakeWorker(text='{"action":"no_change","summary":"ok"}')
    proxy = FakeProxy()
    daemon = StewardDaemon(
        config,
        store=store,
        providers={"p": FakeProvider()},
        publisher_factory=lambda **kwargs: FakePublisher(),
        workspace_factory=lambda **kwargs: FakeWorkspaces(patch=PatchSet("", (), 0, 0)),
        worker_factory=lambda **kwargs: worker,
        proxy=proxy,
    )
    try:
        daemon.run_once(kinds={"retro"})
        assert worker.calls
        assert store.get(f"retro:{repo_key}:1").status == "done"  # type: ignore[union-attr]
        assert proxy.issued and proxy.revoked
        assert proxy.issued[-1] in proxy.revoked
    finally:
        daemon.close()


def test_exhausted_ci_fix_calls_finalize_exhausted(tmp_path: Path):
    config = make_config(tmp_path, mode="draft-pr", sandbox="process")
    store = setup_store(config)
    provider = FakeProvider()
    repo_key = config.repos[0].key
    provider.crs[1] = ChangeRequest(1, "Draft", "", "open", True, "steward/x", "main", "h1", is_fork=False)
    store.claim(Ticket(
        work_key="issue:root", provider="p", repo_key=repo_key, kind="issue", number=7,
        cr_number=1, source_branch="steward/x", target_branch="main", head_sha="h1",
        published_head_sha="h1", published_at=utc(-100), status="done",
    ))
    for attempt in (1, 2, 3):
        store.claim(Ticket(
            work_key=f"ci-fix:{repo_key}:1:{attempt}", provider="p", repo_key=repo_key,
            kind="ci-fix", number=1, cr_number=1, source_branch="steward/x",
            target_branch="main", head_sha="h1", attempt=attempt, status="done",
        ))
    publisher = FakePublisher()
    daemon = StewardDaemon(
        config,
        store=store,
        providers={"p": provider},
        publisher_factory=lambda **kwargs: publisher,
        workspace_factory=lambda **kwargs: FakeWorkspaces(),
        worker_factory=lambda **kwargs: FakeWorker(),
    )
    try:
        daemon.run_once(kinds={"ci-fix"})
        assert any(c[0] == "finalize_exhausted" for c in publisher.calls)
        assert store.get("issue:root").status == "needs_human"  # type: ignore[union-attr]
    finally:
        daemon.close()


def test_recovery_non_draft_cr_is_needs_human_not_success(tmp_path: Path):
    config = make_config(tmp_path, mode="draft-pr", sandbox="process")
    store = setup_store(config)
    provider = FakeProvider()
    provider.branch_heads["steward/x"] = "newhead"
    provider.crs[1] = ChangeRequest(1, "Existing", "", "open", False, "steward/x", "main", "newhead", is_fork=False)
    repo_key = config.repos[0].key
    store.claim(Ticket(
        work_key="issue:non-draft", provider="p", repo_key=repo_key, kind="issue", number=7,
        source_branch="steward/x", target_branch="main", head_sha="old",
        status="retry_wait", checkpoint="recovery_finalize", next_retry_at=utc(-10),
        payload={"pre_push": {"title": "T", "body": "B", "new_head": "newhead", "source_branch": "steward/x", "base_branch": "main"}},
    ))
    daemon = StewardDaemon(config, store=store, providers={"p": provider})
    try:
        daemon.run_once(kinds={"issue"})
        ticket = store.get("issue:non-draft")
        assert ticket is not None
        assert ticket.status == "needs_human"
        assert ticket.cr_number == 1
        assert ticket.published_head_sha == "newhead"
    finally:
        daemon.close()


def test_interrupted_remote_head_mismatch_is_superseded(tmp_path: Path):
    config = make_config(tmp_path, mode="draft-pr", sandbox="process")
    store = setup_store(config)
    provider = FakeProvider()
    provider.branch_heads["steward/x"] = "human-head"
    repo_key = config.repos[0].key
    store.claim(Ticket(
        work_key="issue:head-mismatch", provider="p", repo_key=repo_key, kind="issue", number=7,
        source_branch="steward/x", target_branch="main", head_sha="old", published_head_sha="old",
        status="interrupted", checkpoint="pre_push",
        payload={"pre_push": {"title": "T", "body": "B", "new_head": "newhead", "source_branch": "steward/x", "base_branch": "main"}},
    ))
    daemon = StewardDaemon(config, store=store, providers={"p": provider})
    try:
        daemon.run_once(kinds={"issue"})
        ticket = store.get("issue:head-mismatch")
        assert ticket is not None
        assert ticket.status == "superseded"
        assert ticket.retry_count == 0
        assert ticket.published_head_sha == "old"
    finally:
        daemon.close()


# --- dependency-update review execution (dep-review spec §6, §10) ---

_GO_ALIGNED = (
    "module x\n\ngo 1.22\n\nrequire (\n"
    "\tk8s.io/api v0.37.3\n\tk8s.io/apimachinery v0.37.3\n\tk8s.io/client-go v0.37.3\n)\n"
)
_GO_SPLIT = (
    "module x\n\ngo 1.22\n\nrequire (\n"
    "\tk8s.io/api v0.37.4\n\tk8s.io/apimachinery v0.37.3\n\tk8s.io/client-go v0.37.3\n)\n"
)


def _dep_daemon(tmp_path: Path, *, worker_text: str, files: list[str], go_mod: str, outcome=PublishOutcome.done, store=None):
    config = make_config(tmp_path, mode="draft-pr", sandbox="process")
    repo = replace(
        config.repos[0],
        review=True,
        dependency_review=DependencyReviewConfig(
            authors="upgrade-bots",
            bot_logins=("dependabot[bot]",),
            groups=(DependencyGroupConfig(name="kubernetes-client", packages=("k8s.io/api", "k8s.io/apimachinery", "k8s.io/client-go")),),
        ),
    )
    config = replace(config, repos=(repo,))
    if store is None:
        store = setup_store(config)
    provider = FakeProvider()
    provider.crs[7] = ChangeRequest(7, "bump", "", "open", False, "dependabot/k8s", "main", "h7", is_fork=False, author="dependabot[bot]")
    provider.branch_heads["main"] = "base7"
    provider.cr_files[7] = files
    provider.cr_diff[7] = "diff --git a/go.mod b/go.mod\n@@ -3,2 +3,2 @@\n-\tk8s.io/api v0.37.3\n+\tk8s.io/api v0.37.4\n"
    provider.files_at_ref[("go.mod", "h7")] = go_mod.encode()
    provider.files_at_ref[("go.mod", "base7")] = _GO_ALIGNED.encode()
    workspace = FakeWorkspaces()
    worker = FakeWorker(text=worker_text)
    publisher = FakePublisher(outcome=outcome)
    publisher.store = store
    daemon = StewardDaemon(
        config,
        store=store,
        providers={"p": provider},
        publisher_factory=lambda **kwargs: publisher,
        workspace_factory=lambda **kwargs: workspace,
        worker_factory=lambda **kwargs: worker,
        proxy=FakeProxy(),
    )
    return daemon, store, provider, worker, publisher


def test_dep_review_runs_checks_prompt_and_finalizes_verdict(tmp_path: Path):
    daemon, store, provider, worker, publisher = _dep_daemon(
        tmp_path, worker_text='{"verdict":"compatible","summary":"aligned set","findings":[]}', files=["go.mod", "go.sum"], go_mod=_GO_ALIGNED
    )
    try:
        summary = daemon.run_once()
        assert summary.claimed == 1 and summary.completed == 1, summary.to_dict()
        assert len(worker.calls) == 1
        prompt = worker.calls[0]["prompt"]
        assert "untrusted" in prompt.lower()
        assert "check results" in prompt.lower() and "facts" in prompt.lower()
        assert "kubernetes-client/alignment" in prompt and "[pass]" in prompt
        assert "go.mod" in prompt and "diff --git" in prompt
        finalize = [c for c in publisher.calls if c[0] == "finalize_dep_review"]
        assert len(finalize) == 1
        assert finalize[0][2]["verdict"] == "compatible"
        ticket = store.list_tickets(kind="dep-review")[0]
        assert ticket.status == "done"
        assert ticket.payload["classification"] == "dependency"
        assert ticket.payload["check_results"][0]["status"] == "pass"
        assert ticket.notification_pending is False
        assert provider.file_reads and ("go.mod", "h7") in provider.file_reads
        assert not [c for c in provider.__dict__.get("calls", []) if "label" in str(c)]
    finally:
        daemon.close()


def test_dep_review_failed_check_forces_incompatible_over_worker_verdict(tmp_path: Path):
    daemon, store, provider, worker, publisher = _dep_daemon(
        tmp_path, worker_text='{"verdict":"compatible","summary":"looks fine","findings":[]}', files=["go.mod", "go.sum"], go_mod=_GO_SPLIT
    )
    try:
        summary = daemon.run_once()
        assert summary.completed == 1
        prompt = worker.calls[0]["prompt"]
        assert "[fail]" in prompt and "kubernetes-client/alignment" in prompt
        finalize = [c for c in publisher.calls if c[0] == "finalize_dep_review"]
        assert finalize[0][2]["verdict"] == "incompatible"
        assert store.list_tickets(kind="dep-review")[0].status == "done"
    finally:
        daemon.close()


def test_dep_review_lockfile_only_short_circuits_without_worker(tmp_path: Path):
    daemon, store, provider, worker, publisher = _dep_daemon(
        tmp_path, worker_text="should not run", files=["go.sum"], go_mod=_GO_ALIGNED
    )
    try:
        summary = daemon.run_once()
        assert summary.completed == 1
        assert worker.calls == []
        finalize = [c for c in publisher.calls if c[0] == "finalize_dep_review"]
        assert finalize[0][2]["verdict"] == "unverifiable"
        assert store.list_tickets(kind="dep-review")[0].status == "done"
    finally:
        daemon.close()


def test_dep_review_needs_human_never_schedules_label_notification(tmp_path: Path):
    daemon, store, provider, worker, publisher = _dep_daemon(
        tmp_path, worker_text='{"verdict":"compatible","summary":"ok","findings":[]}', files=["go.mod"], go_mod=_GO_ALIGNED, outcome=PublishOutcome.needs_human
    )
    try:
        summary = daemon.run_once()
        assert summary.needs_human == 1
        ticket = store.list_tickets(kind="dep-review")[0]
        assert ticket.status == "needs_human"
        assert ticket.notification_pending is False
        # A notification retry pass must not touch the provider for this kind,
        # even if a dep-review ticket somehow carries notification_pending=True.
        flagged = replace(ticket, notification_pending=True)
        store.update_cas(flagged, ticket.status)
        assert daemon._retry_pending_notifications() == []
        assert store.get(ticket.work_key).notification_pending is False
        assert not [c for c in publisher.calls if c[0] in {"mark_needs_human", "cleanup_terminal"}]
    finally:
        daemon.close()


@pytest.mark.skipif(not os.environ.get("STEWARD_TEST_POSTGRES_DSN"), reason="STEWARD_TEST_POSTGRES_DSN not set")
def test_dep_review_full_daemon_flow_on_postgres(tmp_path: Path):
    """The deployment backend: scan -> claim -> checks -> worker -> finalize -> done."""
    from steward.store import PostgresStore

    store = PostgresStore(os.environ["STEWARD_TEST_POSTGRES_DSN"])
    store.migrate()
    # Independent of whatever earlier runs left behind: a needs_human row for
    # this CR would (correctly) suppress the scan and make the test meaningless.
    with store._read() as conn:
        tables = [
            r[0]
            for r in conn.exec_driver_sql(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'schema_migrations'"
            ).fetchall()
        ]
    if tables:
        with store.write_tx() as conn:
            conn.exec_driver_sql("TRUNCATE " + ", ".join(f'"{t}"' for t in tables) + " RESTART IDENTITY CASCADE")
    try:
        daemon, store, provider, worker, publisher = _dep_daemon(
            tmp_path,
            worker_text='{"verdict":"compatible","summary":"aligned set","findings":[]}',
            files=["go.mod", "go.sum"],
            go_mod=_GO_ALIGNED,
            store=store,
        )
        try:
            summary = daemon.run_once()
            assert (summary.claimed, summary.completed) == (1, 1), summary.to_dict()
            assert len(worker.calls) == 1
            finalize = [c for c in publisher.calls if c[0] == "finalize_dep_review"]
            assert finalize and finalize[0][2]["verdict"] == "compatible"
            tickets = store.list_tickets(kind="dep-review")
            assert len(tickets) == 1 and tickets[0].status == "done"
            assert tickets[0].payload["classification"] == "dependency"
            assert tickets[0].payload["check_results"][0]["status"] == "pass"
            assert tickets[0].notification_pending is False
            # A second poll neither duplicates the work key nor reruns the worker.
            daemon.run_once()
            assert len(store.list_tickets(kind="dep-review")) == 1
            assert len(worker.calls) == 1
        finally:
            daemon.close()
    finally:
        store.close()
