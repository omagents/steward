from __future__ import annotations

import fnmatch
import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

import yaml

API_PROTOCOLS = ("openai-completions", "openai-responses", "anthropic-messages")
SANDBOX_PROFILES = ("podman", "process")
MODES = ("observe", "draft-pr")


class ConfigError(Exception):
    pass


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    lowered = host.lower()
    if lowered == "localhost":
        return True
    try:
        return ipaddress.ip_address(lowered).is_loopback
    except ValueError:
        return False


def _validate_url(url: str, *, label: str, allow_path: bool = True) -> None:
    try:
        parsed = urlparse(url)
    except Exception as exc:  # pragma: no cover - urlparse is permissive
        raise ConfigError(f"{label} is not a valid URL: {url!r}") from exc
    if parsed.scheme not in {"http", "https"}:
        raise ConfigError(f"{label} must use http or https: {url!r}")
    if not parsed.hostname:
        raise ConfigError(f"{label} must include a host: {url!r}")
    if parsed.scheme != "https" and not _is_loopback(parsed.hostname):
        raise ConfigError(f"{label} must use HTTPS for non-loopback hosts: {url!r}")
    if parsed.username or parsed.password:
        raise ConfigError(f"{label} must not embed credentials")
    if not allow_path and parsed.path not in {"", "/"}:
        raise ConfigError(f"{label} must be origin-only (no path): {url!r}")
    if parsed.query or parsed.fragment:
        raise ConfigError(f"{label} must not include query or fragment")


def _validate_webhook_url(url: str, *, label: str) -> None:
    if len(url) > 2048:
        raise ConfigError(f"{label} must be at most 2048 characters")
    try:
        parsed = urlparse(url)
    except Exception as exc:  # pragma: no cover - urlparse is permissive
        raise ConfigError(f"{label} is not a valid URL") from exc
    if parsed.scheme not in {"http", "https"}:
        raise ConfigError(f"{label} must use http or https")
    if not parsed.hostname:
        raise ConfigError(f"{label} must include a host")
    if parsed.scheme != "https" and not _is_loopback(parsed.hostname):
        raise ConfigError(f"{label} must use HTTPS for non-loopback hosts")
    if parsed.username or parsed.password:
        raise ConfigError(f"{label} must not embed credentials")
    if parsed.fragment:
        raise ConfigError(f"{label} must not include a fragment")


def _reject_unknown(mapping: Mapping[str, Any], allowed: set[str], where: str) -> None:
    if not isinstance(mapping, Mapping):
        raise ConfigError(f"{where} must be a mapping")
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise ConfigError(f"unknown {where} field(s): {', '.join(unknown)}")


def _resolve_secret(value: Any, env: Mapping[str, str], *, label: str, warnings: list[str]) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{label} must be a non-empty secret reference")
    if value.startswith("env:"):
        name = value[4:]
        if not name:
            raise ConfigError(f"{label} env reference must name a variable")
        resolved = env.get(name)
        if not resolved:
            raise ConfigError(f"{label} references unset environment variable {name}")
        return resolved
    if value.startswith("file:"):
        path = Path(value[5:]).expanduser()
        try:
            content = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ConfigError(f"{label} references unreadable file {path}: {exc}") from exc
        if not content:
            raise ConfigError(f"{label} file {path} is empty")
        return content
    warnings.append(f"{label} uses a literal secret; prefer env: or file: references")
    return value


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    type: str
    url: str
    auth_type: str = "token"
    token: str | None = field(default=None, repr=False)
    app_id: int | None = None
    installation_id: int | None = None
    private_key: str | None = field(default=None, repr=False)
    wip_prefixes: tuple[str, ...] = ("WIP: ", "[WIP] ")
    min_version: str | None = None
    api_url: str | None = None

    @property
    def host(self) -> str:
        return (urlparse(self.url).hostname or "").lower()


@dataclass(frozen=True)
class LabelConfig:
    ready: str = "steward:ready"
    reply: str = "steward:reply"
    replied: str = "steward:replied"
    in_progress: str = "steward:in-progress"
    needs_human: str = "steward:needs-human"
    skip: str = "steward:skip"


@dataclass(frozen=True)
class SecurityConfig:
    ecosystem: str = ""
    feeds: tuple[str, ...] = ("osv",)
    interval_hours: int = 168
    unavailable_backoff_hours: int = 6
    allow_lockfile_changes: bool = False


_DEPENDENCY_BOT_PROVIDER_KEYS = ("github", "gitea", "gitlab")
_DEPENDENCY_BOT_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


@dataclass(frozen=True)
class DependencyBotAlias:
    """One named bot directory entry, keyed by provider type (spec §3.0)."""

    name: str
    github: tuple[str, ...] = ()
    gitea: tuple[str, ...] = ()
    gitlab: tuple[str, ...] = ()


def _dependency_bot_logins(alias: DependencyBotAlias, provider_type: str) -> tuple[str, ...]:
    if provider_type not in _DEPENDENCY_BOT_PROVIDER_KEYS:
        return ()
    return getattr(alias, provider_type)


@dataclass(frozen=True)
class DependencyBotsConfig:
    aliases: tuple[DependencyBotAlias, ...] = ()

    def resolve(self, alias: str, provider_type: str) -> tuple[str, ...]:
        for entry in self.aliases:
            if entry.name == alias:
                return _dependency_bot_logins(entry, provider_type)
        return ()

    def alias_names(self) -> frozenset[str]:
        return frozenset(entry.name for entry in self.aliases)


@dataclass(frozen=True)
class DependencyGroupConfig:
    name: str
    packages: tuple[str, ...]
    require_aligned: bool = True
    engines: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class DependencyReviewConfig:
    """Per-repository dependency-update compatibility review settings (spec §3.1)."""

    authors: str | tuple[str, ...]
    bot_logins: tuple[str, ...]
    post_comment: bool = False
    groups: tuple[DependencyGroupConfig, ...] = ()
    max_manifest_paths: int = 20
    max_manifest_bytes: int = 1048576


@dataclass(frozen=True)
class StatusWebhookConfig:
    """Optional chat webhook second sink for one alias (spec 2026-12-31 §6.8)."""

    url: str = field(repr=False)
    format: str = "slack"
    events: tuple[str, ...] = ("overview", "track_open", "track_close")


@dataclass(frozen=True)
class StatusReportConfig:
    """One status report sink (spec 2026-12-31 §3). """

    alias: str
    provider: str
    repo: str
    issue_title: str = "Steward status"
    min_interval_seconds: int = 300
    webhook: StatusWebhookConfig | None = None


