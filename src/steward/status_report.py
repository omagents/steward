"""Status report rendering and change detection (spec 2026-12-31, Phase 0).

Phase 0 is read-only: nothing here writes to a provider. It provides the
currency predicate used to decide whether a ticket still needs a human, the
canonical fingerprint that drives change detection, and the overview renderer
with the untrusted-text pipeline and body budget.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from steward.config import RepoConfig, StatusReportConfig, repo_key_for
from steward.sanitize import _GENERIC_PATTERNS, neutralize_outbound_commands
from steward.store import Store, Ticket

STATUS_KINDS = frozenset({"status-report", "status-track"})
ACTIVE_STATUSES = ("queued", "running", "waiting_ci", "retry_wait", "interrupted")
PARENT_KINDS = frozenset({"issue", "janitor", "security"})

# §5.3 body budget
MAX_ACTIVE_PER_REPO = 50
MAX_NEEDS_HUMAN_PER_REPO = 100
MAX_RECENT_PER_REPO = 50
MAX_BODY_CHARS = 60000

_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|>])")


def ticket_is_current(store: Store, ticket: Ticket) -> bool:
    """Delegate to the store's single currency implementation (spec 2026-12-31 §6.2)."""
    return store.ticket_is_current(ticket)


def needs_human_now(store: Store, ticket: Ticket) -> bool:
    """A ticket that needs a human now: needs_human or non-retryable failed, and current."""
    if ticket.kind in STATUS_KINDS:
        return False
    if not (ticket.status == "needs_human" or (ticket.status == "failed" and not ticket.retryable)):
        return False
    return ticket_is_current(store, ticket)


@dataclass(frozen=True)
class RepoHealth:
    repo_key: str
    mode: str
    last_scan_at: str | None = None
    last_ok_at: str | None = None
    last_error: str | None = None


@dataclass(frozen=True)
class ReportEntry:
    repo_key: str
    kind: str
    work_key: str
    status: str
    retryable: bool = False
    current: bool = True
    number: int | None = None
    cr_number: int | None = None
    title: str = ""
    reason: str = ""
    link: str = ""
    age_seconds: int | None = None
    tracking_only: bool = False


def scan_error_digest(error: str | None) -> str:
    """16-hex digest of the error text; empty when there is no error."""
    if not error:
        return ""
    return hashlib.sha256(error.encode("utf-8")).hexdigest()[:16]


def fingerprint(
    alias: str,
    repos: Sequence[RepoHealth],
    entries: Sequence[ReportEntry],
) -> str:
    """Canonical reportable state, excluding timestamps and status tickets."""
    document = {
        "alias": alias,
        "repos": sorted(
            [repo.repo_key, repo.mode, scan_error_digest(repo.last_error)] for repo in repos
        ),
        "tickets": sorted(
            [e.repo_key, e.kind, e.work_key, e.status, bool(e.retryable), bool(e.current)]
            for e in entries
            if e.kind not in STATUS_KINDS
        ),
    }
    payload = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# Internal placeholder used while escaping/truncating: it contains no character
# that HTML or Markdown escaping touches, so the marker survives and is turned
# into [REDACTED] at the end of the pipeline.
_SENTINEL = "\x00REDACTED\x00"


def _to_redacted(text: str) -> str:
    return text.replace(_SENTINEL, "[REDACTED]")


def redact_secrets(text: str, secrets: Iterable[str]) -> str:
    cleaned = text
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        cleaned = cleaned.replace(secret, _SENTINEL)
    return cleaned


def _redact_generic(text: str) -> str:
    cleaned = text
    for _name, pattern in _GENERIC_PATTERNS:
        cleaned = pattern.sub(_SENTINEL, cleaned)
    return cleaned


def sanitize_untrusted(
    text: str,
    *,
    secrets: Sequence[str] = (),
    provider_type: str = "github",
    deny_patterns: Sequence[str] = (),
    max_chars: int = 120,
    is_title: bool = False,
) -> str:
    """Untrusted-text pipeline of spec §5.2.

    Order matters: configured secrets are redacted from the raw text before any
    transformation can split or escape them; then generic secret patterns are
    redacted, HTML and Markdown are escaped, the text is truncated, and finally
    command neutralization runs followed by a second generic redaction (a
    neutralization can lengthen a string past a pattern's minimum length).
    """
    cleaned = redact_secrets(text or "", secrets)
    cleaned = _redact_generic(cleaned)
    cleaned = html.escape(cleaned, quote=True)
    cleaned = _MD_SPECIAL.sub(r"\\\1", cleaned)
    cleaned = cleaned.replace("\n", " ").replace("\r", " ")
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max(0, max_chars - 1)].rstrip() + "…"
    cleaned = neutralize_outbound_commands(
        cleaned, provider_type=provider_type, is_title=is_title, deny_patterns=deny_patterns
    )
    cleaned = _redact_generic(cleaned)
    return _to_redacted(cleaned)


