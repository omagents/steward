from __future__ import annotations

import fnmatch
import hashlib
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Sequence

from steward.config import Config, ConfigError, RepoConfig
from steward.dep_review import Classification, classify_change_request
from steward.models import ChangeRequest, CheckSet, EditProvenance, Issue, LabelEvent, RepoRef
from steward.providers.base import ProviderError, SCMProvider
from steward.providers.registry import build_repo_ref
from steward.state import make_work_key, parse_attempt
from steward.store import Store, Ticket, utcnow


@dataclass
class ScanItem:
    work_key: str = ""
    kind: str = ""
    provider: str = ""
    repo_key: str = ""
    repo_url: str = ""
    number: int | None = None
    source_branch: str = ""
    target_branch: str = ""
    head_sha: str = ""
    attempt: int = 0
    request_id: str = ""
    finding_id: str = ""
    finding: dict[str, Any] = field(default_factory=dict)
    period: str = ""
    mode: str = ""
    language: str = ""
    max_changed_lines: int = 300
    max_attempts: int = 3
    reset_generation: int = 0
    cr_reset_generation: int = 0
    origin_kind: str = ""
    authorized_by: str | None = None
    authorized_at: str | None = None
    authorization_event_id: str | None = None
    authorized_content_hash: str | None = None
    claimed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ScanResult:
    items: list[ScanItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Per-repository error texts for the same errors (status report health).
    errors_by_repo: dict[str, list[str]] = field(default_factory=dict)


def resolve_provider(providers: Any, repo: RepoConfig) -> SCMProvider:
    if isinstance(providers, dict):
        if repo.key in providers:
            return providers[repo.key]
        if repo.provider in providers:
            return providers[repo.provider]
        raise ProviderError(f"no provider configured for {repo.key}")
    if isinstance(providers, (list, tuple)):
        for provider in providers:
            if getattr(provider, "name", None) == repo.provider:
                return provider
        raise ProviderError(f"no provider configured for {repo.provider}")
    return providers


def resolve_ref(config: Config, refs: dict[str, RepoRef] | None, repo: RepoConfig) -> RepoRef:
    if refs and repo.key in refs:
        return refs[repo.key]
    provider_cfg = config.provider_by_name(repo.provider)
    return build_repo_ref(provider_cfg, repo.url)


def build_repo_refs(config: Config) -> dict[str, RepoRef]:
    refs: dict[str, RepoRef] = {}
    for repo in config.repos:
        provider_cfg = config.provider_by_name(repo.provider)
        refs[repo.key] = build_repo_ref(provider_cfg, repo.url)
    return refs


def content_hash(title: str, body: str) -> str:
    return hashlib.sha256(f"{title}\0{body}".encode("utf-8")).hexdigest()


def issue_payload(issue: Issue) -> dict[str, Any]:
    return {
        "number": issue.number,
        "title": issue.title,
        "body": issue.body,
        "state": issue.state,
        "labels": list(issue.labels),
        "author": issue.author,
        "web_url": issue.web_url,
        "updated_at": issue.updated_at,
        "last_edited_at": issue.last_edited_at,
        "last_editor": issue.last_editor,
    }


def cr_payload(cr: ChangeRequest) -> dict[str, Any]:
    return {
        "number": cr.number,
        "title": cr.title,
        "body": cr.body,
        "state": cr.state,
        "draft": cr.draft,
        "source_branch": cr.source_branch,
        "target_branch": cr.target_branch,
        "head_sha": cr.head_sha,
        "labels": list(cr.labels),
        "author": cr.author,
        "web_url": cr.web_url,
        "is_fork": cr.is_fork,
        "author_association": cr.author_association,
        "head_repo": cr.head_repo,
        "merged": cr.merged,
    }


def matches_pattern(name: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) or name == pattern for pattern in patterns)


def required_checks_passed(checks: CheckSet, required_checks: Sequence[str]) -> bool:
    for required in required_checks:
        matching = [
            check
            for check in checks.checks
            if check.name == required or fnmatch.fnmatchcase(check.name, required)
        ]
        if not matching or not all(check.bucket == "pass" for check in matching):
            return False
    return True


