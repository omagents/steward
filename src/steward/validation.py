from __future__ import annotations

import fnmatch
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from steward.models import ChangeRequest, CheckSet, Issue, LabelEvent, RepoRef
from steward.providers.base import ProviderError, SCMProvider
from steward.sandbox import PatchSet, SandboxError, parse_patch_text
from steward.sanitize import OutboundSanitizationError, detect_secrets, neutralize_outbound_commands
from steward.state import DEFAULT_PROTECTED_PATHS, protected_paths_touched

_MARKER_RE = re.compile(r"<!--\s*steward:.*?-->", re.IGNORECASE | re.DOTALL)
_UNCLOSED_PREFIX_RE = re.compile(r"<!--\s*steward:", re.IGNORECASE)
from steward.dep_review import LOCKFILE_BASENAMES

# One definition of "lockfile" for classification and publication guards
# (spec §4.1). Compared casefolded, like the path basename it is matched against.
_LOCKFILES = frozenset(name.casefold() for name in LOCKFILE_BASENAMES)


@dataclass
class ValidationResult:
    ok: bool
    reasons: list[str] = field(default_factory=list)


@dataclass
class ValidationContext:
    operation: str
    provider: SCMProvider | None = None
    repo: Any = None
    ref: RepoRef | None = None
    store: Any = None
    ticket: Any = None
    config: Any = None
    issue: Issue | None = None
    cr: ChangeRequest | None = None
    checks: CheckSet | None = None
    patch: PatchSet | str | None = None
    label_event: LabelEvent | None = None
    terminal_cleanup: bool = False
    outbound_texts: Mapping[str, str] = field(default_factory=dict)
    expected_head_sha: str | None = None
    now: float | None = None
    extra_secrets: Sequence[str] = ()
    status_alias: str | None = None
    status_event: str | None = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ValidationContext":
        allowed = {field.name for field in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        return cls(**{key: val for key, val in value.items() if key in allowed})


def strip_steward_markers(text: str) -> str:
    current = text or ""
    for _ in range(50):
        updated = _MARKER_RE.sub("", current)
        if updated == current:
            break
        current = updated
    if _MARKER_RE.search(current):
        raise OutboundSanitizationError("Steward marker could not be stripped")
    if _UNCLOSED_PREFIX_RE.search(current):
        raise OutboundSanitizationError("unclosed Steward marker prefix remains")
    return current


def prepare_outbound_text(
    text: str,
    *,
    provider_type: str,
    is_title: bool = False,
    deny_patterns: Sequence[str] = (),
    secrets: Sequence[str] = (),
    expected_marker: str | None = None,
) -> str:
    stripped = strip_steward_markers(text)
    neutralized = neutralize_outbound_commands(
        stripped,
        provider_type=provider_type,
        is_title=is_title,
        deny_patterns=deny_patterns,
    )
    found = detect_secrets(neutralized, secret_values=secrets)
    if found:
        raise OutboundSanitizationError(f"outbound payload contains secret ({', '.join(found)})")
    if expected_marker is not None:
        if _MARKER_RE.search(neutralized):
            raise OutboundSanitizationError("outbound payload contains unexplained Steward marker")
        if not _MARKER_RE.fullmatch(expected_marker):
            raise OutboundSanitizationError("expected marker is not a valid Steward marker")
        final = (neutralized.rstrip() + "\n" + expected_marker) if neutralized.strip() else expected_marker
        matches = _MARKER_RE.findall(final)
        if matches != [expected_marker]:
            raise OutboundSanitizationError("outbound payload must contain exactly one authoritative marker")
        if _UNCLOSED_PREFIX_RE.search(strip_steward_markers(final)):
            raise OutboundSanitizationError("unclosed Steward marker prefix remains")
        return final
    if _UNCLOSED_PREFIX_RE.search(neutralized):
        raise OutboundSanitizationError("unclosed Steward marker prefix remains")
    return neutralized


def issue_content_hash(title: str, body: str) -> str:
    return hashlib.sha256(f"{title}\0{body}".encode("utf-8")).hexdigest()


def validate_patch_for_publication(
    patch: PatchSet | str,
    *,
    repo: Any,
    ticket_kind: str = "issue",
    secrets: Sequence[str] = (),
    protected_paths: Sequence[str] = (),
) -> list[str]:
    reasons: list[str] = []
    text = patch.text if isinstance(patch, PatchSet) else str(patch or "")
    if not text.strip():
        return ["empty patch"]
    try:
        parsed = parse_patch_text(text)
    except SandboxError as exc:
        return [f"unsafe patch: {exc}"]
    if not parsed.files:
        reasons.append("patch contains no changed files")
    patterns = list(protected_paths) if protected_paths else list(getattr(repo, "protected_paths", ()) or ())
    touched = protected_paths_touched(parsed.files, patterns)
    if touched:
        reasons.append(f"protected paths touched: {', '.join(touched)}")
    changed = parsed.additions + parsed.deletions
    if changed > repo.max_changed_lines:
        reasons.append(f"diff exceeds max_changed_lines ({changed} > {repo.max_changed_lines})")
    lockfile_rejected = ticket_kind == "ci-fix" or (
        ticket_kind == "security" and not getattr(repo.security, "allow_lockfile_changes", False)
    )
    if lockfile_rejected:
        lockfiles = [
            path
            for path in parsed.files
            if path.replace("\\", "/").split("/")[-1].casefold() in _LOCKFILES
        ]
        if lockfiles:
            label = "security tasks" if ticket_kind == "security" else "ci-fix tasks"
            reasons.append(f"lockfile changes are forbidden for {label}: {', '.join(lockfiles)}")
    found = detect_secrets(text, secret_values=secrets, added_lines_only=True)
    if found:
        reasons.append(f"patch contains secrets: {', '.join(found)}")
    return reasons


def _matches(name: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) or name == pattern for pattern in patterns)


