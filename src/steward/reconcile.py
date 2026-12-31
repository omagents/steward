from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from steward.config import Config, ConfigError, RepoConfig
from steward.models import RepoRef
from steward.providers.base import ProviderError, SCMProvider
from steward.scan import (
    ScanItem,
    ScanResult,
    _auth_label_event,
    _parse_ts,
    _root_origin_kind,
    content_hash,
    has_blocking_pass,
    required_checks_passed,
    resolve_provider,
    resolve_ref,
)
from steward.store import Store, Ticket, utcnow


@dataclass
class ReconcileResult:
    processed: int = 0
    transitions: list[dict[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _repo_config(config: Config, repo_key: str) -> RepoConfig | None:
    try:
        return config.repo_by_key(repo_key)
    except ConfigError:
        return None


def _transition_with_notify(
    store: Store,
    publisher: Any,
    ticket: Ticket,
    new_status: str,
    reason: str,
    *,
    expected_status: str | None = None,
    notify: bool = True,
) -> Ticket | None:
    current = store.get(ticket.work_key)
    if current is None:
        return None
    if expected_status is None:
        expected_status = current.status
    if current.status != expected_status:
        return None
    candidate = replace(
        current,
        status=new_status,
        notification_pending=True if (new_status == "needs_human" and notify) else current.notification_pending,
    )
    updated = store.update_cas(
        candidate,
        expected_status,
        supersede_review_on_done=(new_status == "done" and reason == "cr-closed"),
    )
    if updated is None:
        return None
    if notify and publisher is not None:
        try:
            if new_status == "needs_human":
                if hasattr(publisher, "mark_needs_human"):
                    publisher.mark_needs_human(updated, reason=reason)
                elif hasattr(publisher, "cleanup_terminal"):
                    publisher.cleanup_terminal(updated, reason=reason)
            else:
                if hasattr(publisher, "cleanup_terminal"):
                    publisher.cleanup_terminal(updated, reason=reason)
                elif hasattr(publisher, "remove_in_progress"):
                    publisher.remove_in_progress(updated)
        except Exception:
            return updated
    if updated.notification_pending:
        cleared = store.update(replace(updated, notification_pending=False))
        return cleared or updated
    return updated


def _issue_stop_label(
    provider: SCMProvider,
    ref: RepoRef,
    ticket: Ticket,
    repo: RepoConfig,
) -> bool:
    if ticket.kind in {"issue", "janitor", "security"} and ticket.number is not None:
        if ticket.cr_number is None or ticket.number != ticket.cr_number:
            try:
                issue = provider.get_issue(ref, ticket.number)
            except ProviderError:
                return False
            if repo.labels.skip in issue.labels or repo.labels.needs_human in issue.labels:
                return True
    return False


def reconcile_waiting_ci(
    config: Config,
    providers: Any,
    store: Store,
    refs: dict[str, RepoRef] | None,
    publisher: Any,
    *,
    kinds: set[str] | None = None,
    now: float | None = None,
) -> ReconcileResult:
    result = ReconcileResult()
    now_ts = now if now is not None else time.time()
    tickets = store.list_tickets(status="waiting_ci")
    for ticket in tickets:
        if kinds is not None and ticket.kind not in kinds and ticket.origin_kind not in kinds:
            continue
        result.processed += 1
        repo = _repo_config(config, ticket.repo_key)
        if repo is None:
            updated = store.update(
                replace(ticket, status="superseded", notification_pending=False)
            )
            result.transitions.append(
                {"work_key": ticket.work_key, "status": "superseded", "reason": "repo-removed"}
            )
            continue
        if repo.mode != "draft-pr":
            continue
        try:
            provider = resolve_provider(providers, repo)
            ref = resolve_ref(config, refs, repo)
        except ProviderError as exc:
            result.errors.append(f"{ticket.work_key}: {exc}")
            continue
        if ticket.cr_number is None:
            continue
        try:
            cr = provider.get_change_request(ref, ticket.cr_number)
        except ProviderError as exc:
            result.errors.append(f"{ticket.work_key}: {exc}")
            continue
        if cr.state != "open" or cr.merged:
            if _transition_with_notify(store, publisher, ticket, "done", "cr-closed"):
                result.transitions.append(
                    {"work_key": ticket.work_key, "status": "done", "reason": "cr-closed"}
                )
            continue
        if not cr.draft:
            if _transition_with_notify(store, publisher, ticket, "done", "cr-human-ready"):
                result.transitions.append(
                    {"work_key": ticket.work_key, "status": "done", "reason": "cr-human-ready"}
                )
            continue
        if ticket.published_head_sha and cr.head_sha != ticket.published_head_sha:
            if _transition_with_notify(store, publisher, ticket, "superseded", "head-moved"):
                result.transitions.append(
                    {"work_key": ticket.work_key, "status": "superseded", "reason": "head-moved"}
                )
            continue
        if (
            repo.labels.skip in cr.labels
            or repo.labels.needs_human in cr.labels
            or _issue_stop_label(provider, ref, ticket, repo)
        ):
            if _transition_with_notify(store, publisher, ticket, "needs_human", "stop-label"):
                result.transitions.append(
                    {"work_key": ticket.work_key, "status": "needs_human", "reason": "stop-label"}
                )
            continue
        if store.has_terminal_for_cr(ticket.repo_key, ticket.cr_number):
            if _transition_with_notify(store, publisher, ticket, "needs_human", "cr-terminal-sibling"):
                result.transitions.append(
                    {
                        "work_key": ticket.work_key,
                        "status": "needs_human",
                        "reason": "cr-terminal-sibling",
                    }
                )
            continue
        head = ticket.published_head_sha or ticket.head_sha or cr.head_sha
        try:
            checks = provider.list_checks(
                ref,
                head,
                change_request_number=cr.number,
                required_checks=repo.required_checks,
                approval_gated_checks=repo.approval_gated_checks,
                non_blocking_checks=repo.non_blocking_checks,
            )
        except ProviderError as exc:
            result.errors.append(f"{ticket.work_key}: {exc}")
            continue
        is_retro = ticket.kind == "retro" or ticket.origin_kind == "retro"
        if checks.complete and checks.overall_bucket == "fail":
            # A failed current head closes this waiting attempt so the scanner
            # can allocate the next bounded ci-fix attempt. Retro is different:
            # its CI failure always requires a human, never another code change.
            new_status = "needs_human" if is_retro else "done"
            reason = "retro-ci-failed" if is_retro else "ci-failed"
            if _transition_with_notify(store, publisher, ticket, new_status, reason):
                result.transitions.append(
                    {"work_key": ticket.work_key, "status": new_status, "reason": reason}
                )
            continue
        if checks.complete and checks.overall_bucket == "pass":
            ready_capable = (
                bool(checks.checks)
                and required_checks_passed(checks, repo.required_checks)
                and has_blocking_pass(checks, repo)
            )
            published_at = ticket.published_at or ticket.created_at
            published_ts = _parse_ts(published_at)
            grace_elapsed = published_ts is not None and now_ts - published_ts >= repo.ready_grace_seconds
            if ready_capable and grace_elapsed:
                if ticket.kind == "ci-fix":
                    # The repair attempt is complete. The parent/tracker stays
                    # waiting for a separately claimed ready work key.
                    if _transition_with_notify(store, publisher, ticket, "done", "ci-fix-green"):
                        result.transitions.append(
                            {"work_key": ticket.work_key, "status": "done", "reason": "ci-fix-green"}
                        )
                # Primary/tracking parents stay waiting: only a claimed ready
                # ticket may perform the ready write and close them.
                continue
            # Missing required checks or an unelapsed grace period is still a
            # bounded wait and must eventually time out, never look green.
            if _wait_timeout(store, publisher, ticket, repo, now_ts, result):
                continue
            continue
        if _wait_timeout(store, publisher, ticket, repo, now_ts, result):
            continue
    return result


def _wait_timeout(
    store: Store,
    publisher: Any,
    ticket: Ticket,
    repo: RepoConfig,
    now_ts: float,
    result: ReconcileResult,
) -> bool:
    published_at = ticket.published_at or ticket.created_at
    published_ts = _parse_ts(published_at)
    if published_ts is None:
        return False
    if now_ts - published_ts < repo.waiting_ci_timeout_seconds:
        return False
    if _transition_with_notify(store, publisher, ticket, "needs_human", "waiting-timeout"):
        result.transitions.append(
            {"work_key": ticket.work_key, "status": "needs_human", "reason": "waiting-timeout"}
        )
    return True


def _item_from_ticket(repo: RepoConfig, ticket: Ticket, *, claimed: bool) -> ScanItem:
    payload = dict(ticket.payload or {})
    return ScanItem(
        work_key=ticket.work_key,
        kind=ticket.kind,
        provider=ticket.provider,
        repo_key=ticket.repo_key,
        repo_url=repo.url,
        number=ticket.number,
        source_branch=ticket.source_branch,
        target_branch=ticket.target_branch,
        head_sha=ticket.head_sha,
        attempt=ticket.attempt,
        request_id=str(payload.get("request_id") or ""),
        finding_id=str(payload.get("finding_id") or ""),
        finding=payload,
        period=str(payload.get("period") or ""),
        mode=repo.mode,
        language=repo.language,
        max_changed_lines=repo.max_changed_lines,
        max_attempts=repo.max_attempts,
        reset_generation=ticket.reset_generation,
        cr_reset_generation=ticket.cr_reset_generation,
        origin_kind=ticket.origin_kind,
        authorized_by=ticket.authorized_by,
        authorized_at=ticket.authorized_at,
        authorization_event_id=ticket.authorization_event_id,
        authorized_content_hash=ticket.authorized_content_hash,
        claimed=claimed,
    )


def run_due_retry_wait(
    config: Config,
    providers: Any,
    store: Store,
    refs: dict[str, RepoRef] | None,
    publisher: Any,
    *,
    kinds: set[str] | None = None,
    now: float | None = None,
) -> ScanResult:
    result = ScanResult()
    now_ts = now if now is not None else time.time()
    for ticket in store.list_tickets(status="retry_wait"):
        if kinds is not None and ticket.kind not in kinds and ticket.origin_kind not in kinds:
            continue
        if ticket.kind in {"status-report", "status-track"}:
            continue
        if ticket.next_retry_at is not None:
            due_ts = _parse_ts(ticket.next_retry_at)
            if due_ts is not None and due_ts > now_ts:
                continue
        repo = _repo_config(config, ticket.repo_key)
        if repo is None:
            current = store.get(ticket.work_key)
            if current is not None and current.status == "retry_wait":
                store.update_cas(
                    replace(current, status="superseded", notification_pending=False), "retry_wait"
                )
            continue
        if repo.mode != "draft-pr":
            continue
        try:
            provider = resolve_provider(providers, repo)
            ref = resolve_ref(config, refs, repo)
        except ProviderError as exc:
            result.errors.append(f"{ticket.work_key}: {exc}")
            continue
        if ticket.kind == "ci-fix":
            if ticket.cr_number is None:
                continue
            try:
                cr = provider.get_change_request(ref, ticket.cr_number)
            except ProviderError as exc:
                result.errors.append(f"{ticket.work_key}: {exc}")
                continue
            last = store.get_last_published_ticket(repo.key, cr.number, ticket.source_branch)
            if (
                cr.state != "open"
                or cr.merged
                or not cr.draft
                or last is None
                or last.published_head_sha != cr.head_sha
            ):
                current = store.get(ticket.work_key)
                if current is not None and current.status == "retry_wait":
                    store.update_cas(replace(current, status="superseded"), "retry_wait")
                continue
            try:
                checks = provider.list_checks(
                    ref,
                    cr.head_sha,
                    change_request_number=cr.number,
                    required_checks=repo.required_checks,
                    approval_gated_checks=repo.approval_gated_checks,
                    non_blocking_checks=repo.non_blocking_checks,
                )
            except ProviderError as exc:
                result.errors.append(f"{ticket.work_key}: {exc}")
                continue
            if checks.complete and checks.overall_bucket == "pass":
                current = store.get(ticket.work_key)
                if current is None or current.status != "retry_wait":
                    continue
                updated = store.update_cas(replace(current, status="superseded"), "retry_wait")
                if updated is None:
                    continue
                generation = store.current_reset_generation(repo.key, "cr", str(cr.number))
                root_kind = ticket.origin_kind or _root_origin_kind(
                    store, repo.key, cr.number, cr.source_branch
                )
                if root_kind not in {"issue", "janitor", "security", "retro"}:
                    root_kind = "issue"
                wait_key = f"ci-wait:{repo.key}:{cr.number}:{cr.head_sha}:s{updated.id}"
                if store.get(wait_key) is None:
                    store.claim(
                        Ticket(
                            work_key=wait_key,
                            provider=repo.provider,
                            repo_key=repo.key,
                            kind=root_kind,
                            number=ticket.number,
                            cr_number=cr.number,
                            source_branch=cr.source_branch,
                            target_branch=cr.target_branch,
                            head_sha=cr.head_sha,
                            published_head_sha=cr.head_sha,
                            published_at=utcnow(),
                            attempt=0,
                            origin_kind=root_kind,
                            tracking_only=True,
                            status="waiting_ci",
                            cr_reset_generation=generation,
                            payload={"origin_ticket": ticket.work_key, "from_ci_fix": True},
                        )
                    )
                continue
            if checks.complete and checks.overall_bucket == "fail":
                claimed = store.claim(
                    replace(
                        ticket,
                        owner=ticket.owner or "retry",
                        lease_expires_at=_iso(now_ts + 3600),
                    )
                )
                if claimed.outcome == "retry" and claimed.ticket is not None:
                    result.items.append(_item_from_ticket(repo, claimed.ticket, claimed=True))
                continue
            current = store.get(ticket.work_key)
            if current is None or current.status != "retry_wait":
                continue
            new_count = current.retry_count + 1
            if new_count >= current.max_retries:
                _transition_with_notify(
                    store,
                    publisher,
                    current,
                    "needs_human",
                    "retry-exhausted",
                    expected_status="retry_wait",
                )
            else:
                delay = min(3600, 60 * (2 ** (new_count - 1)))
                store.update_cas(
                    replace(
                        current,
                        status="retry_wait",
                        retry_count=new_count,
                        next_retry_at=_iso(now_ts + delay),
                    ),
                    "retry_wait",
                )
            continue
        if ticket.kind in {"issue", "reply"} and ticket.number is not None:
            try:
                issue = provider.get_issue(ref, ticket.number)
            except ProviderError as exc:
                result.errors.append(f"{ticket.work_key}: {exc}")
                continue
            label = repo.labels.ready if ticket.kind == "issue" else repo.labels.reply
            invalid = issue.state not in {"open", "opened"} or label not in issue.labels
            event = None
            if not invalid:
                event, _problem = _auth_label_event(provider, ref, issue, label, store)
                if event is None:
                    invalid = True
                elif ticket.authorized_content_hash and content_hash(issue.title, issue.body) != ticket.authorized_content_hash:
                    invalid = True
                elif ticket.authorized_by and event.actor != ticket.authorized_by:
                    invalid = True
            if invalid:
                current = store.get(ticket.work_key)
                if current is not None and current.status == "retry_wait":
                    store.update_cas(replace(current, status="superseded"), "retry_wait")
                continue
        claimed = store.claim(
            replace(
                ticket,
                owner=ticket.owner or "retry",
                lease_expires_at=_iso(now_ts + 3600),
            )
        )
        if claimed.outcome == "retry" and claimed.ticket is not None:
            result.items.append(_item_from_ticket(repo, claimed.ticket, claimed=True))
    return result