def has_blocking_pass(checks: CheckSet, repo: RepoConfig) -> bool:
    for check in checks.checks:
        if check.bucket != "pass":
            continue
        if check.waiting_for_approval and matches_pattern(check.name, repo.approval_gated_checks):
            continue
        if matches_pattern(check.name, repo.non_blocking_checks):
            continue
        return True
    return False


def _auth_label_event(
    provider: SCMProvider,
    ref: RepoRef,
    issue: Issue,
    label: str,
    store: Store,
) -> tuple[LabelEvent | None, str]:
    try:
        event = provider.get_issue_label_event(ref, issue.number, label)
    except ProviderError as exc:
        return None, f"label event read failed: {exc}"
    if event is None:
        return None, "missing label event"
    actor = event.actor
    if not actor:
        return None, "label event has no actor"
    try:
        if not provider.can_actor_write(ref, actor):
            return None, f"label actor {actor!r} is not a verified writer"
    except ProviderError as exc:
        return None, f"label actor permission check failed: {exc}"
    try:
        provenance = provider.get_issue_edit_provenance(ref, issue.number, since=event.created_at)
    except ProviderError as exc:
        return None, f"edit provenance check failed: {exc}"
    if provenance.unexplained_update:
        return None, "unexplained issue update after authorization"
    for edit in provenance.edits:
        if not edit.editor:
            return None, f"{edit.field} edit by unknown actor after authorization"
        try:
            writer = provider.can_actor_write(ref, edit.editor)
        except ProviderError as exc:
            return None, f"edit actor permission check failed: {exc}"
        if not writer:
            return None, f"{edit.field} edited by non-writer {edit.editor!r} after authorization"
    return event, ""


def _root_origin_kind(store: Store, repo_key: str, cr_number: int, source_branch: str) -> str:
    tickets = store.list_tickets(repo_key=repo_key, cr_number=cr_number)
    root_kinds = {"issue", "janitor", "security", "retro"}
    candidates = [
        ticket
        for ticket in tickets
        if not ticket.tracking_only and ticket.kind in root_kinds and ticket.source_branch == source_branch
    ]
    if not candidates:
        candidates = [
            ticket
            for ticket in tickets
            if not ticket.tracking_only and ticket.kind in root_kinds
        ]
    if not candidates:
        return "issue"
    candidates.sort(
        key=lambda ticket: (
            0 if ticket.published_head_sha else 1,
            ticket.id if ticket.id is not None else 0,
        )
    )
    return candidates[0].kind


def _default_branch(provider: SCMProvider, ref: RepoRef) -> str:
    try:
        return provider.get_default_branch(ref)
    except ProviderError:
        return "main"


def scan_issues(
    config: Config,
    providers: Any,
    store: Store,
    refs: dict[str, RepoRef] | None,
    repo: RepoConfig,
    *,
    now: float | None = None,
) -> ScanResult:
    result = ScanResult()
    provider = resolve_provider(providers, repo)
    ref = resolve_ref(config, refs, repo)
    try:
        issues = provider.list_open_issues(ref)
    except ProviderError as exc:
        result.errors.append(f"{repo.key} issue: {exc}")
        return result
    target_branch = _default_branch(provider, ref)
    now_ts = int(now if now is not None else time.time())
    for issue in issues:
        if issue.state not in {"open", "opened"}:
            continue
        if repo.labels.ready not in issue.labels:
            continue
        if repo.labels.skip in issue.labels or repo.labels.needs_human in issue.labels:
            continue
        try:
            event, problem = _auth_label_event(provider, ref, issue, repo.labels.ready, store)
            if event is None:
                continue
            generation = store.current_reset_generation(repo.key, "issue", str(issue.number))
            work_key = make_work_key("issue", repo.key, issue.number, reset_generation=generation)
            if store.has_work_key(work_key):
                continue
            branch = f"steward/issue-{issue.number}-"
            if generation > 0:
                branch += f"r{generation}-"
            branch += str(now_ts)
            result.items.append(
                ScanItem(
                    work_key=work_key,
                    kind="issue",
                    provider=repo.provider,
                    repo_key=repo.key,
                    repo_url=repo.url,
                    number=issue.number,
                    source_branch=branch,
                    target_branch=target_branch,
                    mode=repo.mode,
                    language=repo.language,
                    max_changed_lines=repo.max_changed_lines,
                    max_attempts=repo.max_attempts,
                    reset_generation=generation,
                    authorized_by=event.actor,
                    authorized_at=event.created_at,
                    authorization_event_id=event.event_id,
                    authorized_content_hash=content_hash(issue.title, issue.body),
                    finding={"issue": issue_payload(issue)},
                )
            )
        except ProviderError as exc:
            result.errors.append(f"{repo.key} issue #{issue.number}: {exc}")
    return result