def repo_key_for(provider_name: str, url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.port and parsed.port not in {80, 443}:
        host = f"{host}:{parsed.port}"
    path = parsed.path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return f"{provider_name}:{host}/{path}"


@dataclass(frozen=True)
class RepoConfig:
    url: str
    provider: str
    language: str = ""
    mode: str = "observe"
    review: bool = False
    review_draft: bool = False
    allowed_authors: tuple[str, ...] = ()
    slop_gate: str = "none"
    security: SecurityConfig = field(default_factory=SecurityConfig)
    janitor: bool = False
    janitor_interval_hours: int = 168
    janitor_unavailable_backoff_hours: int = 6
    protected_paths: tuple[str, ...] = ()
    required_checks: tuple[str, ...] = ()
    allow_empty_required_checks: bool = False
    approval_gated_checks: tuple[str, ...] = ()
    non_blocking_checks: tuple[str, ...] = ()
    chatops_deny_patterns: tuple[str, ...] = ()
    ready_grace_seconds: int = 120
    waiting_ci_timeout_seconds: int = 3600
    open_cr_limit: int = 3
    max_retries: int = 5
    max_attempts: int = 3
    max_changed_lines: int = 300
    max_log_lines: int = 300
    max_prompt_bytes: int = 32000
    labels: LabelConfig = field(default_factory=LabelConfig)
    dependency_review: DependencyReviewConfig | None = None
    status_report: str = ""
    # Derived at load time: the repository URL is a status_reports alias sink.
    is_status_repo: bool = False

    @property
    def key(self) -> str:
        parsed = urlparse(self.url)
        host = (parsed.hostname or "").lower()
        if parsed.port and parsed.port not in {80, 443}:
            host = f"{host}:{parsed.port}"
        path = parsed.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        return f"{self.provider}:{host}/{path}"


@dataclass(frozen=True)
class ServerConfig:
    name: str = "steward"
    state_dir: str = "~/.local/state/steward"
    poll_interval_seconds: int = 60
    log_level: str = "info"


@dataclass(frozen=True)
class StorageConfig:
    backend: str = "sqlite"
    sqlite_path: str = ""
    postgres_dsn: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class EgressProxyConfig:
    socket_path: str
    model_upstream_url: str
    model_upstream_token: str = field(repr=False, default="")
    model_auth_header: str = "Authorization"
    max_requests_per_task: int = 100
    max_total_tokens_per_task: int = 500000
    max_response_bytes_per_task: int = 16777216
    model_allowed_methods_paths: tuple[tuple[str, str], ...] = (
        ("POST", "/v1/chat/completions"),
        ("POST", "/v1/responses"),
        ("POST", "/v1/messages"),
    )
    osv_upstream_url: str = "https://api.osv.dev"
    osv_proxy_prefix: str = "/osv"
    osv_allowed_methods_paths: tuple[tuple[str, str], ...] = (
        ("POST", "/v1/query"),
        ("POST", "/v1/querybatch"),
        ("GET", "/v1/vulns/*"),
    )
    allowed_routes: tuple[str, ...] = ("model", "osv")


@dataclass(frozen=True)
class AgentConfig:
    runtime: str = "pi-rpc"
    sandbox: str = "podman"
    image: str = ""
    container_uid: int = 10001
    container_gid: int = 10001
    container_socket_path: str = "/run/steward/egress.sock"
    provider: str = "openai"
    api_protocol: str = "openai-responses"
    model: str = "gpt-5.4"
    model_proxy_url: str = "http://127.0.0.1:18765"
    proxy_token_ttl_seconds: int = 3600
    max_patch_bytes: int = 2097152
    max_worker_output_bytes: int = 8388608
    timeout_seconds: int = 3600


@dataclass(frozen=True)
class RetroConfig:
    enabled: bool = False
    target_repo: str = ""
    interval_days: int = 7


@dataclass(frozen=True)
class Config:
    version: int
    server: ServerConfig
    storage: StorageConfig
    providers: tuple[ProviderConfig, ...]
    agent: AgentConfig
    egress_proxy: EgressProxyConfig
    retro: RetroConfig
    repos: tuple[RepoConfig, ...]
    dependency_bots: DependencyBotsConfig | None = None
    status_reports: tuple[StatusReportConfig, ...] = ()
    warnings: tuple[str, ...] = ()

    def status_report(self, alias: str) -> StatusReportConfig | None:
        for entry in self.status_reports:
            if entry.alias == alias:
                return entry
        return None

    @property
    def status_repo_keys(self) -> frozenset[str]:
        return frozenset(repo_key_for(entry.provider, entry.repo) for entry in self.status_reports)

    def provider_by_name(self, name: str) -> ProviderConfig:
        for provider in self.providers:
            if provider.name == name:
                return provider
        raise ConfigError(f"unknown provider name: {name}")

    def repo_by_key(self, key: str) -> RepoConfig:
        for repo in self.repos:
            if repo.key == key:
                return repo
        raise ConfigError(f"unknown repository: {key}")


_PROVIDER_FIELDS = {
    "name",
    "type",
    "url",
    "auth_type",
    "token",
    "app_id",
    "installation_id",
    "private_key",
    "wip_prefixes",
    "min_version",
    "api_url",
}
_SERVER_FIELDS = {"name", "state_dir", "poll_interval_seconds", "log_level"}
_STORAGE_FIELDS = {"backend", "sqlite_path", "postgres_dsn"}
_AGENT_FIELDS = {
    "runtime",
    "sandbox",
    "image",
    "container_uid",
    "container_gid",
    "container_socket_path",
    "provider",
    "api_protocol",
    "model",
    "model_proxy_url",
    "proxy_token_ttl_seconds",
    "max_patch_bytes",
    "max_worker_output_bytes",
    "timeout_seconds",
}
_EGRESS_FIELDS = {
    "socket_path",
    "model_upstream_url",
    "model_upstream_token",
    "model_auth_header",
    "max_requests_per_task",
    "max_total_tokens_per_task",
    "max_response_bytes_per_task",
    "model_allowed_methods_paths",
    "osv_upstream_url",
    "osv_proxy_prefix",
    "osv_allowed_methods_paths",
    "allowed_routes",
}
_RETRO_FIELDS = {"enabled", "target_repo", "interval_days"}
_REPO_FIELDS = {
    "url",
    "provider",
    "language",
    "mode",
    "review",
    "review_draft",
    "allowed_authors",
    "slop_gate",
    "security",
    "janitor",
    "janitor_interval_hours",
    "janitor_unavailable_backoff_hours",
    "protected_paths",
    "required_checks",
    "allow_empty_required_checks",
    "approval_gated_checks",
    "non_blocking_checks",
    "chatops_deny_patterns",
    "ready_grace_seconds",
    "waiting_ci_timeout_seconds",
    "open_cr_limit",
    "max_retries",
    "max_attempts",
    "max_changed_lines",
    "max_log_lines",
    "max_prompt_bytes",
    "labels",
    "dependency_review",
    "status_report",
}
_SECURITY_FIELDS = {
    "ecosystem",
    "feeds",
    "interval_hours",
    "unavailable_backoff_hours",
    "allow_lockfile_changes",
}
_LABEL_FIELDS = {"ready", "reply", "replied", "in_progress", "needs_human", "skip"}
_DEPENDENCY_REVIEW_FIELDS = {
    "enabled",
    "authors",
    "post_comment",
    "groups",
    "max_manifest_paths",
    "max_manifest_bytes",
}
_DEPENDENCY_GROUP_FIELDS = {"name", "packages", "require_aligned", "engines"}
_STATUS_REPORT_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_STATUS_REPORT_FIELDS = {"provider", "repo", "issue_title", "min_interval_seconds", "webhook"}
_STATUS_WEBHOOK_FIELDS = {"url", "format", "events"}
_STATUS_WEBHOOK_FORMATS = ("slack", "json")
_STATUS_WEBHOOK_EVENTS = ("overview", "track_open", "track_close")
_STEWARD_MARKER_RE = re.compile(r"<!--\s*steward:", re.IGNORECASE)
_ROOT_FIELDS = {
    "version",
    "server",
    "storage",
    "providers",
    "agent",
    "egress_proxy",
    "retro",
    "repos",
    "dependency_bots",
    "status_reports",
}


def _tuple_of_str(value: Any, *, label: str, non_empty: bool = False) -> tuple[str, ...]:
    if value is None:
        value = []
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{label} must be a list of strings")
    result = tuple(value)
    if non_empty and not result:
        raise ConfigError(f"{label} must not be empty")
    return result


def _methods_paths(value: Any, *, label: str) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, (list, tuple)):
        raise ConfigError(f"{label} must be a list of [METHOD, /path] pairs")
    result: list[tuple[str, str]] = []
    for item in value:
        if (
            not isinstance(item, (list, tuple))
            or len(item) != 2
            or not all(isinstance(part, str) for part in item)
        ):
            raise ConfigError(f"{label} entries must be [METHOD, /path] pairs")
        method, path = item
        if not path.startswith("/"):
            raise ConfigError(f"{label} paths must start with /")
        result.append((method.upper(), path))
    return tuple(result)


