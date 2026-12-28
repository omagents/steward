from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from steward.sandbox import ProcessRunner


@dataclass
class DiscoveryOutcome:
    status: str
    items: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""


@dataclass
class SecurityScanOutcome:
    status: str
    findings: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""


def _run_helper_json(
    role: str,
    workspace: Path,
    *,
    runner: Any = None,
    command: Sequence[str] | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 120.0,
    max_output_bytes: int = 2_000_000,
) -> tuple[Any, str]:
    runner = runner if runner is not None else ProcessRunner()
    argv = list(command) if command is not None else [role, "--json", "--workspace", str(workspace)]
    helper_env = env if env is not None else {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    try:
        result = runner.run(
            argv,
            env=dict(helper_env),
            timeout=timeout,
            max_stdout_bytes=max_output_bytes,
        )
    except FileNotFoundError:
        return None, f"{role} helper not installed"
    except Exception as exc:
        return None, f"{role} helper unavailable: {exc}"
    if result.timed_out:
        return None, f"{role} helper timed out"
    if result.budget_exceeded:
        return None, f"{role} helper exceeded output cap"
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace") if isinstance(result.stderr, bytes) else str(result.stderr)
        return None, f"{role} helper failed (exit {result.returncode}): {stderr[:300]}"
    try:
        text_value = result.stdout.decode("utf-8") if isinstance(result.stdout, bytes) else str(result.stdout)
        return json.loads(text_value), ""
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"{role} helper returned invalid JSON: {exc}"


def collect_security_findings(
    repo: Any,
    workspace: Path | str,
    *,
    runner: Any = None,
    command: Sequence[str] | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> SecurityScanOutcome:
    data, error = _run_helper_json(
        "patchbot",
        Path(workspace),
        runner=runner,
        command=command,
        env=env,
        timeout=timeout,
    )
    if error:
        return SecurityScanOutcome(status="unavailable", findings=[], error=error)
    if isinstance(data, dict):
        findings = data.get("findings")
    elif isinstance(data, list):
        findings = data
    else:
        findings = None
    if not isinstance(findings, list) or not all(isinstance(item, dict) for item in findings):
        return SecurityScanOutcome(
            status="unavailable", findings=[], error="patchbot returned an invalid findings payload"
        )
    if not findings:
        return SecurityScanOutcome(status="clean", findings=[], error="")
    return SecurityScanOutcome(status="found", findings=findings, error="")


def collect_janitor_candidates(
    repo: Any,
    workspace: Path | str,
    default_branch: str,
    *,
    runner: Any = None,
    command: Sequence[str] | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> DiscoveryOutcome:
    data, error = _run_helper_json(
        "ddslop",
        Path(workspace),
        runner=runner,
        command=command,
        env=env,
        timeout=timeout,
    )
    if error:
        return DiscoveryOutcome(status="unavailable", items=[], error=error)
    if isinstance(data, dict):
        candidates = data.get("candidates")
    elif isinstance(data, list):
        candidates = data
    else:
        candidates = None
    if not isinstance(candidates, list) or not all(isinstance(item, dict) for item in candidates):
        return DiscoveryOutcome(
            status="unavailable", items=[], error="ddslop returned an invalid candidates payload"
        )
    if not candidates:
        return DiscoveryOutcome(status="clean", items=[], error="")
    items: list[dict[str, Any]] = []
    for candidate in candidates:
        canonical = json.dumps(candidate, sort_keys=True, separators=(",", ":"), default=str)
        fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        item = dict(candidate)
        item.setdefault("fingerprint", fingerprint)
        items.append(item)
    return DiscoveryOutcome(status="found", items=items, error="")


def is_triage_only_finding(finding: dict[str, Any]) -> bool:
    if not isinstance(finding, dict):
        return False
    if finding.get("triage_only") is True:
        return True
    if finding.get("dependency_bump_only") is True:
        return True
    if finding.get("requires_lockfile_update") is True:
        return True
    if str(finding.get("kind") or "").lower() in {"dependency_bump", "lockfile_update", "lockfile_required"}:
        return True
    return str(finding.get("fix_type") or "").lower() in {"dependency_bump", "version_bump", "lockfile"}


def security_target(finding: dict[str, Any]) -> str:
    ecosystem = str(finding.get("ecosystem") or "")
    package = str(finding.get("package") or "")
    advisory = str(finding.get("advisory") or finding.get("advisory_id") or finding.get("id") or "")
    return f"{ecosystem}:{package}:{advisory}"


__all__ = [
    "DiscoveryOutcome",
    "SecurityScanOutcome",
    "collect_janitor_candidates",
    "collect_security_findings",
    "is_triage_only_finding",
    "security_target",
]