def scan_replies(
    config: Config,
    providers: Any,
    store: Store,
    refs: dict[str, RepoRef] | None,
    repo: RepoConfig,
    *,
    now: float | None = None,
) -> ScanResult:
    result = ScanResult()
    provider = resolve_provider(providers, repo)
    ref = resolve_ref(config, refs, repo)
    try:
        issues = provider.list_open_issues(ref)
    except ProviderError as exc:
        result.errors.append(f"{repo.key} reply: {exc}")
        return result
    target_branch = _default_branch(provider, ref)
    for issue in issues:
        if issue.state not in {"open", "opened"}:
            continue
        if repo.labels.reply not in issue.labels:
            continue
        if repo.labels.replied in issue.labels:
            continue
        if repo.labels.skip in issue.labels or repo.labels.needs_human in issue.labels:
            continue
        try:
            event, problem = _auth_label_event(provider, ref, issue, repo.labels.reply, store)
            if event is None:
                continue
            request_id = event.event_id
            generation = store.current_reset_generation(repo.key, "reply", str(issue.number))
            work_key = make_work_key(
                "reply",
                repo.key,
                issue.number,
                request_id=request_id or None,
                reset_generation=generation,
            )
            if store.has_work_key(work_key):
                continue
            result.items.append(
                ScanItem(
                    work_key=work_key,
                    kind="reply",
                    provider=repo.provider,
                    repo_key=repo.key,
                    repo_url=repo.url,
                    number=issue.number,
                    source_branch="",
                    target_branch=target_branch,
                    request_id=request_id,
                    mode=repo.mode,
                    language=repo.language,
                    max_changed_lines=repo.max_changed_lines,
                    max_attempts=repo.max_attempts,
                    reset_generation=generation,
                    authorized_by=event.actor,
                    authorized_at=event.created_at,
                    authorization_event_id=event.event_id,
                    authorized_content_hash=content_hash(issue.title, issue.body),
                    finding={"issue": issue_payload(issue), "label_event_id": event.event_id},
                )
            )
        except ProviderError as exc:
            result.errors.append(f"{repo.key} reply #{issue.number}: {exc}")
    return result


def _bot_login(provider: SCMProvider) -> str | None:
    try:
        return provider.check_auth().login
    except ProviderError:
        return None


def _remote_attempts(
    provider: SCMProvider,
    ref: RepoRef,
    cr_number: int,
    *,
    bot_login: str | None,
    reset_generation: int,
) -> int:
    attempts: list[int] = []
    if not bot_login:
        return 0
    try:
        comments = provider.list_change_request_comments(ref, cr_number)
    except ProviderError:
        comments = []
    for comment in comments:
        value = parse_attempt(
            comment.body,
            author=comment.author,
            bot_login=bot_login,
            reset_generation=reset_generation,
        )
        if value is not None:
            attempts.append(value)
    try:
        reviews = provider.list_change_request_reviews(ref, cr_number)
    except ProviderError:
        reviews = []
    for review in reviews:
        body = str(review.get("body") or "")
        author = review.get("author")
        value = parse_attempt(
            body,
            author=author,
            bot_login=bot_login,
            reset_generation=reset_generation,
        )
        if value is not None:
            attempts.append(value)
    return max(attempts) if attempts else 0


