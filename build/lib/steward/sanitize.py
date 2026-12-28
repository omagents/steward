from __future__ import annotations

import re
from typing import Iterable, Sequence


class OutboundSanitizationError(ValueError):
    """Raised when an outbound payload still contains an unsafe command."""


_GENERIC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("gitlab-token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b")),
    ("model-api-key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("credentialed-dsn", re.compile(r"\b(?:postgres(?:ql)?|mysql|redis)://[^\s:@/]+:[^\s@/]+@")),
    (
        "literal-credential",
        re.compile(r"(?i)\b(?:password|passwd|secret|token)\s*=\s*[\"'][^\"'\s]{8,}[\"']"),
    ),
)


def _redact_values(text: str, secret_values: Iterable[str]) -> str:
    cleaned = text
    for secret in sorted({s for s in secret_values if s}, key=len, reverse=True):
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def sanitize_error(
    text: str,
    secrets: Iterable[str] = (),
    *,
    max_length: int = 2000,
) -> str:
    cleaned = _redact_values(text or "", secrets)
    for _name, pattern in _GENERIC_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length] + "..."
    return cleaned


def _generic_scan_text(text: str, added_lines_only: bool) -> str:
    if not added_lines_only:
        return text
    relevant: list[str] = []
    for line in text.splitlines():
        if line.startswith("diff --git ") or line.startswith("+++ ") or line.startswith("--- "):
            relevant.append(line)
        elif line.startswith("+") and not line.startswith("+++"):
            relevant.append(line)
    return "\n".join(relevant)


def detect_secrets(
    text: str,
    *,
    secret_values: Sequence[str] = (),
    added_lines_only: bool = False,
) -> list[str]:
    """Return descriptions of any configured secrets or credential patterns found."""
    found: list[str] = []
    if not text:
        return found
    if any(secret and secret in text for secret in secret_values):
        found.append("configured-secret")
    scan_text = _generic_scan_text(text, added_lines_only)
    for name, pattern in _GENERIC_PATTERNS:
        if pattern.search(scan_text):
            found.append(name)
    return found


_PREFIX = r"^[ \t]*(?:>[ \t]*)*(?:(?:[-*+]|\d+[.)])[ \t]*)?"
_GITLAB_QUICK_ACTION = re.compile(_PREFIX + r"/([A-Za-z_][^\n]*)", re.MULTILINE)
_BUILTIN_CHATOPS = re.compile(
    _PREFIX
    + r"/(approve|lgtm|merge|hold|cancel|retest|test|ok-to-test|close|reopen|label|unlabel|assign|unassign|cc)\b[^\n]*",
    re.IGNORECASE | re.MULTILINE,
)
_BUILTIN_MENTIONS = re.compile(r"@(bors|mergifyio)\b", re.IGNORECASE)
_RAW_GITLAB_LINE = re.compile(_PREFIX + r"/(?=[A-Za-z_])", re.MULTILINE)
_RAW_CHATOPS_LINE = re.compile(
    _PREFIX
    + r"/(?:approve|lgtm|merge|hold|cancel|retest|test|ok-to-test|close|reopen|label|unlabel|assign|unassign|cc)\b",
    re.IGNORECASE | re.MULTILINE,
)


def _escape_leading_slash(line_prefix: str, rest: str) -> str:
    return line_prefix + "\\/" + rest


def _neutralize_gitlab_lines(text: str) -> str:
    def repl(match: re.Match[str]) -> str:
        full = match.group(0)
        slash_index = match.start(1) - match.start(0) - 1
        return full[:slash_index] + "\\/" + full[slash_index + 1 :]

    current = text
    for _ in range(20):
        updated = _GITLAB_QUICK_ACTION.sub(repl, current)
        if updated == current:
            break
        current = updated
    return current


def _neutralize_builtin_slash_commands(text: str) -> str:
    def repl(match: re.Match[str]) -> str:
        full = match.group(0)
        slash_index = match.start(1) - match.start(0) - 1
        return full[:slash_index] + "\\/" + full[slash_index + 1 :]

    current = text
    for _ in range(20):
        updated = _BUILTIN_CHATOPS.sub(repl, current)
        if updated == current:
            break
        current = updated
    return current


def neutralize_outbound_commands(
    text: str,
    *,
    provider_type: str,
    is_title: bool = False,
    deny_patterns: Sequence[str] = (),
) -> str:
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if is_title:
        if provider_type == "gitlab":
            normalized = _neutralize_gitlab_lines(normalized)
        normalized = _neutralize_builtin_slash_commands(normalized)
        normalized = re.sub(r"\s*\n+\s*", " ", normalized).strip()
    if provider_type == "gitlab":
        normalized = _neutralize_gitlab_lines(normalized)
    normalized = _neutralize_builtin_slash_commands(normalized)
    normalized = _BUILTIN_MENTIONS.sub(lambda m: "[at]" + m.group(1), normalized)

    compiled_deny: list[re.Pattern[str]] = []
    for pattern in deny_patterns:
        try:
            compiled = re.compile(pattern, re.IGNORECASE | re.MULTILINE)
        except re.error as exc:
            raise OutboundSanitizationError(f"invalid chatops deny pattern: {pattern!r}") from exc
        compiled_deny.append(compiled)
        normalized = compiled.sub("[neutralized]", normalized)

    # Fail-closed post-check over the final assembled payload.
    if provider_type == "gitlab" and _RAW_GITLAB_LINE.search(normalized):
        raise OutboundSanitizationError("raw GitLab quick action remains after neutralization")
    if _RAW_CHATOPS_LINE.search(normalized):
        raise OutboundSanitizationError("raw chat-ops slash command remains after neutralization")
    if _BUILTIN_MENTIONS.search(normalized):
        raise OutboundSanitizationError("raw chat-ops mention remains after neutralization")
    for compiled in compiled_deny:
        if compiled.search(normalized):
            raise OutboundSanitizationError("raw configured chat-ops pattern remains after neutralization")
    return normalized


_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ENV_LINE = re.compile(r"^[A-Z][A-Z0-9_]*=")


def sanitize_ci_log(
    text: str,
    *,
    secret_values: Sequence[str] = (),
    max_lines: int = 300,
) -> str:
    cleaned = _ANSI_ESCAPE.sub("", text or "")
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CONTROL_CHARS.sub("", cleaned)
    cleaned = sanitize_error(cleaned, secret_values, max_length=10**9)
    lines: list[str] = []
    for line in cleaned.splitlines():
        stripped = line.strip()
        if _ENV_LINE.match(stripped):
            lines.append("[environment line redacted]")
            continue
        lines.append(line)
    if max_lines > 0:
        lines = lines[-max_lines:]
    else:
        lines = []
    return "\n".join(lines)
