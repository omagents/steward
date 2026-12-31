from __future__ import annotations

import json
import os
import stat
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, ClassVar, Collection, Literal, Sequence

from steward.models import (
    ChangeRequest,
    ChangedFile,
    Check,
    CheckSet,
    Comment,
    DiffResult,
    EditProvenance,
    Issue,
    LabelEvent,
    ProviderUser,
    RepoRef,
    ReviewComment,
)
from steward.sanitize import sanitize_error


class ProviderError(Exception):
    pass


class ProviderAuthError(ProviderError):
    pass


class ProviderRateLimitError(ProviderError):
    def __init__(self, message: str = "provider rate limited", *, retry_after_seconds: float | None = None):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class ProviderUnsupported(ProviderError):
    def __init__(self, message: str = "provider operation unsupported", *, change_request: ChangeRequest | None = None):
        super().__init__(message)
        self.change_request = change_request


class SCMProvider(ABC):
    type_name: ClassVar[str] = "unknown"
    capabilities: ClassVar[frozenset[str]] = frozenset()
    git_username: ClassVar[str] = "steward"

    def __init__(
        self,
        *,
        name: str,
        url: str,
        token: str | None = None,
        api_url: str | None = None,
        client: Any = None,
    ) -> None:
        self.name = name
        self.url = url.rstrip("/")
        self.token = token
        self.api_url = api_url
        self.client = client

    @classmethod
    @abstractmethod
    def parse_repo_url(cls, url: str) -> tuple[str, str]:
        raise NotImplementedError

    @abstractmethod
    def check_auth(self) -> ProviderUser:
        raise NotImplementedError

    def get_git_credentials(self, repo: RepoRef) -> tuple[str, str]:
        if not self.token:
            raise ProviderAuthError(f"provider {self.name} has no static git credentials")
        return self.git_username, self.token

    def active_secrets(self) -> Collection[str]:
        return (self.token,) if self.token else ()

    def can_actor_write(self, repo: RepoRef, actor: str) -> bool:
        raise ProviderUnsupported("can_actor_write unsupported")

    def get_repo(self, repo: RepoRef) -> dict[str, Any]:
        raise ProviderUnsupported("get_repo unsupported")

    def get_default_branch(self, repo: RepoRef) -> str:
        raise ProviderUnsupported("get_default_branch unsupported")

    def list_open_issues(
        self, repo: RepoRef, *, label: str | None = None, state: str = "open"
    ) -> list[Issue]:
        """Open (default) or all issues; pull requests are never returned."""
        raise ProviderUnsupported("list_open_issues unsupported")

    def create_issue(self, repo: RepoRef, *, title: str, body: str) -> Issue:
        raise ProviderUnsupported("create_issue unsupported")

    def update_issue_body(self, repo: RepoRef, number: int, body: str) -> None:
        raise ProviderUnsupported("update_issue_body unsupported")

    def close_issue(self, repo: RepoRef, number: int) -> None:
        raise ProviderUnsupported("close_issue unsupported")

    def get_issue(self, repo: RepoRef, number: int) -> Issue:
        raise ProviderUnsupported("get_issue unsupported")

    def list_issue_comments(self, repo: RepoRef, number: int) -> list[Comment]:
        raise ProviderUnsupported("list_issue_comments unsupported")

    def get_issue_label_event(self, repo: RepoRef, number: int, label: str) -> LabelEvent | None:
        raise ProviderUnsupported("get_issue_label_event unsupported")

    def get_issue_edit_provenance(self, repo: RepoRef, number: int, *, since: str) -> EditProvenance:
        raise ProviderUnsupported("get_issue_edit_provenance unsupported")

    def post_issue_comment(self, repo: RepoRef, number: int, body: str) -> None:
        raise ProviderUnsupported("post_issue_comment unsupported")

    def add_issue_label(self, repo: RepoRef, number: int, label: str) -> None:
        raise ProviderUnsupported("add_issue_label unsupported")

    def remove_issue_label(self, repo: RepoRef, number: int, label: str) -> None:
        raise ProviderUnsupported("remove_issue_label unsupported")

    def list_open_change_requests(self, repo: RepoRef) -> list[ChangeRequest]:
        raise ProviderUnsupported("list_open_change_requests unsupported")

    def find_change_request_by_branch(
        self, repo: RepoRef, source_branch: str, *, state: str = "all"
    ) -> ChangeRequest | None:
        raise ProviderUnsupported("find_change_request_by_branch unsupported")

    def get_change_request(self, repo: RepoRef, number: int) -> ChangeRequest:
        raise ProviderUnsupported("get_change_request unsupported")

    def list_change_request_comments(self, repo: RepoRef, number: int) -> list[Comment]:
        raise ProviderUnsupported("list_change_request_comments unsupported")

    def list_change_request_reviews(self, repo: RepoRef, number: int) -> list[dict[str, Any]]:
        raise ProviderUnsupported("list_change_request_reviews unsupported")

    def get_branch_head(self, repo: RepoRef, branch: str) -> str | None:
        raise ProviderUnsupported("get_branch_head unsupported")

    def get_change_request_files(self, repo: RepoRef, number: int) -> list[ChangedFile]:
        raise ProviderUnsupported("get_change_request_files unsupported")

    def get_change_request_diff(self, repo: RepoRef, number: int, *, max_bytes: int = 60000) -> DiffResult:
        raise ProviderUnsupported("get_change_request_diff unsupported")

    def get_file_at_ref(
        self,
        repo: RepoRef,
        path: str,
        ref: str,
        *,
        max_bytes: int = 1048576,
    ) -> bytes | None:
        """Raw bytes of ``path`` as of ``ref``; None when absent.

        Used by dependency review to read the post-change manifest at the
        change-request head. Content is untrusted and size-bounded; adapters
        raise ProviderUnsupported above ``max_bytes`` so callers never hold an
        unbounded file.
        """
        raise ProviderUnsupported("get_file_at_ref unsupported")

    def create_change_request(
        self,
        repo: RepoRef,
        *,
        source_branch: str,
        target_branch: str,
        title: str,
        body: str,
        draft: bool = True,
    ) -> ChangeRequest:
        raise ProviderUnsupported("create_change_request unsupported")

    def mark_ready_for_review(self, repo: RepoRef, number: int) -> None:
        raise ProviderUnsupported("mark_ready_for_review unsupported")

    def convert_to_draft(self, repo: RepoRef, number: int) -> None:
        raise ProviderUnsupported("convert_to_draft unsupported")

    @staticmethod
    def validate_review_event(event: str) -> str:
        if event not in {"comment", "request_changes"}:
            raise ProviderUnsupported(f"review event {event!r} is not supported (never approve)")
        return event

    def submit_change_request_review(
        self,
        repo: RepoRef,
        number: int,
        *,
        body: str,
        expected_head_sha: str,
        event: str = "comment",
        comments: Sequence[ReviewComment] = (),
    ) -> None:
        raise ProviderUnsupported("submit_change_request_review unsupported")

    def post_change_request_comment(self, repo: RepoRef, number: int, body: str) -> None:
        raise ProviderUnsupported("post_change_request_comment unsupported")

    def add_change_request_label(self, repo: RepoRef, number: int, label: str) -> None:
        raise ProviderUnsupported("add_change_request_label unsupported")

    def remove_change_request_label(self, repo: RepoRef, number: int, label: str) -> None:
        raise ProviderUnsupported("remove_change_request_label unsupported")

    def list_checks(
        self,
        repo: RepoRef,
        ref: str,
        *,
        change_request_number: int | None = None,
        required_checks: Sequence[str] = (),
        approval_gated_checks: Sequence[str] = (),
        non_blocking_checks: Sequence[str] = (),
    ) -> CheckSet:
        raise ProviderUnsupported("list_checks unsupported")

    def get_check_log(self, repo: RepoRef, check: Check, *, max_lines: int = 300) -> str | None:
        raise ProviderUnsupported("get_check_log unsupported")

    def probe_repo_capabilities(self, repo: RepoRef) -> dict[str, Any]:
        raise ProviderUnsupported("probe_repo_capabilities unsupported")


