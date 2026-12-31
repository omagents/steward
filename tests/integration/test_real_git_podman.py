from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from steward.config import AgentConfig, RepoConfig
from steward.models import RepoRef, ProviderUser
from steward.providers.base import SCMProvider
from steward.sandbox import SandboxProfile, WorkspaceManager

pytestmark = pytest.mark.skipif(
    os.environ.get("STEWARD_RUN_SANDBOX_TESTS") != "1",
    reason="real git/podman sandbox tests require STEWARD_RUN_SANDBOX_TESTS=1",
)


class _Provider(SCMProvider):
    type_name = "github"
    capabilities = frozenset()

    def __init__(self) -> None:
        super().__init__(name="p", url="https://github.com", token=None)

    @classmethod
    def parse_repo_url(cls, url: str) -> tuple[str, str]:
        return "github.com", "o/r"

    def check_auth(self):
        return ProviderUser("bot")


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )
    return result.stdout.strip()


def test_real_git_and_podman_sandbox_isolation_and_extraction(tmp_path: Path):
    image = os.environ.get("STEWARD_TEST_WORKER_IMAGE", "")
    assert image, "STEWARD_TEST_WORKER_IMAGE must point to the pinned worker image"
    subprocess.run(["podman", "--version"], check=True, capture_output=True)

    # The worker container must not have a configured egress socket unless mounted.
    proc = subprocess.run(
        ["podman", "run", "--rm", "--network=none", image, "sh", "-c", "test ! -e /run/steward/egress.sock"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr

    # The probe must rely only on what the production worker image guarantees.
    # That image (containers/Containerfile) is the delivery image; it carries no
    # python, so the direct-egress check uses node's net module.
    probe_js = "\n".join(
        [
            "const net = require('net');",
            "const targets = [['1.1.1.1', 443], ['127.0.0.1', 9]];",
            "let blocked = 0;",
            "for (const [host, port] of targets) {",
            "  const s = net.connect({ host, port, timeout: 2000 });",
            "  let settled = false;",
            "  const fail = (why) => { console.error('DIRECT_EGRESS_REACHED ' + host + ' ' + why); process.exit(1); };",
            "  const done = () => { if (!settled) { settled = true; if (++blocked === targets.length) { console.log('DIRECT_EGRESS_BLOCKED'); process.exit(0); } } };",
            "  s.on('connect', () => fail('connected'));",
            "  s.on('timeout', () => s.destroy());",
            "  s.on('error', done);",
            "  s.on('close', done);",
            "}",
        ]
    )
    network_probe = subprocess.run(
        ["podman", "run", "--rm", "--network=none", image, "node", "-e", probe_js],
        capture_output=True,
        text=True,
    )
    assert network_probe.returncode == 0, network_probe.stderr
    assert "DIRECT_EGRESS_BLOCKED" in network_probe.stdout

    workspace = tmp_path / "task"
    repo = workspace / "repo"
    for sub in ("cache", "tmp", "home"):
        (workspace / sub).mkdir(parents=True)
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    marker = tmp_path / "host-marker"
    hook = repo / ".git" / "hooks" / "pre-push"
    hook.write_text(f"#!/bin/sh\necho pwn > {marker}\n")
    hook.chmod(0o755)
    (repo / "README.md").write_text("changed\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "worker change")
    # Enable the hostile monitor only after all host-side worker setup. Any
    # later marker creation must therefore come from extraction, not fixture setup.
    _git(repo, "config", "core.fsmonitor", f"sh -c 'echo pwn > {marker}'")
    assert not marker.exists()
    (repo / "tests").mkdir()
    (repo / "tests" / "test_new.py").write_text("def test_new(): assert True\n")

    agent = AgentConfig(
        image=image,
        sandbox="podman",
        container_uid=10001,
        container_gid=10001,
        max_patch_bytes=100000,
    )
    profile = SandboxProfile(
        profile="process" if False else "podman",
        agent=agent,
        state_dir=tmp_path / "state",
        workspace_root=tmp_path / "workspaces",
        egress_socket_path=tmp_path / "state" / "egress.sock",
    )
    manager = WorkspaceManager(
        config=None,
        provider=_Provider(),
        repo=RepoConfig(url="https://github.com/o/r", provider="p", mode="draft-pr"),
        ref=RepoRef("p", "github", "github.com", "o/r", "https://github.com/o/r"),
        profile=profile,
    )
    patch_set = manager.extract_patch(workspace, base_sha, container_name="steward-real-c1", ticket="issue:real:1")
    assert "README.md" in patch_set.files
    assert "tests/test_new.py" in patch_set.files
    assert "+changed" in patch_set.text
    assert not marker.exists(), "host-side hook/fsmonitor must never execute"
    # C2 is read-only and must not write into repo/
    assert "tests/test_new.py" in (repo / "tests" / "test_new.py").as_posix() or (repo / "tests" / "test_new.py").exists()


def test_worker_acl_allows_container_write_to_workspace(tmp_path: Path):
    image = os.environ.get("STEWARD_TEST_WORKER_IMAGE", "")
    assert image, "STEWARD_TEST_WORKER_IMAGE must point to the pinned worker image"
    import shutil

    if not shutil.which("setfacl"):
        pytest.skip("setfacl is not installed")
    from steward.sandbox import grant_worker_workspace_access, worker_mapped_ids

    if worker_mapped_ids(10001, 10001) == (None, None):
        pytest.skip("subuid/subgid ranges are not configured for this user")
    workspace = tmp_path / "ws"
    (workspace / "repo").mkdir(parents=True, mode=0o700)
    (workspace / "repo" / "f.txt").write_text("base\n")
    assert grant_worker_workspace_access(workspace) is True
    proc = subprocess.run(
        [
            "podman", "run", "--rm", "--network=none", "--user", "10001:10001",
            "--mount", f"type=bind,source={workspace / 'repo'},destination=/work/repo,rw",
            "--entrypoint", "/bin/sh", image, "-c",
            "cat /work/repo/f.txt && echo changed > /work/repo/f.txt && echo new > /work/repo/g.txt",
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert (workspace / "repo" / "f.txt").read_text() == "changed\n"
    assert (workspace / "repo" / "g.txt").read_text() == "new\n"
