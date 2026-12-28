from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

import pytest

from steward.config import (
    AgentConfig,
    Config,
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
    CheckSet,
    Comment,
    EditProvenance,
    Issue,
    IssueEdit,
    LabelEvent,
    ProviderUser,
    RepoRef,
    ReviewComment,
    aggregate_checks,
)
from steward.providers.base import ProviderError, ProviderUnsupported, SCMProvider
from steward.providers.registry import build_repo_ref
from steward.reconcile import ReconcileResult, reconcile_waiting_ci, run_due_retry_wait
from steward.scan import (
    ScanItem,
    ScanResult,
    build_repo_refs,
    scan,
    scan_ci_fixes,
    scan_dependency_reviews,
    scan_issues,
    scan_ready,
    scan_replies,
    scan_reviews,
)
from steward.state import make_work_key
from steward.store import SqliteStore, Ticket


def utc(offset_seconds: float = 0.0) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


def content_hash(title: str, body: str) -> str:
    return hashlib.sha256(f"{title}\0{body}".encode("utf-8")).hexdigest()


def make_config(tmp_path: Path, repo_kwargs_list: list[dict[str, Any]], retro: RetroConfig | None = None) -> Config:
    provider = ProviderConfig(name="p", type="github", url="https://github.com", token="t")
    repos = []
    for kwargs in repo_kwargs_list:
        name = kwargs.pop("name")
        defaults = dict(
            url=f"https://github.com/o/{name}",
            provider="p",
            language="python",
            mode="draft-pr",
            required_checks=("test",),
            security=SecurityConfig(ecosystem="pypi"),
            labels=LabelConfig(),
        )
        defaults.update(kwargs)
        repos.append(RepoConfig(**defaults))
    return Config(
        version=1,
        server=ServerConfig(state_dir=str(tmp_path)),
        storage=StorageConfig(sqlite_path=str(tmp_path / "state.db")),
        providers=(provider,),
        agent=AgentConfig(image="img@sha256:" + "a" * 64),
        egress_proxy=EgressProxyConfig(
            socket_path=str(tmp_path / "egress.sock"),
            model_upstream_url="https://api.openai.com",
            model_upstream_token="secret",
        ),
        retro=retro or RetroConfig(),
        repos=tuple(repos),
    )


def make_ref(repo: RepoConfig) -> RepoRef:
    provider = ProviderConfig(name="p", type="github", url="https://github.com", token="t")
    return build_repo_ref(provider, repo.url)


class FakeProvider(SCMProvider):
    type_name = "github"
    capabilities = frozenset()

    def __init__(self) -> None:
        super().__init__(name="p", url="https://github.com", token="t")
        self.bot_login = "steward-bot"
        self.writers = {"alice"}
        self.issues: list[Issue] = []
        self.issue_by_number: dict[int, Issue] = {}
        self.label_events: dict[tuple[int, str], LabelEvent] = {}
        self.edits: dict[int, EditProvenance] = {}
        self.crs: dict[int, ChangeRequest] = {}
        self.checks: dict[Any, CheckSet] = {}
        self.comments: dict[int, list[Comment]] = {}
        self.reviews: dict[int, list[dict[str, Any]]] = {}
        self.cr_files: dict[int, list[str]] = {}
        self.files_at_ref: dict[tuple[str, str], bytes] = {}
        self.branch_heads: dict[str, str] = {}
        self.fail_list_issues = False
        self.default_branch = "main"
        self.calls: list[tuple] = []

    @classmethod
    def parse_repo_url(cls, url: str) -> tuple[str, str]:
        return "github.com", url.split("github.com/")[-1]

    def check_auth(self) -> ProviderUser:
        return ProviderUser(login=self.bot_login)

    def can_actor_write(self, repo: RepoRef, actor: str) -> bool:
        return bool(actor) and actor in self.writers and actor != self.bot_login

    def get_default_branch(self, repo: RepoRef) -> str:
        return self.default_branch

    def list_open_issues(self, repo: RepoRef, *, label: str | None = None) -> list[Issue]:
        if self.fail_list_issues:
            raise ProviderError("provider issue list failed")
        issues = list(self.issues)
        if label:
            issues = [issue for issue in issues if label in issue.labels]
        return issues

    def get_issue(self, repo: RepoRef, number: int) -> Issue:
        if number in self.issue_by_number:
            return self.issue_by_number[number]
        raise ProviderError(f"issue {number} not found")

    def get_issue_label_event(self, repo: RepoRef, number: int, label: str) -> LabelEvent | None:
        return self.label_events.get((number, label))

    def get_issue_edit_provenance(self, repo: RepoRef, number: int, *, since: str) -> EditProvenance:
        return self.edits.get(number, EditProvenance(supported=True))

    def list_open_change_requests(self, repo: RepoRef) -> list[ChangeRequest]:
        return [cr for cr in self.crs.values() if cr.state == "open"]

    def get_change_request(self, repo: RepoRef, number: int) -> ChangeRequest:
        if number not in self.crs:
            raise ProviderError(f"cr {number} not found")
        return self.crs[number]

    def find_change_request_by_branch(self, repo: RepoRef, source_branch: str, *, state: str = "all") -> ChangeRequest | None:
        for cr in self.crs.values():
            if cr.source_branch == source_branch:
                return cr
        return None

    def get_branch_head(self, repo: RepoRef, branch: str) -> str | None:
        return self.branch_heads.get(branch)

    def list_checks(
        self,
        repo: RepoRef,
        ref: str,
        *,
        change_request_number: int | None = None,
        required_checks: Sequence[str] = (),
        approval_gated_checks: Sequence[str] = (),
        non_blocking_checks: Sequence[str] = (),
    ) -> CheckSet:
        key = (change_request_number, ref)
        if key in self.checks:
            return self.checks[key]
        if ref in self.checks:
            return self.checks[ref]
        return aggregate_checks([], complete=True)

    def list_change_request_comments(self, repo: RepoRef, number: int) -> list[Comment]:
        return self.comments.get(number, [])

    def list_change_request_reviews(self, repo: RepoRef, number: int) -> list[dict[str, Any]]:
        return self.reviews.get(number, [])

    def get_change_request_files(self, repo: RepoRef, number: int) -> list[ChangedFile]:
        return [ChangedFile(path=p, additions=1, deletions=1) for p in self.cr_files.get(number, [])]

    def get_file_at_ref(
        self, repo: RepoRef, path: str, ref: str, *, max_bytes: int = 1048576
    ) -> bytes | None:
        self.calls.append(("get_file_at_ref", path, ref))
        data = self.files_at_ref.get((path, ref))
        if data is None or len(data) > max_bytes:
            return None
        return data

    def submit_change_request_review(
        self,
        repo: RepoRef,
        number: int,
        *,
        body: str,
        expected_head_sha: str,
        event: str = "comment",
        comments: Sequence[ReviewComment] = (),
    ) -> None:
        self.calls.append(("submit_review", number, body, event, expected_head_sha))
        self.reviews.setdefault(number, []).append(
            {"author": self.bot_login, "head": expected_head_sha, "body": body, "commit_id": expected_head_sha}
        )

    def post_change_request_comment(self, repo: RepoRef, number: int, body: str) -> None:
        self.calls.append(("post_cr_comment", number, body))

    def add_change_request_label(self, repo: RepoRef, number: int, label: str) -> None:
        self.calls.append(("add_cr_label", number, label))

    def remove_change_request_label(self, repo: RepoRef, number: int, label: str) -> None:
        self.calls.append(("remove_cr_label", number, label))

    def add_issue_label(self, repo: RepoRef, number: int, label: str) -> None:
        self.calls.append(("add_issue_label", number, label))

    def remove_issue_label(self, repo: RepoRef, number: int, label: str) -> None:
        self.calls.append(("remove_issue_label", number, label))


