from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from steward.config import AgentConfig, RepoConfig
from steward.gitops import GitOperationError, build_askpass_script, daemon_git_env, prepare_git_network_env
from steward.prompts import load_template
from steward.providers.base import ProviderError, SCMProvider
from steward.sandbox import (
    CommandResult,
    PatchSet,
    SandboxError,
    SandboxProfile,
    WorkspaceManager,
    parse_patch_text,
    safe_read_regular_file,
)
from steward.models import ProviderUser, RepoRef
from steward.pi_rpc import PiRpcError, PiRpcWorker, WorkerResult


def default_agent(**overrides) -> AgentConfig:
    kwargs = dict(
        image="registry.example.com/worker@sha256:" + "b" * 64,
        container_uid=10001,
        container_gid=10001,
        max_patch_bytes=1024,
        max_worker_output_bytes=4096,
        timeout_seconds=5,
    )
    kwargs.update(overrides)
    return AgentConfig(**kwargs)


class FakeRunner:
    def __init__(self, responses: list[CommandResult] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.responses = list(responses or [])

    def run(
        self,
        argv,
        *,
        env=None,
        input_bytes=None,
        timeout=None,
        max_stdout_bytes=None,
        cwd=None,
        **kwargs,
    ) -> CommandResult:
        self.calls.append(
            {
                "argv": list(argv),
                "env": dict(env or {}),
                "input": input_bytes,
                "timeout": timeout,
                "max_stdout_bytes": max_stdout_bytes,
                "cwd": cwd,
            }
        )
        if self.responses:
            return self.responses.pop(0)
        return CommandResult(0, b"", b"", False, False)


class FakeGitProvider(SCMProvider):
    type_name = "github"
    capabilities = frozenset()

    def __init__(self, token: str = "ghs_dynamic_canary_token", *, fail: bool = False) -> None:
        super().__init__(name="github", url="https://github.com", token=None)
        self.dynamic = token
        self.fail = fail
        self.credential_calls = 0

    @classmethod
    def parse_repo_url(cls, url: str) -> tuple[str, str]:
        return "github.com", "o/r"

    def check_auth(self) -> ProviderUser:
        return ProviderUser("bot")

    def active_secrets(self):
        return ("private-key", self.dynamic)

    def get_git_credentials(self, repo: RepoRef) -> tuple[str, str]:
        self.credential_calls += 1
        return "x-access-token", self.dynamic


def make_profile(tmp_path: Path, profile: str = "podman", agent: AgentConfig | None = None) -> SandboxProfile:
    return SandboxProfile(
        profile=profile,
        agent=agent or default_agent(),
        state_dir=tmp_path / "state",
        workspace_root=tmp_path / "workspaces",
        egress_socket_path=tmp_path / "state" / "run" / "egress.sock",
    )


def test_sandbox_profile_labels_mounts_env_and_modes(tmp_path: Path):
    agent = default_agent()
    profile = make_profile(tmp_path, "podman", agent)
    ticket = "issue:github:github.com/o/r:7"
    labels = profile.label_args(ticket=ticket, role="pi")
    joined = " ".join(labels)
    assert "steward.managed=true" in joined
    assert f"steward.state_dir_hash={profile.state_dir_hash}" in joined
    assert f"steward.ticket={ticket}" in joined
    assert "steward.role=pi" in joined

    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/run/steward/home",
        "STEWARD_MODEL_PROXY_URL": "http://127.0.0.1:18765",
        "STEWARD_MODEL_PROXY_TOKEN": "scoped-token",
    }
    argv = profile.build_container_argv(
        image=agent.image,
        container_name="steward-test",
        workspace=tmp_path / "workspaces" / "task",
        command=["pi", "--mode", "rpc"],
        env=env,
        ticket=ticket,
        role="pi",
        mount_socket=True,
        read_only_image=False,
    )
    text_argv = " ".join(argv)
    assert "--network=none" in argv
    assert "--user" in argv and f"{agent.container_uid}:{agent.container_gid}" in argv
    assert "--label" in argv
    assert "steward.managed=true" in text_argv
    assert "steward.state_dir_hash=" in text_argv
    assert "steward.ticket=" + ticket in text_argv
    assert "steward.role=pi" in text_argv
    assert "scoped-token" not in text_argv  # scoped token comes from runner env, never argv
    assert "ghs_" not in text_argv
    assert "sk-" not in text_argv
    # daemon state dir is never mounted as a directory; only the fresh per-task
    # workspace (repo/cache/tmp/home) and the egress socket are mounted
    mounts = [argv[i + 1] for i, value in enumerate(argv) if value == "--mount"]
    mount_text = " ".join(mounts)
    assert f"source={tmp_path / 'state'}," not in mount_text
    assert "state.db" not in mount_text
    assert any("workspaces" in mount for mount in mounts)
    # root and extraction repo mounts stay read-only; the fresh per-task home
    # is writable because Pi needs its own state directory (trust/lock files).
    assert any("destination=/work/repo,rw" in mount for mount in mounts)
    assert any("destination=/run/steward/home,rw" in mount for mount in mounts)
    assert "-i" in argv
    assert any("egress.sock" in mount for mount in mounts)

    with pytest.raises(SandboxError):
        make_profile(tmp_path, "process", agent).validate_for_mode("draft-pr")
    # observe process profile allowed
    make_profile(tmp_path, "process", agent).validate_for_mode("observe")