def scan_ci_fixes(
    config: Config,
    providers: Any,
    store: Store,
    refs: dict[str, RepoRef] | None,
    repo: RepoConfig,
    *,
    now: float | None = None,
) -> ScanResult:
    result = ScanResult()
    provider = resolve_provider(providers, repo)
    ref = resolve_ref(config, refs, repo)
    try:
        change_requests = provider.list_open_change_requests(ref)
    except ProviderError as exc:
        result.errors.append(f"{repo.key} ci-fix: {exc}")
        return result
    bot_login = _bot_login(provider)
    active_statuses = {"queued", "running", "waiting_ci", "retry_wait", "interrupted"}
    for cr in change_requests:
        if cr.state != "open" or cr.merged:
            continue
        if not cr.source_branch.startswith("steward/"):
            continue
        if not cr.draft:
            continue
        if store.has_terminal_for_cr(repo.key, cr.number):
            continue
        last = store.get_last_published_ticket(repo.key, cr.number, cr.source_branch)
        if last is None or last.published_head_sha != cr.head_sha:
            continue
        tickets = store.list_tickets(repo_key=repo.key, cr_number=cr.number)
        if any(ticket.kind == "retro" or ticket.origin_kind == "retro" for ticket in tickets):
            continue
        suppressed = False
        for ticket in tickets:
            if ticket.status in active_statuses and (
                ticket.kind in {"ci-fix", "ready", "review"} or ticket.tracking_only
            ):
                suppressed = True
                break
        if suppressed:
            continue
        generation = store.current_reset_generation(repo.key, "cr", str(cr.number))
        recorded = store.next_attempt_for_cr(repo.key, cr.number, reset_generation=generation)
        remote = _remote_attempts(
            provider,
            ref,
            cr.number,
            bot_login=bot_login,
            reset_generation=generation,
        )
        next_attempt = max(recorded, remote) + 1
        if next_attempt > repo.max_attempts:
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
            result.errors.append(f"{repo.key} ci-fix checks #{cr.number}: {exc}")
            continue
        if not checks.complete or checks.overall_bucket != "fail":
            continue
        work_key = make_work_key(
            "ci-fix",
            repo.key,
            cr.number,
            attempt=next_attempt,
            reset_generation=generation,
        )
        if store.has_work_key(work_key):
            continue
        origin_kind = _root_origin_kind(store, repo.key, cr.number, cr.source_branch)
        result.items.append(
            ScanItem(
                work_key=work_key,
                kind="ci-fix",
                provider=repo.provider,
                repo_key=repo.key,
                repo_url=repo.url,
                number=cr.number,
                source_branch=cr.source_branch,
                target_branch=cr.target_branch,
                head_sha=cr.head_sha,
                attempt=next_attempt,
                mode=repo.mode,
                language=repo.language,
                max_changed_lines=repo.max_changed_lines,
                max_attempts=repo.max_attempts,
                reset_generation=generation,
                cr_reset_generation=generation,
                origin_kind=origin_kind,
                finding={
                    "cr": cr_payload(cr),
                    "attempt": next_attempt,
                    "check_fingerprint": checks.fingerprint,
                },
            )
        )
    return result