def sanitize_provider_error(text: str, provider: SCMProvider | None = None, secrets: Sequence[str] = ()) -> str:
    values = set(secrets)
    if provider is not None:
        values.update(provider.active_secrets())
    return sanitize_error(text, values)


def _cache_root(container_sandbox_home: Path) -> Path:
    return Path(container_sandbox_home).parent / "cache"


def _tmp_root(container_sandbox_home: Path) -> Path:
    return Path(container_sandbox_home).parent / "tmp"


def build_worker_env(
    base_env: dict[str, str],
    *,
    container_sandbox_home: Path,
    role: Literal["pi", "patchbot", "ddslop"],
    model_proxy_url: str,
    proxy_token: str | None = None,
    secret_values: Sequence[str] = (),
    secret_names: Sequence[str] = (),
    agent_provider: str | None = None,
    agent_model: str | None = None,
) -> dict[str, str]:
    if role not in {"pi", "patchbot", "ddslop"}:
        raise ValueError(f"unknown worker role: {role}")
    home = Path(container_sandbox_home)
    cache = _cache_root(home)
    tmp = _tmp_root(home)
    env: dict[str, str] = {
        "PATH": base_env.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
        "LANG": base_env.get("LANG", "C.UTF-8"),
        "LC_ALL": base_env.get("LC_ALL", base_env.get("LANG", "C.UTF-8")),
        "XDG_CACHE_HOME": str(cache),
        "TMPDIR": str(tmp),
        "GOCACHE": str(cache / "go-build"),
        "npm_config_cache": str(cache / "npm"),
    }
    if role == "pi":
        env["STEWARD_MODEL_PROXY_URL"] = model_proxy_url
        env["STEWARD_PROXY_ROUTES"] = "model"
        if proxy_token:
            env["STEWARD_MODEL_PROXY_TOKEN"] = proxy_token
        if agent_provider:
            env["STEWARD_PROVIDER"] = agent_provider
        if agent_model:
            env["STEWARD_MODEL"] = agent_model
    elif role == "patchbot":
        env["STEWARD_MODEL_PROXY_URL"] = model_proxy_url
        env["STEWARD_PROXY_ROUTES"] = "osv"
        env["PATCHBOT_FEEDS_INTERNAL_URL"] = model_proxy_url.rstrip("/") + "/osv"
        if proxy_token:
            env["STEWARD_MODEL_PROXY_TOKEN"] = proxy_token
    # ddslop receives no proxy token, proxy URL, or socket.

    forbidden_names = set(secret_names or ())
    forbidden_values = [value for value in secret_values if value]
    for key in list(env):
        if key in forbidden_names:
            del env[key]
            continue
        value = env[key]
        if any(secret in value for secret in forbidden_values):
            del env[key]
    return env


def write_pi_models_config(
    host_sandbox_home: Path,
    *,
    api_protocol: Literal["openai-completions", "openai-responses", "anthropic-messages"],
    model: str,
    model_proxy_url: str,
) -> Path:
    if api_protocol not in {"openai-completions", "openai-responses", "anthropic-messages"}:
        raise ValueError(f"unsupported api_protocol: {api_protocol}")
    base = model_proxy_url.rstrip("/")
    if api_protocol in {"openai-completions", "openai-responses"}:
        if not base.endswith("/v1"):
            base = base + "/v1"
    elif base.endswith("/v1"):
        base = base[:-3]
    data = {
        "providers": {
            "steward": {
                "baseUrl": base,
                "apiKey": "$STEWARD_MODEL_PROXY_TOKEN",
                "api": api_protocol,
                "models": [{"id": model, "name": model}],
            }
        }
    }
    home = Path(host_sandbox_home)
    openai_dir = home / ".pi" / "agent"
    openai_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(home, 0o750)
        os.chmod(home / ".pi", 0o750)
        os.chmod(openai_dir, 0o750)
    except OSError:
        pass
    target = openai_dir / "models.json"
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(target, 0o640)
    except OSError:
        pass
    return target