def _required_checks_passed(checks: CheckSet, required: Sequence[str]) -> bool:
    for required_name in required:
        matching = [
            check
            for check in checks.checks
            if check.name == required_name or fnmatch.fnmatchcase(check.name, required_name)
        ]
        if not matching or not all(check.bucket == "pass" for check in matching):
            return False
    return True


def _blocking_pass(checks: CheckSet, repo: Any) -> bool:
    for check in checks.checks:
        if check.bucket != "pass":
            continue
        if check.waiting_for_approval and _matches(check.name, repo.approval_gated_checks):
            continue
        if _matches(check.name, repo.non_blocking_checks):
            continue
        return True
    return False


def _parse_ts(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    text_value = value.strip()
    if text_value.endswith("Z"):
        text_value = text_value[:-1] + "+00:00"
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(text_value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _all_secrets(context: ValidationContext) -> set[str]:
    values: set[str] = set(context.extra_secrets or ())
    provider = context.provider
    if provider is not None and hasattr(provider, "active_secrets"):
        try:
            values.update(str(secret) for secret in provider.active_secrets() if secret)
        except Exception:
            pass
    cfg = context.config
    if cfg is not None:
        for prov in getattr(cfg, "providers", ()):
            if getattr(prov, "token", None):
                values.add(str(prov.token))
            if getattr(prov, "private_key", None):
                values.add(str(prov.private_key))
        egress = getattr(cfg, "egress_proxy", None)
        if egress is not None and getattr(egress, "model_upstream_token", None):
            values.add(str(egress.model_upstream_token))
        storage = getattr(cfg, "storage", None)
        if storage is not None and getattr(storage, "postgres_dsn", None):
            values.add(str(storage.postgres_dsn))
        for entry in getattr(cfg, "status_reports", ()) or ():
            webhook = getattr(entry, "webhook", None)
            if webhook is not None and getattr(webhook, "url", None):
                values.add(str(webhook.url))
    return {value for value in values if value}


def _live_issue(ctx: ValidationContext) -> Issue | None:
    if ctx.issue is not None:
        return ctx.issue
    if ctx.provider is not None and ctx.ref is not None and ctx.ticket is not None and ctx.ticket.number is not None:
        return ctx.provider.get_issue(ctx.ref, ctx.ticket.number)
    return None


def _live_cr(ctx: ValidationContext) -> ChangeRequest | None:
    if ctx.cr is not None:
        return ctx.cr
    if (
        ctx.provider is not None
        and ctx.ref is not None
        and ctx.ticket is not None
        and ctx.ticket.cr_number is not None
    ):
        return ctx.provider.get_change_request(ctx.ref, ctx.ticket.cr_number)
    return None


def _authorization_ok(
    ctx: ValidationContext,
    issue: Issue,
    label: str,
    reasons: list[str],
) -> None:
    provider = ctx.provider
    repo = ctx.repo
    ticket = ctx.ticket
    if issue.state not in {"open", "opened"}:
        reasons.append("issue is not open")
    if label not in issue.labels:
        reasons.append(f"authorization label {label!r} is absent")
    if provider is None or ctx.ref is None:
        return
    event = ctx.label_event
    if event is None:
        try:
            event = provider.get_issue_label_event(ctx.ref, issue.number, label)
        except ProviderError as exc:
            reasons.append(f"unable to read label event: {exc}")
            return
    if event is None:
        reasons.append("authorization label event missing")
        return
    actor = event.actor
    if not actor:
        reasons.append("authorization label has no actor")
    else:
        try:
            if not provider.can_actor_write(ctx.ref, actor):
                reasons.append(f"label actor {actor!r} is not a verified writer")
        except ProviderError as exc:
            reasons.append(f"label actor verification failed: {exc}")
    try:
        provenance = provider.get_issue_edit_provenance(ctx.ref, issue.number, since=event.created_at)
    except ProviderError as exc:
        reasons.append(f"edit provenance check failed: {exc}")
        provenance = None
    if provenance is not None:
        current_hash = issue_content_hash(issue.title, issue.body)
        hash_matches = bool(
            ticket is not None
            and getattr(ticket, "authorized_content_hash", None)
            and current_hash == ticket.authorized_content_hash
        )
        # Gitea cannot expose body edit history. At scan/claim time an
        # unexplained update fails closed; after claim, an unchanged content
        # hash proves benign label/comment activity without accepting edits.
        if provenance.unexplained_update and not hash_matches:
            reasons.append("unexplained issue update after authorization")
        for edit in provenance.edits:
            if not edit.editor:
                reasons.append(f"{edit.field} edited by unknown actor after authorization")
                continue
            try:
                if not provider.can_actor_write(ctx.ref, edit.editor):
                    reasons.append(f"{edit.field} edited by non-writer {edit.editor!r} after authorization")
            except ProviderError as exc:
                reasons.append(f"edit actor verification failed: {exc}")
    if ticket is not None and getattr(ticket, "authorized_content_hash", None):
        if current_hash != ticket.authorized_content_hash:
            reasons.append("issue content changed after authorization")


def validate_write(context: ValidationContext | Mapping[str, Any]) -> ValidationResult:
    if isinstance(context, Mapping):
        context = ValidationContext.from_mapping(context)
    ctx = context
    reasons: list[str] = []
    provider = ctx.provider
    repo = ctx.repo
    ticket = ctx.ticket
    store = ctx.store
    if repo is None:
        return ValidationResult(False, ["repository configuration missing"])
    if getattr(repo, "mode", None) != "draft-pr":
        reasons.append("repository is not in draft-pr mode")
    if store is not None and hasattr(store, "check_writer_lock"):
        try:
            if not store.check_writer_lock():
                reasons.append("writer lock heartbeat unhealthy")
        except Exception:
            reasons.append("writer lock heartbeat error")
    secrets = _all_secrets(ctx)
    for name, text_value in (ctx.outbound_texts or {}).items():
        found = detect_secrets(str(text_value), secret_values=sorted(secrets))
        if found:
            reasons.append(f"outbound field {name} contains secrets: {', '.join(found)}")

    operation = ctx.operation
    needs_cr = operation in {"ci-fix", "ready", "review", "dep-review"} or (
        operation in {"label", "terminal"} and ticket is not None and not ctx.terminal_cleanup
    )
    cr: ChangeRequest | None = None
    issue: Issue | None = None
    if needs_cr and ticket is not None and getattr(ticket, "cr_number", None) is not None:
        try:
            cr = _live_cr(ctx)
        except ProviderError as exc:
            reasons.append(f"unable to revalidate change request: {exc}")
    if operation in {"issue", "reply", "label"}:
        try:
            issue = _live_issue(ctx)
        except ProviderError as exc:
            reasons.append(f"unable to revalidate issue: {exc}")
    if cr is None and ctx.cr is not None:
        cr = ctx.cr
    if issue is None and ctx.issue is not None:
        issue = ctx.issue

    if not ctx.terminal_cleanup:
        labels_checked = False
        if cr is not None:
            labels_checked = True
            if repo.labels.skip in cr.labels or repo.labels.needs_human in cr.labels:
                reasons.append("stop label present on change request")
        if issue is not None:
            labels_checked = True
            if repo.labels.skip in issue.labels or repo.labels.needs_human in issue.labels:
                reasons.append("stop label present on issue")
        if not labels_checked and operation in {"ready", "review", "ci-fix", "dep-review"}:
            reasons.append("unable to check stop labels")

    if operation == "issue":
        if issue is None:
            reasons.append("issue unavailable")
        else:
            _authorization_ok(ctx, issue, repo.labels.ready, reasons)
            if ctx.patch is not None:
                reasons.extend(
                    validate_patch_for_publication(
                        ctx.patch, repo=repo, ticket_kind=getattr(ticket, "kind", "issue"), secrets=sorted(secrets)
                    )
                )
    elif operation == "reply":
        if issue is None:
            reasons.append("issue unavailable")
        else:
            _authorization_ok(ctx, issue, repo.labels.reply, reasons)
    elif operation == "label":
        if issue is None:
            reasons.append("issue unavailable")
        else:
            label = repo.labels.reply if ticket is not None and ticket.kind == "reply" else repo.labels.ready
            _authorization_ok(ctx, issue, label, reasons)
    elif operation == "ci-fix":
        if cr is None:
            reasons.append("change request unavailable")
        else:
            if cr.state != "open" or cr.merged:
                reasons.append("change request is not open")
            if not cr.draft:
                reasons.append("change request is not a draft")
            if ticket is not None and store is not None:
                last = store.get_last_published_ticket(ticket.repo_key, cr.number, cr.source_branch)
                if last is None or last.published_head_sha != cr.head_sha:
                    reasons.append("stale change request head or missing published ticket")
                if store.has_terminal_for_cr(ticket.repo_key, cr.number):
                    reasons.append("change request has a terminal ticket in this generation")
                tickets = store.list_tickets(repo_key=ticket.repo_key, cr_number=cr.number)
                if any(t.kind == "retro" or t.origin_kind == "retro" for t in tickets):
                    reasons.append("retro-originated change request cannot enter ci-fix")
            if ctx.checks is None:
                reasons.append("fresh checks unavailable")
            elif not ctx.checks.complete or ctx.checks.overall_bucket != "fail":
                reasons.append("fresh checks are not a complete failure")
            if ctx.patch is not None:
                reasons.extend(
                    validate_patch_for_publication(
                        ctx.patch, repo=repo, ticket_kind="ci-fix", secrets=sorted(secrets)
                    )
                )
    elif operation == "ready":
        if cr is None:
            reasons.append("change request unavailable")
        else:
            if cr.state != "open" or cr.merged:
                reasons.append("change request is not open")
            if not cr.draft:
                reasons.append("change request is already non-draft")
            if ticket is not None and store is not None:
                if not cr.source_branch.startswith("steward/"):
                    reasons.append("ready requires a steward/ branch")
                last = store.get_last_published_ticket(ticket.repo_key, cr.number, cr.source_branch)
                if last is None or last.published_head_sha != cr.head_sha:
                    reasons.append("stale change request head or missing published ticket")
                published_at = last.published_at if last is not None else None
                if ticket.head_sha and ticket.head_sha != cr.head_sha:
                    reasons.append("stale ready ticket head")
                if store.has_terminal_for_cr(ticket.repo_key, cr.number):
                    reasons.append("change request has a terminal ticket in this generation")
                if published_at:
                    published_ts = _parse_ts(published_at)
                    now_ts = ctx.now if ctx.now is not None else __import__("time").time()
                    if published_ts is not None and now_ts - published_ts < repo.ready_grace_seconds:
                        reasons.append("grace period not elapsed")
            if ctx.checks is None:
                reasons.append("fresh checks unavailable")
            else:
                checks = ctx.checks
                if not checks.complete:
                    reasons.append("checks incomplete")
                elif checks.overall_bucket != "pass":
                    reasons.append(f"checks not pass ({checks.overall_bucket})")
                if not checks.checks:
                    reasons.append("no checks present")
                if not _required_checks_passed(checks, repo.required_checks):
                    reasons.append("required checks are not all pass")
                if not _blocking_pass(checks, repo):
                    reasons.append("no non-exempt blocking pass check")
    elif operation == "review":
        if cr is None:
            reasons.append("change request unavailable")
        else:
            if cr.state != "open" or cr.merged:
                reasons.append("change request is not open")
            if cr.is_fork:
                reasons.append("fork change requests are excluded")
            expected = ctx.expected_head_sha or (ticket.head_sha if ticket is not None else None)
            if expected is None or cr.head_sha != expected:
                reasons.append("stale change request head")
            if ticket is not None and ticket.head_sha and ticket.head_sha != cr.head_sha:
                reasons.append("stale review ticket head")
            if cr.source_branch.startswith("steward/"):
                if store is None or ticket is None:
                    reasons.append("steward branch requires local ticket")
                else:
                    last = store.get_last_published_ticket(ticket.repo_key, cr.number, cr.source_branch)
                    if last is None or last.published_head_sha != cr.head_sha:
                        reasons.append("steward branch head is not Steward-published/adopted")
            else:
                if cr.author not in repo.allowed_authors:
                    reasons.append("human author is not allowlisted for review")
    elif operation == "dep-review":
        if cr is None:
            reasons.append("change request unavailable")
        else:
            dep = getattr(repo, "dependency_review", None)
            if dep is None or not getattr(dep, "bot_logins", ()):
                reasons.append("dependency review is not enabled for this repository")
            if cr.state != "open" or cr.merged:
                reasons.append("change request is not open")
            if cr.is_fork:
                reasons.append("fork change requests are excluded")
            if cr.source_branch.startswith("steward/"):
                reasons.append("dependency review never targets steward/ branches")
            if dep is not None and cr.author not in dep.bot_logins:
                reasons.append("author is not a configured dependency bot")
            expected = ctx.expected_head_sha or (ticket.head_sha if ticket is not None else None)
            if expected is None or cr.head_sha != expected:
                reasons.append("stale change request head")
            if ticket is not None and ticket.head_sha and ticket.head_sha != cr.head_sha:
                reasons.append("stale dep-review ticket head")
    elif operation == "status-report":
        alias = (ticket.payload or {}).get("alias") if ticket is not None else None
        if not getattr(repo, "is_status_repo", False):
            reasons.append("target repository is not a status repository")
        if getattr(repo, "mode", None) != "draft-pr":
            reasons.append("status repository must be in draft-pr mode")
        status_cfg = ctx.config.status_report(alias) if ctx.config is not None and isinstance(alias, str) else None
        if status_cfg is None:
            reasons.append("unknown status report alias")
        if ticket is not None and (ticket.payload or {}).get("status_repo_key") != repo.key:
            reasons.append("stale status repository binding")
        if store is not None and isinstance(alias, str):
            state = store.get_status_report_state(alias)
            seq = (ticket.payload or {}).get("seq") if ticket is not None else None
            if state is None:
                reasons.append("status report state missing")
            elif state.get("write_sequence") != seq:
                reasons.append("stale status report sequence")
            if state is not None and status_cfg is not None and not (ticket.payload or {}).get("recovery"):
                last = _parse_ts(state.get("last_written_at"))
                now_ts = ctx.now if ctx.now is not None else __import__("time").time()
                if last is not None and now_ts - last < status_cfg.min_interval_seconds:
                    reasons.append("status report interval not elapsed")
    elif operation == "status-track":
        payload = (ticket.payload or {}) if ticket is not None else {}
        alias = payload.get("alias")
        if not getattr(repo, "is_status_repo", False):
            reasons.append("target repository is not a status repository")
        if getattr(repo, "mode", None) != "draft-pr":
            reasons.append("status repository must be in draft-pr mode")
        status_cfg = ctx.config.status_report(alias) if ctx.config is not None and isinstance(alias, str) else None
        if status_cfg is None:
            reasons.append("unknown status report alias")
        if payload.get("status_repo_key") != repo.key:
            reasons.append("stale status repository binding")
        ticket_work_key = payload.get("ticket_work_key")
        underlying = store.get(ticket_work_key) if store is not None and isinstance(ticket_work_key, str) else None
        row = (
            store.get_status_track_state(ticket_work_key, alias)
            if store is not None and isinstance(ticket_work_key, str) and isinstance(alias, str)
            else None
        )
        op = payload.get("operation")
        if op == "open":
            if underlying is None:
                reasons.append("underlying ticket unavailable")
            else:
                under_repo = None
                if ctx.config is not None and store is not None:
                    for candidate in ctx.config.repos:
                        if candidate.key == underlying.repo_key:
                            under_repo = candidate
                            break
                if under_repo is None or under_repo.status_report != alias:
                    reasons.append("underlying ticket repository is not reported by this alias")
                if not (
                    underlying.kind not in ("status-report", "status-track")
                    and (
                        underlying.status == "needs_human"
                        or (underlying.status == "failed" and not underlying.retryable)
                    )
                    and store.ticket_is_current(underlying)
                ):
                    reasons.append("underlying ticket does not need a human")
            if row is not None and row.get("state") in {"open", "closed_by_human"}:
                reasons.append("tracking issue already open or dismissed")
        elif op == "close":
            if row is None or row.get("state") != "open":
                reasons.append("no open tracking issue to close")
            else:
                repo_missing = underlying is None
                references = False
                if underlying is not None and ctx.config is not None:
                    for candidate in ctx.config.repos:
                        if candidate.key == underlying.repo_key:
                            references = candidate.status_report == alias
                            break
                still_needy = False
                if underlying is not None and store is not None:
                    still_needy = (
                        underlying.kind not in ("status-report", "status-track")
                        and (
                            underlying.status == "needs_human"
                            or (underlying.status == "failed" and not underlying.retryable)
                        )
                        and store.ticket_is_current(underlying)
                    )
                if not repo_missing and references and still_needy:
                    reasons.append("underlying ticket still needs a human")
        else:
            reasons.append("unknown status-track operation")
        # Marker/ownership check when an issue number is already known.
        known_number = None
        if op == "open" and payload.get("issue_number") is not None:
            known_number = int(payload["issue_number"])
        elif op == "close" and row is not None and row.get("issue_number") is not None:
            known_number = int(row["issue_number"])
        if known_number is not None and ctx.provider is not None and ctx.ref is not None:
            try:
                tracked = ctx.provider.get_issue(ctx.ref, known_number)
            except Exception:
                reasons.append("tracking issue unavailable")
            else:
                try:
                    bot = str(ctx.provider.check_auth().login or "")
                except Exception:
                    bot = ""
                marker = f"steward:status-track ticket={payload.get('token')} alias={alias}"
                if (
                    not bot
                    or str(tracked.author).casefold() != bot.casefold()
                    or tracked.is_pull_request
                    or marker not in (tracked.body or "")
                ):
                    reasons.append("tracking issue ownership check failed")
    elif operation == "status-webhook":
        alias = ctx.status_alias
        status_cfg = ctx.config.status_report(alias) if ctx.config is not None and isinstance(alias, str) else None
        if status_cfg is None:
            reasons.append("unknown status report alias")
        elif getattr(status_cfg, "webhook", None) is None:
            reasons.append("status report alias has no webhook configured")
        elif ctx.status_event not in status_cfg.webhook.events:
            reasons.append("status webhook event is not enabled for this alias")
        if not getattr(repo, "is_status_repo", False):
            reasons.append("target repository is not a status repository")
        if getattr(repo, "mode", None) != "draft-pr":
            reasons.append("status repository must be in draft-pr mode")
    elif operation == "retro":
        if ctx.patch is not None:
            reasons.extend(
                validate_patch_for_publication(
                    ctx.patch, repo=repo, ticket_kind="retro", secrets=sorted(secrets)
                )
            )
    elif operation == "terminal":
        # Terminal cleanup is deliberately exempt from stop-label checks, but
        # still passes common mode/lock/outbound validation above.
        pass
    else:
        reasons.append(f"unknown validation operation: {operation}")

    return ValidationResult(ok=not reasons, reasons=reasons)


__all__ = [
    "DEFAULT_PROTECTED_PATHS",
    "ValidationContext",
    "ValidationResult",
    "issue_content_hash",
    "prepare_outbound_text",
    "strip_steward_markers",
    "validate_patch_for_publication",
    "validate_write",
]
