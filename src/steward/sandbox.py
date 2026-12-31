from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

from steward.config import AgentConfig, RepoConfig
from steward.gitops import (
    DAEMON_GIT_CONFIG_ARGS,
    GitOperationError,
    daemon_git_env,
    extraction_container_env,
    extraction_shell_script,
    prepare_git_network_env,
    run_git_checked,
)
from steward.models import RepoRef
from steward.providers.base import SCMProvider


class SandboxError(RuntimeError):
    pass


@dataclass
class CommandResult:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False
    budget_exceeded: bool = False


class ProcessRunner:
    """Subprocess runner with process-group termination and bounded output."""

    def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        input_bytes: bytes | None = None,
        timeout: float | None = None,
        max_stdout_bytes: int | None = None,
        cwd: str | Path | None = None,
        stdin_close_on_marker: bytes | None = None,
        **kwargs: Any,
    ) -> CommandResult:
        proc = subprocess.Popen(
            list(argv),
            stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=dict(env) if env is not None else {"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            cwd=str(cwd) if cwd else None,
        )
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        state = {
            "stdout_bytes": 0,
            "budget": False,
            "stdin_closed": False,
            "tail": b"",
        }

        def read_stream(
            stream: Any,
            chunks: list[bytes],
            cap: int | None,
            marker: bytes | None = None,
        ) -> None:
            try:
                reader = getattr(stream, "read1", stream.read)
                while True:
                    chunk = reader(4096)
                    if not chunk:
                        break
                    if marker is not None and not state["stdin_closed"]:
                        window = state["tail"] + chunk
                        if marker in window:
                            state["stdin_closed"] = True
                            stdin_pipe = proc.stdin
                            if stdin_pipe is not None:
                                try:
                                    stdin_pipe.close()
                                except (BrokenPipeError, OSError, ValueError):
                                    pass
                        state["tail"] = window[-len(marker):]
                    if cap is not None and len(chunks) == 0:
                        total = len(chunk)
                    else:
                        total = sum(len(c) for c in chunks) + len(chunk)
                    if cap is not None and total > cap:
                        allowed = max(0, cap - sum(len(c) for c in chunks))
                        if allowed:
                            chunks.append(chunk[:allowed])
                        if cap is max_stdout_bytes:
                            state["budget"] = True
                        _kill_group(proc)
                        break
                    chunks.append(chunk)
            except (OSError, ValueError):
                return

        def write_input() -> None:
            if input_bytes is None or proc.stdin is None:
                return
            try:
                proc.stdin.write(input_bytes)
                proc.stdin.flush()
                if stdin_close_on_marker is None:
                    proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                return

        stdout_thread = threading.Thread(
            target=read_stream,
            args=(proc.stdout, stdout_chunks, max_stdout_bytes, stdin_close_on_marker),
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=read_stream,
            args=(proc.stderr, stderr_chunks, None),
            daemon=True,
        )
        input_thread = threading.Thread(target=write_input, daemon=True) if input_bytes is not None else None
        stdout_thread.start()
        stderr_thread.start()
        if input_thread is not None:
            input_thread.start()

        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_group(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if state["budget"]:
            _kill_group(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        stdout_thread.join(timeout=5)
        stderr_thread.join(timeout=5)
        if input_thread is not None:
            input_thread.join(timeout=1)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
        return CommandResult(
            returncode=proc.returncode if proc.returncode is not None else -1,
            stdout=b"".join(stdout_chunks),
            stderr=b"".join(stderr_chunks),
            timed_out=timed_out,
            budget_exceeded=bool(state["budget"]),
        )


def _kill_group(proc: subprocess.Popen[Any]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except Exception:
            pass


@dataclass
class SandboxProfile:
    profile: str
    agent: AgentConfig
    state_dir: Path
    workspace_root: Path
    egress_socket_path: Path | None = None

    def __post_init__(self) -> None:
        if self.profile not in {"podman", "process"}:
            raise SandboxError(f"unknown sandbox profile: {self.profile}")
        self.state_dir = Path(self.state_dir)
        self.workspace_root = Path(self.workspace_root)
        if self.egress_socket_path is not None:
            self.egress_socket_path = Path(self.egress_socket_path)

    @property
    def state_dir_hash(self) -> str:
        return hashlib.sha256(str(self.state_dir).encode("utf-8")).hexdigest()

    def validate_for_mode(self, mode: str) -> None:
        if mode == "draft-pr" and self.profile != "podman":
            raise SandboxError("draft-pr requires sandbox: podman (process is never a production write profile)")

    def label_args(self, *, ticket: str, role: str) -> list[str]:
        labels = [
            "steward.managed=true",
            f"steward.state_dir_hash={self.state_dir_hash}",
            f"steward.ticket={ticket}",
            f"steward.role={role}",
        ]
        args: list[str] = []
        for label in labels:
            args.extend(["--label", label])
        return args

    def build_container_argv(
        self,
        *,
        image: str,
        container_name: str,
        workspace: Path,
        command: Sequence[str],
        env: Mapping[str, str],
        ticket: str,
        role: str,
        mount_socket: bool = False,
        read_only_image: bool = False,
        read_only_repo: bool = False,
        tmpfs_tmp: bool = False,
        include_task_mounts: bool = True,
    ) -> list[str]:
        workspace = Path(workspace)
        argv: list[str] = [
            "podman",
            "run",
            "-i",
            "--rm",
            "--name",
            container_name,
            "--network=none",
            "--security-opt=no-new-privileges",
            "--user",
            f"{self.agent.container_uid}:{self.agent.container_gid}",
            "--workdir",
            "/work/repo" if include_task_mounts else "/",
        ]
        argv.extend(self.label_args(ticket=ticket, role=role))
        if read_only_image:
            argv.append("--read-only")
        if include_task_mounts:
            repo_options = "readonly" if read_only_repo else "rw"
            argv.extend(
                [
                    "--mount",
                    f"type=bind,source={workspace / 'repo'},destination=/work/repo,{repo_options}",
                    "--mount",
                    f"type=bind,source={workspace / 'cache'},destination=/run/steward/cache,rw",
                    "--mount",
                    f"type=bind,source={workspace / 'tmp'},destination=/run/steward/tmp,rw",
                    "--mount",
                    f"type=bind,source={workspace / 'home'},destination=/run/steward/home,rw",
                ]
            )
        if tmpfs_tmp:
            argv.extend(["--tmpfs", "/tmp:rw,noexec,nosuid,size=64m"])
        if mount_socket and self.egress_socket_path is not None:
            argv.extend(
                [
                    "--mount",
                    f"type=bind,source={self.egress_socket_path},destination={self.agent.container_socket_path}",
                ]
            )
        for key, value in env.items():
            if key == "STEWARD_MODEL_PROXY_TOKEN":
                # The scoped proxy token is inherited from the podman process
                # environment by name and never appears in argv.
                argv.extend(["--env", key])
            else:
                # Non-secret container environment is passed explicitly so the
                # podman process itself can keep the daemon's HOME/XDG paths.
                argv.extend(["--env", f"{key}={value}"])
        argv.append(image)
        argv.extend(command)
        return argv

    def remove_container_args(self, container_name: str, *, podman_bin: str = "podman") -> list[str]:
        return [podman_bin, "rm", "-f", container_name]


def worker_container_name(workspace: Path, role: str = "pi") -> str:
    digest = hashlib.sha256(str(Path(workspace)).encode("utf-8")).hexdigest()[:16]
    return f"steward-{role}-{digest}"


def _subid_start(path: str, name: str) -> int | None:
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                parts = line.strip().split(":")
                if len(parts) >= 2 and parts[0] == name:
                    return int(parts[1])
    except (OSError, ValueError):
        return None
    return None


def worker_mapped_ids(container_uid: int, container_gid: int) -> tuple[int | None, int | None]:
    """Host-side ids of the rootless worker process for ACL grants.

    Rootless Podman maps container uid 0 to the daemon user and container
    uid/gid N (N >= 1) to ``subuid_start + N - 1``. Returns (None, None) when
    the subid ranges are unavailable so callers can degrade gracefully.
    """
    import pwd

    try:
        name = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return None, None
    uid_start = _subid_start("/etc/subuid", name)
    gid_start = _subid_start("/etc/subgid", name)
    mapped_uid = uid_start + container_uid - 1 if uid_start is not None and container_uid >= 1 else None
    mapped_gid = gid_start + container_gid - 1 if gid_start is not None and container_gid >= 1 else None
    return mapped_uid, mapped_gid


def _run_setfacl(args: Sequence[str], timeout: float = 30) -> bool:
    try:
        result = subprocess.run(
            ["setfacl", *args],
            capture_output=True,
            timeout=timeout,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def grant_worker_workspace_access(
    workspace: Path,
    *,
    container_uid: int = 10001,
    container_gid: int = 10001,
    recursive: bool = True,
) -> bool:
    """Grant the mapped rootless worker rw access to a workspace via POSIX ACLs.

    The daemon owns the workspace and keeps ownership; only the mapped worker
    uid/gid receives ACL entries. Default ACLs on directories let files the
    worker or the daemon creates later stay accessible to both. Best-effort:
    when setfacl or the subid ranges are unavailable the sandbox still starts
    and the permission failure surfaces on the first worker command.
    """
    uid, gid = worker_mapped_ids(container_uid, container_gid)
    workspace = Path(workspace)
    if uid is None and gid is None:
        return False
    entries: list[str] = []
    if uid is not None:
        entries.append(f"u:{uid}:rwX")
    if gid is not None:
        entries.append(f"g:{gid}:rwX")
    if not entries:
        return False
    spec = ",".join(entries)
    ok = True
    args = ["-m", spec]
    if recursive:
        args.insert(0, "-R")
    ok = _run_setfacl([*args, str(workspace)]) and ok
    # Full default ACL: the worker keeps rw on everything it creates (the
    # kernel intersects permissions with the requested create mode, so regular
    # files get rw and directories rwx) while the daemon owner retains read
    # access to inspect worker output.
    default_entries: list[str] = ["u::rwx"]
    if uid is not None:
        default_entries.append(f"u:{uid}:rwx")
    default_entries.append("g::rwx")
    if gid is not None:
        default_entries.append(f"g:{gid}:rwx")
    default_entries.extend(["o::r-x", "m::rwx"])
    default_spec = ",".join(default_entries)
    if workspace.is_dir():
        for root, dirs, _files in os.walk(workspace):
            for directory in [root, *[os.path.join(root, d) for d in dirs]]:
                ok = _run_setfacl(["-d", "-m", default_spec, directory]) and ok
    return ok


def grant_worker_socket_access(
    socket_path: Path,
    *,
    container_uid: int = 10001,
    container_gid: int = 10001,
) -> bool:
    """Grant the mapped rootless worker read/write on the daemon egress socket."""
    uid, gid = worker_mapped_ids(container_uid, container_gid)
    if uid is None and gid is None:
        return False
    socket_path = Path(socket_path)
    entries: list[str] = []
    traverse: list[str] = []
    if uid is not None:
        entries.append(f"u:{uid}:rw")
        traverse.append(f"u:{uid}:--x")
    if gid is not None:
        entries.append(f"g:{gid}:rw")
        traverse.append(f"g:{gid}:--x")
    ok = True
    if socket_path.exists():
        ok = _run_setfacl(["-m", ",".join(entries), str(socket_path)]) and ok
    parent = socket_path.parent
    if parent.is_dir():
        ok = _run_setfacl(["-m", ",".join(traverse), str(parent)]) and ok
    return ok


def safe_read_regular_file(path: Path | str, max_bytes: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise SandboxError(f"refusing to open handoff file {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SandboxError(f"handoff path is not a regular file: {path}")
        if st.st_size > max_bytes:
            raise SandboxError(f"handoff file exceeds byte cap: {path}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise SandboxError(f"handoff file exceeds byte cap: {path}")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


@dataclass
class PatchSet:
    text: str
    files: tuple[str, ...] = ()
    additions: int = 0
    deletions: int = 0


_MODE_LINE = re.compile(r"^(new file mode|deleted file mode|old mode|new mode) ([0-7]{6})$")
_INDEX_MODE_LINE = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+ ([0-7]{6})$")
_ALLOWED_MODES = {"100644", "100755"}


def _validate_patch_path(raw: str) -> str:
    if not raw or raw.startswith('"') or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise SandboxError(f"invalid patch path: {raw!r}")
    path = raw
    if path.startswith("a/") or path.startswith("b/"):
        path = path[2:]
    if not path or path.startswith("/") or path.startswith("\\"):
        raise SandboxError(f"absolute or empty patch path rejected: {raw!r}")
    if "\t" in path or "\n" in path or "\r" in path:
        raise SandboxError(f"control character in patch path: {raw!r}")
    segments = path.split("/")
    if any(segment in {"", ".", "..", ".git"} for segment in segments):
        raise SandboxError(f"unsafe patch path rejected: {raw!r}")
    return path


def parse_patch_text(text: str, *, max_bytes: int | None = None) -> PatchSet:
    if max_bytes is not None and len(text.encode("utf-8")) > max_bytes:
        raise SandboxError("patch exceeds byte cap")
    if "GIT binary patch" in text or re.search(r"^Binary files .* differ$", text, re.MULTILINE):
        raise SandboxError("binary patches are rejected")
    files: list[str] = []
    current_old: str | None = None
    current_new: str | None = None
    additions = 0
    deletions = 0
    for line in text.splitlines():
        if line.startswith("diff --git "):
            rest = line[len("diff --git ") :]
            if '"' in rest:
                raise SandboxError("quoted diff headers are rejected")
            parts = rest.split(" ")
            if len(parts) != 2:
                raise SandboxError(f"malformed diff header: {line!r}")
            current_old = _validate_patch_path(parts[0])
            current_new = _validate_patch_path(parts[1])
            continue
        mode_match = _MODE_LINE.match(line) or _INDEX_MODE_LINE.match(line)
        if mode_match:
            mode = mode_match.group(mode_match.lastindex or 1)
            if mode in {"120000", "160000"} or mode not in _ALLOWED_MODES:
                raise SandboxError(f"unsupported file mode in patch: {mode}")
            continue
        if line.startswith("--- "):
            raw = line[4:]
            if raw != "/dev/null":
                if '"' in raw:
                    raise SandboxError("quoted diff headers are rejected")
                current_old = _validate_patch_path(raw)
            continue
        if line.startswith("+++ "):
            raw = line[4:]
            if raw != "/dev/null":
                if '"' in raw:
                    raise SandboxError("quoted diff headers are rejected")
                current_new = _validate_patch_path(raw)
            path = current_new or current_old
            if path and path not in files:
                files.append(path)
            continue
        if line.startswith("+") and not line.startswith("+++"):
            additions += 1
        elif line.startswith("-") and not line.startswith("---"):
            deletions += 1
    if not files and text.strip():
        raise SandboxError("patch contains no valid file headers")
    return PatchSet(text=text, files=tuple(files), additions=additions, deletions=deletions)


class WorkspaceManager:
    def __init__(
        self,
        *,
        config: Any = None,
        provider: SCMProvider,
        repo: RepoConfig,
        ref: RepoRef,
        profile: SandboxProfile,
        runner: Any = None,
        podman_bin: str = "podman",
        askpass_dir: Path | None = None,
    ) -> None:
        self.config = config
        self.provider = provider
        self.repo = repo
        self.ref = ref
        self.profile = profile
        self.runner = runner if runner is not None else ProcessRunner()
        self.podman_bin = podman_bin
        self.askpass_dir = Path(askpass_dir) if askpass_dir is not None else profile.state_dir / "askpass"
        self.last_base_sha = "HEAD"

    def _workspace_path(self, work_key: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", work_key)[:80]
        digest = hashlib.sha256(work_key.encode("utf-8")).hexdigest()[:8]
        return self.profile.workspace_root / f"{safe}-{digest}"

    def _init_workspace(self, path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
        for name in ("repo", "cache", "tmp", "home"):
            sub = path / name
            sub.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(sub, 0o700)
            except OSError:
                pass
        grant_worker_workspace_access(
            path,
            container_uid=self.profile.agent.container_uid,
            container_gid=self.profile.agent.container_gid,
            recursive=True,
        )
        return path

    def prepare_empty_workspace(self, work_key: str) -> Path:
        return self._init_workspace(self._workspace_path(work_key))

    def prepare_workspace(
        self,
        ticket: Any,
        repo: Any = None,
        branch: str | None = None,
        base_branch: str | None = None,
        checkout_ref: str = "",
    ) -> Path:
        work_key = getattr(ticket, "work_key", None) or str(ticket)
        workspace = self._init_workspace(self._workspace_path(work_key))
        repo_dir = workspace / "repo"
        origin_parsed = urlparse(self.ref.web_url)
        expected_origin = f"{origin_parsed.scheme}://{origin_parsed.netloc}"
        env = prepare_git_network_env(
            self.provider,
            self.ref,
            expected_origin,
            askpass_dir=self.askpass_dir,
            base_env=dict(os.environ),
        )
        branch_name = base_branch or getattr(repo, "default_branch", None) if repo is not None else base_branch
        clone_argv = ["git", *DAEMON_GIT_CONFIG_ARGS, "clone"]
        if branch_name:
            clone_argv.extend(["--branch", str(branch_name)])
        clone_argv.extend(["--", self.ref.web_url, str(repo_dir)])
        run_git_checked(
            self.runner,
            clone_argv,
            env=env,
            provider=self.provider,
            timeout=self.profile.agent.timeout_seconds,
        )
        if checkout_ref:
            fetch_env = prepare_git_network_env(
                self.provider,
                self.ref,
                expected_origin,
                askpass_dir=self.askpass_dir,
                base_env=dict(os.environ),
            )
            run_git_checked(
                self.runner,
                ["git", "-C", str(repo_dir), *DAEMON_GIT_CONFIG_ARGS, "fetch", "origin", checkout_ref],
                env=fetch_env,
                provider=self.provider,
                timeout=self.profile.agent.timeout_seconds,
            )
            local_env = daemon_git_env(dict(os.environ))
            run_git_checked(
                self.runner,
                ["git", "-C", str(repo_dir), "checkout", "--detach", checkout_ref],
                env=local_env,
                provider=self.provider,
                timeout=60,
            )
        try:
            head_result = self.runner.run(
                ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
                env=daemon_git_env(dict(os.environ)),
                timeout=30,
            )
            head = head_result.stdout.decode("utf-8", errors="replace").strip()
            if head:
                self.last_base_sha = head
        except Exception:
            self.last_base_sha = "HEAD"
        grant_worker_workspace_access(
            workspace,
            container_uid=self.profile.agent.container_uid,
            container_gid=self.profile.agent.container_gid,
            recursive=True,
        )
        return workspace

    def remove_container(self, container_name: str) -> None:
        if self.profile.profile != "podman":
            return
        try:
            self.runner.run(
                self.profile.remove_container_args(container_name, podman_bin=self.podman_bin),
                env=daemon_git_env(),
                timeout=30,
            )
        except Exception:
            pass

    def extract_patch(
        self,
        workspace: Path,
        base_sha: str,
        *,
        container_name: str | None = None,
        ticket: Any = None,
        role: str = "extract",
    ) -> PatchSet:
        workspace = Path(workspace)
        repo_dir = workspace / "repo"
        max_patch = self.profile.agent.max_patch_bytes
        c1_name = container_name or worker_container_name(workspace, role="pi")
        if self.profile.profile == "process":
            tmp_dir = workspace / "tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            objects_dir = tmp_dir / "objects"
            objects_dir.mkdir(parents=True, exist_ok=True)
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(workspace / "home"),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_INDEX_FILE": str(tmp_dir / "index"),
                "GIT_OBJECT_DIRECTORY": str(objects_dir),
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(repo_dir / ".git" / "objects"),
            }
            script = extraction_shell_script(
                base_sha, git_dir=str(repo_dir / ".git"), work_tree=str(repo_dir)
            )
            result = self.runner.run(
                ["sh", "-c", script],
                env=env,
                timeout=self.profile.agent.timeout_seconds,
                max_stdout_bytes=max_patch,
            )
        else:
            # C1 must be gone before the fresh read-only extraction container runs.
            self.remove_container(c1_name)
            extract_env = extraction_container_env()
            # PATH is needed to locate the host podman binary (e.g. Nix); the
            # container receives its own image PATH separately.
            extract_env["PATH"] = os.environ.get(
                "PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
            )
            ticket_label = (
                getattr(ticket, "work_key", None) if ticket is not None else None
            ) or (str(ticket) if ticket is not None else str(workspace.name))
            script = extraction_shell_script(base_sha)
            extract_name = f"{c1_name}-extract"
            argv = [
                self.podman_bin,
                "run",
                "--rm",
                "--name",
                extract_name,
                "--network=none",
                "--security-opt=no-new-privileges",
                "--read-only",
                "--user",
                f"{self.profile.agent.container_uid}:{self.profile.agent.container_gid}",
                "--workdir",
                "/work/repo",
            ]
            argv.extend(self.profile.label_args(ticket=ticket_label, role=role))
            argv.extend(
                [
                    "--mount",
                    f"type=bind,source={repo_dir},destination=/work/repo,readonly",
                    "--tmpfs",
                    "/tmp:rw,noexec,nosuid,size=64m",
                ]
            )
            for key, value in extraction_container_env().items():
                argv.extend(["--env", f"{key}={value}"])
            argv.extend(["--entrypoint", "/bin/sh", self.profile.agent.image, "-c", script])
            result = self.runner.run(
                argv,
                env=extract_env,
                timeout=self.profile.agent.timeout_seconds,
                max_stdout_bytes=max_patch,
            )
        if result.timed_out or result.budget_exceeded or len(result.stdout) > max_patch:
            raise SandboxError("patch extraction exceeded timeout or byte cap")
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace")
            raise SandboxError(f"patch extraction failed: {stderr[:500]}")
        text = result.stdout.decode("utf-8", errors="replace")
        return parse_patch_text(text, max_bytes=max_patch)

    def cleanup_workspace(self, workspace: Path) -> None:
        workspace = Path(workspace)
        if self.profile.profile == "podman":
            try:
                self.runner.run(
                    ["podman", "unshare", "rm", "-rf", str(workspace)],
                    env=daemon_git_env(),
                    timeout=60,
                )
                if not workspace.exists():
                    return
            except Exception:
                pass
        shutil.rmtree(workspace, ignore_errors=True)

    def reap_orphans(self) -> list[str]:
        if self.profile.profile != "podman":
            return []
        result = self.runner.run(
            [
                self.podman_bin,
                "ps",
                "-aq",
                "--filter",
                "label=steward.managed=true",
                "--filter",
                f"label=steward.state_dir_hash={self.profile.state_dir_hash}",
            ],
            env=daemon_git_env(),
            timeout=30,
        )
        ids = [
            line.strip()
            for line in result.stdout.decode("utf-8", errors="replace").splitlines()
            if line.strip()
        ]
        if ids:
            self.runner.run(
                [self.podman_bin, "rm", "-f", *ids],
                env=daemon_git_env(),
                timeout=60,
            )
        return ids
