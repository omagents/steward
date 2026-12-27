from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from steward.config import (
    AgentConfig,
    Config,
    EgressProxyConfig,
    LabelConfig,
    ProviderConfig,
    RepoConfig,
    RetroConfig,
    ServerConfig,
    StorageConfig,
)
from steward.maintenance import (
    collect_janitor_candidates,
    collect_security_findings,
    is_triage_only_finding,
)
from steward.pi_rpc import WorkerResult
from steward.publish import PublishResult, parse_review_output
from steward.retro import apply_retro_guard, parse_retro_output, run_retro_once
from steward.sandbox import CommandResult, PatchSet, parse_patch_text
from steward.state import PublishOutcome
from steward.store import SqliteStore, Ticket


class FakeRunner:
    def __init__(self, response=None, exc=None) -> None:
        self.response = response
        self.exc = exc
        self.calls = []

    def run(self, argv, **kwargs):
        self.calls.append(list(argv))
        if self.exc is not None:
            raise self.exc
        return self.response or CommandResult(0, b"{}", b"", False, False)


def make_config(tmp_path: Path, *, observe: bool = False) -> Config:
    provider = ProviderConfig(name="p", type="github", url="https://github.com", token="scm-canary-token")
    repo = RepoConfig(
        url="https://github.com/o/r",
        provider="p",
        language="python",
        mode="observe" if observe else "draft-pr",
        required_checks=("test",) if not observe else (),
        labels=LabelConfig(),
        ready_grace_seconds=60,
        max_prompt_bytes=16000,
    )
    return Config(
        version=1,
        server=ServerConfig(state_dir=str(tmp_path)),
        storage=StorageConfig(sqlite_path=str(tmp_path / "state.db")),
        providers=(provider,),
        agent=AgentConfig(image="img@sha256:" + "a" * 64, sandbox="podman"),
        egress_proxy=EgressProxyConfig(
            socket_path=str(tmp_path / "egress.sock"),
            model_upstream_url="https://api.openai.com",
            model_upstream_token="model-canary-token",
        ),
        retro=RetroConfig(enabled=True, target_repo=f"p:github.com/o/r", interval_days=7),
        repos=(repo,),
    )


class FakeWorkspaces:
    def __init__(self, root: Path, patch: PatchSet | None = None) -> None:
        self.root = root
        self.patch = patch or PatchSet("", (), 0, 0)
        self.last_base_sha = "base-sha"
        self.extracted = False

    def prepare_empty_workspace(self, work_key: str) -> Path:
        path = self.root / work_key.replace(":", "_")
        path.mkdir(parents=True, exist_ok=True)
        return path

    def extract_patch(self, workspace: Path, base_sha: str) -> PatchSet:
        self.extracted = True
        return self.patch


class FakeWorker:
    def __init__(self, payload: str, *, exit_code: int = 0, timed_out: bool = False) -> None:
        self.payload = payload
        self.exit_code = exit_code
        self.timed_out = timed_out
        self.prompts: list[str] = []

    def run(self, workspace: Path, prompt: str, artifact_dir: Path, **kwargs):
        self.prompts.append(prompt)
        artifact_dir.mkdir(parents=True, exist_ok=True)
        stdout = artifact_dir / "stdout.log"
        stdout.write_text(self.payload)
        return WorkerResult(
            exit_code=self.exit_code,
            timed_out=self.timed_out,
            duration_seconds=0.0,
            stdout_path=stdout,
            stderr_path=artifact_dir / "stderr.log",
        )


class FakePublisher:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def finalize_retro(self, ticket, **kwargs):
        self.calls.append(("finalize_retro", ticket.work_key, kwargs))
        return PublishResult(
            PublishOutcome.published, "", branch="steward/retro-1", number=11, head_sha="retrohead"
        )


def make_store(tmp_path: Path) -> SqliteStore:
    st = SqliteStore(str(tmp_path / "state.db"))
    st.migrate()
    return st