def _provider_link(repo_url: str, provider_type: str, number: int, *, is_cr: bool) -> str:
    base = repo_url.rstrip("/")
    if provider_type == "gitlab":
        return f"{base}/-/merge_requests/{number}" if is_cr else f"{base}/-/issues/{number}"
    if provider_type == "gitea":
        return f"{base}/pulls/{number}" if is_cr else f"{base}/issues/{number}"
    return f"{base}/pull/{number}" if is_cr else f"{base}/issues/{number}"


def _fmt_age(seconds: int | None) -> str:
    if seconds is None:
        return ""
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def render_overview(
    config: StatusReportConfig,
    *,
    provider_type: str,
    repos: Sequence[tuple[RepoConfig, RepoHealth]],
    entries: Sequence[ReportEntry],
    secrets: Sequence[str] = (),
    deny_patterns: Sequence[str] = (),
    marker: str | None = None,
) -> str:
    """Render the overview issue body (spec §5.2, §5.3).

    Deterministic: no clock is read here; ages come from ``ReportEntry``.
    The Uncovered section is intentionally absent (spec §5.3): it names
    repositories that did not opt into reporting and stays local.
    """
    def clean(value: str, limit: int = 120, *, is_title: bool = False) -> str:
        return sanitize_untrusted(
            value,
            secrets=secrets,
            provider_type=provider_type,
            deny_patterns=deny_patterns,
            max_chars=limit,
            is_title=is_title,
        )

    by_repo: dict[str, list[ReportEntry]] = {}
    for entry in entries:
        if entry.kind in STATUS_KINDS:
            continue
        by_repo.setdefault(entry.repo_key, []).append(entry)

    health_lines: list[str] = []
    active_lines: list[str] = []
    need_lines: list[str] = []
    recent_lines: list[str] = []

    for repo, health in sorted(repos, key=lambda item: item[0].key):
        name = clean(repo.key, 200, is_title=True)
        health_lines.append(
            f"- `{name}` — mode={health.mode}; last scan {health.last_scan_at or 'never'}; "
            f"last ok {health.last_ok_at or 'never'}"
            + (f"; last error: {clean(health.last_error or '', 300)}" if health.last_error else "")
        )
        items = by_repo.get(repo.key, [])
        active = [e for e in items if e.status in ACTIVE_STATUSES]
        needy = [
            e for e in items
            if e.current and (e.status == "needs_human" or (e.status == "failed" and not e.retryable))
        ]
        recent = [e for e in items if e.status in {"done", "failed", "superseded"} and e not in needy]
        for bucket, cap, lines in (
            ("active", MAX_ACTIVE_PER_REPO, active_lines),
            ("needs", MAX_NEEDS_HUMAN_PER_REPO, need_lines),
            ("recent", MAX_RECENT_PER_REPO, recent_lines),
        ):
            shown = bucket_items = None
            if bucket == "active":
                shown, bucket_items = active[:cap], active
            elif bucket == "needs":
                shown, bucket_items = needy[:cap], needy
            else:
                shown, bucket_items = recent[:cap], recent
            for entry in shown:
                ident = f"#{entry.number}" if entry.number is not None else f"`{clean(entry.work_key, 80, is_title=True)}`"
                parts = [f"- `{name}` {entry.kind} {ident} [{entry.status}]"]
                age = _fmt_age(entry.age_seconds)
                if age:
                    parts.append(f"({age})")
                if entry.title:
                    parts.append(clean(entry.title, 120, is_title=True))
                if bucket == "needs" and entry.reason:
                    parts.append(f"— {clean(entry.reason, 300)}")
                if bucket == "needs" and entry.link:
                    parts.append(entry.link)
                lines.append(" ".join(parts))
            if len(bucket_items) > len(shown):
                lines.append(f"- … and {len(bucket_items) - len(shown)} more")

    sections = [
        f"# {clean(config.issue_title, 200, is_title=True)}",
        "",
        f"Status report for alias **{clean(config.alias, 60, is_title=True)}** (provider {provider_type}).",
        "",
        "## Health",
        *(health_lines or ["- no repositories"]),
        "",
        "## Active work",
        *(active_lines or ["- none"]),
        "",
        "## Needs human",
        *(need_lines or ["- none"]),
        "",
        "## Recent outcomes",
        *(recent_lines or ["- none"]),
    ]
    if marker:
        sections += ["", marker]
    body = "\n".join(sections) + "\n"
    if len(body) > MAX_BODY_CHARS:
        # Trim in the documented order: recent, active, needs; Health stays.
        for trim in ("## Recent outcomes", "## Active work", "## Needs human"):
            if len(body) <= MAX_BODY_CHARS:
                break
            start = body.find(trim)
            nxt = body.find("\n## ", start + 1)
            end = nxt if nxt != -1 else body.rfind("\n\n") if "\n\n" in body else len(body)
            body = body[:start] + trim + "\n- (truncated to fit the body budget)\n" + body[end:]
    return body


