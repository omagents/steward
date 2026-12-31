from __future__ import annotations

import fnmatch
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Literal, Sequence


@dataclass(frozen=True)
class RepoRef:
    provider_name: str
    provider_type: str
    host: str
    path: str
    web_url: str
    api_repo_id: str | int | None = None


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    state: str = "open"
    labels: tuple[str, ...] = ()
    author: str = ""
    web_url: str = ""
    updated_at: str = ""
    last_edited_at: str | None = None
    last_editor: str | None = None
    is_pull_request: bool = False


@dataclass(frozen=True)
class IssueEdit:
    field: Literal["title", "body", "unknown"]
    editor: str | None
    edited_at: str


@dataclass(frozen=True)
class EditProvenance:
    supported: bool
    edits: tuple[IssueEdit, ...] = ()
    unexplained_update: bool = False


@dataclass(frozen=True)
class LabelEvent:
    event_id: str
    label: str
    actor: str
    created_at: str


@dataclass(frozen=True)
class Comment:
    id: str
    body: str
    author: str
    created_at: str
    updated_at: str = ""


@dataclass(frozen=True)
class ChangeRequest:
    number: int
    title: str
    body: str
    state: str
    draft: bool
    source_branch: str
    target_branch: str
    head_sha: str
    labels: tuple[str, ...] = ()
    author: str = ""
    web_url: str = ""
    is_fork: bool = True
    author_association: str = ""
    head_repo: str = ""
    merged: bool = False


@dataclass(frozen=True)
class ChangedFile:
    path: str
    additions: int
    deletions: int


@dataclass(frozen=True)
class Check:
    name: str
    state: str
    bucket: str
    details_url: str | None = None
    external_id: str | None = None
    kind: str = "unknown"
    allow_failure: bool = False
    waiting_for_approval: bool = False


@dataclass(frozen=True)
class CheckSet:
    checks: tuple[Check, ...]
    complete: bool
    overall_bucket: str
    fingerprint: str


@dataclass(frozen=True)
class DiffResult:
    text: str
    truncated: bool = False


@dataclass(frozen=True)
class ReviewComment:
    path: str
    line: int
    body: str
    severity: str = "info"
    side: str = "RIGHT"


@dataclass(frozen=True)
class ProviderUser:
    login: str
    can_write: bool | None = None


def _matches(name: str, patterns: Sequence[str]) -> bool:
    for pattern in patterns:
        if fnmatch.fnmatchcase(name, pattern) or name == pattern:
            return True
    return False


def aggregate_checks(
    checks: Sequence[Check],
    *,
    complete: bool,
    required_checks: Sequence[str] = (),
    approval_gated_checks: Sequence[str] = (),
    non_blocking_checks: Sequence[str] = (),
) -> CheckSet:
    """Aggregate provider checks with fail-closed classification.

    Required checks are always blocking. Approval-gated checks are exempt only
    while explicitly waiting for approval. Non-blocking checks never count
    toward pass and never block. Unconfigured waiting checks stay blocking.
    """
    classified: list[tuple[Check, str]] = []
    for check in checks:
        is_required = _matches(check.name, required_checks)
        if is_required:
            classification = "blocking"
        elif check.waiting_for_approval and _matches(check.name, approval_gated_checks):
            classification = "gated"
        elif _matches(check.name, non_blocking_checks):
            classification = "non_blocking"
        else:
            classification = "blocking"
        classified.append((check, classification))

    blocking_buckets = [check.bucket for check, cls in classified if cls == "blocking"]

    if not complete:
        overall = "pending"
    elif any(bucket in {"pending", "unknown"} for bucket in blocking_buckets):
        overall = "pending"
    elif any(bucket == "fail" for bucket in blocking_buckets):
        overall = "fail"
    elif blocking_buckets and all(bucket in {"pass", "skip"} for bucket in blocking_buckets) and any(
        bucket == "pass" for bucket in blocking_buckets
    ):
        overall = "pass"
    elif blocking_buckets and all(bucket == "skip" for bucket in blocking_buckets):
        overall = "skip"
    else:
        overall = "unknown"

    fingerprint_payload = {
        "complete": complete,
        "checks": [
            {
                "name": check.name,
                "state": check.state,
                "bucket": check.bucket,
                "details_url": check.details_url,
                "external_id": check.external_id,
                "kind": check.kind,
                "allow_failure": check.allow_failure,
                "waiting_for_approval": check.waiting_for_approval,
                "classification": cls,
            }
            for check, cls in sorted(
                classified,
                key=lambda item: (
                    item[0].name,
                    item[0].kind,
                    item[0].external_id or "",
                    item[0].state,
                    item[0].bucket,
                    item[1],
                ),
            )
        ],
    }
    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return CheckSet(
        checks=tuple(checks),
        complete=complete,
        overall_bucket=overall,
        fingerprint=fingerprint,
    )