def test_maintenance_discovery_outcomes_fail_closed(tmp_path: Path):
    repo = make_config(tmp_path).repos[0]
    unavailable_missing = collect_security_findings(
        repo, tmp_path, runner=FakeRunner(exc=FileNotFoundError("patchbot"))
    )
    assert unavailable_missing.status == "unavailable"
    unavailable_nonzero = collect_security_findings(
        repo, tmp_path, runner=FakeRunner(CommandResult(2, b"", b"boom", False, False))
    )
    assert unavailable_nonzero.status == "unavailable"
    unavailable_json = collect_security_findings(
        repo, tmp_path, runner=FakeRunner(CommandResult(0, b"not json", b"", False, False))
    )
    assert unavailable_json.status == "unavailable"
    clean = collect_security_findings(
        repo, tmp_path, runner=FakeRunner(CommandResult(0, b'{"findings":[]}', b"", False, False))
    )
    assert clean.status == "clean" and clean.findings == []
    found = collect_security_findings(
        repo,
        tmp_path,
        runner=FakeRunner(CommandResult(0, b'{"findings":[{"ecosystem":"pypi","package":"x","advisory":"A"}]}', b"", False, False)),
    )
    assert found.status == "found" and len(found.findings) == 1
    invalid_shape = collect_security_findings(
        repo, tmp_path, runner=FakeRunner(CommandResult(0, b'{"findings":"bad"}', b"", False, False))
    )
    assert invalid_shape.status == "unavailable"

    jan_missing = collect_janitor_candidates(
        repo, tmp_path, "main", runner=FakeRunner(exc=FileNotFoundError("ddslop"))
    )
    assert jan_missing.status == "unavailable"
    jan_clean = collect_janitor_candidates(
        repo, tmp_path, "main", runner=FakeRunner(CommandResult(0, b"[]", b"", False, False))
    )
    assert jan_clean.status == "clean"
    jan_found = collect_janitor_candidates(
        repo,
        tmp_path,
        "main",
        runner=FakeRunner(CommandResult(0, b'[{"path":"a.py","reason":"dup"}]', b"", False, False)),
    )
    assert jan_found.status == "found"
    assert len(jan_found.items[0]["fingerprint"]) == 64
    assert is_triage_only_finding({"triage_only": True})
    assert is_triage_only_finding({"dependency_bump_only": True})
    assert not is_triage_only_finding({"fix_type": "code"})


def test_retro_output_parser_is_strict():
    assert parse_retro_output('{"action":"no_change","summary":"ok"}').action == "no_change"
    mem = parse_retro_output(
        '{"action":"memory","memory":{"scope":"repo","content":"hint"},"summary":"ok"}'
    )
    assert mem.action == "memory" and mem.memory["content"] == "hint"
    assert parse_retro_output('{"action":"patch","memory":null,"summary":"p"}').action == "patch"
    for bad in [
        "not json",
        "[]",
        '{"action":"memory"}',
        '{"action":"patch","memory":{"content":"x"}}',
        '{"action":"no_change","memory":{"content":"x"}}',
        '{"action":"patch","memory":{"content":"x"}}',
        '{"action":"other"}',
    ]:
        with pytest.raises(ValueError):
            parse_retro_output(bad)


def test_apply_retro_guard_allows_only_prompts_and_docs():
    assert apply_retro_guard(["prompts/retro.md", "docs/guide.md"]) == []
    for bad in [
        "config/steward.yaml",
        "src/steward/core.py",
        "tests/test_core.py",
        ".github/workflows/ci.yml",
        "pyproject.toml",
        "docs/CODEOWNERS",
        "docs/../AGENTS.md",
        "AGENTS.md",
    ]:
        assert apply_retro_guard([bad]), bad