def scan_ready(
    config: Config,
    providers: Any,
    store: Store,
    refs: dict[str, RepoRef] | None,
    repo: RepoConfig,
    *,
    now: float | None = None,
) -> ScanResult:
    result = ScanResult()
    provider = resolve_provider(providers, repo)
    ref = resolve_ref(config, refs, repo)
    try:
        change_requests = provider.list_open_change_requests(ref)
    except ProviderError as exc:
        result.errors.append(f"{repo.key} ready: {exc}")
        return result
    now_ts = now if now is not None else time.time()
    for cr in change_requests:
        if cr.state != "open" or cr.merged or not cr.draft:
            continue
        if not cr.source_branch.startswith("steward/"):
            continue
        if store.has_terminal_for_cr(repo.key, cr.number):
            continue
        last = store.get_last_published_ticket(repo.key, cr.number, cr.source_branch)
        if last is None or last.published_head_sha != cr.head_sha:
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
            result.errors.append(f"{repo.key} ready checks #{cr.number}: {exc}")
            continue
        if not checks.complete or checks.overall_bucket != "pass":
            continue
        if not checks.checks:
            continue
        if not required_checks_passed(checks, repo.required_checks):
            continue
        if not has_blocking_pass(checks, repo):
            continue
        published_at = last.published_at
        if not published_at:
            continue
        from steward.scan import _parse_ts  # local import to avoid clutter

        published_ts = _parse_ts(published_at)
        if published_ts is None:
            continue
        if now_ts - published_ts < repo.ready_grace_seconds:
            continue
        generation = store.current_reset_generation(repo.key, "cr", str(cr.number))
        work_key = make_work_key(
            "ready",
            repo.key,
            cr.number,
            head_sha=cr.head_sha,
            check_fingerprint=checks.fingerprint,
            reset_generation=generation,
        )
        if store.has_work_key(work_key):
            continue
        origin_kind = _root_origin_kind(store, repo.key, cr.number, cr.source_branch)
        result.items.append(
            ScanItem(
                work_key=work_key,
                kind="ready",
                provider=repo.provider,
                repo_key=repo.key,
                repo_url=repo.url,
                number=cr.number,
                source_branch=cr.source_branch,
                target_branch=cr.target_branch,
                head_sha=cr.head_sha,
                mode=repo.mode,
                language=repo.language,
                max_changed_lines=repo.max_changed_lines,
                max_attempts=repo.max_attempts,
                reset_generation=generation,
                cr_reset_generation=generation,
                origin_kind=origin_kind,
                finding={
                    "cr": cr_payload(cr),
                    "check_fingerprint": checks.fingerprint,
                    "checks": [check.name for check in checks.checks],
                },
            )
        )
    return result