def test_workspace_prepare_clone_env_askpass_and_error_redaction(tmp_path: Path):
    provider = FakeGitProvider(token="ghs_secret_dynamic_token")
    repo_cfg = RepoConfig(url="https://github.com/o/r", provider="github", language="python", mode="draft-pr")
    ref = RepoRef("github", "github", "github.com", "o/r", "https://github.com/o/r")
    runner = FakeRunner([CommandResult(0, b"", b"", False, False)])
    profile = make_profile(tmp_path, "podman")
    manager = WorkspaceManager(
        config=None,
        provider=provider,
        repo=repo_cfg,
        ref=ref,
        profile=profile,
        runner=runner,
        podman_bin="podman",
        askpass_dir=tmp_path / "askpass",
    )
    ticket = type(
        "T",
        (),
        {"work_key": "issue:github:github.com/o/r:7", "source_branch": "steward/issue-7-1", "cr_number": None},
    )()
    workspace = manager.prepare_workspace(ticket, branch="steward/issue-7-1", base_branch="main", checkout_ref="")
    assert workspace.is_dir()
    assert (workspace / "repo").is_dir()
    assert (workspace / "cache").is_dir()
    assert (workspace / "tmp").is_dir()
    assert provider.credential_calls == 1
    git_calls = [c for c in runner.calls if "clone" in c["argv"] or "fetch" in c["argv"]]
    assert git_calls
    call = git_calls[0]
    argv_text = " ".join(call["argv"])
    assert "ghs_secret_dynamic_token" not in argv_text
    assert call["env"]["GIT_CONFIG_NOSYSTEM"] == "1"
    assert call["env"]["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert call["env"]["STEWARD_ASKPASS_PASSWORD"] == "ghs_secret_dynamic_token"
    assert call["env"]["GIT_TERMINAL_PROMPT"] == "0"
    askpass = Path(call["env"]["GIT_ASKPASS"])
    assert askpass.exists()
    assert "ghs_secret_dynamic_token" not in askpass.read_text()
    assert stat.S_IMODE(askpass.stat().st_mode) & 0o077 == 0
    # no host global safe.directory config
    assert "safe.directory" not in argv_text

    # failing git clone must redact dynamic token using active_secrets
    failing_runner = FakeRunner(
        [CommandResult(1, b"", b"fatal: authentication failed for ghs_secret_dynamic_token", False, False)]
    )
    manager2 = WorkspaceManager(
        config=None,
        provider=FakeGitProvider(token="ghs_secret_dynamic_token"),
        repo=repo_cfg,
        ref=ref,
        profile=make_profile(tmp_path / "m2", "podman"),
        runner=failing_runner,
        podman_bin="podman",
        askpass_dir=tmp_path / "m2" / "askpass",
    )
    with pytest.raises(GitOperationError) as exc:
        manager2.prepare_workspace(ticket, branch="steward/issue-7-1", base_branch="main")
    assert "ghs_secret_dynamic_token" not in str(exc.value)


def test_askpass_script_only_answers_expected_origin(tmp_path: Path):
    script = build_askpass_script(tmp_path)
    assert "ghs_" not in script.read_text()
    env = {
        **os.environ,
        "STEWARD_ASKPASS_ORIGIN": "https://github.com",
        "STEWARD_ASKPASS_USERNAME": "x-access-token",
        "STEWARD_ASKPASS_PASSWORD": "secret-token",
    }
    ok = subprocess.run(
        [str(script)],
        input="Password for 'https://x-access-token@github.com': ",
        text=True,
        capture_output=True,
        env=env,
    )
    assert ok.returncode == 0
    assert ok.stdout.strip() == "secret-token"
    bad = subprocess.run(
        [str(script)],
        input="Password for 'https://evil.example': ",
        text=True,
        capture_output=True,
        env=env,
    )
    assert bad.returncode != 0


def test_extraction_runs_in_fresh_readonly_container_after_killing_c1(tmp_path: Path):
    agent = default_agent(max_patch_bytes=4096)
    profile = make_profile(tmp_path, "podman", agent)
    patch = b"diff --git a/a.txt b/a.txt\nnew file mode 100644\n--- /dev/null\n+++ b/a.txt\n@@ -0,0 +1 @@\n+hello\n"
    runner = FakeRunner(
        [
            CommandResult(0, b"", b"", False, False),  # podman rm -f C1
            CommandResult(0, patch, b"", False, False),  # C2 extract
        ]
    )
    manager = WorkspaceManager(
        config=None,
        provider=FakeGitProvider(),
        repo=RepoConfig(url="https://github.com/o/r", provider="github", language="python", mode="draft-pr"),
        ref=RepoRef("github", "github", "github.com", "o/r", "https://github.com/o/r"),
        profile=profile,
        runner=runner,
        podman_bin="podman",
    )
    workspace = tmp_path / "task"
    (workspace / "repo").mkdir(parents=True)
    (workspace / "repo" / "hostile").write_text("x")
    patch_set = manager.extract_patch(workspace, "base123", container_name="steward-c1", ticket="issue:k:7")
    assert isinstance(patch_set, PatchSet)
    assert patch_set.files == ("a.txt",)
    assert patch_set.additions == 1 and patch_set.deletions == 0
    assert len(runner.calls) == 2
    rm_call, extract_call = runner.calls
    assert rm_call["argv"][:3] == ["podman", "rm", "-f"]
    assert "steward-c1" in rm_call["argv"]
    argv = extract_call["argv"]
    text_argv = " ".join(argv)
    for needle in [
        "--network=none",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",
        "readonly",
        "GIT_INDEX_FILE=/tmp/index",
        "GIT_OBJECT_DIRECTORY=/tmp/objects",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES=/work/repo/.git/objects",
        "core.fsmonitor=false",
        "diff.external=",
        "core.hooksPath=/dev/null",
        "core.quotepath=false",
        "core.attributesfile=/dev/null",
        "core.excludesfile=/dev/null",
        "--no-textconv",
        "--no-binary",
        "--no-renames",
        "base123",
        "steward.role=extract",
    ]:
        assert needle in text_argv, needle
    assert "egress.sock" not in text_argv
    env = extract_call["env"]
    assert env.get("PATH") == os.environ.get("PATH")
    assert env.get("GIT_INDEX_FILE") == "/tmp/index"
    assert env.get("GIT_OBJECT_DIRECTORY") == "/tmp/objects"
    assert env.get("GIT_ALTERNATE_OBJECT_DIRECTORIES") == "/work/repo/.git/objects"

    # oversize patch stream fails closed
    big_runner = FakeRunner(
        [
            CommandResult(0, b"", b"", False, False),
            CommandResult(0, b"x" * 5000, b"", False, False),
        ]
    )
    manager_big = WorkspaceManager(
        config=None,
        provider=FakeGitProvider(),
        repo=RepoConfig(url="https://github.com/o/r", provider="github", language="python", mode="draft-pr"),
        ref=RepoRef("github", "github", "github.com", "o/r", "https://github.com/o/r"),
        profile=profile,
        runner=big_runner,
        podman_bin="podman",
    )
    with pytest.raises(SandboxError):
        manager_big.extract_patch(workspace, "base123", container_name="steward-c1")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_process_extraction_read_only_repo_captures_untracked_and_committed(tmp_path: Path):
    workspace = tmp_path / "task"
    repo = workspace / "repo"
    (workspace / "cache").mkdir(parents=True)
    (workspace / "tmp").mkdir(parents=True)
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    # simulate worker: modify tracked, commit, plus untracked new regression test
    (repo / "README.md").write_text("changed\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "worker change")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_new.py").write_text("def test_new(): assert True\n")
    # verify extraction uses read-only repo and tmpfs/index outside repo
    before_files = sorted(str(p.relative_to(repo)) for p in repo.rglob("*"))
    profile = make_profile(tmp_path, "process", default_agent(max_patch_bytes=100000))
    manager = WorkspaceManager(
        config=None,
        provider=FakeGitProvider(),
        repo=RepoConfig(url="https://github.com/o/r", provider="github", language="python", mode="observe"),
        ref=RepoRef("github", "github", "github.com", "o/r", "https://github.com/o/r"),
        profile=profile,
        runner=None,
        podman_bin="podman",
    )
    patch_set = manager.extract_patch(workspace, base_sha)
    assert "README.md" in patch_set.files
    assert "tests/test_new.py" in patch_set.files
    assert "test_new" in patch_set.text
    assert "+changed" in patch_set.text
    after_files = sorted(str(p.relative_to(repo)) for p in repo.rglob("*"))
    assert before_files == after_files  # zero writes into repo/


def test_safe_file_handoff_adversarial(tmp_path: Path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET")
    state_db = tmp_path / "state.db"
    state_db.write_text("dbsecret")
    link_zero = tmp_path / "link_zero"
    link_zero.symlink_to("/dev/zero")
    link_state = tmp_path / "link_state"
    link_state.symlink_to(state_db)
    link_secret = tmp_path / "link_secret"
    link_secret.symlink_to(secret)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 2048)

    for path in (link_zero, link_state, link_secret, fifo, big):
        with pytest.raises(SandboxError):
            safe_read_regular_file(path, max_bytes=1024)
    ok = tmp_path / "ok.txt"
    ok.write_text("hello")
    assert safe_read_regular_file(ok, max_bytes=1024) == b"hello"


@pytest.mark.parametrize(
    "patch",
    [
        "diff --git a/.git/config b/.git/config\n--- a/.git/config\n+++ b/.git/config\n@@\n+x\n",
        "diff --git a/../evil b/../evil\n--- a/../evil\n+++ b/../evil\n@@\n+x\n",
        "diff --git a//etc/passwd b//etc/passwd\n--- /etc/passwd\n+++ /etc/passwd\n@@\n+x\n",
        "diff --git a/a b/a\nnew file mode 120000\n--- /dev/null\n+++ b/a\n@@ -0,0 +1 @@\n+/etc/passwd\n",
        "diff --git a/a b/a\nindex 123..456 160000\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n+Subproject commit abc\n",
        "diff --git a/a b/a\nGIT binary patch\nliteral 1\n",
        "diff --git a/a b/a\nBinary files a/a and b/a differ\n",
        "diff --git \"a/a\\tb\" \"b/a\\tb\"\n--- \"a/a\\tb\"\n+++ \"b/a\\tb\"\n@@\n+x\n",
    ],
)
def test_patch_validation_rejects_unsafe_paths_modes_and_binary(patch: str):
    with pytest.raises(SandboxError):
        parse_patch_text(patch, max_bytes=1024 * 1024)


def test_patch_counts_cannot_be_undercounted_by_metadata():
    patch = (
        "diff --git a/x.py b/x.py\n"
        "--- a/x.py\n"
        "+++ b/x.py\n"
        "@@ -1 +1,3 @@\n"
        "-old\n"
        "+new\n"
        "+more\n"
        "+extra\n"
    )
    ps = parse_patch_text(patch, max_bytes=1024 * 1024)
    assert ps.additions == 3 and ps.deletions == 1
    assert ps.files == ("x.py",)


def test_build_argv_flag_verification_and_prompt_via_stdin(tmp_path: Path):
    agent = default_agent()
    profile = make_profile(tmp_path, "podman", agent)
    worker = PiRpcWorker(agent=agent, sandbox=profile, runner=FakeRunner())
    mandatory = {"--mode", "--no-session", "--no-context-files", "--no-extensions", "--no-skills", "--tools"}
    argv = worker.build_argv(read_only=False, supported_flags=mandatory)
    assert argv[0] == "pi"
    for flag in mandatory:
        assert flag in argv
    assert argv[argv.index("--tools") + 1] == "read,write,edit,bash"
    assert "--no-mcp" not in argv
    read_only_argv = worker.build_argv(read_only=True, supported_flags=mandatory | {"--no-mcp"})
    assert "--no-mcp" in read_only_argv
    assert read_only_argv[read_only_argv.index("--tools") + 1] == "read,grep,find,ls"
    with pytest.raises(PiRpcError):
        worker.build_argv(read_only=False, supported_flags=mandatory - {"--no-session"})


def test_pi_rpc_run_artifacts_timeout_and_container_cleanup(tmp_path: Path):
    agent = default_agent(max_worker_output_bytes=2048)
    profile = make_profile(tmp_path, "podman", agent)
    settled = json.dumps({"type": "agent_settled"}) + "\n"
    runner = FakeRunner(
        [
            CommandResult(0, settled.encode(), b"stderr", False, False),
            CommandResult(0, b"", b"", False, False),  # podman rm -f after run
        ]
    )
    worker = PiRpcWorker(agent=agent, sandbox=profile, runner=runner)
    workspace = tmp_path / "task"
    (workspace / "repo").mkdir(parents=True)
    (workspace / "cache").mkdir()
    (workspace / "tmp").mkdir()
    (workspace / "home").mkdir()
    artifact_dir = tmp_path / "artifacts"
    prompt = "SECRET_PROMPT_TEXT_SHOULD_NOT_BE_ARGV"
    result = worker.run(
        workspace,
        prompt,
        artifact_dir,
        env={"PATH": "/usr/bin:/bin", "HOME": "/run/steward/home", "STEWARD_MODEL_PROXY_TOKEN": "scoped"},
    )
    assert isinstance(result, WorkerResult)
    assert result.exit_code == 0
    assert result.timed_out is False
    assert Path(result.stdout_path).exists()
    assert Path(result.stderr_path).exists()
    assert stat.S_IMODE(Path(result.stdout_path).stat().st_mode) & 0o077 == 0
    assert stat.S_IMODE(artifact_dir.stat().st_mode) & 0o077 == 0
    first_call = runner.calls[0]
    assert prompt not in " ".join(first_call["argv"])
    assert first_call["input"] is not None
    assert prompt.encode() in first_call["input"]
    assert json.loads(first_call["input"].splitlines()[0])["type"] == "prompt"
    assert any("rm" in c["argv"] and "-f" in c["argv"] for c in runner.calls)

    # timeout kills podman container forcefully
    timeout_runner = FakeRunner(
        [
            CommandResult(124, b"", b"", True, False),
            CommandResult(0, b"", b"", False, False),
        ]
    )
    timeout_worker = PiRpcWorker(agent=agent, sandbox=profile, runner=timeout_runner)
    result_timeout = timeout_worker.run(workspace, "prompt", artifact_dir, env={"PATH": "/usr/bin:/bin"})
    assert result_timeout.timed_out is True
    assert any("rm" in c["argv"] and "-f" in c["argv"] for c in timeout_runner.calls)

    # budget exceeded kills container and marks result
    budget_runner = FakeRunner(
        [
            CommandResult(0, b"x" * 5000, b"", False, True),
            CommandResult(0, b"", b"", False, False),
        ]
    )
    budget_worker = PiRpcWorker(agent=agent, sandbox=profile, runner=budget_runner)
    result_budget = budget_worker.run(workspace, "prompt", artifact_dir, env={"PATH": "/usr/bin:/bin"})
    assert result_budget.budget_exceeded is True
    assert any("rm" in c["argv"] and "-f" in c["argv"] for c in budget_runner.calls)


def test_container_files_start_forwarder_only_when_socket_present():
    root = Path(__file__).resolve().parents[1]
    forwarder = (root / "containers" / "forwarder.sh").read_text()
    containerfile = (root / "containers" / "Containerfile").read_text()
    assert "127.0.0.1" in forwarder and "18765" in forwarder
    assert "/run/steward/egress.sock" in forwarder
    assert "socat" in forwarder
    assert "trap" in forwarder
    assert "ddslop" in forwarder
    assert "-S" in forwarder  # socket presence check
    assert '"$@"\n' in forwarder  # RPC stdin must survive the forwarder
    # One delivery image for both roles: the forwarder is the WORKER entrypoint,
    # both roles run as uid 10001, and nested rootless podman (option B) is present.
    assert "COPY containers/forwarder.sh /usr/local/bin/steward-forwarder" in containerfile
    assert 'ENTRYPOINT ["/usr/local/bin/steward-forwarder"]' in containerfile
    assert "USER 10001:10001" in containerfile
    assert "podman fuse-overlayfs uidmap" in containerfile
    assert "@earendil-works/pi-coding-agent" in containerfile


def test_pi_includes_steward_provider_model_and_container_no_new_privileges(tmp_path: Path):
    agent = default_agent(model="gpt-5.4")
    profile = make_profile(tmp_path, "podman", agent)
    worker = PiRpcWorker(agent=agent, sandbox=profile, runner=FakeRunner())
    argv = worker.build_argv(read_only=False)
    assert argv[argv.index("--provider") + 1] == "steward"
    assert argv[argv.index("--model") + 1] == "gpt-5.4"
    container = profile.build_container_argv(
        image=agent.image,
        container_name="x",
        workspace=tmp_path / "workspaces" / "task",
        command=argv,
        env={"STEWARD_MODEL_PROXY_TOKEN": "proxy-secret", "PATH": "/usr/bin"},
        ticket="k",
        role="pi",
    )
    assert "--security-opt=no-new-privileges" in container
    assert "proxy-secret" not in " ".join(container)
    assert "--env" in container
    assert "STEWARD_MODEL_PROXY_TOKEN" in container
    # The token is passed by environment name only; non-secret worker env is
    # explicit so the host podman process can keep the daemon's HOME.
    assert container[container.index("STEWARD_MODEL_PROXY_TOKEN") - 1] == "--env"
    assert "STEWARD_MODEL_PROXY_TOKEN" not in [a.split("=", 1)[0] for a in container if "=" in a]
    assert "PATH=/usr/bin" in container


# --- worker ACL grants (rootless mapped uid/gid) ---------------------------------


def test_worker_mapped_ids_computes_subid_offset(monkeypatch):
    from steward import sandbox

    monkeypatch.setattr(sandbox, "_subid_start", lambda path, name: 100000 if path.endswith("subuid") else 200000)
    assert sandbox.worker_mapped_ids(10001, 10001) == (110000, 210000)
    monkeypatch.setattr(sandbox, "_subid_start", lambda path, name: None)
    assert sandbox.worker_mapped_ids(10001, 10001) == (None, None)


def test_grant_worker_workspace_access_invokes_setfacl(tmp_path, monkeypatch):
    from steward import sandbox

    calls = []
    monkeypatch.setattr(sandbox, "_subid_start", lambda path, name: 100000)
    monkeypatch.setattr(sandbox, "_run_setfacl", lambda args, timeout=30: calls.append(args) or True)
    workspace = tmp_path / "ws"
    (workspace / "repo").mkdir(parents=True)
    assert sandbox.grant_worker_workspace_access(workspace) is True
    assert ["-R", "-m", "u:110000:rwX,g:110000:rwX", str(workspace)] in calls
    expected_spec = "u::rwx,u:110000:rwx,g::rwx,g:110000:rwx,o::r-x,m::rwx"
    default_calls = [c for c in calls if c[:3] == ["-d", "-m", expected_spec]]
    assert {c[-1] for c in default_calls} == {str(workspace), str(workspace / "repo")}


def test_grant_worker_socket_access_grants_rw_and_traverse(tmp_path, monkeypatch):
    from steward import sandbox

    calls = []
    monkeypatch.setattr(sandbox, "_subid_start", lambda path, name: 100000)
    monkeypatch.setattr(sandbox, "_run_setfacl", lambda args, timeout=30: calls.append(args) or True)
    run = tmp_path / "run"
    run.mkdir()
    sock = run / "egress.sock"
    sock.write_text("")
    assert sandbox.grant_worker_socket_access(sock) is True
    assert ["-m", "u:110000:rw,g:110000:rw", str(sock)] in calls
    assert ["-m", "u:110000:--x,g:110000:--x", str(run)] in calls


def test_grant_worker_access_degrades_without_subid_ranges(tmp_path, monkeypatch):
    from steward import sandbox

    calls = []
    monkeypatch.setattr(sandbox, "_subid_start", lambda path, name: None)
    monkeypatch.setattr(sandbox, "_run_setfacl", lambda args, timeout=30: calls.append(args) or True)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    assert sandbox.grant_worker_workspace_access(workspace) is False
    assert sandbox.grant_worker_socket_access(workspace / "sock") is False
    assert calls == []



def test_pi_rpc_host_env_keeps_daemon_runtime_dirs(tmp_path, monkeypatch):
    import os

    from steward.sandbox import SandboxProfile

    agent = default_agent(model="gemini-x")
    profile = SandboxProfile(
        profile="podman",
        agent=agent,
        state_dir=tmp_path / "state",
        workspace_root=tmp_path / "workspaces",
        egress_socket_path=tmp_path / "state" / "egress.sock",
    )

    class CaptureRunner(FakeRunner):
        def __init__(self):
            super().__init__()
            self.captured_env = None
            self.captured_argv = None

        def run(self, argv, *, env=None, input_bytes=None, **kwargs):
            if self.captured_argv is None:
                self.captured_argv = list(argv)
                self.captured_env = dict(env or {})
            return super().run(argv, env=env, input_bytes=input_bytes, **kwargs)

    runner = CaptureRunner()
    worker = PiRpcWorker(agent=agent, sandbox=profile, runner=runner)
    monkeypatch.setenv("HOME", "/daemon/home")
    monkeypatch.setenv("XDG_DATA_HOME", "/daemon/data")
    workspace = tmp_path / "workspaces" / "task"
    worker.run(
        workspace,
        "hello",
        tmp_path / "artifacts",
        env={
            "PATH": "/usr/bin",
            "HOME": "/run/steward/home",
            "XDG_DATA_HOME": "/worker/data",
            "STEWARD_MODEL_PROXY_TOKEN": "proxy-secret",
        },
    )
    assert runner.captured_env["HOME"] == "/daemon/home"
    assert runner.captured_env["XDG_DATA_HOME"] == "/daemon/data"
    assert runner.captured_env["STEWARD_MODEL_PROXY_TOKEN"] == "proxy-secret"
    assert "HOME=/run/steward/home" in runner.captured_argv
    assert "proxy-secret" not in " ".join(runner.captured_argv)


def test_process_runner_closes_stdin_when_stdout_marker_settles():
    from steward.sandbox import ProcessRunner

    runner = ProcessRunner()
    marker = b'"type":"agent_settled"'
    script = "printf '%s\\n' '" + marker.decode() + "'; cat >/dev/null; echo done"
    result = runner.run(
        ["sh", "-c", script],
        env={"PATH": "/usr/bin:/bin"},
        input_bytes=b"prompt\n",
        timeout=10,
        max_stdout_bytes=100000,
        stdin_close_on_marker=marker,
    )
    assert not result.timed_out
    assert b"done" in result.stdout