def _positive_int(value: Any, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{label} must be a positive integer")
    return value


def _parse_provider(
    raw: Mapping[str, Any],
    *,
    env: Mapping[str, str],
    known_types: Sequence[str],
    warnings: list[str],
) -> ProviderConfig:
    _reject_unknown(raw, _PROVIDER_FIELDS, "provider")
    name = raw.get("name")
    ptype = raw.get("type")
    url = raw.get("url")
    if not name or not isinstance(name, str):
        raise ConfigError("provider requires a non-empty name")
    if not ptype or not isinstance(ptype, str):
        raise ConfigError(f"provider {name} requires a type")
    if ptype not in known_types:
        available = ", ".join(sorted(known_types))
        raise ConfigError(f"unknown provider type {ptype!r}; available types: {available}")
    if not url or not isinstance(url, str):
        raise ConfigError(f"provider {name} requires a url")
    _validate_url(url, label=f"provider {name} url")

    auth_type = raw.get("auth_type", "token")
    if ptype == "github":
        if auth_type not in {"token", "github_app"}:
            raise ConfigError(f"provider {name} auth_type must be token or github_app")
    else:
        if auth_type != "token":
            raise ConfigError(f"provider {name} only supports auth_type token")
        if raw.get("app_id") is not None or raw.get("installation_id") is not None or raw.get("private_key"):
            raise ConfigError(f"provider {name} does not support github_app fields")

    token = None
    app_id = raw.get("app_id")
    installation_id = raw.get("installation_id")
    private_key = None
    if auth_type == "token":
        if raw.get("token") is None:
            raise ConfigError(f"provider {name} requires a token")
        token = _resolve_secret(raw["token"], env, label=f"provider {name} token", warnings=warnings)
    else:
        if app_id is None or isinstance(app_id, bool) or not isinstance(app_id, int):
            raise ConfigError(f"provider {name} auth_type github_app requires integer app_id")
        if installation_id is None or isinstance(installation_id, bool) or not isinstance(installation_id, int):
            raise ConfigError(f"provider {name} auth_type github_app requires integer installation_id")
        if raw.get("private_key") is None:
            raise ConfigError(f"provider {name} auth_type github_app requires private_key")
        private_key = _resolve_secret(
            raw["private_key"], env, label=f"provider {name} private_key", warnings=warnings
        )

    wip_prefixes = _tuple_of_str(
        raw.get("wip_prefixes", ["WIP: ", "[WIP] "]),
        label=f"provider {name} wip_prefixes",
        non_empty=True,
    )
    min_version = raw.get("min_version")
    if min_version is not None and not isinstance(min_version, str):
        raise ConfigError(f"provider {name} min_version must be a string")
    api_url = raw.get("api_url")
    if api_url is not None:
        if not isinstance(api_url, str):
            raise ConfigError(f"provider {name} api_url must be a string")
        _validate_url(api_url, label=f"provider {name} api_url")

    return ProviderConfig(
        name=name,
        type=ptype,
        url=url,
        auth_type=auth_type,
        token=token,
        app_id=app_id,
        installation_id=installation_id,
        private_key=private_key,
        wip_prefixes=wip_prefixes,
        min_version=min_version,
        api_url=api_url,
    )


def _parse_agent(raw: Mapping[str, Any], *, warnings: list[str]) -> AgentConfig:
    _reject_unknown(raw, _AGENT_FIELDS, "agent")
    runtime = raw.get("runtime", "pi-rpc")
    if runtime != "pi-rpc":
        raise ConfigError("agent.runtime must be pi-rpc")
    sandbox = raw.get("sandbox", "podman")
    if sandbox not in SANDBOX_PROFILES:
        raise ConfigError(f"agent.sandbox must be one of: {', '.join(SANDBOX_PROFILES)}")
    image = raw.get("image", "")
    if not isinstance(image, str):
        raise ConfigError("agent.image must be a string")
    api_protocol = raw.get("api_protocol", "openai-responses")
    if api_protocol not in API_PROTOCOLS:
        raise ConfigError(f"agent.api_protocol must be one of: {', '.join(API_PROTOCOLS)}")
    model_proxy_url = raw.get("model_proxy_url", "http://127.0.0.1:18765")
    if not isinstance(model_proxy_url, str):
        raise ConfigError("agent.model_proxy_url must be a string")
    _validate_url(model_proxy_url, label="agent.model_proxy_url")
    parsed = urlparse(model_proxy_url)
    if parsed.path not in {"", "/"}:
        raise ConfigError("agent.model_proxy_url must be origin/root-only (no /v1 suffix)")
    if image and "@sha256:" not in image:
        warnings.append("agent.image is not digest-pinned")
    container_uid = raw.get("container_uid", 10001)
    container_gid = raw.get("container_gid", 10001)
    if not isinstance(container_uid, int) or isinstance(container_uid, bool) or container_uid <= 0:
        raise ConfigError("agent.container_uid must be a positive integer")
    if not isinstance(container_gid, int) or isinstance(container_gid, bool) or container_gid <= 0:
        raise ConfigError("agent.container_gid must be a positive integer")
    socket_path = raw.get("container_socket_path", "/run/steward/egress.sock")
    if not isinstance(socket_path, str) or not socket_path.startswith("/"):
        raise ConfigError("agent.container_socket_path must be an absolute path")
    provider = raw.get("provider", "openai")
    model = raw.get("model", "gpt-5.4")
    if not isinstance(provider, str) or not provider:
        raise ConfigError("agent.provider must be a non-empty string")
    if not isinstance(model, str) or not model:
        raise ConfigError("agent.model must be a non-empty string")
    return AgentConfig(
        runtime=runtime,
        sandbox=sandbox,
        image=image,
        container_uid=container_uid,
        container_gid=container_gid,
        container_socket_path=socket_path,
        provider=provider,
        api_protocol=api_protocol,
        model=model,
        model_proxy_url=model_proxy_url,
        proxy_token_ttl_seconds=_positive_int(
            raw.get("proxy_token_ttl_seconds", 3600), label="agent.proxy_token_ttl_seconds"
        ),
        max_patch_bytes=_positive_int(raw.get("max_patch_bytes", 2097152), label="agent.max_patch_bytes"),
        max_worker_output_bytes=_positive_int(
            raw.get("max_worker_output_bytes", 8388608), label="agent.max_worker_output_bytes"
        ),
        timeout_seconds=_positive_int(raw.get("timeout_seconds", 3600), label="agent.timeout_seconds"),
    )


def _parse_egress(raw: Mapping[str, Any], *, env: Mapping[str, str], warnings: list[str]) -> EgressProxyConfig:
    _reject_unknown(raw, _EGRESS_FIELDS, "egress_proxy")
    if "socket_path" not in raw or not isinstance(raw["socket_path"], str) or not raw["socket_path"]:
        raise ConfigError("egress_proxy.socket_path is required")
    model_url = raw.get("model_upstream_url")
    osv_url = raw.get("osv_upstream_url", "https://api.osv.dev")
    if not isinstance(model_url, str) or not model_url:
        raise ConfigError("egress_proxy.model_upstream_url is required")
    if not isinstance(osv_url, str):
        raise ConfigError("egress_proxy.osv_upstream_url must be a string")
    _validate_url(model_url, label="egress_proxy.model_upstream_url", allow_path=False)
    _validate_url(osv_url, label="egress_proxy.osv_upstream_url", allow_path=False)
    token_raw = raw.get("model_upstream_token")
    if token_raw is None:
        raise ConfigError("egress_proxy.model_upstream_token is required")
    token = _resolve_secret(
        token_raw, env, label="egress_proxy.model_upstream_token", warnings=warnings
    )
    auth_header = raw.get("model_auth_header", "Authorization")
    if auth_header not in {"Authorization", "x-api-key"}:
        raise ConfigError("egress_proxy.model_auth_header must be Authorization or x-api-key")
    routes = _tuple_of_str(raw.get("allowed_routes", ["model", "osv"]), label="egress_proxy.allowed_routes", non_empty=True)
    if any(route not in {"model", "osv"} for route in routes) or len(set(routes)) != len(routes):
        raise ConfigError("egress_proxy.allowed_routes supports only model and osv")
    prefix = raw.get("osv_proxy_prefix", "/osv")
    if not isinstance(prefix, str) or not prefix.startswith("/"):
        raise ConfigError("egress_proxy.osv_proxy_prefix must start with /")
    return EgressProxyConfig(
        socket_path=raw["socket_path"],
        model_upstream_url=model_url,
        model_upstream_token=token,
        model_auth_header=auth_header,
        max_requests_per_task=_positive_int(
            raw.get("max_requests_per_task", 100), label="egress_proxy.max_requests_per_task"
        ),
        max_total_tokens_per_task=_positive_int(
            raw.get("max_total_tokens_per_task", 500000), label="egress_proxy.max_total_tokens_per_task"
        ),
        max_response_bytes_per_task=_positive_int(
            raw.get("max_response_bytes_per_task", 16777216),
            label="egress_proxy.max_response_bytes_per_task",
        ),
        model_allowed_methods_paths=_methods_paths(
            raw.get(
                "model_allowed_methods_paths",
                [["POST", "/v1/chat/completions"], ["POST", "/v1/responses"], ["POST", "/v1/messages"]],
            ),
            label="egress_proxy.model_allowed_methods_paths",
        ),
        osv_upstream_url=osv_url,
        osv_proxy_prefix=prefix,
        osv_allowed_methods_paths=_methods_paths(
            raw.get(
                "osv_allowed_methods_paths",
                [["POST", "/v1/query"], ["POST", "/v1/querybatch"], ["GET", "/v1/vulns/*"]],
            ),
            label="egress_proxy.osv_allowed_methods_paths",
        ),
        allowed_routes=routes,
    )


def _parse_security(raw: Mapping[str, Any], *, where: str) -> SecurityConfig:
    _reject_unknown(raw, _SECURITY_FIELDS, f"{where}.security")
    ecosystem = raw.get("ecosystem", "")
    if not isinstance(ecosystem, str):
        raise ConfigError(f"{where}.security.ecosystem must be a string")
    return SecurityConfig(
        ecosystem=ecosystem,
        feeds=_tuple_of_str(raw.get("feeds", ["osv"]), label=f"{where}.security.feeds", non_empty=True),
        interval_hours=_positive_int(raw.get("interval_hours", 168), label=f"{where}.security.interval_hours"),
        unavailable_backoff_hours=_positive_int(
            raw.get("unavailable_backoff_hours", 6), label=f"{where}.security.unavailable_backoff_hours"
        ),
        allow_lockfile_changes=bool(raw.get("allow_lockfile_changes", False)),
    )


def _parse_labels(raw: Mapping[str, Any], *, where: str) -> LabelConfig:
    _reject_unknown(raw, _LABEL_FIELDS, f"{where}.labels")
    values = {field: raw.get(field, getattr(LabelConfig, field)) for field in _LABEL_FIELDS}
    for field_name in _LABEL_FIELDS:
        if not isinstance(values[field_name], str) or not values[field_name]:
            raise ConfigError(f"{where}.labels.{field_name} must be a non-empty string")
    return LabelConfig(**values)


def _parse_dependency_bots(raw: Any) -> DependencyBotsConfig:
    if not isinstance(raw, Mapping):
        raise ConfigError("dependency_bots must be a mapping")
    aliases: list[DependencyBotAlias] = []
    seen: set[str] = set()
    for name, entry in raw.items():
        if not isinstance(name, str) or not _DEPENDENCY_BOT_ALIAS_RE.match(name):
            raise ConfigError(f"dependency_bots alias {name!r} must match [a-z0-9][a-z0-9-]*")
        if name in seen:
            raise ConfigError(f"duplicate dependency_bots alias {name!r}")
        seen.add(name)
        if not isinstance(entry, Mapping):
            raise ConfigError(f"dependency_bots.{name} must be a mapping")
        _reject_unknown(entry, set(_DEPENDENCY_BOT_PROVIDER_KEYS), f"dependency_bots.{name}")
        lists = {
            key: _tuple_of_str(entry.get(key, []), label=f"dependency_bots.{name}.{key}", non_empty=key in entry)
            for key in _DEPENDENCY_BOT_PROVIDER_KEYS
        }
        if not any(lists.values()):
            raise ConfigError(f"dependency_bots.{name} must list at least one provider type")
        aliases.append(DependencyBotAlias(name=name, **lists))
    return DependencyBotsConfig(aliases=tuple(aliases))


def _parse_dependency_review(
    raw: Any,
    *,
    where: str,
    provider_type: str,
    bots: DependencyBotsConfig | None,
    referenced_bot_aliases: set[str] | None = None,
) -> DependencyReviewConfig | None:
    _reject_unknown(raw, _DEPENDENCY_REVIEW_FIELDS, f"{where}.dependency_review")
    authors = raw.get("authors")
    if isinstance(authors, str):
        alias = authors
        if not _DEPENDENCY_BOT_ALIAS_RE.match(alias):
            raise ConfigError(f"{where}.dependency_review.authors alias {alias!r} must match [a-z0-9][a-z0-9-]*")
        if bots is None or alias not in bots.alias_names():
            raise ConfigError(f"{where}.dependency_review.authors references unknown dependency_bots alias {alias!r}")
        if referenced_bot_aliases is not None:
            referenced_bot_aliases.add(alias)
        logins = bots.resolve(alias, provider_type)
        if not logins:
            raise ConfigError(
                f"dependency_bots.{alias} has no list for provider type {provider_type!r} "
                f"required by {where}"
            )
    else:
        alias = None
        logins = _tuple_of_str(authors, label=f"{where}.dependency_review.authors", non_empty=True)
    groups_raw = raw.get("groups", [])
    if not isinstance(groups_raw, list):
        raise ConfigError(f"{where}.dependency_review.groups must be a list")
    groups: list[DependencyGroupConfig] = []
    seen_groups: set[str] = set()
    seen_packages: dict[str, str] = {}
    for group_raw in groups_raw:
        if not isinstance(group_raw, Mapping):
            raise ConfigError(f"{where}.dependency_review.groups entries must be mappings")
        _reject_unknown(group_raw, _DEPENDENCY_GROUP_FIELDS, f"{where}.dependency_review.groups")
        name = group_raw.get("name")
        if not isinstance(name, str) or not name:
            raise ConfigError(f"{where}.dependency_review.groups[].name must be a non-empty string")
        if name in seen_groups:
            raise ConfigError(f"duplicate dependency_review group {name!r}")
        seen_groups.add(name)
        packages = _tuple_of_str(
            group_raw.get("packages"), label=f"{where}.dependency_review.groups[{name}].packages", non_empty=True
        )
        for package in packages:
            if package in seen_packages:
                raise ConfigError(
                    f"package {package!r} appears in dependency_review groups {seen_packages[package]!r} and {name!r}"
                )
            seen_packages[package] = name
        require_aligned = group_raw.get("require_aligned", True)
        if require_aligned is not True:
            raise ConfigError(
                f"{where}.dependency_review.groups[{name}].require_aligned must be true "
                "(a group with no alignment rule has no meaning)"
            )
        engines_raw = group_raw.get("engines", {})
        if not isinstance(engines_raw, Mapping):
            raise ConfigError(f"{where}.dependency_review.groups[{name}].engines must be a mapping")
        engines: list[tuple[str, str]] = []
        package_set = set(packages)
        for key, package in engines_raw.items():
            if not isinstance(key, str) or not key or not isinstance(package, str):
                raise ConfigError(f"{where}.dependency_review.groups[{name}].engines must map string keys to package names")
            if package not in package_set:
                raise ConfigError(
                    f"{where}.dependency_review.groups[{name}].engines[{key}] names package {package!r} "
                    "which is not in the group's packages"
                )
            engines.append((key, package))
        groups.append(
            DependencyGroupConfig(
                name=name,
                packages=packages,
                require_aligned=True,
                engines=tuple(sorted(engines)),
            )
        )
    if not raw.get("enabled", False):
        return None
    return DependencyReviewConfig(
        authors=alias if alias is not None else logins,
        bot_logins=logins,
        post_comment=bool(raw.get("post_comment", False)),
        groups=tuple(groups),
        max_manifest_paths=_positive_int(
            raw.get("max_manifest_paths", 20), label=f"{where}.dependency_review.max_manifest_paths"
        ),
        max_manifest_bytes=_positive_int(
            raw.get("max_manifest_bytes", 1048576), label=f"{where}.dependency_review.max_manifest_bytes"
        ),
    )


def _overlap(patterns: Sequence[str], required: Sequence[str]) -> bool:
    for pattern in patterns:
        for req in required:
            if pattern == req or fnmatch.fnmatchcase(req, pattern) or fnmatch.fnmatchcase(pattern, req):
                return True
    return False


def _parse_status_webhook(
    alias: str, raw: Any, *, env: Mapping[str, str], warnings: list[str]
) -> StatusWebhookConfig | None:
    if raw is None:
        return None
    where = f"status_reports.{alias}.webhook"
    if not isinstance(raw, Mapping):
        raise ConfigError(f"{where} must be a mapping")
    _reject_unknown(raw, _STATUS_WEBHOOK_FIELDS, where)
    if "url" not in raw:
        raise ConfigError(f"{where} requires a url")
    url_value = _resolve_secret(raw.get("url"), env=env, label=f"{where}.url", warnings=warnings)
    _validate_webhook_url(url_value, label=f"{where}.url")
    fmt = raw.get("format", "slack")
    if not isinstance(fmt, str) or fmt not in _STATUS_WEBHOOK_FORMATS:
        raise ConfigError(f"{where}.format must be one of {', '.join(_STATUS_WEBHOOK_FORMATS)}")
    events_raw = raw.get("events", list(_STATUS_WEBHOOK_EVENTS))
    if not isinstance(events_raw, list) or not events_raw:
        raise ConfigError(f"{where}.events must be a non-empty list")
    events: list[str] = []
    for item in events_raw:
        if not isinstance(item, str) or item not in _STATUS_WEBHOOK_EVENTS:
            raise ConfigError(
                f"{where}.events entries must be among {', '.join(_STATUS_WEBHOOK_EVENTS)}"
            )
        if item in events:
            raise ConfigError(f"{where}.events contains duplicate {item!r}")
        events.append(item)
    return StatusWebhookConfig(url=url_value, format=fmt, events=tuple(events))


def _parse_status_reports(
    raw: Any,
    *,
    providers_by_name: Mapping[str, ProviderConfig],
    env: Mapping[str, str],
    warnings: list[str],
) -> tuple[StatusReportConfig, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, Mapping):
        raise ConfigError("status_reports must be a mapping")
    entries: list[StatusReportConfig] = []
    seen: set[str] = set()
    for alias, body in raw.items():
        if not isinstance(alias, str) or not _STATUS_REPORT_ALIAS_RE.match(alias):
            raise ConfigError(f"status_reports alias {alias!r} must match [a-z0-9][a-z0-9-]*")
        if alias in seen:
            raise ConfigError(f"duplicate status_reports alias {alias!r}")
        seen.add(alias)
        if not isinstance(body, Mapping):
            raise ConfigError(f"status_reports.{alias} must be a mapping")
        _reject_unknown(body, _STATUS_REPORT_FIELDS, f"status_reports.{alias}")
        provider_name = body.get("provider")
        repo = body.get("repo")
        if not isinstance(provider_name, str) or not provider_name:
            raise ConfigError(f"status_reports.{alias} requires a provider name")
        if provider_name not in providers_by_name:
            raise ConfigError(f"status_reports.{alias} references unknown provider {provider_name!r}")
        if not isinstance(repo, str) or not repo:
            raise ConfigError(f"status_reports.{alias} requires a repo URL")
        _validate_url(repo, label=f"status_reports.{alias}.repo")
        title = body.get("issue_title", "Steward status")
        if not isinstance(title, str) or not title.strip() or "\n" in title or len(title) > 200:
            raise ConfigError(f"status_reports.{alias}.issue_title must be one non-empty line of at most 200 characters")
        if _STEWARD_MARKER_RE.search(title):
            raise ConfigError(f"status_reports.{alias}.issue_title must not contain a Steward marker")
        interval = _positive_int(
            body.get("min_interval_seconds", 300), label=f"status_reports.{alias}.min_interval_seconds"
        )
        webhook = _parse_status_webhook(
            alias, body.get("webhook"), env=env, warnings=warnings
        )
        entries.append(
            StatusReportConfig(
                alias=alias,
                provider=provider_name,
                repo=repo,
                issue_title=title,
                min_interval_seconds=interval,
                webhook=webhook,
            )
        )
    return tuple(entries)


def _parse_repo(
    raw: Mapping[str, Any],
    *,
    providers_by_name: Mapping[str, ProviderConfig],
    warnings: list[str],
    seen_keys: set[str],
    dependency_bots: DependencyBotsConfig | None = None,
    referenced_bot_aliases: set[str] | None = None,
    status_repo_keys: frozenset[str] = frozenset(),
) -> RepoConfig:
    _reject_unknown(raw, _REPO_FIELDS, "repo")
    url = raw.get("url")
    provider_name = raw.get("provider")
    if not url or not isinstance(url, str):
        raise ConfigError("repository requires a url")
    if not provider_name or not isinstance(provider_name, str):
        raise ConfigError("repository requires a provider name")
    if provider_name not in providers_by_name:
        raise ConfigError(f"repository references unknown provider {provider_name!r}")
    _validate_url(url, label=f"repository {url} url")
    provider = providers_by_name[provider_name]
    parsed = urlparse(url)
    if (parsed.hostname or "").lower() != provider.host:
        raise ConfigError(
            f"repository {url} host {parsed.hostname!r} does not match provider {provider_name} host {provider.host!r}"
        )
    mode = raw.get("mode", "observe")
    if mode not in MODES:
        raise ConfigError(f"repository {url} mode must be one of: {', '.join(MODES)}")
    language = raw.get("language", "")
    if not isinstance(language, str):
        raise ConfigError(f"repository {url} language must be a string")
    required_checks = _tuple_of_str(raw.get("required_checks", []), label=f"repository {url} required_checks")
    approval_gated = _tuple_of_str(
        raw.get("approval_gated_checks", []), label=f"repository {url} approval_gated_checks"
    )
    non_blocking = _tuple_of_str(
        raw.get("non_blocking_checks", []), label=f"repository {url} non_blocking_checks"
    )
    if _overlap(approval_gated, required_checks):
        raise ConfigError(f"repository {url} approval_gated_checks must not overlap required_checks")
    if _overlap(non_blocking, required_checks):
        raise ConfigError(f"repository {url} non_blocking_checks must not overlap required_checks")
    is_status_repo = repo_key_for(provider_name, url) in status_repo_keys
    status_report_ref = raw.get("status_report", "")
    if not isinstance(status_report_ref, str):
        raise ConfigError(f"repository {url} status_report must be an alias string")
    allow_empty = bool(raw.get("allow_empty_required_checks", False))
    if is_status_repo and status_report_ref:
        raise ConfigError(f"status repository {url} must not set status_report")
    if mode == "draft-pr" and not is_status_repo and not required_checks:
        if not allow_empty:
            raise ConfigError(
                f"repository {url} mode draft-pr requires non-empty required_checks "
                "(or explicit allow_empty_required_checks: true)"
            )
        warnings.append(
            f"repository {url} sets allow_empty_required_checks: true; premature ready transitions are possible"
        )
    labels = _parse_labels(raw.get("labels", {}), where=f"repository {url}")
    security = _parse_security(raw.get("security", {}), where=f"repository {url}")
    review = bool(raw.get("review", False))
    dependency_review = None
    if "dependency_review" in raw:
        dependency_review = _parse_dependency_review(
            raw.get("dependency_review"),
            where=f"repository {url}",
            provider_type=provider.type,
            bots=dependency_bots,
            referenced_bot_aliases=referenced_bot_aliases,
        )
        if dependency_review is not None and not review:
            raise ConfigError(f"repository {url} dependency_review requires review: true")
    repo = RepoConfig(
        url=url,
        provider=provider_name,
        language=language,
        mode=mode,
        review=review,
        review_draft=bool(raw.get("review_draft", False)),
        allowed_authors=_tuple_of_str(raw.get("allowed_authors", []), label=f"repository {url} allowed_authors"),
        slop_gate=raw.get("slop_gate", "none") if isinstance(raw.get("slop_gate", "none"), str) else "none",
        security=security,
        janitor=bool(raw.get("janitor", False)),
        janitor_interval_hours=_positive_int(
            raw.get("janitor_interval_hours", 168), label=f"repository {url} janitor_interval_hours"
        ),
        janitor_unavailable_backoff_hours=_positive_int(
            raw.get("janitor_unavailable_backoff_hours", 6),
            label=f"repository {url} janitor_unavailable_backoff_hours",
        ),
        protected_paths=_tuple_of_str(
            raw.get("protected_paths", []), label=f"repository {url} protected_paths"
        ),
        required_checks=required_checks,
        allow_empty_required_checks=allow_empty,
        approval_gated_checks=approval_gated,
        non_blocking_checks=non_blocking,
        chatops_deny_patterns=_tuple_of_str(
            raw.get("chatops_deny_patterns", []), label=f"repository {url} chatops_deny_patterns"
        ),
        ready_grace_seconds=_positive_int(
            raw.get("ready_grace_seconds", 120), label=f"repository {url} ready_grace_seconds"
        ),
        waiting_ci_timeout_seconds=_positive_int(
            raw.get("waiting_ci_timeout_seconds", 3600),
            label=f"repository {url} waiting_ci_timeout_seconds",
        ),
        open_cr_limit=_positive_int(raw.get("open_cr_limit", 3), label=f"repository {url} open_cr_limit"),
        max_retries=_positive_int(raw.get("max_retries", 5), label=f"repository {url} max_retries"),
        max_attempts=_positive_int(raw.get("max_attempts", 3), label=f"repository {url} max_attempts"),
        max_changed_lines=_positive_int(
            raw.get("max_changed_lines", 300), label=f"repository {url} max_changed_lines"
        ),
        max_log_lines=_positive_int(raw.get("max_log_lines", 300), label=f"repository {url} max_log_lines"),
        max_prompt_bytes=_positive_int(
            raw.get("max_prompt_bytes", 32000), label=f"repository {url} max_prompt_bytes"
        ),
        labels=labels,
        dependency_review=dependency_review,
        status_report=status_report_ref,
        is_status_repo=is_status_repo,
    )
    if is_status_repo:
        if repo.review or repo.janitor or repo.security.ecosystem or repo.dependency_review is not None:
            raise ConfigError(
                f"status repository {url} must not carry maintenance settings "
                "(review, janitor, security.ecosystem, dependency_review)"
            )
    if repo.key in seen_keys:
        raise ConfigError(f"duplicate repository allowlist entry: {repo.key}")
    seen_keys.add(repo.key)
    return repo


def load_config(
    path: str | os.PathLike[str],
    env: Mapping[str, str] | None = None,
    known_types: Sequence[str] = ("github", "gitea", "gitlab"),
) -> Config:
    env_map = dict(os.environ if env is None else env)
    config_path = Path(path).expanduser()
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read config {config_path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {config_path}: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise ConfigError("config root must be a mapping")
    _reject_unknown(raw, _ROOT_FIELDS, "config")
    if raw.get("version") != 1:
        raise ConfigError("config version must be 1")

    warnings: list[str] = []

    server_raw = raw.get("server", {})
    _reject_unknown(server_raw, _SERVER_FIELDS, "server")
    server = ServerConfig(
        name=server_raw.get("name", "steward"),
        state_dir=str(Path(str(server_raw.get("state_dir", "~/.local/state/steward"))).expanduser()),
        poll_interval_seconds=_positive_int(
            server_raw.get("poll_interval_seconds", 60), label="server.poll_interval_seconds"
        ),
        log_level=server_raw.get("log_level", "info"),
    )

    storage_raw = raw.get("storage", {"backend": "sqlite"})
    _reject_unknown(storage_raw, _STORAGE_FIELDS, "storage")
    backend = storage_raw.get("backend", "sqlite")
    if backend not in {"sqlite", "postgres"}:
        raise ConfigError("storage.backend must be sqlite or postgres")
    sqlite_path = storage_raw.get("sqlite_path")
    if sqlite_path is None:
        sqlite_path = str(Path(server.state_dir) / "state.db")
    postgres_dsn = None
    if backend == "postgres":
        if storage_raw.get("postgres_dsn") is None:
            raise ConfigError("storage.postgres_dsn is required for postgres backend")
        postgres_dsn = _resolve_secret(
            storage_raw["postgres_dsn"], env_map, label="storage.postgres_dsn", warnings=warnings
        )
    storage = StorageConfig(backend=backend, sqlite_path=str(Path(sqlite_path).expanduser()), postgres_dsn=postgres_dsn)

    provider_raws = raw.get("providers", [])
    if not isinstance(provider_raws, list):
        raise ConfigError("providers must be a list")
    providers: list[ProviderConfig] = []
    seen_provider_names: set[str] = set()
    for provider_raw in provider_raws:
        if not isinstance(provider_raw, Mapping):
            raise ConfigError("provider entries must be mappings")
        provider = _parse_provider(
            provider_raw, env=env_map, known_types=tuple(known_types), warnings=warnings
        )
        if provider.name in seen_provider_names:
            raise ConfigError(f"duplicate provider name: {provider.name}")
        seen_provider_names.add(provider.name)
        providers.append(provider)
    providers_by_name = {provider.name: provider for provider in providers}

    agent_raw = raw.get("agent", {})
    if not isinstance(agent_raw, Mapping):
        raise ConfigError("agent must be a mapping")
    agent = _parse_agent(agent_raw, warnings=warnings)

    egress_raw = raw.get("egress_proxy")
    if not isinstance(egress_raw, Mapping):
        raise ConfigError("egress_proxy configuration is required")
    egress = _parse_egress(egress_raw, env=env_map, warnings=warnings)

    dependency_bots_raw = raw.get("dependency_bots")
    dependency_bots = None
    if dependency_bots_raw is not None:
        if not isinstance(dependency_bots_raw, Mapping):
            raise ConfigError("dependency_bots must be a mapping")
        dependency_bots = _parse_dependency_bots(dependency_bots_raw)

    status_reports = _parse_status_reports(
        raw.get("status_reports"),
        providers_by_name=providers_by_name,
        env=env_map,
        warnings=warnings,
    )
    status_repo_keys = frozenset(repo_key_for(e.provider, e.repo) for e in status_reports)

    repo_raws = raw.get("repos", [])
    if not isinstance(repo_raws, list):
        raise ConfigError("repos must be a list")
    repos: list[RepoConfig] = []
    seen_keys: set[str] = set()
    referenced_bot_aliases: set[str] = set()
    for repo_raw in repo_raws:
        if not isinstance(repo_raw, Mapping):
            raise ConfigError("repo entries must be mappings")
        repos.append(
            _parse_repo(
                repo_raw,
                providers_by_name=providers_by_name,
                warnings=warnings,
                seen_keys=seen_keys,
                dependency_bots=dependency_bots,
                referenced_bot_aliases=referenced_bot_aliases,
                status_repo_keys=status_repo_keys,
            )
        )
    repo_by_key = {repo.key: repo for repo in repos}
    if dependency_bots is not None:
        unreferenced = sorted(dependency_bots.alias_names() - referenced_bot_aliases)
        if unreferenced:
            raise ConfigError(f"unreferenced dependency_bots alias(es): {', '.join(unreferenced)}")

    if status_reports:
        aliases = {e.alias for e in status_reports}
        referenced: set[str] = set()
        for repo in repos:
            if not repo.status_report:
                continue
            if repo.status_report not in aliases:
                raise ConfigError(
                    f"repository {repo.url} references unknown status_reports alias {repo.status_report!r}"
                )
            entry = next(e for e in status_reports if e.alias == repo.status_report)
            if repo.provider != entry.provider:
                raise ConfigError(
                    f"repository {repo.url} status_report {entry.alias!r} requires the same provider "
                    f"({entry.provider!r}, not {repo.provider!r})"
                )
            referenced.add(entry.alias)
        for entry in status_reports:
            sink = repo_by_key.get(repo_key_for(entry.provider, entry.repo))
            if sink is None:
                raise ConfigError(
                    f"status_reports.{entry.alias} repo {entry.repo} is not an entry in repos"
                )
            if not sink.is_status_repo:
                raise ConfigError(f"status_reports.{entry.alias} repo {entry.repo} must be a status repository")
            if sink.mode != "draft-pr":
                raise ConfigError(
                    f"status repository {sink.url} must be in draft-pr mode to receive reports"
                )
        unreferenced = sorted(aliases - referenced)
        if unreferenced:
            raise ConfigError(f"unreferenced status_reports alias(es): {', '.join(unreferenced)}")
        uncovered = sorted(
            repo.url for repo in repos if not repo.is_status_repo and not repo.status_report
        )
        if uncovered:
            warnings.append("repositories not covered by any status report: " + ", ".join(uncovered))
        # Physical identity: same provider type + host + path under two provider names,
        # when any entry is a status repository.
        def _physical(repo: RepoConfig) -> tuple[str, str]:
            provider_cfg = providers_by_name[repo.provider]
            parsed = urlparse(repo.url)
            path = parsed.path.strip("/").casefold()
            if path.endswith(".git"):
                path = path[:-4]
            return provider_cfg.type, (parsed.hostname or "").casefold() + "/" + path

        sink_identities = {
            _physical(repo_by_key[repo_key_for(entry.provider, entry.repo)])
            for entry in status_reports
            if repo_key_for(entry.provider, entry.repo) in repo_by_key
        }
        for repo in repos:
            if repo.is_status_repo:
                continue
            if _physical(repo) in sink_identities:
                raise ConfigError(
                    "same physical repository appears as a status repository and a scanned target "
                    f"under provider {repo.provider!r}"
                )
                raise ConfigError(
                    "same physical repository appears under provider names "
                    + ", ".join(sorted(names))
                    + " and one of them is a status repository"
                )

    retro_raw = raw.get("retro", {})
    if not isinstance(retro_raw, Mapping):
        raise ConfigError("retro must be a mapping")
    _reject_unknown(retro_raw, _RETRO_FIELDS, "retro")
    retro = RetroConfig(
        enabled=bool(retro_raw.get("enabled", False)),
        target_repo=str(retro_raw.get("target_repo", "") or ""),
        interval_days=_positive_int(retro_raw.get("interval_days", 7), label="retro.interval_days"),
    )
    if retro.enabled:
        if not retro.target_repo or retro.target_repo not in repo_by_key:
            raise ConfigError("retro.target_repo must reference a configured repository when retro is enabled")
        target = repo_by_key[retro.target_repo]
        if target.is_status_repo:
            raise ConfigError("retro.target_repo must not be a status repository")
        if not target.required_checks or target.allow_empty_required_checks:
            raise ConfigError("retro.target_repo requires non-empty required_checks and no empty-checks opt-out")
        if target.mode == "draft-pr" and agent.sandbox != "podman":
            raise ConfigError("retro.target_repo in draft-pr mode requires agent.sandbox: podman")

    for repo in repos:
        if repo.mode == "draft-pr" and not repo.is_status_repo and agent.sandbox != "podman":
            raise ConfigError(f"repository {repo.url} in draft-pr mode requires agent.sandbox: podman")
    if agent.sandbox == "podman" and not agent.image:
        raise ConfigError("agent.image is required when agent.sandbox is podman")

    return Config(
        version=1,
        server=server,
        storage=storage,
        providers=tuple(providers),
        agent=agent,
        egress_proxy=egress,
        retro=retro,
        repos=tuple(repos),
        dependency_bots=dependency_bots,
        status_reports=status_reports,
        warnings=tuple(warnings),
    )