class FakePublisher:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def mark_needs_human(self, ticket: Ticket, *, reason: str = "") -> None:
        self.calls.append(("needs_human", ticket.work_key, reason))

    def cleanup_terminal(self, ticket: Ticket, *, reason: str = "") -> None:
        self.calls.append(("cleanup", ticket.work_key, reason))


def make_store(tmp_path: Path) -> SqliteStore:
    store = SqliteStore(str(tmp_path / "state.db"))
    store.migrate()
    return store


def base_issue(number: int, *, title="Title", body="Body", labels=(), author="alice") -> Issue:
    return Issue(
        number=number,
        title=title,
        body=body,
        state="open",
        labels=tuple(labels),
        author=author,
        updated_at="2026-01-01T00:00:00Z",
    )


def test_scan_issues_and_replies_authorization_and_pr_exclusion(tmp_path: Path):
    cfg = make_config(tmp_path, [{"name": "r", "review": False}])
    repo = cfg.repos[0]
    provider = FakeProvider()
    provider.issues = [
        base_issue(1, labels=("steward:ready",)),
        base_issue(2, labels=("steward:ready", "steward:skip")),
        base_issue(3, labels=("steward:reply",)),
        base_issue(4, labels=("steward:reply",)),
        base_issue(5, labels=("steward:ready",)),
        base_issue(6, labels=("steward:ready",)),
        base_issue(7, labels=("steward:reply",)),
        base_issue(8, labels=("steward:reply", "steward:replied")),
    ]
    for number, issue in ((i.number, i) for i in provider.issues):
        provider.issue_by_number[number] = issue
    provider.label_events[(1, "steward:ready")] = LabelEvent("evt1", "steward:ready", "alice", "2026-01-02T00:00:00Z")
    provider.label_events[(2, "steward:ready")] = LabelEvent("evt2", "steward:ready", "alice", "2026-01-02T00:00:00Z")
    provider.label_events[(3, "steward:reply")] = LabelEvent("evt3", "steward:reply", "bob", "2026-01-02T00:00:00Z")
    provider.label_events[(4, "steward:reply")] = LabelEvent("evt4", "steward:reply", "alice", "2026-01-02T00:00:00Z")
    provider.label_events[(5, "steward:ready")] = LabelEvent("evt5", "steward:ready", "steward-bot", "2026-01-02T00:00:00Z")
    provider.label_events[(6, "steward:ready")] = LabelEvent("evt6", "steward:ready", "alice", "2026-01-02T00:00:00Z")
    provider.label_events[(7, "steward:reply")] = LabelEvent("evt7", "steward:reply", "alice", "2026-01-02T00:00:00Z")
    provider.label_events[(8, "steward:reply")] = LabelEvent("evt8", "steward:reply", "alice", "2026-01-02T00:00:00Z")
    provider.edits[6] = EditProvenance(
        supported=True,
        edits=(IssueEdit("body", "bob", "2026-01-03T00:00:00Z"),),
    )
    provider.edits[7] = EditProvenance(supported=False, unexplained_update=True)
    store = make_store(tmp_path)
    ref = make_ref(repo)
    try:
        issues = scan_issues(cfg, {repo.key: provider}, store, {repo.key: ref}, repo)
        assert [item.number for item in issues.items] == [1]
        item = issues.items[0]
        assert item.kind == "issue"
        assert item.work_key == make_work_key("issue", repo.key, 1)
        assert item.source_branch.startswith("steward/issue-1-")
        assert item.authorized_by == "alice"
        assert item.authorized_at == "2026-01-02T00:00:00Z"
        assert item.authorization_event_id == "evt1"
        assert item.authorized_content_hash == content_hash("Title", "Body")
        assert item.finding["issue"]["number"] == 1

        replies = scan_replies(cfg, {repo.key: provider}, store, {repo.key: ref}, repo)
        assert [item.number for item in replies.items] == [4]
        reply = replies.items[0]
        assert reply.request_id == "evt4"
        assert reply.work_key == make_work_key("reply", repo.key, 4, request_id="evt4")
        assert reply.authorized_by == "alice"

        # historical done reply for old event id does not block a new label event generation
        old_key = make_work_key("reply", repo.key, 4, request_id="evt-old")
        claimed = store.claim(
            Ticket(
                work_key=old_key,
                provider="p",
                repo_key=repo.key,
                kind="reply",
                number=4,
                status="done",
                cr_reset_generation=0,
            )
        )
        assert claimed.outcome == "claimed"
        replies2 = scan_replies(cfg, {repo.key: provider}, store, {repo.key: ref}, repo)
        assert [item.number for item in replies2.items] == [4]
        # same request id done is skipped
        provider.label_events[(4, "steward:reply")] = LabelEvent("evt-old", "steward:reply", "alice", "2026-01-02T00:00:00Z")
        replies3 = scan_replies(cfg, {repo.key: provider}, store, {repo.key: ref}, repo)
        assert replies3.items == []
    finally:
        store.close()