def _ts(value: str | None) -> float | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        from datetime import datetime

        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _entry_for(ticket: Ticket, repo: RepoConfig, provider_type: str, store: Store, now: float) -> ReportEntry:
    number = ticket.cr_number if ticket.cr_number is not None else ticket.number
    payload = ticket.payload or {}
    title = ""
    for key in ("cr", "issue"):
        block = payload.get(key)
        if isinstance(block, dict) and block.get("title"):
            title = str(block["title"])
            break
    link = ""
    if number is not None:
        link = _provider_link(repo.url, provider_type, number, is_cr=ticket.cr_number is not None)
    created = _ts(ticket.created_at)
    return ReportEntry(
        repo_key=ticket.repo_key,
        kind=ticket.kind,
        work_key=ticket.work_key,
        status=ticket.status,
        retryable=bool(ticket.retryable),
        current=ticket_is_current(store, ticket),
        number=number,
        cr_number=ticket.cr_number,
        title=title,
        reason=ticket.needs_human_reason or "",
        link=link,
        age_seconds=int(now - created) if created is not None else None,
        tracking_only=bool(ticket.tracking_only),
    )


def build_alias_report(config, store: Store, alias: str, *, now: float | None = None) -> tuple[str, str, dict]:
    """Assemble (fingerprint, body, data) for one alias. Reads only."""
    import time

    entry = config.status_report(alias)
    if entry is None:
        raise KeyError(alias)
    provider_type = config.provider_by_name(entry.provider).type
    covered = [repo for repo in config.repos if repo.status_report == alias]
    stamp = time.time() if now is None else now

    repos_pairs: list[tuple[RepoConfig, RepoHealth]] = []
    entries: list[ReportEntry] = []
    for repo in sorted(covered, key=lambda r: r.key):
        state = store.get_repo_scan_state(repo.key) if hasattr(store, "get_repo_scan_state") else None
        health = RepoHealth(
            repo_key=repo.key,
            mode=repo.mode,
            last_scan_at=(state or {}).get("last_scan_at"),
            last_ok_at=(state or {}).get("last_ok_at"),
            last_error=(state or {}).get("last_error"),
        )
        repos_pairs.append((repo, health))
        for ticket in store.list_tickets(repo_key=repo.key):
            entries.append(_entry_for(ticket, repo, provider_type, store, stamp))

    fp = fingerprint(alias, [h for _r, h in repos_pairs], entries)
    body = render_overview(
        entry,
        provider_type=provider_type,
        repos=repos_pairs,
        entries=entries,
        marker=None,
    )
    data = {
        "alias": alias,
        "provider": entry.provider,
        "provider_type": provider_type,
        "status_repo": repo_key_for(entry.provider, entry.repo),
        "fingerprint": fp,
        "issue_title": entry.issue_title,
        "repos": [
            {
                "repo_key": h.repo_key,
                "mode": h.mode,
                "last_scan_at": h.last_scan_at,
                "last_ok_at": h.last_ok_at,
                "last_error": h.last_error,
            }
            for _r, h in repos_pairs
        ],
        "needs_human": [
            {
                "repo_key": e.repo_key,
                "kind": e.kind,
                "work_key": e.work_key,
                "number": e.number,
                "reason": e.reason,
                "link": e.link,
                "tracking_only": bool(e.tracking_only),
            }
            for e in entries
            if e.kind not in STATUS_KINDS
            and e.current
            and (e.status == "needs_human" or (e.status == "failed" and not e.retryable))
        ],
    }
    return fp, body, data



