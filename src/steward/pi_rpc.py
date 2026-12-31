from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from steward.config import AgentConfig
from steward.gitops import daemon_git_env
from steward.sandbox import (
    CommandResult,
    ProcessRunner,
    SandboxProfile,
    worker_container_name,
)

MANDATORY_PI_FLAGS = {
    "--mode",
    "--no-session",
    "--no-context-files",
    "--no-extensions",
    "--no-skills",
    "--tools",
}
CODING_TOOLS = "read,write,edit,bash"
READ_ONLY_TOOLS = "read,grep,find,ls"


class PiRpcError(ValueError):
    pass


@dataclass
class WorkerResult:
    exit_code: int
    timed_out: bool
    duration_seconds: float
    stdout_path: Path
    stderr_path: Path
    budget_exceeded: bool = False


class PiRpcWorker:
    def __init__(
        self,
        *,
        agent: AgentConfig,
        sandbox: SandboxProfile | None = None,
        runner: Any = None,
        podman_bin: str = "podman",
    ) -> None:
        self.agent = agent
        self.sandbox = sandbox
        self.runner = runner if runner is not None else ProcessRunner()
        self.podman_bin = podman_bin

    def build_argv(
        self,
        *,
        read_only: bool = False,
        supported_flags: Iterable[str] | None = None,
    ) -> list[str]:
        supported = set(MANDATORY_PI_FLAGS if supported_flags is None else supported_flags)
        missing = MANDATORY_PI_FLAGS - supported
        if missing:
            raise PiRpcError(
                f"pinned Pi CLI is missing mandatory isolation flags: {', '.join(sorted(missing))}"
            )
        argv = [
            "pi",
            "--mode",
            "rpc",
            "--no-session",
            "--no-context-files",
            "--no-extensions",
            "--no-skills",
        ]
        if "--no-mcp" in supported:
            argv.append("--no-mcp")
        argv.extend(["--tools", READ_ONLY_TOOLS if read_only else CODING_TOOLS])
        argv.extend(["--provider", "steward", "--model", self.agent.model])
        return argv

    def run(
        self,
        workspace: Path,
        prompt_text: str,
        artifact_dir: Path,
        *,
        read_only: bool = False,
        env: dict[str, str] | None = None,
        supported_flags: Iterable[str] | None = None,
    ) -> WorkerResult:
        workspace = Path(workspace)
        artifact_dir = Path(artifact_dir)
        artifact_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(artifact_dir, 0o700)
        except OSError:
            pass
        stdout_path = artifact_dir / "stdout.log"
        stderr_path = artifact_dir / "stderr.log"

        worker_env = dict(env or {"PATH": "/usr/local/bin:/usr/bin:/bin"})
        pi_argv = self.build_argv(read_only=read_only, supported_flags=supported_flags)
        rpc_input = (
            json.dumps({"id": "prompt-1", "type": "prompt", "message": prompt_text}) + "\n"
        ).encode("utf-8")

        container_name: str | None = None
        if self.sandbox is not None and self.sandbox.profile == "podman":
            container_name = worker_container_name(workspace, role="pi")
            argv = self.sandbox.build_container_argv(
                image=self.agent.image,
                container_name=container_name,
                workspace=workspace,
                command=pi_argv,
                env=worker_env,
                ticket=workspace.name,
                role="pi",
                mount_socket=True,
                read_only_image=False,
            )
        else:
            argv = pi_argv

        started = time.monotonic()
        try:
            host_env = {**os.environ, **worker_env}
            # Rootless podman needs the daemon's own runtime paths (HOME/XDG/
            # TMPDIR) to find its storage and configuration. The worker values
            # for those keys are passed explicitly to the container by
            # build_container_argv; the proxy token stays inherited by name.
            for key in ("HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "TMPDIR"):
                if key in os.environ:
                    host_env[key] = os.environ[key]
                else:
                    host_env.pop(key, None)
            # The daemon needs its own PATH to locate podman; worker_env PATH
            # remains the minimal value used inside the container.
            host_env["PATH"] = os.environ.get("PATH", worker_env.get("PATH", "/usr/bin:/bin"))
            result: CommandResult = self.runner.run(
                argv,
                env=host_env,
                input_bytes=rpc_input,
                timeout=self.agent.timeout_seconds,
                max_stdout_bytes=self.agent.max_worker_output_bytes,
                stdin_close_on_marker=b'"type":"agent_settled"',
            )
        finally:
            duration = time.monotonic() - started
            if container_name is not None and self.sandbox is not None:
                try:
                    self.runner.run(
                        [self.podman_bin, "rm", "-f", container_name],
                        env=daemon_git_env(),
                        timeout=30,
                    )
                except Exception:
                    pass

        max_out = self.agent.max_worker_output_bytes
        stdout_bytes = result.stdout[:max_out]
        stderr_bytes = result.stderr[:max_out]
        stdout_path.write_bytes(stdout_bytes)
        stderr_path.write_bytes(stderr_bytes)
        for path in (stdout_path, stderr_path):
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

        settled = False
        for line in stdout_bytes.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and event.get("type") == "agent_settled":
                settled = True
                break

        exit_code = int(result.returncode)
        if not settled and not result.timed_out and not result.budget_exceeded and exit_code == 0:
            exit_code = 1
        return WorkerResult(
            exit_code=exit_code,
            timed_out=bool(result.timed_out),
            duration_seconds=duration,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            budget_exceeded=bool(result.budget_exceeded),
        )