def _gated_checks(required=("test",), gated=("deploy",), sibling_status="pass") -> CheckSet:
    checks = [
        Check("test", "completed/success" if sibling_status == "pass" else "completed/failure", sibling_status),
        Check("deploy", "waiting", "pending", kind="check_run", waiting_for_approval=True),
    ]
    return aggregate_checks(
        checks,
        complete=True,
        required_checks=required,
        approval_gated_checks=gated,
        non_blocking_checks=(),
    )


def test_approval_gated_checks_ready_and_ci_fix(tmp_path: Path):
    cfg = make_config(
        tmp_path,
        [{"name": "r", "required_checks": ("test",), "approval_gated_checks": ("deploy",), "ready_grace_seconds": 10}],
    )
    repo = cfg.repos[0]
    provider = FakeProvider()
    cr = ChangeRequest(
        number=1,
        title="T",
        body="B",
        state="open",
        draft=True,
        source_branch="steward/issue-1-1",
        target_branch="main",
        head_sha="sha1",
        is_fork=False,
        author="steward-bot",
    )
    provider.crs[1] = cr
    provider.checks[(1, "sha1")] = _gated_checks()
    store = make_store(tmp_path)
    ref = make_ref(repo)
    try:
        store.claim(
            Ticket(
                work_key="issue:parent",
                provider="p",
                repo_key=repo.key,
                kind="issue",
                number=1,
                cr_number=1,
                source_branch=cr.source_branch,
                target_branch="main",
                head_sha="sha1",
                published_head_sha="sha1",
                published_at=utc(-1000),
                status="waiting_ci",
            )
        )
        ready = scan_ready(cfg, {repo.key: provider}, store, {repo.key: ref}, repo)
        assert [item.number for item in ready.items] == [1]
        assert ready.items[0].kind == "ready"
        assert ready.items[0].head_sha == "sha1"
        assert ready.items[0].work_key.startswith(f"ready:{repo.key}:1:sha1:")

        # unconfigured waiting check -> overall pending -> not ready
        cfg2 = make_config(tmp_path / "c2", [{"name": "r", "required_checks": ("test",), "ready_grace_seconds": 10}])
        repo2 = cfg2.repos[0]
        provider2 = FakeProvider()
        provider2.crs[1] = cr
        provider2.checks[(1, "sha1")] = aggregate_checks(
            [Check("test", "completed/success", "pass"), Check("deploy", "waiting", "pending", waiting_for_approval=True)],
            complete=True,
            required_checks=("test",),
        )
        store2 = make_store(tmp_path / "c2")
        ref2 = make_ref(repo2)
        try:
            store2.claim(
                Ticket(
                    work_key="issue:parent",
                    provider="p",
                    repo_key=repo2.key,
                    kind="issue",
                    number=1,
                    cr_number=1,
                    source_branch=cr.source_branch,
                    target_branch="main",
                    head_sha="sha1",
                    published_head_sha="sha1",
                    published_at=utc(-1000),
                    status="waiting_ci",
                )
            )
            assert scan_ready(cfg2, {repo2.key: provider2}, store2, {repo2.key: ref2}, repo2).items == []
            # sibling fail + gated waiting -> complete fail blocking -> ci-fix allowed
            provider.checks[(1, "sha1")] = _gated_checks(sibling_status="fail")
            fix = scan_ci_fixes(cfg, {repo.key: provider}, store, {repo.key: ref}, repo)
            assert [item.attempt for item in fix.items] == [1]
        finally:
            store2.close()
    finally:
        store.close()


