from __future__ import annotations

import os
import shlex
import stat
from pathlib import Path
from typing import Any, Mapping

from steward.providers.base import SCMProvider, sanitize_error
from steward.models import RepoRef

ASKPASS_SCRIPT = """#!/bin/sh
set -u
prompt="${1:-}"
if [ -z "$prompt" ]; then
  IFS= read -r prompt || true
fi
origin="${STEWARD_ASKPASS_ORIGIN:-}"
expected_host="${origin#*://}"
expected_host="${expected_host%%/*}"
if [ -z "$expected_host" ]; then exit 1; fi
case "$prompt" in
  *"://${expected_host}"*|*"@${expected_host}"*) ;;
  *) exit 1 ;;
esac
case "$prompt" in
  Username*|username*) printf '%s\\n' "${STEWARD_ASKPASS_USERNAME:-}" ;;
  Password*|password*) printf '%s\\n' "${STEWARD_ASKPASS_PASSWORD:-}" ;;
  *) exit 1 ;;
esac
"""


class GitOperationError(RuntimeError):
    pass


def daemon_git_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": (base_env or {}).get("PATH", os.environ.get("PATH", "/usr/bin:/bin")),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }
    if base_env:
        for key in ("LANG", "LC_ALL"):
            if key in base_env:
                env[key] = base_env[key]
    return env


def build_askpass_script(directory: Path) -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    script = directory / "askpass.sh"
    script.write_text(ASKPASS_SCRIPT, encoding="utf-8")
    os.chmod(script, 0o700)
    return script


def prepare_git_network_env(
    provider: SCMProvider,
    repo: RepoRef,
    expected_origin: str,
    *,
    askpass_dir: Path,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    username, password = provider.get_git_credentials(repo)
    script = build_askpass_script(askpass_dir)
    env = daemon_git_env(base_env)
    env.update(
        {
            "GIT_ASKPASS": str(script),
            "STEWARD_ASKPASS_ORIGIN": expected_origin.rstrip("/"),
            "STEWARD_ASKPASS_USERNAME": username,
            "STEWARD_ASKPASS_PASSWORD": password,
        }
    )
    return env


DAEMON_GIT_CONFIG_ARGS = (
    "-c",
    "credential.helper=",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "diff.external=",
)


def sanitize_git_error(text: str, provider: SCMProvider | None = None) -> str:
    secrets = list(provider.active_secrets()) if provider is not None else []
    return sanitize_error(text, secrets)


def run_git_checked(
    runner: Any,
    argv: list[str],
    *,
    env: Mapping[str, str],
    provider: SCMProvider | None = None,
    timeout: float | None = None,
    cwd: str | Path | None = None,
) -> Any:
    result = runner.run(argv, env=dict(env), timeout=timeout, cwd=str(cwd) if cwd else None)
    if result.returncode != 0 or result.timed_out:
        stderr = result.stderr.decode("utf-8", errors="replace") if isinstance(result.stderr, bytes) else str(result.stderr)
        stdout = result.stdout.decode("utf-8", errors="replace") if isinstance(result.stdout, bytes) else str(result.stdout)
        message = sanitize_git_error(f"{stderr}\n{stdout}".strip(), provider)
        raise GitOperationError(f"git command failed (exit {result.returncode}): {message}")
    return result


EXTRACTION_GIT_CONFIG = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "diff.external=",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.quotepath=false",
    "-c",
    "core.attributesfile=/dev/null",
    "-c",
    "core.excludesfile=/dev/null",
)


def extraction_shell_script(base_sha: str, *, git_dir: str = "/work/repo/.git", work_tree: str = "/work/repo") -> str:
    if not base_sha or any(ch.isspace() for ch in base_sha):
        raise GitOperationError("invalid base sha for patch extraction")
    quoted_sha = shlex.quote(base_sha)
    git = f"git --git-dir={shlex.quote(git_dir)} --work-tree={shlex.quote(work_tree)}"
    config = " ".join(shlex.quote(part) for part in EXTRACTION_GIT_CONFIG)
    return (
        "set -eu\n"
        ': "${GIT_OBJECT_DIRECTORY:=/tmp/objects}"\n'
        'mkdir -p "$GIT_OBJECT_DIRECTORY"\n'
        'NO_BINARY=""\n'
        "if git diff -h 2>&1 | grep -q -- '--no-binary'; then NO_BINARY='--no-binary'; fi\n"
        f"{git} {config} read-tree {quoted_sha}\n"
        f"{git} {config} add -A\n"
        f"{git} {config} diff --cached --no-ext-diff --no-textconv $NO_BINARY --no-renames {quoted_sha}\n"
    )


def extraction_container_env() -> dict[str, str]:
    return {
        "GIT_INDEX_FILE": "/tmp/index",
        "GIT_OBJECT_DIRECTORY": "/tmp/objects",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/work/repo/.git/objects",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }


__all__ = [
    "ASKPASS_SCRIPT",
    "DAEMON_GIT_CONFIG_ARGS",
    "EXTRACTION_GIT_CONFIG",
    "GitOperationError",
    "build_askpass_script",
    "daemon_git_env",
    "extraction_container_env",
    "extraction_shell_script",
    "prepare_git_network_env",
    "run_git_checked",
    "sanitize_git_error",
]
