from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Literal


class TicketStatus(str, Enum):
    queued = "queued"
    running = "running"
    waiting_ci = "waiting_ci"
    retry_wait = "retry_wait"
    interrupted = "interrupted"
    superseded = "superseded"
    needs_human = "needs_human"
    done = "done"
    failed = "failed"

    # Upper-case aliases for readability at call sites.
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_CI = "waiting_ci"
    RETRY_WAIT = "retry_wait"
    INTERRUPTED = "interrupted"
    SUPERSEDED = "superseded"
    NEEDS_HUMAN = "needs_human"
    DONE = "done"
    FAILED = "failed"


class PublishOutcome(str, Enum):
    published = "published"
    done = "done"
    needs_human = "needs_human"
    retry_wait = "retry_wait"
    interrupted = "interrupted"
    superseded = "superseded"
    skipped = "skipped"
    observe = "observe"

    PUBLISHED = "published"
    DONE = "done"
    NEEDS_HUMAN = "needs_human"
    RETRY_WAIT = "retry_wait"
    INTERRUPTED = "interrupted"
    SUPERSEDED = "superseded"
    SKIPPED = "skipped"
    OBSERVE = "observe"


_WAITING_KINDS = {"issue", "janitor", "security", "ci-fix", "retro"}


def transition(kind: str, outcome: PublishOutcome | str) -> TicketStatus | None:
    outcome_value = outcome.value if isinstance(outcome, PublishOutcome) else str(outcome)
    if outcome_value == "published":
        return TicketStatus.waiting_ci if kind in _WAITING_KINDS else None
    if outcome_value == "done":
        return TicketStatus.done
    if outcome_value == "needs_human":
        return TicketStatus.needs_human
    if outcome_value == "retry_wait":
        return TicketStatus.retry_wait
    if outcome_value == "interrupted":
        return TicketStatus.interrupted
    if outcome_value == "superseded":
        return TicketStatus.superseded
    if outcome_value in {"skipped", "observe"}:
        return TicketStatus.superseded
    return None


def make_work_key(
    kind: str,
    repo_key: str,
    number: int | None = None,
    *,
    attempt: int | None = None,
    request_id: str | None = None,
    head_sha: str | None = None,
    check_fingerprint: str | None = None,
    period: str | None = None,
    target: str | None = None,
    reset_generation: int = 0,
) -> str:
    if kind == "issue":
        if number is None:
            raise ValueError("issue work key requires number")
        key = f"issue:{repo_key}:{number}"
    elif kind == "reply":
        if number is None:
            raise ValueError("reply work key requires number")
        key = f"reply:{repo_key}:{number}"
        if request_id:
            key += f":{request_id}"
    elif kind == "ci-fix":
        if number is None or attempt is None:
            raise ValueError("ci-fix work key requires number and attempt")
        key = f"ci-fix:{repo_key}:{number}:{attempt}"
    elif kind == "ready":
        if number is None or not head_sha or not check_fingerprint:
            raise ValueError("ready work key requires number, head_sha and check_fingerprint")
        key = f"ready:{repo_key}:{number}:{head_sha}:{check_fingerprint}"
    elif kind in {"review", "dep-review"}:
        if number is None or not head_sha:
            raise ValueError(f"{kind} work key requires number and head_sha")
        key = f"{kind}:{repo_key}:{number}:{head_sha}"
    elif kind in {"status-report", "status-track"}:
        # Shape: <kind>:<status_repo_key>:<target>, e.g.
        # status-report:<repo>:<alias>:s<seq>, status-track:<repo>:<alias>:<token>:<op>:s<seq>.
        if not target:
            raise ValueError(f"{kind} work key requires target")
        key = f"{kind}:{repo_key}:{target}"
    elif kind == "retro":
        if not period:
            raise ValueError("retro work key requires period")
        key = f"retro:{repo_key}:{period}"
    elif kind in {"janitor", "security"}:
        if target:
            key = f"{kind}:{repo_key}:{target}"
        elif period:
            key = f"{kind}:{repo_key}:{period}"
        elif number is not None:
            key = f"{kind}:{repo_key}:{number}"
        else:
            raise ValueError(f"{kind} work key requires target, period or number")
    else:
        raise ValueError(f"unknown work key kind: {kind}")
    if reset_generation > 0:
        key += f":r{reset_generation}"
    return key


_CI_FIX_MARKER = re.compile(
    r"<!--\s*steward:ci-fix\s+gen=(\d+)\s+attempt=(\d+)\s*-->",
    re.IGNORECASE | re.DOTALL,
)


def attempt_marker(reset_generation: int, attempt: int) -> str:
    return f"<!-- steward:ci-fix gen={reset_generation} attempt={attempt} -->"


def parse_attempt(
    text: str,
    *,
    author: str | None = None,
    bot_login: str | None = None,
    reset_generation: int = 0,
) -> int | None:
    if not text or not author or not bot_login or author != bot_login:
        return None
    attempts: list[int] = []
    for match in _CI_FIX_MARKER.finditer(text):
        if int(match.group(1)) == reset_generation:
            attempts.append(int(match.group(2)))
    return max(attempts) if attempts else None


_NEEDS_HUMAN_MARKER = re.compile(r"<!--\s*steward:needs-human(?:\s[^>]*)?-->", re.IGNORECASE | re.DOTALL)


def is_needs_human(
    text: str,
    *,
    author: str | None = None,
    bot_login: str | None = None,
) -> bool:
    if not text or not author or not bot_login or author != bot_login:
        return False
    return bool(_NEEDS_HUMAN_MARKER.search(text))


def changed_line_count(patch: str) -> int:
    total = 0
    for line in patch.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+") or line.startswith("-"):
            total += 1
    return total


def within_budget(patch_or_count: str | int, max_changed_lines: int) -> bool:
    count = changed_line_count(patch_or_count) if isinstance(patch_or_count, str) else int(patch_or_count)
    return count <= max_changed_lines


DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (
    ".github/workflows/**",
    ".github/actions/**",
    ".github/dependabot.yml",
    ".github/dependabot.yaml",
    ".github/CODEOWNERS",
    "CODEOWNERS",
    "docs/CODEOWNERS",
    ".gitlab-ci.yml",
    ".gitlab/**",
    ".gitea/workflows/**",
    ".gitea/**",
    "AGENTS.md",
    ".pi/**",
    ".steward/**",
    "evals/**",
    "tests/security/**",
    "tests/golden/**",
)


def _normalize_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    return normalized.casefold()


def protected_paths_touched(
    paths: Iterable[str],
    protected: Iterable[str] = (),
) -> list[str]:
    patterns = [p.replace("\\", "/").lstrip("/").casefold() for p in DEFAULT_PROTECTED_PATHS]
    patterns.extend(p.replace("\\", "/").lstrip("/").casefold() for p in protected)
    touched: list[str] = []
    for raw_path in paths:
        path = _normalize_path(raw_path)
        if any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns):
            touched.append(raw_path)
    return touched


@dataclass
class RunSummary:
    scanned: int = 0
    claimed: int = 0
    completed: int = 0
    needs_human: int = 0
    observe: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "claimed": self.claimed,
            "completed": self.completed,
            "needs_human": self.needs_human,
            "observe": self.observe,
            "errors": list(self.errors),
        }