def uncovered_repositories(config, alias: str) -> list[str]:
    entry = config.status_report(alias)
    if entry is None:
        return []
    return sorted(
        repo.key
        for repo in config.repos
        if not repo.is_status_repo and not repo.status_report and repo.provider == entry.provider
    )


WEBHOOK_EVENTS = ("overview", "track_open", "track_close")


def _escape_slack(text: str) -> str:
    escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    for mention in ("@channel", "@here", "@everyone"):
        escaped = escaped.replace(mention, mention.replace("@", "at "))
    return escaped


def build_status_webhook_payload(
    event_type: str,
    event_key: str,
    *,
    alias: str,
    status_repo_key: str,
    provider_type: str,
    status_repo_url: str,
    overview_issue_number: int | None,
    data: Mapping[str, Any] | None = None,
    ticket: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Trusted-identifiers-only webhook payload (spec 2026-12-31 §6.8)."""
    payload: dict[str, Any] = {
        "source": "steward",
        "alias": alias,
        "event": event_type,
        "event_key": event_key,
        "status_repository": status_repo_key,
        "overview_issue": overview_issue_number,
        "overview_url": (
            _provider_link(status_repo_url, provider_type, int(overview_issue_number), is_cr=False)
            if overview_issue_number is not None
            else ""
        ),
    }
    if event_type in {"overview", "track_open", "track_close"} and data is not None:
        needs_human = list(data.get("needs_human") or [])
        repos = list(data.get("repos") or [])
        payload["repositories"] = len(repos)
        payload["needs_human"] = len(needs_human)
        payload["needs_human_repos"] = sorted(
            {str(item.get("repo_key") or "") for item in needs_human if item.get("repo_key")}
        )
    if event_type in {"track_open", "track_close"} and ticket is not None:
        issue_number = ticket.get("issue_number")
        payload["ticket"] = {
            "repo_key": str(ticket.get("repo_key") or ""),
            "kind": str(ticket.get("kind") or ""),
            "work_key": str(ticket.get("work_key") or ""),
            "issue_number": issue_number,
            "url": (
                _provider_link(status_repo_url, provider_type, int(issue_number), is_cr=False)
                if issue_number is not None
                else ""
            ),
            "state": str(ticket.get("state") or ""),
            "close_reason": str(ticket.get("close_reason") or ""),
        }
    return payload


def format_status_webhook_request(payload: Mapping[str, Any], fmt: str) -> dict[str, Any]:
    """Slack-compatible text or structured JSON body for one webhook event."""
    if fmt == "json":
        return dict(payload)
    alias = _escape_slack(str(payload.get("alias") or ""))
    event = str(payload.get("event") or "")
    overview_url = str(payload.get("overview_url") or "")
    if event == "overview":
        needs = int(payload.get("needs_human") or 0)
        repos = int(payload.get("repositories") or 0)
        repo_keys = ", ".join(_escape_slack(str(k)) for k in payload.get("needs_human_repos") or [])
        text = (
            f"[Steward] {alias}: {needs} item(s) need a human across {repos} repositor(y/ies)"
            + (f" ({repo_keys})" if repo_keys else "")
            + (f" — {overview_url}" if overview_url else "")
        )
    else:
        ticket = payload.get("ticket") or {}
        repo_key = _escape_slack(str(ticket.get("repo_key") or ""))
        kind = _escape_slack(str(ticket.get("kind") or ""))
        work_key = _escape_slack(str(ticket.get("work_key") or ""))
        url = str(ticket.get("url") or "")
        if event == "track_open":
            text = f"[Steward] {alias}: needs human — {repo_key} {kind} {work_key}"
        else:
            reason = _escape_slack(str(ticket.get("close_reason") or "closed"))
            text = f"[Steward] {alias}: closed ({reason}) — {repo_key} {kind} {work_key}"
        if url:
            text += f" ({url})"
    return {"text": text}