def test_ci_fix_attempts_reconcile_and_scan(tmp_path: Path):
    cfg = make_config(tmp_path, [{"name": "r", "required_checks": ("test",), "max_attempts": 2}])
    repo = cfg.repos[0]
    provider = FakeProvider()
    cr = ChangeRequest(
        number=1, title="T", body="B", state="open", draft=True,
        source_branch="steward/issue-1-1", target_branch="main", head_sha="sha1",
        is_fork=False, author="steward-bot",
    )
    provider.crs[1] = cr
    failing = aggregate_checks([Check("test", "failure", "fail")], complete=True, required_checks=("test",))
    provider.checks[(1, "sha1")] = failing
    store = make_store(tmp_path)
    ref = make_ref(repo)
    publisher = FakePublisher()
    try:
        parent = Ticket(
            work_key="issue:parent", provider="p", repo_key=repo.key, kind="issue", number=1,
            cr_number=1, source_branch=cr.source_branch, target_branch="main", head_sha="sha1",
            published_head_sha="sha1", published_at=utc(-100), status="waiting_ci",
        )
        store.claim(parent)
        # attempt 1
        fix1 = scan_ci_fixes(cfg, {repo.key: provider}, store, {repo.key: ref}, repo)
        assert [item.attempt for item in fix1.items] == [1]
        item1 = fix1.items[0]
        assert item1.work_key == "ci-fix:" + repo.key + ":1:1"
        t1 = replace(
            store.claim(Ticket(
                work_key=item1.work_key, provider="p", repo_key=repo.key, kind="ci-fix", number=1,
                cr_number=1, source_branch=cr.source_branch, target_branch="main", head_sha="sha1",
                published_head_sha="sha1", published_at=utc(-100), attempt=1, origin_kind="issue",
                status="waiting_ci", payload=item1.finding,
            )).ticket
        )
        # while attempt 1 ticket is waiting_ci, scan suppresses new attempt
        assert scan_ci_fixes(cfg, {repo.key: provider}, store, {repo.key: ref}, repo).items == []
        result = reconcile_waiting_ci(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        assert store.get(t1.work_key).status == "done"  # terminalized attempt 1  # type: ignore[union-attr]
        # attempt 2
        fix2 = scan_ci_fixes(cfg, {repo.key: provider}, store, {repo.key: ref}, repo)
        assert [item.attempt for item in fix2.items] == [2]
        t2 = store.claim(Ticket(
            work_key=fix2.items[0].work_key, provider="p", repo_key=repo.key, kind="ci-fix", number=1,
            cr_number=1, source_branch=cr.source_branch, target_branch="main", head_sha="sha1",
            published_head_sha="sha1", published_at=utc(-100), attempt=2, origin_kind="issue",
            status="waiting_ci",
        )).ticket
        assert t2 is not None
        reconcile_waiting_ci(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        assert store.get(t2.work_key).status == "done"  # type: ignore[union-attr]
        # max attempts exhausted -> no attempt 3
        assert scan_ci_fixes(cfg, {repo.key: provider}, store, {repo.key: ref}, repo).items == []
        # green path leaves no waiting ticket
        provider.checks[(1, "sha1")] = aggregate_checks(
            [Check("test", "success", "pass")], complete=True, required_checks=("test",)
        )
        # reset generation for a fresh CR scenario: add new cr draft? reuse cr with max_attempts reached no ci-fix
        assert scan_ci_fixes(cfg, {repo.key: provider}, store, {repo.key: ref}, repo).items == []
    finally:
        store.close()


def test_ci_fix_ready_pr_retro_and_suppression(tmp_path: Path):
    cfg = make_config(tmp_path, [{"name": "r", "required_checks": ("test",)}])
    repo = cfg.repos[0]
    provider = FakeProvider()
    failing = aggregate_checks([Check("test", "failure", "fail")], complete=True, required_checks=("test",))
    store = make_store(tmp_path)
    ref = make_ref(repo)
    publisher = FakePublisher()
    try:
        # non-draft PR is never fixed
        ready_pr = ChangeRequest(
            number=1, title="T", body="", state="open", draft=False,
            source_branch="steward/a", target_branch="main", head_sha="sha1", is_fork=False,
        )
        provider.crs[1] = ready_pr
        provider.checks[(1, "sha1")] = failing
        store.claim(Ticket(
            work_key="issue:a", provider="p", repo_key=repo.key, kind="issue", number=1,
            cr_number=1, source_branch="steward/a", published_head_sha="sha1", published_at=utc(-100),
            status="waiting_ci",
        ))
        assert scan_ci_fixes(cfg, {repo.key: provider}, store, {repo.key: ref}, repo).items == []

        # retro-originated CR never claims ci-fix; reconcile failed CI -> needs_human
        retro_cr = replace(ready_pr, number=2, draft=True, source_branch="steward/retro-1")
        provider.crs[2] = retro_cr
        provider.checks[(2, "sha1")] = failing
        retro_ticket = Ticket(
            work_key="retro:root", provider="p", repo_key=repo.key, kind="retro", number=None,
            cr_number=2, source_branch="steward/retro-1", published_head_sha="sha1", published_at=utc(-100),
            status="waiting_ci", origin_kind="retro",
        )
        store.claim(retro_ticket)
        assert scan_ci_fixes(cfg, {repo.key: provider}, store, {repo.key: ref}, repo).items == []
        reconcile_waiting_ci(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        assert store.get("retro:root").status == "needs_human"  # type: ignore[union-attr]
        assert any(call[0] == "needs_human" for call in publisher.calls)

        # human moved head -> superseded, not fixed/ready
        moved_cr = ChangeRequest(
            number=3, title="T", body="", state="open", draft=True,
            source_branch="steward/b", target_branch="main", head_sha="human-sha", is_fork=False,
        )
        provider.crs[3] = moved_cr
        provider.checks[(3, "sha1")] = failing
        moved = Ticket(
            work_key="issue:moved", provider="p", repo_key=repo.key, kind="issue", number=3,
            cr_number=3, source_branch="steward/b", published_head_sha="sha1", published_at=utc(-100),
            status="waiting_ci",
        )
        store.claim(moved)
        reconcile_waiting_ci(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        assert store.get(moved.work_key).status == "superseded"  # type: ignore[union-attr]
        assert scan_ci_fixes(cfg, {repo.key: provider}, store, {repo.key: ref}, repo).items == []

        # local terminal suppression prevents rerun
        provider.crs[4] = ChangeRequest(
            number=4, title="T", body="", state="open", draft=True,
            source_branch="steward/c", target_branch="main", head_sha="sha1", is_fork=False,
        )
        provider.checks[(4, "sha1")] = failing
        store.claim(Ticket(
            work_key="issue:base-c", provider="p", repo_key=repo.key, kind="issue", number=4,
            cr_number=4, source_branch="steward/c", published_head_sha="sha1", published_at=utc(-100),
            status="waiting_ci",
        ))
        store.claim(Ticket(
            work_key="ci-fix:c:1", provider="p", repo_key=repo.key, kind="ci-fix", number=4,
            cr_number=4, source_branch="steward/c", attempt=1, status="needs_human",
            cr_reset_generation=0,
        ))
        assert scan_ci_fixes(cfg, {repo.key: provider}, store, {repo.key: ref}, repo).items == []
    finally:
        store.close()


def test_ready_check_guards_grace_and_reconcile_green_not_closed(tmp_path: Path):
    cfg = make_config(tmp_path, [{"name": "r", "required_checks": ("test",), "ready_grace_seconds": 60}])
    repo = cfg.repos[0]
    provider = FakeProvider()
    cr = ChangeRequest(
        number=1, title="T", body="", state="open", draft=True,
        source_branch="steward/a", target_branch="main", head_sha="sha1", is_fork=False,
    )
    provider.crs[1] = cr
    store = make_store(tmp_path)
    ref = make_ref(repo)
    publisher = FakePublisher()
    try:
        parent = Ticket(
            work_key="issue:parent", provider="p", repo_key=repo.key, kind="issue", number=1,
            cr_number=1, source_branch=cr.source_branch, published_head_sha="sha1",
            published_at=utc(-100), status="waiting_ci",
        )
        store.claim(parent)

        def ready_for(cs: CheckSet) -> list[ScanItem]:
            provider.checks[(1, "sha1")] = cs
            return scan_ready(cfg, {repo.key: provider}, store, {repo.key: ref}, repo).items

        assert ready_for(aggregate_checks([Check("test", "queued", "pending")], complete=True, required_checks=("test",))) == []
        assert ready_for(aggregate_checks([Check("test", "failure", "fail")], complete=True, required_checks=("test",))) == []
        assert ready_for(aggregate_checks([Check("test", "success", "pass")], complete=False, required_checks=("test",))) == []
        assert ready_for(aggregate_checks([], complete=True)) == []
        assert ready_for(aggregate_checks([Check("test", "skipped", "skip")], complete=True, required_checks=("test",))) == []
        assert ready_for(aggregate_checks([Check("tests", "success", "pass")], complete=True, required_checks=("test",))) == []
        assert ready_for(aggregate_checks([Check("test", "skipped", "skip"), Check("other", "success", "pass")], complete=True, required_checks=("test",))) == []
        green = aggregate_checks(
            [Check("test", "success", "pass")], complete=True, required_checks=("test",)
        )
        # grace not elapsed
        provider.checks[(1, "sha1")] = green
        store.update(replace(parent, published_at=utc(-5)))
        assert scan_ready(cfg, {repo.key: provider}, store, {repo.key: ref}, repo).items == []
        # grace elapsed -> ready selected
        store.update(replace(parent, published_at=utc(-1000)))
        items = scan_ready(cfg, {repo.key: provider}, store, {repo.key: ref}, repo).items
        assert len(items) == 1 and items[0].kind == "ready"
        # reconcile does not close waiting ticket early on green
        before_status = store.get(parent.work_key).status
        reconcile_waiting_ci(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        assert store.get(parent.work_key).status == before_status == "waiting_ci"
    finally:
        store.close()


def test_review_authorization_scope_and_dedup(tmp_path: Path):
    cfg = make_config(
        tmp_path,
        [{"name": "r", "review": True, "review_draft": False, "allowed_authors": ("alice",)}],
    )
    repo = cfg.repos[0]
    provider = FakeProvider()
    provider.writers = {"alice"}
    crs = {
        1: ChangeRequest(1, "fork", "", "open", False, "feature/a", "main", "h1", is_fork=True, author="alice"),
        2: ChangeRequest(2, "unlisted", "", "open", False, "feature/b", "main", "h2", is_fork=False, author="bob"),
        3: ChangeRequest(3, "allowed", "", "open", False, "feature/c", "main", "h3", is_fork=False, author="alice"),
        4: ChangeRequest(4, "human-steward", "", "open", False, "steward/human", "main", "h4", is_fork=False, author="alice"),
        5: ChangeRequest(5, "steward-owned", "", "open", False, "steward/owned", "main", "h5", is_fork=False, author="steward-bot"),
        6: ChangeRequest(6, "reviewed-remote", "", "open", False, "feature/d", "main", "h6", is_fork=False, author="alice"),
        7: ChangeRequest(7, "suppressed", "", "open", False, "feature/e", "main", "h7", is_fork=False, author="alice"),
    }
    provider.crs = crs
    provider.reviews[6] = [
        {"author": "steward-bot", "head": "h6", "body": "<!-- steward:review head=h6 -->", "commit_id": "h6"},
        {"author": "eve", "head": "h6", "body": "<!-- steward:review head=h6 -->", "commit_id": "h6"},
    ]
    store = make_store(tmp_path)
    ref = make_ref(repo)
    try:
        # local published ticket for steward-owned CR
        store.claim(Ticket(
            work_key="issue:owned", provider="p", repo_key=repo.key, kind="issue", number=5,
            cr_number=5, source_branch="steward/owned", head_sha="h5", published_head_sha="h5",
            published_at=utc(-100), status="waiting_ci",
        ))
        # terminal needs_human current gen suppresses cr 7
        store.claim(Ticket(
            work_key="ci-fix:suppress:1", provider="p", repo_key=repo.key, kind="ci-fix", number=7,
            cr_number=7, source_branch="feature/e", attempt=1, status="needs_human", cr_reset_generation=0,
        ))
        # local done review for h6 also suppress (both remote and local)
        items = scan_reviews(cfg, {repo.key: provider}, store, {repo.key: ref}, repo).items
        numbers = sorted(item.number for item in items)
        assert numbers == [3, 5]
        assert all(item.kind == "review" for item in items)
        assert all(item.head_sha in {"h3", "h5"} for item in items)
    finally:
        store.close()


def test_scan_error_isolation_between_repos(tmp_path: Path):
    cfg = make_config(tmp_path, [{"name": "bad"}, {"name": "good"}])
    bad_repo, good_repo = cfg.repos
    bad_provider = FakeProvider()
    bad_provider.fail_list_issues = True
    good_provider = FakeProvider()
    good_provider.issues = [base_issue(1, labels=("steward:ready",))]
    good_provider.issue_by_number[1] = good_provider.issues[0]
    good_provider.label_events[(1, "steward:ready")] = LabelEvent("evt1", "steward:ready", "alice", "2026-01-02T00:00:00Z")
    store = make_store(tmp_path)
    refs = build_repo_refs(cfg)
    try:
        result = scan(
            cfg,
            {bad_repo.key: bad_provider, good_repo.key: good_provider},
            store,
            kinds={"issue"},
            refs=refs,
        )
        assert result.errors
        assert any("bad" in err or bad_repo.key in err for err in result.errors)
        assert [item.number for item in result.items] == [1]
        assert result.items[0].repo_key == good_repo.key
    finally:
        store.close()


def test_reconcile_stop_labels_terminal_sibling_timeout_observe_removed(tmp_path: Path):
    cfg = make_config(tmp_path, [{"name": "r", "required_checks": ("test",), "waiting_ci_timeout_seconds": 60}])
    repo = cfg.repos[0]
    provider = FakeProvider()
    provider.crs[1] = ChangeRequest(
        1, "T", "", "open", True, "steward/a", "main", "sha1", labels=("steward:skip",), is_fork=False
    )
    store = make_store(tmp_path)
    ref = make_ref(repo)
    publisher = FakePublisher()
    try:
        waiting = Ticket(
            work_key="issue:skip-me", provider="p", repo_key=repo.key, kind="issue", number=1,
            cr_number=1, source_branch="steward/a", published_head_sha="sha1", published_at=utc(-10),
            status="waiting_ci",
        )
        store.claim(waiting)
        reconcile_waiting_ci(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        assert store.get(waiting.work_key).status == "needs_human"  # type: ignore[union-attr]
        assert any(c[0] == "needs_human" for c in publisher.calls)

        # terminal sibling current generation moves parent to needs_human
        provider.crs[2] = ChangeRequest(2, "T2", "", "open", True, "steward/b", "main", "sha2", is_fork=False)
        parent = Ticket(
            work_key="issue:sibling", provider="p", repo_key=repo.key, kind="issue", number=2,
            cr_number=2, source_branch="steward/b", published_head_sha="sha2", published_at=utc(-10),
            status="waiting_ci",
        )
        store.claim(parent)
        store.claim(Ticket(
            work_key="review:bad", provider="p", repo_key=repo.key, kind="review", number=2,
            cr_number=2, head_sha="sha2", status="needs_human", cr_reset_generation=0,
        ))
        reconcile_waiting_ci(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        assert store.get(parent.work_key).status == "needs_human"  # type: ignore[union-attr]

        # timeout with pending/no checks -> needs_human
        provider.crs[3] = ChangeRequest(3, "T3", "", "open", True, "steward/c", "main", "sha3", is_fork=False)
        provider.checks[(3, "sha3")] = aggregate_checks([], complete=True)
        old = Ticket(
            work_key="issue:timeout", provider="p", repo_key=repo.key, kind="issue", number=3,
            cr_number=3, source_branch="steward/c", published_head_sha="sha3", published_at=utc(-500),
            status="waiting_ci",
        )
        store.claim(old)
        reconcile_waiting_ci(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        assert store.get(old.work_key).status == "needs_human"  # type: ignore[union-attr]

        # observe repo leaves waiting intact and performs no writes
        cfg_observe = make_config(tmp_path / "obs", [{"name": "r", "mode": "observe", "required_checks": ()}])
        repo_obs = cfg_observe.repos[0]
        provider.crs[4] = ChangeRequest(4, "T4", "", "open", True, "steward/d", "main", "sha4", is_fork=False)
        obs_ticket = Ticket(
            work_key="issue:observe", provider="p", repo_key=repo_obs.key, kind="issue", number=4,
            cr_number=4, source_branch="steward/d", published_head_sha="sha4", published_at=utc(-10),
            status="waiting_ci", notification_pending=True,
        )
        store.claim(obs_ticket)
        before_calls = len(publisher.calls)
        reconcile_waiting_ci(cfg_observe, {repo_obs.key: provider}, store, {repo_obs.key: ref}, publisher)
        after = store.get(obs_ticket.work_key)
        assert after is not None and after.status == "waiting_ci" and after.notification_pending is True
        assert len(publisher.calls) == before_calls

        # removed repo -> superseded locally, clear notification_pending, no provider writes
        removed = Ticket(
            work_key="issue:removed", provider="p", repo_key="p:github.com/o/gone", kind="issue",
            number=9, status="waiting_ci", notification_pending=True,
        )
        store.claim(removed)
        reconcile_waiting_ci(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        after_removed = store.get(removed.work_key)
        assert after_removed is not None
        assert after_removed.status == "superseded"
        assert after_removed.notification_pending is False
    finally:
        store.close()


def test_run_due_retry_wait_green_tracking_pending_and_kinds_filter(tmp_path: Path):
    cfg = make_config(tmp_path, [{"name": "r", "required_checks": ("test",), "max_retries": 2}])
    repo = cfg.repos[0]
    provider = FakeProvider()
    cr = ChangeRequest(
        1, "T", "", "open", True, "steward/a", "main", "sha1", is_fork=False, author="steward-bot"
    )
    provider.crs[1] = cr
    green = aggregate_checks([Check("test", "success", "pass")], complete=True, required_checks=("test",))
    pending = aggregate_checks([Check("test", "queued", "pending")], complete=True, required_checks=("test",))
    failing = aggregate_checks([Check("test", "failure", "fail")], complete=True, required_checks=("test",))
    provider.checks[(1, "sha1")] = green
    store = make_store(tmp_path)
    ref = make_ref(repo)
    publisher = FakePublisher()
    try:
        base = Ticket(
            work_key="issue:base", provider="p", repo_key=repo.key, kind="issue", number=1,
            cr_number=1, source_branch="steward/a", target_branch="main", head_sha="sha1",
            published_head_sha="sha1", published_at=utc(-100), status="waiting_ci",
        )
        store.claim(base)
        # green checks during due retry -> superseded + tracking_only ci-wait in same logical step
        retry_green = Ticket(
            work_key="ci-fix:" + repo.key + ":1:2", provider="p", repo_key=repo.key, kind="ci-fix",
            number=1, cr_number=1, source_branch="steward/a", target_branch="main", head_sha="sha1",
            attempt=2, origin_kind="issue", status="retry_wait", next_retry_at=utc(-10),
            cr_reset_generation=0, owner=None,
        )
        assert store.claim(retry_green).outcome == "claimed"
        result = run_due_retry_wait(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        assert store.get(retry_green.work_key).status == "superseded"  # type: ignore[union-attr]
        tracking = store.list_tickets(repo_key=repo.key, tracking_only=True)
        assert len(tracking) == 1
        assert tracking[0].status == "waiting_ci"
        assert tracking[0].kind == "issue"
        assert tracking[0].attempt == 0
        assert tracking[0].tracking_only is True
        assert "ci-wait:" in tracking[0].work_key

        # pending checks -> bounded retry_wait same attempt, then needs_human at max_retries
        provider.crs[2] = replace(cr, number=2, source_branch="steward/b")
        provider.checks[(2, "sha1")] = pending
        retry_pending = Ticket(
            work_key="ci-fix:" + repo.key + ":2:2", provider="p", repo_key=repo.key, kind="ci-fix",
            number=2, cr_number=2, source_branch="steward/b", target_branch="main", head_sha="sha1",
            attempt=2, origin_kind="issue", status="retry_wait", next_retry_at=utc(-10),
            retry_count=0, max_retries=2, cr_reset_generation=0,
        )
        store.claim(retry_pending)
        # need local published base for CR2
        store.claim(Ticket(
            work_key="issue:base2", provider="p", repo_key=repo.key, kind="issue", number=2,
            cr_number=2, source_branch="steward/b", target_branch="main", head_sha="sha1",
            published_head_sha="sha1", published_at=utc(-100), status="waiting_ci",
        ))
        run_due_retry_wait(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        updated = store.get(retry_pending.work_key)
        assert updated.status == "retry_wait"
        assert updated.attempt == 2
        assert updated.retry_count == 1
        assert updated.next_retry_at is not None and updated.next_retry_at > utc(0)
        # expire next_retry_at again -> retry_count reaches max -> needs_human
        store.update(replace(updated, next_retry_at=utc(-10)))
        run_due_retry_wait(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        final = store.get(retry_pending.work_key)
        assert final.status == "needs_human"

        # failing checks -> due retry claimed and returned as item
        provider.crs[3] = replace(cr, number=3, source_branch="steward/c")
        provider.checks[(3, "sha1")] = failing
        store.claim(Ticket(
            work_key="issue:base3", provider="p", repo_key=repo.key, kind="issue", number=3,
            cr_number=3, source_branch="steward/c", target_branch="main", head_sha="sha1",
            published_head_sha="sha1", published_at=utc(-100), status="waiting_ci",
        ))
        retry_fail = Ticket(
            work_key="ci-fix:" + repo.key + ":3:2", provider="p", repo_key=repo.key, kind="ci-fix",
            number=3, cr_number=3, source_branch="steward/c", target_branch="main", head_sha="sha1",
            attempt=2, origin_kind="issue", status="retry_wait", next_retry_at=utc(-10),
            cr_reset_generation=0,
        )
        store.claim(retry_fail)
        result_fail = run_due_retry_wait(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        assert [item.work_key for item in result_fail.items] == [retry_fail.work_key]
        assert store.get(retry_fail.work_key).status == "running"  # type: ignore[union-attr]

        # kinds filter prevents unrelated retry execution
        provider.crs[4] = replace(cr, number=4, source_branch="steward/d")
        provider.checks[(4, "sha1")] = failing
        store.claim(Ticket(
            work_key="issue:base4", provider="p", repo_key=repo.key, kind="issue", number=4,
            cr_number=4, source_branch="steward/d", target_branch="main", head_sha="sha1",
            published_head_sha="sha1", published_at=utc(-100), status="waiting_ci",
        ))
        retry_retro = Ticket(
            work_key="ci-fix:" + repo.key + ":4:2", provider="p", repo_key=repo.key, kind="ci-fix",
            number=4, cr_number=4, source_branch="steward/d", target_branch="main", head_sha="sha1",
            attempt=2, origin_kind="issue", status="retry_wait", next_retry_at=utc(-10),
            cr_reset_generation=0,
        )
        store.claim(retry_retro)
        filtered = run_due_retry_wait(
            cfg, {repo.key: provider}, store, {repo.key: ref}, publisher, kinds={"retro"}
        )
        assert filtered.items == []
        assert store.get(retry_retro.work_key).status == "retry_wait"  # type: ignore[union-attr]
    finally:
        store.close()


def test_reconcile_closes_failed_parent_and_waits_for_required_grace(tmp_path: Path):
    cfg = make_config(tmp_path, [{"name": "r", "required_checks": ("test",), "waiting_ci_timeout_seconds": 60, "ready_grace_seconds": 60}])
    repo = cfg.repos[0]
    provider = FakeProvider()
    provider.crs[1] = ChangeRequest(1, "T", "", "open", True, "steward/a", "main", "sha1", is_fork=False)
    provider.checks[(1, "sha1")] = aggregate_checks([Check("test", "failure", "fail")], complete=True, required_checks=("test",))
    store = make_store(tmp_path)
    ref = make_ref(repo)
    publisher = FakePublisher()
    try:
        parent = Ticket(
            work_key="issue:failed-parent", provider="p", repo_key=repo.key, kind="issue", number=1,
            cr_number=1, source_branch="steward/a", published_head_sha="sha1", published_at=utc(-10),
            status="waiting_ci",
        )
        store.claim(parent)
        reconcile_waiting_ci(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        assert store.get(parent.work_key).status == "done"  # type: ignore[union-attr]

        # Complete overall pass but required check does not pass -> not done, timeout applies.
        provider.checks[(1, "sha1")] = aggregate_checks(
            [Check("other", "success", "pass"), Check("test", "skipped", "skip")],
            complete=True,
            required_checks=("test",),
        )
        green_parent = Ticket(
            work_key="ci-fix:required-parent", provider="p", repo_key=repo.key, kind="ci-fix", number=1,
            cr_number=1, source_branch="steward/a", published_head_sha="sha1", published_at=utc(-10),
            attempt=1, status="waiting_ci",
        )
        store.claim(green_parent)
        reconcile_waiting_ci(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        assert store.get(green_parent.work_key).status == "waiting_ci"  # type: ignore[union-attr]
        store.update(replace(store.get(green_parent.work_key), published_at=utc(-100)))
        reconcile_waiting_ci(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        assert store.get(green_parent.work_key).status == "needs_human"  # type: ignore[union-attr]
    finally:
        store.close()


def test_gitea_unexplained_update_is_allowed_only_when_content_hash_matches(tmp_path: Path):
    from steward.validation import ValidationContext, validate_write

    cfg = make_config(tmp_path, [{"name": "r"}])
    repo = cfg.repos[0]
    provider = FakeProvider()
    issue = base_issue(7, labels=("steward:ready",))
    provider.issue_by_number[7] = issue
    provider.label_events[(7, "steward:ready")] = LabelEvent("evt", "steward:ready", "alice", "2026-01-01T00:00:00Z")
    provider.edits[7] = EditProvenance(supported=False, unexplained_update=True)
    ticket = Ticket(
        work_key="issue:gitea", provider="p", repo_key=repo.key, kind="issue", number=7,
        authorized_by="alice", authorized_at="2026-01-01T00:00:00Z",
        authorized_content_hash=content_hash(issue.title, issue.body),
    )
    ctx = ValidationContext(
        operation="issue", provider=provider, repo=repo, ref=make_ref(repo),
        ticket=ticket, issue=issue,
    )
    assert validate_write(ctx).ok is True
    changed = replace(issue, body="mutated")
    ctx2 = ValidationContext(
        operation="issue", provider=provider, repo=repo, ref=make_ref(repo),
        ticket=ticket, issue=changed,
    )
    assert validate_write(ctx2).ok is False


def test_closed_cr_supersedes_ready_and_review_siblings(tmp_path: Path):
    cfg = make_config(tmp_path, [{"name": "r"}])
    repo = cfg.repos[0]
    provider = FakeProvider()
    provider.crs[1] = ChangeRequest(1, "T", "", "closed", True, "steward/a", "main", "sha1", is_fork=False, merged=True)
    store = make_store(tmp_path)
    ref = make_ref(repo)
    publisher = FakePublisher()
    try:
        parent = Ticket(
            work_key="issue:closed-parent", provider="p", repo_key=repo.key, kind="issue", number=1,
            cr_number=1, source_branch="steward/a", published_head_sha="sha1", published_at=utc(-10),
            head_sha="sha1", status="waiting_ci",
        )
        store.claim(parent)
        ready = Ticket(
            work_key="ready:closed-parent", provider="p", repo_key=repo.key, kind="ready", number=1,
            cr_number=1, source_branch="steward/a", head_sha="sha1", status="queued",
        )
        review = Ticket(
            work_key="review:closed-parent", provider="p", repo_key=repo.key, kind="review", number=1,
            cr_number=1, source_branch="steward/a", head_sha="sha1", status="queued",
        )
        assert store.claim(ready).outcome == "claimed"
        assert store.claim(review).outcome == "claimed"
        reconcile_waiting_ci(cfg, {repo.key: provider}, store, {repo.key: ref}, publisher)
        assert store.get(parent.work_key).status == "done"  # type: ignore[union-attr]
        assert store.get(ready.work_key).status == "superseded"  # type: ignore[union-attr]
        assert store.get(review.work_key).status == "superseded"  # type: ignore[union-attr]
    finally:
        store.close()


# --- dependency-update review scanner (dep-review spec §6.1) ---


def _dep_repo_config(tmp_path: Path, *, mode: str = "draft-pr", allowed_authors=()):
    return make_config(
        tmp_path,
        [
            {
                "name": "r",
                "mode": mode,
                "review": True,
                "review_draft": False,
                "allowed_authors": tuple(allowed_authors),
                "dependency_review": DependencyReviewConfig(
                    authors="upgrade-bots", bot_logins=("dependabot[bot]",)
                ),
            }
        ],
    )


def _bot_cr(number: int, head: str, *, author="dependabot[bot]", is_fork=False, branch=None):
    return ChangeRequest(
        number, f"bump {number}", "", "open", False, branch or f"dependabot/{number}", "main", head,
        is_fork=is_fork, author=author,
    )


def test_dep_review_scan_selects_bot_prs_and_classifies(tmp_path: Path):
    cfg = _dep_repo_config(tmp_path, allowed_authors=("alice",))
    repo = cfg.repos[0]
    provider = FakeProvider()
    provider.crs = {
        1: _bot_cr(1, "h1"),                                    # dependency: go.mod + go.sum
        2: _bot_cr(2, "h2", is_fork=True),                       # fork: excluded
        3: _bot_cr(3, "h3", author="alice"),                     # human: not a bot author
        4: _bot_cr(4, "h4"),                                    # not-dependency: source only
        5: _bot_cr(5, "h5"),                                    # not-dependency: workflow only
        6: _bot_cr(6, "h6"),                                    # already done locally
        7: _bot_cr(7, "h7"),                                    # remote marker exists
        8: _bot_cr(8, "h8"),                                    # mixed: go.mod + src
        9: _bot_cr(9, "h9", author="alice"),                     # human in allowed_authors but not bot list
    }
    provider.cr_files = {
        1: ["go.mod", "go.sum"],
        2: ["go.mod"],
        3: ["go.mod"],
        4: ["src/a.go"],
        5: [".github/workflows/ci.yml"],
        6: ["go.mod"],
        7: ["go.mod"],
        8: ["go.mod", "src/a.go"],
        9: ["go.mod"],
    }
    provider.files_at_ref = {("go.mod", "h1"): b"module x\n", ("go.mod", "h8"): b"module x\n"}
    provider.reviews[7] = [
        {"author": "steward-bot", "head": "h7", "body": "<!-- steward:dep-review head=h7 verdict=compatible -->"},
        {"author": "eve", "head": "h7", "body": "<!-- steward:dep-review head=h7 verdict=compatible -->"},
    ]
    store = make_store(tmp_path)
    ref = make_ref(repo)
    try:
        store.claim(Ticket(
            work_key="dep-review:done:6", provider="p", repo_key=repo.key, kind="dep-review", number=6,
            cr_number=6, source_branch="dependabot/6", head_sha="h6", status="done", cr_reset_generation=0,
        ))
        items = scan_dependency_reviews(cfg, {repo.key: provider}, store, {repo.key: ref}, repo).items
        numbers = sorted(item.number for item in items)
        assert numbers == [1, 8], numbers
        by_number = {item.number: item for item in items}
        for item in items:
            assert item.kind == "dep-review"
            assert item.work_key == f"dep-review:{repo.key}:{item.number}:{item.head_sha}"
            assert item.finding["cr"]["author"] == "dependabot[bot]"
        assert by_number[1].finding["classification"] == "dependency"
        assert by_number[1].finding["manifest_paths"] == ["go.mod"]
        assert by_number[8].finding["classification"] == "mixed"
        # No manifest is fetched for classification; selection is files-only.
        assert all(call[0] != "get_file_at_ref" for call in provider.calls)
    finally:
        store.close()


def test_dep_review_scan_observe_mode_creates_no_ticket(tmp_path: Path):
    cfg = _dep_repo_config(tmp_path, mode="observe")
    repo = cfg.repos[0]
    provider = FakeProvider()
    provider.crs = {1: _bot_cr(1, "h1")}
    provider.cr_files = {1: ["go.mod"]}
    store = make_store(tmp_path)
    ref = make_ref(repo)
    try:
        items = scan_dependency_reviews(cfg, {repo.key: provider}, store, {repo.key: ref}, repo).items
        assert items == []
    finally:
        store.close()


def test_dep_review_scan_requires_enabled_and_bot_list(tmp_path: Path):
    cfg = make_config(tmp_path, [{"name": "r", "review": True, "allowed_authors": ("alice",)}])
    repo = cfg.repos[0]
    provider = FakeProvider()
    provider.crs = {1: _bot_cr(1, "h1", author="alice")}
    provider.cr_files = {1: ["go.mod"]}
    store = make_store(tmp_path)
    ref = make_ref(repo)
    try:
        # No dependency_review block: the scanner is a no-op even though the
        # author is allowlisted for ordinary review and touches only manifests.
        assert scan_dependency_reviews(cfg, {repo.key: provider}, store, {repo.key: ref}, repo).items == []
        # Registered in the dispatcher under its own kind.
        from steward.scan import _SCAN_BY_KIND

        assert _SCAN_BY_KIND["dep-review"] is scan_dependency_reviews
    finally:
        store.close()