def _parse_ts(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def scan_reviews(
    config: Config,
    providers: Any,
    store: Store,
    refs: dict[str, RepoRef] | None,
    repo: RepoConfig,
    *,
    now: float | None = None,
) -> ScanResult:
    result = ScanResult()
    if not repo.review:
        return result
    provider = resolve_provider(providers, repo)
    ref = resolve_ref(config, refs, repo)
    try:
        change_requests = provider.list_open_change_requests(ref)
    except ProviderError as exc:
        result.errors.append(f"{repo.key} review: {exc}")
        return result
    bot_login = _bot_login(provider)
    done_reviews = store.list_tickets(repo_key=repo.key, kind="review", status="done")
    for cr in change_requests:
        if cr.state != "open" or cr.merged:
            continue
        if cr.is_fork:
            continue
        if cr.source_branch.startswith("steward/"):
            last = store.get_last_published_ticket(repo.key, cr.number, cr.source_branch)
            if last is None or last.published_head_sha != cr.head_sha:
                continue
        else:
            if cr.author not in repo.allowed_authors:
                continue
        if cr.draft and not repo.review_draft:
            continue
        if store.has_terminal_for_cr(repo.key, cr.number):
            continue
        if any(t.cr_number == cr.number and t.head_sha == cr.head_sha for t in done_reviews):
            continue
        try:
            reviews = provider.list_change_request_reviews(ref, cr.number)
        except ProviderError as exc:
            result.errors.append(f"{repo.key} review markers #{cr.number}: {exc}")
            continue
        if bot_login:
            marker = f"steward:review head={cr.head_sha}"
            if any(
                review.get("author") == bot_login
                and (review.get("head") == cr.head_sha or marker in str(review.get("body") or ""))
                for review in reviews
            ):
                continue
        generation = store.current_reset_generation(repo.key, "cr", str(cr.number))
        work_key = make_work_key(
            "review", repo.key, cr.number, head_sha=cr.head_sha, reset_generation=generation
        )
        if store.has_work_key(work_key):
            continue
        origin_kind = _root_origin_kind(store, repo.key, cr.number, cr.source_branch)
        result.items.append(
            ScanItem(
                work_key=work_key,
                kind="review",
                provider=repo.provider,
                repo_key=repo.key,
                repo_url=repo.url,
                number=cr.number,
                source_branch=cr.source_branch,
                target_branch=cr.target_branch,
                head_sha=cr.head_sha,
                mode=repo.mode,
                language=repo.language,
                max_changed_lines=repo.max_changed_lines,
                max_attempts=repo.max_attempts,
                reset_generation=generation,
                cr_reset_generation=generation,
                origin_kind=origin_kind,
                finding={"cr": cr_payload(cr), "expected_head_sha": cr.head_sha},
            )
        )
    return result


def scan_retro(
    config: Config,
    providers: Any,
    store: Store,
    refs: dict[str, RepoRef] | None,
    repo: RepoConfig,
    *,
    now: float | None = None,
) -> ScanResult:
    result = ScanResult()
    if not config.retro.enabled or config.retro.target_repo != repo.key:
        return result
    if repo.mode == "observe":
        return result
    provider = resolve_provider(providers, repo)
    ref = resolve_ref(config, refs, repo)
    now_ts = now if now is not None else time.time()
    period = str(int(now_ts) // (config.retro.interval_days * 86400))
    work_key = make_work_key("retro", repo.key, period=period)
    if store.has_work_key(work_key):
        return result
    result.items.append(
        ScanItem(
            work_key=work_key,
            kind="retro",
            provider=repo.provider,
            repo_key=repo.key,
            repo_url=repo.url,
            number=None,
            source_branch="",
            target_branch=_default_branch(provider, ref),
            period=period,
            mode=repo.mode,
            language=repo.language,
            max_changed_lines=repo.max_changed_lines,
            max_attempts=repo.max_attempts,
            finding={"period": period},
        )
    )
    return result


def scan_janitor(
    config: Config,
    providers: Any,
    store: Store,
    refs: dict[str, RepoRef] | None,
    repo: RepoConfig,
    *,
    now: float | None = None,
) -> ScanResult:
    # Discovery is performed by the orchestrator under the writer lock; this
    # lock-free scanner does not launch any sandboxed discovery itself.
    return ScanResult()


def scan_security(
    config: Config,
    providers: Any,
    store: Store,
    refs: dict[str, RepoRef] | None,
    repo: RepoConfig,
    *,
    now: float | None = None,
) -> ScanResult:
    # Discovery is performed by the orchestrator under the writer lock.
    return ScanResult()


def scan_dependency_reviews(
    config: Config,
    providers: Any,
    store: Store,
    refs: dict[str, RepoRef] | None,
    repo: RepoConfig,
    *,
    now: float | None = None,
) -> ScanResult:
    """Select bot-authored dependency change requests for a compatibility verdict.

    Authorization is the repository's resolved bot list alone (spec §6.1):
    ``allowed_authors`` is deliberately not consulted, forks are excluded,
    and bot change requests are never on ``steward/`` branches. Classification
    here is a files-only pre-filter; the orchestrator recomputes it with the
    manifest text before rendering the verdict prompt.
    """
    result = ScanResult()
    dep = repo.dependency_review
    if dep is None or not repo.review:
        return result
    if repo.mode != "draft-pr":
        return result
    provider = resolve_provider(providers, repo)
    ref = resolve_ref(config, refs, repo)
    try:
        change_requests = provider.list_open_change_requests(ref)
    except ProviderError as exc:
        result.errors.append(f"{repo.key} dep-review: {exc}")
        return result
    bot_login = _bot_login(provider)
    done_tickets = store.list_tickets(repo_key=repo.key, kind="dep-review", status="done")
    for cr in change_requests:
        if cr.state != "open" or cr.merged or cr.is_fork:
            continue
        if cr.source_branch.startswith("steward/"):
            continue
        if cr.author not in dep.bot_logins:
            continue
        if store.has_terminal_for_cr(repo.key, cr.number):
            continue
        if any(t.cr_number == cr.number and t.head_sha == cr.head_sha for t in done_tickets):
            continue
        try:
            reviews = provider.list_change_request_reviews(ref, cr.number)
        except ProviderError as exc:
            result.errors.append(f"{repo.key} dep-review markers #{cr.number}: {exc}")
            continue
        dep_marker = f"steward:dep-review head={cr.head_sha}"
        if bot_login and any(
            review.get("author") == bot_login
            and review.get("head") == cr.head_sha
            and (review.get("kind") == "dep-review" or dep_marker in str(review.get("body") or ""))
            for review in reviews
        ):
            continue
        try:
            files = provider.get_change_request_files(ref, cr.number)
        except ProviderError as exc:
            result.errors.append(f"{repo.key} dep-review files #{cr.number}: {exc}")
            continue
        changed_paths = [changed.path for changed in files]
        # package.json confinement is decided at execution time from base/head
        # text; here it is assumed confined so npm dependency PRs are selected.
        provisional = classify_change_request(
            changed_paths,
            manifest_paths_diff={
                path: True for path in changed_paths if path.replace("\\", "/").rsplit("/", 1)[-1] == "package.json"
            },
            max_manifest_paths=dep.max_manifest_paths,
        )
        if provisional.classification == Classification.NOT_DEPENDENCY:
            continue
        generation = store.current_reset_generation(repo.key, "cr", str(cr.number))
        work_key = make_work_key(
            "dep-review", repo.key, cr.number, head_sha=cr.head_sha, reset_generation=generation
        )
        if store.has_work_key(work_key):
            continue
        result.items.append(
            ScanItem(
                work_key=work_key,
                kind="dep-review",
                provider=repo.provider,
                repo_key=repo.key,
                repo_url=repo.url,
                number=cr.number,
                source_branch=cr.source_branch,
                target_branch=cr.target_branch,
                head_sha=cr.head_sha,
                mode=repo.mode,
                language=repo.language,
                max_changed_lines=repo.max_changed_lines,
                max_attempts=repo.max_attempts,
                reset_generation=generation,
                cr_reset_generation=generation,
                origin_kind="",
                finding={
                    "cr": cr_payload(cr),
                    "expected_head_sha": cr.head_sha,
                    "classification": provisional.classification.value,
                    "manifest_paths": list(provisional.manifest_paths),
                    "reason": provisional.reason,
                },
            )
        )
    return result


_SCAN_BY_KIND = {
    "issue": scan_issues,
    "reply": scan_replies,
    "ci-fix": scan_ci_fixes,
    "ready": scan_ready,
    "review": scan_reviews,
    "dep-review": scan_dependency_reviews,
    "janitor": scan_janitor,
    "security": scan_security,
    "retro": scan_retro,
}


def scan(
    config: Config,
    providers: Any,
    store: Store,
    *,
    kinds: set[str] | None = None,
    refs: dict[str, RepoRef] | None = None,
    now: float | None = None,
) -> ScanResult:
    result = ScanResult()
    if refs is None:
        refs = build_repo_refs(config)
    selected = sorted(kinds) if kinds is not None else list(_SCAN_BY_KIND)
    for repo in config.repos:
        if repo.is_status_repo:
            # Status repositories are report sinks, never maintenance targets (spec 2026-12-31 §4).
            continue
        for kind in selected:
            scanner = _SCAN_BY_KIND.get(kind)
            if scanner is None:
                continue
            try:
                sub = scanner(config, providers, store, refs, repo, now=now)
            except Exception as exc:  # per-repo/kind error isolation
                message = f"{repo.key} {kind}: {type(exc).__name__}: {exc}"
                result.errors.append(message)
                result.errors_by_repo.setdefault(repo.key, []).append(
                    f"{kind}: {type(exc).__name__}: {exc}"
                )
                continue
            result.items.extend(sub.items)
            result.errors.extend(sub.errors)
            for error in sub.errors:
                if error.startswith(f"{repo.key} "):
                    result.errors_by_repo.setdefault(repo.key, []).append(error[len(repo.key) + 1:])
    return result