def test_retro_no_change_memory_and_patch_flows(tmp_path: Path):
    cfg = make_config(tmp_path)
    store = make_store(tmp_path)
    try:
        # NO_CHANGE -> done, no PR
        workspaces = FakeWorkspaces(tmp_path / "ws1")
        worker = FakeWorker('{"action":"no_change","summary":"nothing"}')
        publisher = FakePublisher()
        summary = run_retro_once(cfg, {}, store, workspaces, worker, publisher, now=1000000)
        assert summary.completed == 1
        assert publisher.calls == []
        tickets = store.list_tickets(kind="retro")
        assert tickets and tickets[0].status == "done"

        # memory action -> pending memory stored, done, not injected
        workspaces2 = FakeWorkspaces(tmp_path / "ws2")
        worker2 = FakeWorker(
            '{"action":"memory","memory":{"scope":"repo","kind":"note","content":"remember this hint","tags":["a"],"confidence":0.8},"summary":"m"}'
        )
        publisher2 = FakePublisher()
        summary2 = run_retro_once(cfg, {}, store, workspaces2, worker2, publisher2, now=1000000 + 7 * 86400)
        assert summary2.completed == 1
        pending = store.memory_list(pending=True)
        assert len(pending) == 1 and pending[0].approved is False and pending[0].content == "remember this hint"
        assert "model-canary-token" not in worker2.prompts[0]
        assert "scm-canary-token" not in worker2.prompts[0]
        assert "remember this hint" not in worker2.prompts[0]  # pending not injected
        # bounded history/memory no tokens in prompt
        assert "Memory summary" in worker2.prompts[0]

        # patch action touching protected path rejected
        bad_patch = parse_patch_text(
            "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n"
            "--- a/.github/workflows/ci.yml\n+++ b/.github/workflows/ci.yml\n@@\n+x\n"
        )
        workspaces_bad = FakeWorkspaces(tmp_path / "ws3", patch=bad_patch)
        worker_bad = FakeWorker('{"action":"patch","summary":"change ci"}')
        publisher_bad = FakePublisher()
        summary_bad = run_retro_once(
            cfg, {}, store, workspaces_bad, worker_bad, publisher_bad, now=1000000 + 14 * 86400
        )
        assert summary_bad.needs_human == 1
        assert publisher_bad.calls == []

        # valid patch action -> published -> waiting_ci
        good_patch = parse_patch_text(
            "diff --git a/prompts/retro.md b/prompts/retro.md\n"
            "--- a/prompts/retro.md\n+++ b/prompts/retro.md\n@@\n+updated guideline\n"
        )
        workspaces_good = FakeWorkspaces(tmp_path / "ws4", patch=good_patch)
        worker_good = FakeWorker('{"action":"patch","summary":"update prompt"}')
        publisher_good = FakePublisher()
        summary_good = run_retro_once(
            cfg, {}, store, workspaces_good, worker_good, publisher_good, now=1000000 + 21 * 86400
        )
        assert summary_good.completed == 1
        assert publisher_good.calls
        latest = store.list_tickets(kind="retro")[-1]
        assert latest.status == "waiting_ci"
        assert latest.cr_number == 11
        assert latest.published_head_sha == "retrohead"

        # patch action with empty workspace diff rejected
        workspaces_empty = FakeWorkspaces(tmp_path / "ws5")
        worker_empty = FakeWorker('{"action":"patch","summary":"no diff"}')
        summary_empty = run_retro_once(
            cfg, {}, store, workspaces_empty, FakeWorker('{"action":"patch","summary":"no diff"}'),
            FakePublisher(), now=1000000 + 28 * 86400,
        )
        assert summary_empty.needs_human == 1
        # invalid JSON rejected
        summary_invalid = run_retro_once(
            cfg, {}, store, FakeWorkspaces(tmp_path / "ws6"), FakeWorker("not json"),
            FakePublisher(), now=1000000 + 35 * 86400,
        )
        assert summary_invalid.needs_human == 1
    finally:
        store.close()


def test_retro_observe_target_is_api_only_noop(tmp_path: Path):
    cfg = make_config(tmp_path, observe=True)
    store = make_store(tmp_path / "obs")
    try:
        summary = run_retro_once(
            cfg, {}, store, FakeWorkspaces(tmp_path / "wsobs"), FakeWorker('{"action":"no_change"}'),
            FakePublisher(), now=1000000,
        )
        assert summary.to_dict() == {
            "scanned": 0,
            "claimed": 0,
            "completed": 0,
            "needs_human": 0,
            "observe": 0,
            "errors": [],
        }
        assert store.list_tickets(kind="retro") == []
    finally:
        store.close()
