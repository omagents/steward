from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from steward.config import Config, ProviderConfig, RepoConfig
from steward.config import repo_key_for
from steward.dep_review import Classification, check_alignment, check_constraints, classify_change_request
from steward.gitops import daemon_git_env
from steward.maintenance import (
    collect_janitor_candidates,
    collect_security_findings,
    is_triage_only_finding,
    security_target,
)
from steward.model_proxy import ModelProxy
from steward.models import Comment, Issue, LabelEvent, RepoRef
from steward.pi_rpc import PiRpcWorker
from steward.prompts import (
    TEMPLATE_REQUIRED,
    PromptTooLarge,
    filter_authorized_comments,
    load_template,
    render_with_memory,
    trim_utf8_bytes,
)
from steward.providers.base import ProviderError, ProviderRateLimitError, ProviderUnsupported
from steward.providers.base import build_worker_env, write_pi_models_config
from steward.providers.registry import build_repo_ref, create_provider
from steward.publish import PublishResult, Publisher, parse_dep_review_output, parse_review_output
from steward.reconcile import (
    reconcile_waiting_ci,
    run_due_retry_wait,
)
from steward.retro import run_retro_once
from steward.sandbox import (
    ProcessRunner,
    SandboxError,
    SandboxProfile,
    WorkspaceManager,
    grant_worker_socket_access,
    grant_worker_workspace_access,
    worker_container_name,
)
from steward.scan import ScanItem, ScanResult, build_repo_refs, resolve_provider, scan as run_scan
from steward.status_report import (
    build_alias_report,
    build_status_webhook_payload,
    needs_human_now,
    sanitize_untrusted,
)
from steward.state import (
    PublishOutcome,
    RunSummary,
    TicketStatus,
    make_work_key,
    protected_paths_touched,
    transition,
)
from steward.store import Store, StoreMigrationError, Ticket, create_store, utcnow
from steward.validation import (
    DEFAULT_PROTECTED_PATHS,
    ValidationContext,
    prepare_outbound_text,
    validate_write,
)


class WriterLockError(RuntimeError):
    pass


class WriterLock:
    def __init__(self, state_dir: str | os.PathLike[str]) -> None:
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / "steward.lock"
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o750)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise WriterLockError(f"another writer holds the lock: {self.path}") from exc
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self) -> "WriterLock":
        self.acquire()
        return self

    def __exit__(self, *args: Any) -> None:
        self.release()


def acquire_lock(state_dir: str | os.PathLike[str]) -> WriterLock:
    lock = WriterLock(state_dir)
    lock.acquire()
    return lock


def _all_secrets(config: Config, provider: Any = None) -> list[str]:
    values: set[str] = set()
    if provider is not None and hasattr(provider, "active_secrets"):
        try:
            values.update(str(secret) for secret in provider.active_secrets() if secret)
        except Exception:
            pass
    for prov in config.providers:
        if getattr(prov, "token", None):
            values.add(str(prov.token))
        if getattr(prov, "private_key", None):
            values.add(str(prov.private_key))
    if getattr(config.egress_proxy, "model_upstream_token", None):
        values.add(str(config.egress_proxy.model_upstream_token))
    if getattr(config.storage, "postgres_dsn", None):
        values.add(str(config.storage.postgres_dsn))
    return sorted(values)


def _message_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("text"), str) and "type" not in item:
                    parts.append(item["text"])
        return "".join(parts)
    return ""


def _worker_output_text(path: Any) -> str:
    """Extract the worker's textual result from a Pi RPC JSONL stream or plain text."""
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    stripped = raw.strip()
    if not stripped:
        return ""
    assistant_texts: list[str] = []
    streamed: list[str] = []
    fallback_lines: list[str] = []
    nonempty_lines = [line for line in stripped.splitlines() if line.strip()]
    for line in nonempty_lines:
        stripped_line = line.strip()
        try:
            event = json.loads(stripped_line)
        except json.JSONDecodeError:
            fallback_lines.append(stripped_line)
            continue
        if not isinstance(event, dict):
            fallback_lines.append(stripped_line)
            continue
        event_type = event.get("type")
        if event_type == "message_update":
            update = event.get("assistantMessageEvent")
            if isinstance(update, dict) and update.get("type") == "text_delta":
                delta = update.get("delta")
                if isinstance(delta, str):
                    streamed.append(delta)
        elif event_type == "message_end":
            message = event.get("message")
            if isinstance(message, dict) and message.get("role") == "assistant":
                text = _message_content_text(message.get("content"))
                if text.strip():
                    assistant_texts.append(text.strip())
        else:
            for key in ("message", "text", "content", "result"):
                value = event.get(key)
                if isinstance(value, str) and value.strip():
                    fallback_lines.append(value.strip())
                    break
    if assistant_texts:
        return assistant_texts[-1]
    if streamed:
        return "".join(streamed).strip()
    if len(nonempty_lines) == 1 and stripped.startswith(("{", "[")):
        return stripped
    return "\n".join(fallback_lines).strip() or stripped


class StewardDaemon:
    def __init__(
        self,
        config: Config,
        *,
        store: Store | None = None,
        providers: Any = None,
        publisher_factory: Callable[..., Any] | None = None,
        workspace_factory: Callable[..., Any] | None = None,
        worker_factory: Callable[..., Any] | None = None,
        runner: Any = None,
        podman_bin: str = "podman",
        proxy: Any = None,
    ) -> None:
        self.config = config
        self.store = store if store is not None else create_store(config, writer=True)
        self.runner = runner if runner is not None else ProcessRunner()
        self.podman_bin = podman_bin
        if providers is None:
            self.providers: dict[str, Any] = {}
            for provider_cfg in config.providers:
                self.providers[provider_cfg.name] = create_provider(provider_cfg)
        elif isinstance(providers, dict):
            self.providers = providers
        else:
            self.providers = {provider.name: provider for provider in providers}
        self.refs = build_repo_refs(config)
        self.publisher_factory = publisher_factory
        self.workspace_factory = workspace_factory
        self.worker_factory = worker_factory
        self.proxy = proxy
        self._started_proxy = False
        self._publishers: dict[str, Any] = {}
        self._workspaces: dict[str, Any] = {}
        self._lock: WriterLock | None = None

    # ------------------------------------------------------------------ helpers
    def _provider(self, repo: RepoConfig) -> Any:
        return resolve_provider(self.providers, repo)

    def _publisher(self, repo: RepoConfig, provider: Any, ref: RepoRef) -> Any:
        if repo.key not in self._publishers:
            if self.publisher_factory is not None:
                self._publishers[repo.key] = self.publisher_factory(
                    config=self.config,
                    provider=provider,
                    repo=repo,
                    ref=ref,
                    store=self.store,
                    runner=self.runner,
                )
            else:
                self._publishers[repo.key] = Publisher(
                    config=self.config,
                    provider=provider,
                    repo=repo,
                    ref=ref,
                    store=self.store,
                    runner=self.runner,
                    podman_bin=self.podman_bin,
                )
        return self._publishers[repo.key]

    def _profile(self) -> SandboxProfile:
        return SandboxProfile(
            profile=self.config.agent.sandbox,
            agent=self.config.agent,
            state_dir=Path(self.config.server.state_dir),
            workspace_root=Path(self.config.server.state_dir) / "workspaces",
            egress_socket_path=Path(self.config.egress_proxy.socket_path),
        )

    def _workspace_manager(self, repo: RepoConfig, provider: Any, ref: RepoRef) -> Any:
        if repo.key not in self._workspaces:
            if self.workspace_factory is not None:
                self._workspaces[repo.key] = self.workspace_factory(
                    config=self.config,
                    provider=provider,
                    repo=repo,
                    ref=ref,
                    profile=self._profile(),
                )
            else:
                self._workspaces[repo.key] = WorkspaceManager(
                    config=self.config,
                    provider=provider,
                    repo=repo,
                    ref=ref,
                    profile=self._profile(),
                    runner=self.runner,
                    podman_bin=self.podman_bin,
                )
        return self._workspaces[repo.key]

    def _worker(self) -> Any:
        if self.worker_factory is not None:
            return self.worker_factory(
                agent=self.config.agent,
                sandbox=self._profile(),
                runner=self.runner,
            )
        return PiRpcWorker(agent=self.config.agent, sandbox=self._profile(), runner=self.runner)

    def _ensure_proxy(self) -> Any:
        if self.proxy is None:
            if self.config.agent.sandbox != "podman" and not any(
                repo.mode == "draft-pr" and not repo.is_status_repo for repo in self.config.repos
            ):
                return None
            self.proxy = ModelProxy(
                self.config.egress_proxy,
                agent_provider=self.config.agent.provider,
                agent_model=self.config.agent.model,
                api_protocol=self.config.agent.api_protocol,
                token_ttl_seconds=self.config.agent.proxy_token_ttl_seconds,
            )
            self.proxy.start()
            self._started_proxy = True
            grant_worker_socket_access(
                Path(self.config.egress_proxy.socket_path),
                container_uid=self.config.agent.container_uid,
                container_gid=self.config.agent.container_gid,
            )
        elif not self._started_proxy and hasattr(self.proxy, "start"):
            try:
                self.proxy.start()
                self._started_proxy = True
                grant_worker_socket_access(
                    Path(self.config.egress_proxy.socket_path),
                    container_uid=self.config.agent.container_uid,
                    container_gid=self.config.agent.container_gid,
                )
            except Exception:
                pass
        return self.proxy

    def close(self) -> None:
        if self.proxy is not None and self._started_proxy:
            try:
                self.proxy.stop()
            except Exception:
                pass
            self._started_proxy = False
        if self._lock is not None:
            self._lock.release()
            self._lock = None
        try:
            self.store.close()
        except Exception:
            pass

    def __enter__(self) -> "StewardDaemon":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    # --------------------------------------------------------------------- scan
    def scan(self, *, kinds: set[str] | None = None) -> ScanResult:
        return run_scan(self.config, self.providers, self.store, kinds=kinds, refs=self.refs)

    # --------------------------------------------------------------- main cycle
    def _reap_orphans(self) -> list[str]:
        if self.config.agent.sandbox != "podman":
            return []
        profile = self._profile()
        result = self.runner.run(
            [
                self.podman_bin,
                "ps",
                "-aq",
                "--filter",
                "label=steward.managed=true",
                "--filter",
                f"label=steward.state_dir_hash={profile.state_dir_hash}",
            ],
            env=daemon_git_env(),
            timeout=30,
        )
        ids = [
            line.strip()
            for line in result.stdout.decode("utf-8", errors="replace").splitlines()
            if line.strip()
        ]
        if ids:
            self.runner.run(
                [self.podman_bin, "rm", "-f", *ids],
                env=daemon_git_env(),
                timeout=60,
            )
        return ids

    def _reconcile_interrupted(self, kinds: set[str] | None = None) -> list[str]:
        errors: list[str] = []
        for ticket in self.store.list_tickets(status="interrupted"):
            if kinds is not None and ticket.kind not in kinds and ticket.origin_kind not in kinds:
                continue
            if ticket.kind in self._STATUS_KINDS:
                continue
            try:
                repo = self.config.repo_by_key(ticket.repo_key)
            except Exception:
                self.store.update_cas(replace(ticket, status="superseded", notification_pending=False), "interrupted")
                continue
            if repo.mode != "draft-pr":
                continue
            try:
                provider = self._provider(repo)
                ref = self.refs[repo.key]
            except ProviderError as exc:
                errors.append(f"{ticket.work_key}: {exc}")
                continue
            try:
                cr = None
                if ticket.cr_number is not None:
                    cr = provider.get_change_request(ref, ticket.cr_number)
                elif ticket.source_branch:
                    cr = provider.find_change_request_by_branch(ref, ticket.source_branch, state="all")
            except ProviderError as exc:
                errors.append(f"{ticket.work_key}: {exc}")
                continue
            if cr is not None and (cr.state != "open" or cr.merged):
                self.store.update_cas(replace(ticket, status="done", notification_pending=False), "interrupted")
                continue
            pre_push = (ticket.payload or {}).get("pre_push") if isinstance(ticket.payload, dict) else None
            if ticket.checkpoint == "pre_push" and pre_push:
                new_head = pre_push.get("new_head")
                branch = pre_push.get("source_branch") or ticket.source_branch
                try:
                    remote_head = provider.get_branch_head(ref, branch)
                except ProviderError as exc:
                    errors.append(f"{ticket.work_key}: {exc}")
                    continue
                if remote_head == new_head and new_head:
                    # Confirm CR identity or create the missing Draft CR from checkpoint.
                    if cr is None and branch:
                        try:
                            cr = provider.find_change_request_by_branch(ref, branch, state="all")
                        except ProviderError:
                            cr = None
                    if cr is None:
                        secrets = _all_secrets(self.config, provider)
                        try:
                            title_s = prepare_outbound_text(
                                str(pre_push.get("title") or ticket.work_key),
                                provider_type=str(getattr(provider, "type_name", "github")),
                                is_title=True,
                                deny_patterns=getattr(repo, "chatops_deny_patterns", ()),
                                secrets=secrets,
                            )
                            body_s = prepare_outbound_text(
                                str(pre_push.get("body") or ""),
                                provider_type=str(getattr(provider, "type_name", "github")),
                                is_title=False,
                                deny_patterns=getattr(repo, "chatops_deny_patterns", ()),
                                secrets=secrets,
                            )
                        except Exception:
                            self.store.update_cas(
                                replace(ticket, status="needs_human", notification_pending=True),
                                "interrupted",
                            )
                            continue
                        if ticket.kind == "issue":
                            try:
                                issue = provider.get_issue(ref, ticket.number)
                            except ProviderError as exc:
                                errors.append(f"{ticket.work_key}: {exc}")
                                continue
                            validation = validate_write(
                                ValidationContext(
                                    operation="issue",
                                    provider=provider,
                                    repo=repo,
                                    ref=ref,
                                    store=self.store,
                                    ticket=ticket,
                                    config=self.config,
                                    issue=issue,
                                )
                            )
                            if not validation.ok:
                                reasons = " ".join(validation.reasons).lower()
                                status = (
                                    "superseded"
                                    if any(
                                        m in reasons
                                        for m in (
                                            "authorization",
                                            "label",
                                            "non-writer",
                                            "unexplained",
                                            "content changed",
                                            "stop label",
                                            "not open",
                                        )
                                    )
                                    else "needs_human"
                                )
                                self.store.update_cas(
                                    replace(ticket, status=status, notification_pending=status == "needs_human"),
                                    "interrupted",
                                )
                                continue
                        if ticket.kind == "ci-fix":
                            checks = provider.list_checks(
                                ref,
                                new_head,
                                change_request_number=ticket.cr_number or None,
                                required_checks=repo.required_checks,
                                approval_gated_checks=repo.approval_gated_checks,
                                non_blocking_checks=repo.non_blocking_checks,
                            )
                            if not checks.complete or checks.overall_bucket != "fail":
                                self.store.update_cas(
                                    replace(ticket, status="needs_human", notification_pending=True),
                                    "interrupted",
                                )
                                continue
                        try:
                            cr = provider.create_change_request(
                                ref,
                                source_branch=branch,
                                target_branch=pre_push.get("base_branch") or ticket.target_branch or "main",
                                title=title_s,
                                body=body_s,
                                draft=True,
                            )
                        except ProviderRateLimitError as exc:
                            self._schedule_recovery_retry(ticket, str(exc))
                            continue
                        except ProviderUnsupported as exc:
                            attached = getattr(exc, "change_request", None)
                            if attached is not None and getattr(attached, "number", None) is not None:
                                cr = attached
                            else:
                                self.store.update_cas(
                                    replace(ticket, status="needs_human", notification_pending=True), "interrupted"
                                )
                                continue
                        except Exception:
                            self.store.update_cas(
                                replace(ticket, status="needs_human", notification_pending=True), "interrupted"
                            )
                            continue
                    generation = self.store.current_reset_generation(repo.key, "cr", str(cr.number))
                    if cr.state == "open" and not cr.draft and ticket.kind in {"issue", "security", "janitor", "retro"}:
                        self.store.update_cas(
                            replace(
                                ticket,
                                cr_number=cr.number,
                                cr_reset_generation=generation,
                                source_branch=branch or ticket.source_branch,
                                published_head_sha=new_head,
                                published_at=utcnow(),
                                head_sha=new_head,
                                status="needs_human",
                                notification_pending=True,
                                checkpoint="published",
                            ),
                            "interrupted",
                        )
                        continue
                    new_status = (
                        "waiting_ci"
                        if ticket.kind in {"issue", "ci-fix", "security", "janitor", "retro"}
                        else "done"
                    )
                    updated = self.store.update_cas(
                        replace(
                            ticket,
                            cr_number=cr.number,
                            cr_reset_generation=generation,
                            source_branch=branch or ticket.source_branch,
                            published_head_sha=new_head,
                            published_at=utcnow(),
                            head_sha=new_head,
                            status=new_status,
                            checkpoint="published",
                            notification_pending=False,
                        ),
                        "interrupted",
                    )
                    continue
                if remote_head and remote_head not in {
                    new_head,
                    ticket.head_sha,
                    ticket.published_head_sha,
                }:
                    self.store.update_cas(
                        replace(ticket, status="superseded", notification_pending=False),
                        "interrupted",
                    )
                else:
                    # Remote branch did not confirm checkpoint head: no confirmed
                    # remote progress, and no phantom published head is persisted.
                    self._no_remote_progress(ticket)
                continue
            if ticket.kind == "review" and cr is not None:
                try:
                    bot = provider.check_auth().login
                    reviews = provider.list_change_request_reviews(ref, cr.number)
                except ProviderError as exc:
                    errors.append(f"{ticket.work_key}: {exc}")
                    continue
                marker = f"steward:review head={ticket.head_sha}"
                if any(r.get("author") == bot and (r.get("head") == ticket.head_sha or marker in str(r.get("body") or "")) for r in reviews):
                    self.store.update_cas(replace(ticket, status="done", notification_pending=False), "interrupted")
                else:
                    self._no_remote_progress(ticket)
                continue
            if ticket.kind == "reply" and ticket.number is not None:
                try:
                    bot = provider.check_auth().login
                    comments = provider.list_issue_comments(ref, ticket.number)
                except ProviderError as exc:
                    errors.append(f"{ticket.work_key}: {exc}")
                    continue
                request_id = str((ticket.payload or {}).get("request_id") or "")
                generation = ticket.reset_generation or int((ticket.payload or {}).get("reset_generation") or 0)
                marker = f"<!-- steward:reply request={request_id} gen={generation} -->"
                if any(c.author == bot and marker in c.body for c in comments):
                    self.store.update_cas(replace(ticket, status="done", notification_pending=False), "interrupted")
                else:
                    self._no_remote_progress(ticket)
                continue
            if ticket.kind == "ready" and cr is not None:
                if not cr.draft:
                    self.store.update_cas(replace(ticket, status="done", notification_pending=False), "interrupted")
                elif ticket.head_sha and cr.head_sha != ticket.head_sha:
                    self.store.update_cas(replace(ticket, status="superseded", notification_pending=False), "interrupted")
                else:
                    self._no_remote_progress(ticket)
                continue
            if cr is not None and cr.head_sha not in {ticket.head_sha, ticket.published_head_sha}:
                self.store.update_cas(replace(ticket, status="superseded", notification_pending=False), "interrupted")
                continue
            self._no_remote_progress(ticket)
        return errors

    def _schedule_recovery_retry(self, ticket: Ticket, reason: str = "") -> None:
        new_count = ticket.retry_count + 1
        if new_count >= ticket.max_retries:
            self.store.update_cas(
                replace(ticket, status="needs_human", retry_count=new_count, notification_pending=True),
                "interrupted",
            )
            return
        next_retry = _iso_time(time.time() + min(3600, 60 * (2 ** (new_count - 1))))
        self.store.update_cas(
            replace(
                ticket,
                status="retry_wait",
                retry_count=new_count,
                next_retry_at=next_retry,
                checkpoint="recovery_finalize",
            ),
            "interrupted",
        )

    def _no_remote_progress(self, ticket: Ticket) -> None:
        self._schedule_recovery_retry(ticket)

    def _resume_recovery_finalize(self, kinds: set[str] | None = None) -> list[str]:
        """Reconcile timed-out post-checkpoint retries before any worker run."""
        errors: list[str] = []
        now_ts = time.time()
        for ticket in self.store.list_tickets(status="retry_wait"):
            if ticket.checkpoint != "recovery_finalize":
                continue
            if ticket.kind in self._STATUS_KINDS:
                continue
            if kinds is not None and ticket.kind not in kinds and ticket.origin_kind not in kinds:
                continue
            if ticket.next_retry_at:
                due = ticket.next_retry_at.replace("Z", "+00:00")
                try:
                    if datetime.fromisoformat(due).timestamp() > now_ts:
                        continue
                except ValueError:
                    pass
            try:
                repo = self.config.repo_by_key(ticket.repo_key)
            except Exception:
                self.store.update_cas(replace(ticket, status="superseded"), "retry_wait")
                continue
            if repo.mode != "draft-pr":
                continue
            try:
                provider = self._provider(repo)
                ref = self.refs[repo.key]
                publisher = self._publisher(repo, provider, ref)
            except ProviderError as exc:
                errors.append(f"{ticket.work_key}: {exc}")
                continue
            try:
                if ticket.kind == "issue":
                    pre = (ticket.payload or {}).get("pre_push") or {}
                    branch = pre.get("source_branch") or ticket.source_branch
                    cr = None
                    if branch:
                        cr = provider.find_change_request_by_branch(ref, branch, state="all")
                    if cr is not None:
                        if cr.state != "open" or cr.merged:
                            self.store.update_cas(replace(ticket, status="done"), "retry_wait")
                            continue
                        if not cr.draft and ticket.kind in {"issue", "security", "janitor", "retro"}:
                            generation = self.store.current_reset_generation(repo.key, "cr", str(cr.number))
                            self.store.update_cas(
                                replace(
                                    ticket,
                                    cr_number=cr.number,
                                    cr_reset_generation=generation,
                                    published_head_sha=pre.get("new_head") or ticket.published_head_sha,
                                    published_at=utcnow(),
                                    head_sha=pre.get("new_head") or ticket.head_sha,
                                    status="needs_human",
                                    notification_pending=True,
                                    checkpoint="published",
                                ),
                                "retry_wait",
                            )
                            continue
                        generation = self.store.current_reset_generation(repo.key, "cr", str(cr.number))
                        self.store.update_cas(
                            replace(
                                ticket,
                                cr_number=cr.number,
                                cr_reset_generation=generation,
                                source_branch=branch or ticket.source_branch,
                                published_head_sha=pre.get("new_head") or ticket.published_head_sha,
                                published_at=utcnow(),
                                head_sha=pre.get("new_head") or ticket.head_sha,
                                status="waiting_ci",
                                checkpoint="published",
                            ),
                            "retry_wait",
                        )
                        continue
                    result = publisher.recover_create_cr(ticket)
                    outcome = str(getattr(result.outcome, "value", result.outcome))
                    if outcome == "published":
                        self.store.update_cas(
                            replace(ticket, status="waiting_ci", checkpoint="published"),
                            "retry_wait",
                        )
                    elif outcome in {"done", "needs_human", "superseded"}:
                        self.store.update_cas(replace(ticket, status=outcome), "retry_wait")
                    else:
                        self._schedule_retry_wait_ticket(ticket)
                elif ticket.kind == "reply":
                    body = str((ticket.payload or {}).get("reply_body") or (ticket.payload or {}).get("body") or "")
                    result = publisher.finalize_issue_reply(ticket, body=body)
                    outcome = str(getattr(result.outcome, "value", result.outcome))
                    if outcome == "done":
                        self.store.update_cas(replace(ticket, status="done"), "retry_wait")
                    elif outcome in {"needs_human", "superseded"}:
                        self.store.update_cas(replace(ticket, status=outcome), "retry_wait")
                    else:
                        self._schedule_retry_wait_ticket(ticket)
                elif ticket.kind == "review":
                    body = str((ticket.payload or {}).get("review_body") or (ticket.payload or {}).get("body") or "")
                    result = publisher.finalize_review(
                        ticket,
                        body=body,
                        event=str((ticket.payload or {}).get("review_event") or "comment"),
                    )
                    outcome = str(getattr(result.outcome, "value", result.outcome))
                    if outcome == "done":
                        self.store.update_cas(replace(ticket, status="done"), "retry_wait")
                    elif outcome in {"needs_human", "superseded"}:
                        self.store.update_cas(replace(ticket, status=outcome), "retry_wait")
                    else:
                        self._schedule_retry_wait_ticket(ticket)
                else:
                    self._schedule_retry_wait_ticket(ticket)
            except (ProviderError, ProviderRateLimitError) as exc:
                errors.append(f"{ticket.work_key}: {exc}")
                current = self.store.get(ticket.work_key) or ticket
                if current.status == "retry_wait":
                    delay = min(3600, 60 * (2 ** max(0, current.retry_count)))
                    self.store.update_cas(
                        replace(current, next_retry_at=_iso_time(time.time() + delay)),
                        "retry_wait",
                    )
            except Exception as exc:
                errors.append(f"{ticket.work_key}: {exc}")
        return errors

    def _schedule_retry_wait_ticket(self, ticket: Ticket) -> None:
        current = self.store.get(ticket.work_key) or ticket
        count = current.retry_count + 1
        if count >= current.max_retries:
            self.store.update_cas(
                replace(current, status="needs_human", retry_count=count, notification_pending=True),
                current.status,
            )
            return
        next_retry = _iso_time(time.time() + min(3600, 60 * (2 ** max(0, count - 1))))
        self.store.update_cas(
            replace(current, retry_count=count, next_retry_at=next_retry), current.status
        )

    def _retry_pending_notifications(self, kinds: set[str] | None = None) -> list[str]:
        errors: list[str] = []
        for ticket in self.store.list_tickets():
            if not ticket.notification_pending:
                continue
            if ticket.kind in self._STATUS_KINDS:
                self.store.update_cas(replace(ticket, notification_pending=False), ticket.status)
                continue
            if ticket.kind == "dep-review":
                # dep-review never adds or removes labels (spec §6.3); a stale
                # flag on this kind is cleared locally, never acted on.
                self.store.update_cas(replace(ticket, notification_pending=False), ticket.status)
                continue
            if kinds is not None and ticket.kind not in kinds and ticket.origin_kind not in kinds:
                continue
            try:
                repo = self.config.repo_by_key(ticket.repo_key)
            except Exception:
                self.store.update_cas(
                    replace(ticket, status="superseded", notification_pending=False), ticket.status
                )
                continue
            if repo.mode != "draft-pr":
                continue
            # Skip stale generation notifications whose watermark has advanced.
            if ticket.cr_number is not None:
                current = self.store.current_reset_generation(ticket.repo_key, "cr", str(ticket.cr_number))
                if ticket.cr_reset_generation < current:
                    self.store.update_cas(replace(ticket, notification_pending=False), ticket.status)
                    continue
            else:
                current = self.store.current_reset_generation(
                    ticket.repo_key, ticket.kind, str(ticket.number or ticket.work_key)
                )
                if ticket.reset_generation < current:
                    self.store.update_cas(replace(ticket, notification_pending=False), ticket.status)
                    continue
            try:
                provider = self._provider(repo)
                ref = self.refs[repo.key]
                publisher = self._publisher(repo, provider, ref)
                if ticket.status == "needs_human":
                    publisher.mark_needs_human(ticket, reason="retry-notification")
                else:
                    if hasattr(publisher, "cleanup_terminal"):
                        publisher.cleanup_terminal(ticket, reason="retry-notification")
            except ProviderRateLimitError:
                continue
            except ProviderError as exc:
                status = getattr(exc, "status_code", None)
                if status not in {403, 404}:
                    errors.append(f"{ticket.work_key}: {exc}")
            except Exception as exc:
                errors.append(f"{ticket.work_key}: {exc}")
            self.store.update(replace(ticket, notification_pending=False))
        return errors

    def _ticket_from_item(self, item: ScanItem, repo: RepoConfig) -> Ticket:
        payload = {**item.finding, "request_id": item.request_id, "period": item.period}
        cr_number = item.number if item.kind in {"ci-fix", "ready", "review", "dep-review"} else None
        return Ticket(
            work_key=item.work_key,
            provider=item.provider,
            repo_key=item.repo_key,
            kind=item.kind,
            number=item.number,
            cr_number=cr_number,
            source_branch=item.source_branch,
            target_branch=item.target_branch,
            head_sha=item.head_sha,
            attempt=item.attempt,
            reset_generation=item.reset_generation,
            cr_reset_generation=item.cr_reset_generation,
            origin_kind=item.origin_kind,
            authorized_by=item.authorized_by,
            authorized_at=item.authorized_at,
            authorization_event_id=item.authorization_event_id,
            authorized_content_hash=item.authorized_content_hash,
            max_retries=repo.max_retries,
            status="queued",
            payload=payload,
        )

    def _finalize_exhausted(self, kinds: set[str] | None = None) -> list[str]:
        if kinds is not None and "ci-fix" not in kinds:
            return []
        errors: list[str] = []
        for repo in self.config.repos:
            if repo.is_status_repo or repo.mode != "draft-pr":
                continue
            try:
                provider = self._provider(repo)
                ref = self.refs[repo.key]
                publisher = self._publisher(repo, provider, ref)
                crs = provider.list_open_change_requests(ref)
            except Exception as exc:
                errors.append(f"{repo.key} exhausted scan: {exc}")
                continue
            for cr in crs:
                if cr.state != "open" or cr.merged or not cr.draft or not cr.source_branch.startswith("steward/"):
                    continue
                if self.store.has_terminal_for_cr(repo.key, cr.number):
                    continue
                tickets = self.store.list_tickets(repo_key=repo.key, cr_number=cr.number)
                if any(t.kind == "retro" or t.origin_kind == "retro" for t in tickets):
                    continue
                last = self.store.get_last_published_ticket(repo.key, cr.number, cr.source_branch)
                if last is None or last.published_head_sha != cr.head_sha:
                    continue
                if any(
                    t.status in {"queued", "running", "waiting_ci", "retry_wait", "interrupted"}
                    and not t.tracking_only
                    and t.kind in {"issue", "janitor", "security", "ci-fix"}
                    for t in tickets
                ):
                    continue
                generation = self.store.current_reset_generation(repo.key, "cr", str(cr.number))
                attempts = self.store.next_attempt_for_cr(
                    repo.key, cr.number, reset_generation=generation
                )
                if attempts + 1 <= repo.max_attempts:
                    continue
                try:
                    publisher.finalize_exhausted(last, reason="max-attempts")
                    self.store.update(
                        replace(last, status="needs_human", notification_pending=True)
                    )
                except Exception as exc:
                    errors.append(f"{repo.key} exhausted #{cr.number}: {exc}")
        return errors

    def _issue_from_payload(self, payload: dict[str, Any]) -> Issue:
        data = payload.get("issue") or {}
        return Issue(
            number=int(data.get("number") or 0),
            title=str(data.get("title") or ""),
            body=str(data.get("body") or ""),
            state=str(data.get("state") or "open"),
            labels=tuple(data.get("labels") or ()),
            author=str(data.get("author") or ""),
            web_url=str(data.get("web_url") or ""),
            updated_at=str(data.get("updated_at") or ""),
        )

    def _prompt_values_issue(
        self,
        article: Issue,
        provider: Any,
        ref: RepoRef,
        repo: RepoConfig,
        ticket: Ticket,
    ) -> dict[str, Any]:
        try:
            comments = provider.list_issue_comments(ref, article.number)
            event = LabelEvent(
                ticket.authorization_event_id or "",
                repo.labels.reply if ticket.kind == "reply" else repo.labels.ready,
                ticket.authorized_by or "",
                ticket.authorized_at or "",
            )
            filtered = filter_authorized_comments(comments, label_event=event, provider=provider, repo=ref)
            comments_text = "\n".join(f"- {c.author}: {c.body}" for c in filtered[:50])
        except Exception:
            comments_text = ""
        protected = ", ".join([*DEFAULT_PROTECTED_PATHS, *repo.protected_paths])
        return {
            "repo_url": repo.url,
            "issue_number": str(article.number),
            "issue_title": article.title,
            "issue_body": article.body,
            "comments": comments_text,
            "protected_paths": protected,
            "max_changed_lines": str(repo.max_changed_lines),
            "language": repo.language,
            "memory": "",
        }

    def _execute_item(
        self,
        item: ScanItem,
        ticket: Ticket,
        *,
        reclaimed: bool = False,
        now: float | None = None,
    ) -> PublishResult:
        repo = self.config.repo_by_key(item.repo_key)
        provider = self._provider(repo)
        ref = self.refs[repo.key]
        publisher = self._publisher(repo, provider, ref)

        if ticket.kind == "retro":
            retro_summary = run_retro_once(
                self.config,
                self.providers,
                self.store,
                self._retro_workspaces(),
                self._retro_worker(),
                self._retro_publisher(),
                now=now,
                retry_ticket=ticket,
            )
            current = self.store.get(ticket.work_key) or ticket
            if current.status == "waiting_ci":
                return PublishResult(PublishOutcome.published, "retro published", branch=current.source_branch, number=current.cr_number, head_sha=current.published_head_sha or "")
            if current.status == "done":
                return PublishResult(PublishOutcome.done, "retro done")
            if current.status == "superseded":
                return PublishResult(PublishOutcome.superseded, "retro superseded")
            return PublishResult(PublishOutcome.needs_human, "retro requires human")

        if item.kind == "ready":
            result = publisher.finalize_ready(ticket)
            if str(getattr(result.outcome, "value", result.outcome)) == "done":
                for waiting in self.store.list_tickets(repo_key=repo.key, cr_number=ticket.cr_number, status="waiting_ci"):
                    if waiting.tracking_only or waiting.kind in {"issue", "janitor", "security", "retro", "ci-fix"}:
                        self.store.update(replace(waiting, status="done", notification_pending=False))
            return result

        if ticket.kind in {"issue", "security", "janitor"}:
            try:
                result_in_progress = publisher.mark_in_progress(ticket)
                if str(getattr(result_in_progress.outcome, "value", result_in_progress.outcome)) == "superseded":
                    return result_in_progress
            except Exception:
                pass

        workspaces = self._workspace_manager(repo, provider, ref)
        if ticket.kind in {"review", "dep-review"}:
            workspace = workspaces.prepare_empty_workspace(ticket.work_key) if hasattr(workspaces, "prepare_empty_workspace") else workspaces.prepare_workspace(ticket, repo, "", "main")
        else:
            base_branch = ticket.target_branch or "main"
            checkout_ref = ticket.head_sha if ticket.kind == "ci-fix" else ""
            workspace = workspaces.prepare_workspace(
                ticket, repo, ticket.source_branch, base_branch, checkout_ref=checkout_ref
            )

        proxy = None
        proxy_token = None
        secrets = _all_secrets(self.config, provider)
        worker_env: dict[str, str] = {"PATH": "/usr/local/bin:/usr/bin:/bin"}
        if self.config.agent.sandbox == "podman" or self.proxy is not None:
            try:
                proxy = self._ensure_proxy()
            except Exception:
                proxy = None
        if proxy is not None:
            proxy_token = proxy.issue_token(routes={"model"})
            try:
                write_pi_models_config(
                    Path(workspace) / "home",
                    api_protocol=self.config.agent.api_protocol,
                    model=self.config.agent.model,
                    model_proxy_url=self.config.agent.model_proxy_url,
                )
                if self.config.agent.sandbox == "podman":
                    # write_pi_models_config narrows home modes, which clears
                    # the ACL mask; regrant the mapped worker its rw entries.
                    grant_worker_workspace_access(
                        Path(workspace),
                        container_uid=self.config.agent.container_uid,
                        container_gid=self.config.agent.container_gid,
                        recursive=True,
                    )
            except Exception:
                pass
            worker_env = build_worker_env(
                dict(os.environ),
                container_sandbox_home=Path("/run/steward/home"),
                role="pi",
                model_proxy_url=self.config.agent.model_proxy_url,
                proxy_token=proxy_token,
                secret_values=secrets,
                secret_names=[p for p in os.environ if "SECRET" in p or "TOKEN" in p or "KEY" in p],
                agent_provider=self.config.agent.provider,
                agent_model=self.config.agent.model,
            )
        elif self.config.agent.sandbox == "process":
            worker_env = build_worker_env(
                dict(os.environ),
                container_sandbox_home=Path("/run/steward/home"),
                role="pi",
                model_proxy_url=self.config.agent.model_proxy_url,
                proxy_token=None,
                secret_values=secrets,
                agent_provider=self.config.agent.provider,
                agent_model=self.config.agent.model,
            )

        worker = self._worker()

        def run_worker(*args: Any, **kwargs: Any) -> Any:
            nonlocal proxy_token
            try:
                return worker.run(*args, **kwargs)
            finally:
                # Revoke the scoped model credential as soon as Pi exits,
                # before patch extraction or any Publisher/provider write.
                if proxy is not None and proxy_token:
                    try:
                        proxy.revoke_token(proxy_token)
                    finally:
                        proxy_token = None

        try:
            if ticket.kind == "dep-review":
                return self._execute_dep_review(ticket, repo, provider, ref, publisher, workspace, run_worker, worker_env)
            if ticket.kind == "review":
                cr_number = ticket.cr_number or item.number
                cr = provider.get_change_request(ref, cr_number)
                diff = provider.get_change_request_diff(ref, cr_number, max_bytes=2_000_000)
                diff_budget = max(0, repo.max_prompt_bytes - 8192)
                _, diff_truncated = trim_utf8_bytes(diff.text, diff_budget)
                if diff_truncated:
                    ticket = self.store.update(replace(ticket, payload={**ticket.payload, "diff_truncated": True})) or ticket
                values = {
                    "repo_url": repo.url,
                    "cr_number": str(cr_number),
                    "head_sha": cr.head_sha,
                    "diff": diff.text,
                    "memory": "",
                }
                prompt = render_with_memory(
                    load_template("pr_review.md"),
                    values,
                    TEMPLATE_REQUIRED["pr_review.md"],
                    store=self.store,
                    repo_key=repo.key,
                    query=f"review {repo.key}",
                    max_prompt_bytes=repo.max_prompt_bytes,
                )
                artifact_dir = Path(workspace) / "artifacts"
                result = run_worker(workspace, prompt, artifact_dir, read_only=True, env=worker_env)
                if result.budget_exceeded:
                    return PublishResult(PublishOutcome.needs_human, "worker budget exceeded")
                if result.timed_out or result.exit_code != 0:
                    return PublishResult(PublishOutcome.needs_human, "review worker failed")
                text_output = _worker_output_text(result.stdout_path)
                verdict, summary_text, comments = parse_review_output(text_output, diff_truncated=diff_truncated)
                body = summary_text or text_output[:4000]
                return publisher.finalize_review(
                    ticket, body=body, comments=comments, event=verdict, expected_head_sha=cr.head_sha, cr=cr
                )
            if ticket.kind == "reply":
                issue = self._issue_from_payload(ticket.payload)
                values = self._prompt_values_issue(issue, provider, ref, repo, ticket)
                prompt = render_with_memory(
                    load_template("issue_reply.md"),
                    values,
                    TEMPLATE_REQUIRED["issue_reply.md"],
                    store=self.store,
                    repo_key=repo.key,
                    query=issue.title,
                    max_prompt_bytes=repo.max_prompt_bytes,
                )
                artifact_dir = Path(workspace) / "artifacts"
                result = run_worker(workspace, prompt, artifact_dir, read_only=True, env=worker_env)
                if result.budget_exceeded:
                    return PublishResult(PublishOutcome.needs_human, "worker budget exceeded")
                if result.timed_out or result.exit_code != 0:
                    return PublishResult(PublishOutcome.needs_human, "reply worker failed")
                reply_text = _worker_output_text(result.stdout_path)
                return publisher.finalize_issue_reply(ticket, body=reply_text, issue=issue)
            if ticket.kind == "ci-fix":
                cr = provider.get_change_request(ref, ticket.cr_number or item.number)
                checks = provider.list_checks(
                    ref,
                    cr.head_sha,
                    change_request_number=cr.number,
                    required_checks=repo.required_checks,
                    approval_gated_checks=repo.approval_gated_checks,
                    non_blocking_checks=repo.non_blocking_checks,
                )
                failing = [check for check in checks.checks if check.bucket == "fail"]
                logs: list[str] = []
                for check in failing:
                    log = provider.get_check_log(ref, check, max_lines=repo.max_log_lines)
                    if log:
                        logs.append(f"[{check.name}]\n{log}")
                if not logs:
                    return PublishResult(PublishOutcome.needs_human, "no CI log available for failing checks")
                protected = ", ".join([*DEFAULT_PROTECTED_PATHS, *repo.protected_paths])
                values = {
                    "repo_url": repo.url,
                    "cr_number": str(cr.number),
                    "source_branch": cr.source_branch,
                    "head_sha": cr.head_sha,
                    "checks_summary": "; ".join(f"{c.name}:{c.bucket}" for c in checks.checks),
                    "ci_log": "\n\n".join(logs),
                    "protected_paths": protected,
                    "max_changed_lines": str(repo.max_changed_lines),
                    "memory": "",
                }
                prompt = render_with_memory(
                    load_template("ci_fix.md"),
                    values,
                    TEMPLATE_REQUIRED["ci_fix.md"],
                    store=self.store,
                    repo_key=repo.key,
                    query=cr.title,
                    max_prompt_bytes=repo.max_prompt_bytes,
                )
                artifact_dir = Path(workspace) / "artifacts"
                result = run_worker(workspace, prompt, artifact_dir, read_only=False, env=worker_env)
                if result.budget_exceeded:
                    return PublishResult(PublishOutcome.needs_human, "worker budget exceeded")
                if result.timed_out or result.exit_code != 0:
                    return PublishResult(PublishOutcome.needs_human, "ci-fix worker failed")
                base_sha = getattr(workspaces, "last_base_sha", None) or cr.head_sha
                patch = workspaces.extract_patch(
                    workspace,
                    base_sha,
                    container_name=worker_container_name(workspace),
                    ticket=ticket.work_key,
                    role="extract",
                )
                text_output = _worker_output_text(result.stdout_path)
                return publisher.finalize_ci_fix(ticket, patch=patch, body=text_output[:4000])
            # issue / security / janitor
            issue = self._issue_from_payload(ticket.payload)
            values = self._prompt_values_issue(issue, provider, ref, repo, ticket)
            template_name = "security_fix.md" if ticket.kind == "security" else (
                "janitor.md" if ticket.kind == "janitor" else "issue_fix.md"
            )
            if ticket.kind == "security":
                finding = ticket.payload.get("finding") or ticket.payload
                values = {
                    "repo_url": repo.url,
                    "advisory_id": str(finding.get("advisory") or finding.get("advisory_id") or ""),
                    "package": str(finding.get("package") or ""),
                    "ecosystem": str(finding.get("ecosystem") or ""),
                    "summary": str(finding.get("summary") or finding.get("description") or ""),
                    "protected_paths": ", ".join([*DEFAULT_PROTECTED_PATHS, *repo.protected_paths]),
                    "memory": "",
                }
            prompt = render_with_memory(
                load_template(template_name),
                values,
                TEMPLATE_REQUIRED[template_name],
                store=self.store,
                repo_key=repo.key,
                query=issue.title or repo.key,
                max_prompt_bytes=repo.max_prompt_bytes,
            )
            artifact_dir = Path(workspace) / "artifacts"
            result = run_worker(workspace, prompt, artifact_dir, read_only=False, env=worker_env)
            if result.budget_exceeded:
                return PublishResult(PublishOutcome.needs_human, "worker budget exceeded")
            if result.timed_out or result.exit_code != 0:
                return PublishResult(PublishOutcome.needs_human, "worker failed")
            base_sha = getattr(workspaces, "last_base_sha", None) or "HEAD"
            patch = workspaces.extract_patch(
                workspace,
                base_sha,
                container_name=worker_container_name(workspace),
                ticket=ticket.work_key,
                role="extract",
            )
            text_output = _worker_output_text(result.stdout_path)
            return publisher.finalize_primary(
                ticket,
                patch=patch,
                issue=issue,
                title=issue.title,
                body=text_output[:4000] or f"Implements issue #{issue.number}",
                commit_message=f"fix: address issue #{issue.number}",
                source_branch=ticket.source_branch,
                base_branch=ticket.target_branch or "main",
            )
        except PromptTooLarge as exc:
            return PublishResult(PublishOutcome.needs_human, f"prompt too large: {exc}")
        finally:
            if proxy is not None and proxy_token:
                try:
                    proxy.revoke_token(proxy_token)
                except Exception:
                    pass
            try:
                if hasattr(workspaces, "cleanup_workspace"):
                    workspaces.cleanup_workspace(workspace)
            except Exception:
                pass

    def _execute_dep_review(
        self,
        ticket: Ticket,
        repo: RepoConfig,
        provider: Any,
        ref: RepoRef,
        publisher: Any,
        workspace: Any,
        run_worker: Any,
        worker_env: dict[str, str],
    ) -> PublishResult:
        """Run one dependency-update compatibility review (spec §6).

        Classification is recomputed here from the changed files plus base/head
        ``package.json`` text, the manifests are read at the ticket head, and the
        deterministic checks run before the worker sees anything. A failed check
        forces ``incompatible``; a lockfile-only change short-circuits without a
        model call.
        """
        dep = repo.dependency_review
        if dep is None:
            return PublishResult(PublishOutcome.needs_human, "dependency review is not enabled for this repository")
        cr_number = ticket.cr_number
        if cr_number is None:
            return PublishResult(PublishOutcome.needs_human, "dep-review ticket missing change request")
        cr = provider.get_change_request(ref, cr_number)
        diff = provider.get_change_request_diff(ref, cr_number, max_bytes=2_000_000)
        diff_budget = max(0, repo.max_prompt_bytes - 8192)
        diff_text, diff_truncated = trim_utf8_bytes(diff.text, diff_budget)
        changed_paths = [changed.path for changed in provider.get_change_request_files(ref, cr_number)]
        confined = _dep_package_json_confined(provider, ref, cr, changed_paths, dep.max_manifest_bytes)
        classification = classify_change_request(
            changed_paths,
            manifest_paths_diff=confined,
            max_manifest_paths=dep.max_manifest_paths,
        )
        if classification.classification == Classification.NOT_DEPENDENCY:
            return PublishResult(PublishOutcome.superseded, "change request is not a dependency update")
        manifests, read_errors = _dep_fetch_manifests(
            provider, ref, classification.manifest_paths, cr.head_sha, dep.max_manifest_bytes
        )
        checks = check_alignment(manifests, dep.groups) + check_constraints(manifests, dep.groups)
        forced_incompatible = any(check.status == "fail" for check in checks)
        forced_unverifiable = any(check.status == "unverifiable" for check in checks)
        facts_unverifiable = bool(read_errors) or diff_truncated or classification.classification == Classification.UNREVIEWABLE
        ticket = self.store.update(
            replace(
                ticket,
                payload={
                    **(ticket.payload or {}),
                    "classification": classification.classification.value,
                    "manifest_paths": list(classification.manifest_paths),
                    "check_results": [_dep_check_dict(check) for check in checks],
                    "read_errors": read_errors,
                    "diff_truncated": diff_truncated,
                },
            )
        ) or ticket
        if classification.classification == Classification.UNREVIEWABLE:
            return publisher.finalize_dep_review(
                ticket, verdict="unverifiable", body=f"unverifiable: {classification.reason}", cr=cr
            )
        if not classification.manifest_paths:
            return publisher.finalize_dep_review(
                ticket,
                verdict="unverifiable",
                body=(
                    "unverifiable: no manifest changed; a lockfile-only update carries no version "
                    "evidence to review."
                ),
                cr=cr,
            )
        values = {
            "repo_url": repo.url,
            "cr_number": str(cr_number),
            "head_sha": cr.head_sha,
            "classification": classification.classification.value,
            "manifest_paths": "\n".join(f"- {path}" for path in classification.manifest_paths),
            "check_results": _dep_render_checks(checks, read_errors),
            "constraints": _dep_render_constraints(dep),
            "diff": diff_text,
            "memory": "",
        }
        prompt = render_with_memory(
            load_template("dep_review.md"),
            values,
            TEMPLATE_REQUIRED["dep_review.md"],
            store=self.store,
            repo_key=repo.key,
            query=f"dep-review {repo.key}",
            max_prompt_bytes=repo.max_prompt_bytes,
        )
        artifact_dir = Path(workspace) / "artifacts"
        result = run_worker(workspace, prompt, artifact_dir, read_only=True, env=worker_env)
        if result.budget_exceeded:
            return PublishResult(PublishOutcome.needs_human, "worker budget exceeded")
        if result.timed_out or result.exit_code != 0:
            return PublishResult(PublishOutcome.needs_human, "dep-review worker failed")
        text_output = _worker_output_text(result.stdout_path)
        verdict, summary, findings = parse_dep_review_output(
            text_output,
            forced_incompatible=forced_incompatible,
            forced_unverifiable=forced_unverifiable,
            unverifiable=facts_unverifiable,
        )
        body = summary or text_output[:4000]
        if findings:
            lines = [body, "", "Findings:"]
            for finding in findings:
                lines.append(f"- {finding.path}:{finding.line} [{finding.severity}] {finding.body}")
            body = "\n".join(lines)
        return publisher.finalize_dep_review(ticket, verdict=verdict, body=body, cr=cr)

    def _discover_security_and_janitor(self, summary: RunSummary, *, kinds: set[str] | None = None) -> None:
        if kinds is not None and not ({"security", "janitor"} & kinds):
            return
        runner = getattr(self, "discovery_runner", None)
        if runner is None:
            return
        now_ts = time.time()
        for repo in self.config.repos:
            if repo.is_status_repo or repo.mode != "draft-pr":
                continue
            if kinds is None or "security" in kinds:
                state = self.store.get_discovery_state(repo.key, "security") or {}
                pending = list(state.get("pending_findings_json") or [])
                last_at = state.get("last_discovery_at")
                last_ts = None
                if last_at:
                    try:
                        last_ts = datetime.fromisoformat(last_at.replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        last_ts = None
                due = last_ts is None or now_ts - last_ts >= repo.security.interval_hours * 3600
                if not pending and due:
                    try:
                        workspace = self._workspace_manager(repo, self._provider(repo), self.refs[repo.key]).prepare_empty_workspace(
                            f"discover-security-{repo.key}"
                        )
                    except Exception:
                        workspace = Path(self.config.server.state_dir) / "discovery-workspace"
                        workspace.mkdir(parents=True, exist_ok=True)
                    outcome = collect_security_findings(
                        repo,
                        workspace,
                        runner=runner,
                        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                    )
                    now_iso = utcnow()
                    if outcome.status == "unavailable":
                        self.store.update_discovery_state(
                            repo.key,
                            "security",
                            last_discovery_at=now_iso,
                            last_outcome="unavailable",
                            pending_findings_json=[],
                        )
                        summary.errors.append(f"{repo.key} security discovery unavailable: {outcome.error}")
                        pending = []
                    else:
                        pending = list(outcome.findings)
                        self.store.update_discovery_state(
                            repo.key,
                            "security",
                            last_discovery_at=now_iso,
                            last_outcome=outcome.status,
                            pending_findings_json=pending,
                        )
                remaining: list[dict[str, Any]] = []
                for finding in pending:
                    if not isinstance(finding, dict):
                        continue
                    if is_triage_only_finding(finding):
                        target = security_target(finding)
                        work_key = make_work_key("security", repo.key, target=target)
                        if not self.store.has_work_key(work_key):
                            self.store.claim(
                                Ticket(
                                    work_key=work_key,
                                    provider=repo.provider,
                                    repo_key=repo.key,
                                    kind="security",
                                    number=None,
                                    status="needs_human",
                                    payload={"triage_only": True, "finding": finding, "target": target},
                                )
                            )
                        continue
                    remaining.append(finding)
                if remaining != pending:
                    self.store.update_discovery_state(
                        repo.key, "security", pending_findings_json=remaining
                    )

    def run_once(
        self,
        *,
        kinds: set[str] | None = None,
        now: float | None = None,
    ) -> RunSummary:
        lock = acquire_lock(self.config.server.state_dir)
        self._lock = lock
        summary = RunSummary()
        try:
            self._reap_orphans()
            self.store.recover_expired(now)
            summary.errors.extend(self._reconcile_interrupted(kinds))
            summary.errors.extend(self._retry_pending_notifications(kinds))
            summary.errors.extend(self._resume_recovery_finalize(kinds))
            reconcile_result = reconcile_waiting_ci(
                self.config,
                self.providers,
                self.store,
                self.refs,
                publisher=self._publisher_for_ticket_factory(),
                kinds=kinds,
                now=now,
            )
            summary.errors.extend(reconcile_result.errors)
            retry_result = run_due_retry_wait(
                self.config,
                self.providers,
                self.store,
                self.refs,
                publisher=self._publisher_for_ticket_factory(),
                kinds=kinds,
                now=now,
            )
            summary.errors.extend(retry_result.errors)
            retry_items = [item for item in retry_result.items if item.claimed]
            summary.claimed += len(retry_items)

            retro_enabled = self.config.retro.enabled and (kinds is None or "retro" in kinds)
            if retro_enabled:
                retro_summary = run_retro_once(
                    self.config,
                    self.providers,
                    self.store,
                    self._retro_workspaces(),
                    self._retro_worker(),
                    self._retro_publisher(),
                    now=now,
                )
                summary.scanned += retro_summary.scanned
                summary.claimed += retro_summary.claimed
                summary.completed += retro_summary.completed
                summary.needs_human += retro_summary.needs_human
                summary.errors.extend(retro_summary.errors)

            summary.errors.extend(self._finalize_exhausted(kinds))
            scan_kinds = None if kinds is None else {k for k in kinds if k != "retro"}
            items_to_run: list[tuple[ScanItem, Ticket, bool]] = []
            for item in retry_items:
                    repo = self.config.repo_by_key(item.repo_key)
                    existing = self.store.get(item.work_key)
                    if existing is None:
                        existing = self._ticket_from_item(item, repo)
                    if existing.status == "running":
                        lease_seconds = max(60, self.config.agent.timeout_seconds) + 300
                        existing = self.store.update(
                            replace(
                                existing,
                                owner=existing.owner or f"steward-{os.getpid()}",
                                lease_expires_at=_iso_time(time.time() + lease_seconds),
                            )
                        ) or existing
                    items_to_run.append((item, existing, True))
            scan_result = ScanResult()
            if kinds is None or scan_kinds:
                scan_result = self.scan(kinds=scan_kinds)
                summary.scanned += len(scan_result.items)
                summary.errors.extend(scan_result.errors)
                for item in scan_result.items:
                    repo = self.config.repo_by_key(item.repo_key)
                    if repo.mode == "observe":
                        summary.observe += 1
                        continue
                    candidate = self._ticket_from_item(item, repo)
                    claim = self.store.claim(candidate)
                    if claim.outcome != "claimed" or claim.ticket is None:
                        continue
                    summary.claimed += 1
                    lease_seconds = max(60, self.config.agent.timeout_seconds) + 300
                    running_ticket = self.store.update(
                        replace(
                            claim.ticket,
                            status="running",
                            owner=f"steward-{os.getpid()}",
                            lease_expires_at=_iso_time(time.time() + lease_seconds),
                        )
                    ) or claim.ticket
                    items_to_run.append((item, running_ticket, False))
            for item, ticket, reclaimed in items_to_run:
                repo = self.config.repo_by_key(item.repo_key)
                if repo.mode != "draft-pr":
                    continue
                run_id = self.store.add_run(ticket.work_key, kind=ticket.kind)
                try:
                    result = self._execute_item(item, ticket, reclaimed=reclaimed, now=now)
                except Exception as exc:
                    result = PublishResult(PublishOutcome.needs_human, f"{type(exc).__name__}: {exc}")
                    summary.errors.append(f"{ticket.work_key}: {exc}")
                outcome = str(getattr(result.outcome, "value", result.outcome))
                status = transition(ticket.kind, outcome)
                latest = self.store.get(ticket.work_key) or ticket
                if outcome == "retry_wait":
                    retry_count = latest.retry_count + 1
                    if retry_count >= latest.max_retries:
                        status = TicketStatus.needs_human
                        latest = replace(latest, retry_count=retry_count)
                    else:
                        delay = min(3600, 60 * (2 ** max(0, retry_count - 1)))
                        latest = replace(
                            latest,
                            retry_count=retry_count,
                            next_retry_at=_iso_time(time.time() + delay),
                        )
                if status is not None:
                    # dep-review never schedules label notifications (spec §6.3).
                    notification_pending = (
                        latest.notification_pending or outcome == "needs_human"
                    ) and ticket.kind != "dep-review"
                    self.store.update(replace(latest, status=status.value, notification_pending=notification_pending))
                self.store.finish_run(
                    run_id,
                    outcome=outcome,
                    exit_code=0 if outcome in {"published", "done"} else 1,
                    detail=getattr(result, "reason", ""),
                )
                if outcome in {"published", "done"}:
                    summary.completed += 1
                elif outcome == "needs_human":
                    summary.needs_human += 1
                elif outcome == "superseded":
                    self.store.update(
                        replace(self.store.get(ticket.work_key) or latest, status="superseded")
                    )
            self._discover_security_and_janitor(summary, kinds=kinds)
            if kinds is None and getattr(self.config, "status_reports", None):
                self._run_status_reports(scan_result, summary, now=now)
            return summary
        finally:
            if self._lock is not None:
                self._lock.release()
                self._lock = None

    _STATUS_KINDS = frozenset({"status-report", "status-track"})

    @staticmethod
    def _status_due(value: str | None, now: float) -> bool:
        if not value:
            return True
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() <= now
        except ValueError:
            return True

    def _finish_status_ticket(self, ticket: Ticket, result: PublishResult, summary: RunSummary) -> None:
        outcome = str(getattr(result.outcome, "value", result.outcome))
        current = self.store.get(ticket.work_key) or ticket
        if outcome == "done":
            summary.completed += 1
            if current.status != "done":
                self.store.update_cas(replace(current, status="done"), current.status)
            return
        if outcome == "needs_human":
            summary.needs_human += 1
            self.store.update_cas(
                replace(current, status="needs_human", notification_pending=False), current.status
            )
            summary.errors.append(f"{ticket.work_key}: {getattr(result, 'reason', '')}")
            return
        if outcome in {"interrupted", "retry_wait"}:
            retry_at = current.next_retry_at
            if outcome == "interrupted" or not retry_at:
                retry_after = getattr(result, "retry_after_seconds", None) or 30
                retry_at = _iso_time(time.time() + max(5, int(retry_after)))
            self.store.update_cas(
                replace(current, status="retry_wait", next_retry_at=retry_at), current.status
            )
            return
        if outcome == "superseded":
            self.store.update_cas(replace(current, status="superseded"), current.status)
            return
        self.store.update_cas(replace(current, status="needs_human"), current.status)
        summary.needs_human += 1

    def _recover_status_tickets(
        self, alias: str, status_repo_key: str, publisher: Any, entry: Any = None
    ) -> None:
        """Resume interrupted/retry-due status tickets for one alias (spec §6.1)."""
        now = time.time()
        for ticket in self.store.list_tickets(repo_key=status_repo_key):
            if ticket.kind not in self._STATUS_KINDS:
                continue
            if (ticket.payload or {}).get("alias") != alias:
                continue
            if ticket.status == "interrupted" or (
                ticket.status == "retry_wait" and self._status_due(ticket.next_retry_at, now)
            ):
                payload = dict(ticket.payload or {})
                payload["recovery"] = True
                resumed = replace(ticket, status="running", payload=payload)
                self.store.update_cas(resumed, ticket.status)
                if ticket.kind == "status-report":
                    result = publisher.finalize_status_report(resumed)
                else:
                    result = publisher.finalize_status_track(resumed)
                outcome = str(getattr(result.outcome, "value", result.outcome))
                if outcome != "done":
                    self.store.update_cas(replace(resumed, status=ticket.status), "running")
                elif ticket.kind == "status-track" and entry is not None:
                    self._dispatch_track_webhook(entry, publisher, resumed, result)

    def _record_scan_state(
        self, alias: str, scan_result: ScanResult | None, stamp: float
    ) -> None:
        now_iso = _iso_time(stamp)
        for repo in self.config.repos:
            if repo.status_report != alias or repo.is_status_repo:
                continue
            errors = None
            if scan_result is not None and repo.key in scan_result.errors_by_repo:
                errors = scan_result.errors_by_repo.get(repo.key) or None
            prior = self.store.get_repo_scan_state(repo.key) or {}
            self.store.set_repo_scan_state(
                repo.key,
                last_scan_at=now_iso,
                last_ok_at=(prior.get("last_ok_at") or now_iso) if not errors else prior.get("last_ok_at"),
                last_error="; ".join(errors) if errors else None,
            )

    def _dispatch_status_webhook(
        self,
        entry: Any,
        publisher: Any,
        event_type: str,
        event_key: str,
        payload: dict[str, Any],
    ) -> None:
        webhook = getattr(entry, "webhook", None)
        if webhook is None or event_type not in webhook.events:
            return
        alias = entry.alias
        try:
            if not self.store.claim_status_webhook_event(
                alias=alias, event_key=event_key, event_type=event_type
            ):
                return
            publisher.send_status_webhook(
                alias=alias, event_key=event_key, event_type=event_type, payload=payload
            )
        except Exception:
            try:
                self.store.finish_status_webhook_event(
                    alias, event_key, delivered=False, http_status=None, error="dispatch error"
                )
            except Exception:
                pass

    def _dispatch_track_webhook(
        self,
        entry: Any,
        publisher: Any,
        ticket: Ticket,
        result: Any,
        *,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        outcome = str(getattr(result.outcome, "value", result.outcome))
        if outcome != "done":
            return
        payload_data = dict(ticket.payload or {})
        operation = str(payload_data.get("operation") or "")
        if operation not in {"open", "close"}:
            return
        alias = entry.alias
        token = str(payload_data.get("token") or "")
        seq = int(payload_data.get("seq") or 0)
        event_type = "track_open" if operation == "open" else "track_close"
        event_key = f"track:{token}:{operation}:s{seq}"
        work_key = str(payload_data.get("ticket_work_key") or "")
        row = self.store.get_status_track_state(work_key, alias) or {}
        issue_number = row.get("issue_number")
        if issue_number is None and operation == "open":
            issue_number = getattr(result, "number", None)
        close_reason = ""
        if operation == "close":
            close_reason = str(row.get("close_reason") or payload_data.get("close_reason") or "resolved")
        state_row = self.store.get_status_report_state(alias) or {}
        overview_number = state_row.get("overview_issue_number")
        entry_provider_type = self.config.provider_by_name(entry.provider).type
        payload = build_status_webhook_payload(
            event_type,
            event_key,
            alias=alias,
            status_repo_key=self.refs.get(repo_key_for(entry.provider, entry.repo), None).repo_key
            if False
            else repo_key_for(entry.provider, entry.repo),
            provider_type=entry_provider_type,
            status_repo_url=entry.repo,
            overview_issue_number=int(overview_number) if overview_number is not None else None,
            data=data,
            ticket={
                "repo_key": payload_data.get("repo_key") or "",
                "kind": payload_data.get("kind") or "",
                "work_key": work_key,
                "issue_number": issue_number,
                "state": "open" if operation == "open" else "closed",
                "close_reason": close_reason,
            },
        )
        self._dispatch_status_webhook(entry, publisher, event_type, event_key, payload)

    def _tracking_content(self, alias: str, item: dict[str, Any]) -> tuple[str, str]:
        secrets = [
            secret
            for provider in self.config.providers
            for secret in (provider.token, provider.private_key)
            if secret
        ]
        if self.config.egress_proxy.model_upstream_token:
            secrets.append(self.config.egress_proxy.model_upstream_token)
        entry = self.config.status_report(alias)
        provider_type = self.config.provider_by_name(entry.provider).type if entry else "github"
        reason_raw = str(item.get("reason") or "").strip() or "not recorded"
        reason = sanitize_untrusted(
            reason_raw,
            secrets=secrets,
            provider_type=provider_type,
            max_chars=600,
        )
        repo_key = str(item.get("repo_key") or "")
        kind = str(item.get("kind") or "")
        number = item.get("number")
        work_key = str(item.get("work_key") or "")
        label = f"#{number}" if number else work_key
        title = f"[needs human] {repo_key} {kind} {label}: {reason}"[:200]
        link = str(item.get("link") or "")
        body = reason + "\n"
        if link:
            body += f"\n{link}\n"
        return title, body

    def _ticket_repo_references_alias(self, repo_key: str, alias: str) -> bool:
        try:
            repo = self.config.repo_by_key(repo_key)
        except Exception:
            return False
        return bool(repo.status_report == alias)

    def _run_status_tracks(
        self,
        entry: Any,
        status_repo_key: str,
        provider: Any,
        publisher: Any,
        data: dict[str, Any],
        summary: RunSummary,
        stamp: float,
    ) -> None:
        alias = entry.alias
        needy = {str(item["work_key"]): item for item in data.get("needs_human", [])}
        rows = {str(r["ticket_work_key"]): r for r in self.store.list_status_track_state(alias)}
        for work_key in sorted(needy):
            if needy[work_key].get("tracking_only"):
                # Derivative ci-wait state: listed in the overview, never tracked.
                continue
            row = rows.get(work_key)
            if row is not None and row.get("state") in {"open", "closed_by_human"}:
                continue
            token = hashlib.sha256(work_key.encode("utf-8")).hexdigest()[:16]
            title, body = self._tracking_content(alias, needy[work_key])
            claimed = self.store.claim_status_track(
                ticket_work_key=work_key,
                alias=alias,
                status_repo_key=status_repo_key,
                provider=entry.provider,
                token=token,
                operation="open",
                title=title,
                body=body,
                repo_key=str(needy[work_key].get("repo_key") or ""),
                kind=str(needy[work_key].get("kind") or ""),
            )
            if claimed is not None:
                result = publisher.finalize_status_track(claimed)
                self._finish_status_ticket(claimed, result, summary)
                self._dispatch_track_webhook(entry, publisher, claimed, result, data=data)
        rows = {str(r["ticket_work_key"]): r for r in self.store.list_status_track_state(alias)}
        for work_key in sorted(rows):
            row = rows[work_key]
            if row.get("state") != "open" or work_key in needy:
                continue
            underlying = self.store.get(work_key)
            if (
                underlying is not None
                and underlying.kind not in self._STATUS_KINDS
                and needs_human_now(self.store, underlying)
                and self._ticket_repo_references_alias(underlying.repo_key, alias)
            ):
                continue
            token = str(row.get("token") or hashlib.sha256(work_key.encode("utf-8")).hexdigest()[:16])
            reason = "reference removed" if underlying is None or not self._ticket_repo_references_alias(
                underlying.repo_key, alias
            ) else "resolved"
            claimed = self.store.claim_status_track(
                ticket_work_key=work_key,
                alias=alias,
                status_repo_key=status_repo_key,
                provider=entry.provider,
                token=token,
                operation="close",
                close_reason=reason,
                repo_key=str((underlying.repo_key if underlying is not None else "")),
                kind=str((underlying.kind if underlying is not None else "")),
            )
            if claimed is not None:
                result = publisher.finalize_status_track(claimed)
                self._finish_status_ticket(claimed, result, summary)
                self._dispatch_track_webhook(entry, publisher, claimed, result, data=data)
        # Human-close detection, throttled to min_interval_seconds.
        state = self.store.get_status_report_state(alias) or {}
        last_check = state.get("last_human_close_check_at")
        due = True
        if last_check:
            try:
                due = (
                    stamp - datetime.fromisoformat(str(last_check).replace("Z", "+00:00")).timestamp()
                    >= entry.min_interval_seconds
                )
            except ValueError:
                due = True
        if not due:
            return
        try:
            bot_login = str(provider.check_auth().login or "")
        except Exception:
            bot_login = ""
        rows = {str(r["ticket_work_key"]): r for r in self.store.list_status_track_state(alias)}
        for work_key in sorted(rows):
            row = rows[work_key]
            if row.get("state") != "open" or row.get("issue_number") is None:
                continue
            underlying = self.store.get(work_key)
            if underlying is None or not needs_human_now(self.store, underlying):
                continue
            try:
                issue = provider.get_issue(self.refs[status_repo_key], int(row["issue_number"]))
            except Exception as exc:
                message = str(exc).lower()
                if getattr(exc, "status_code", None) == 404 or "404" in message or "not found" in message:
                    self.store.mark_track_closed(work_key, alias, state="closed", reason="deleted")
                continue
            token = str(row.get("token") or "")
            marker_ok = f"steward:status-track ticket={token} alias={alias}" in (issue.body or "")
            owned = (
                bool(bot_login)
                and str(issue.author).casefold() == bot_login.casefold()
                and not issue.is_pull_request
                and marker_ok
            )
            if not owned:
                continue
            if str(getattr(issue, "state", "open") or "open").lower() in {"open", "opened"}:
                continue
            self.store.mark_track_closed(
                work_key, alias, state="closed_by_human", reason="closed by human on status repository"
            )
        self.store.set_human_close_check_at(alias, _iso_time(stamp))

    def _run_status_reports(
        self,
        scan_result: ScanResult | None,
        summary: RunSummary,
        *,
        now: float | None = None,
    ) -> None:
        """Status pass: one alias at a time, inside the run's single-writer lock."""
        config = self.config
        entries = getattr(config, "status_reports", None) or []
        if not entries:
            return
        stamp = time.time() if now is None else now
        for entry in entries:
            alias = entry.alias
            try:
                status_repo_key = repo_key_for(entry.provider, entry.repo)
                status_repo = config.repo_by_key(status_repo_key)
            except Exception as exc:
                summary.errors.append(f"status report {alias}: {type(exc).__name__}: {exc}")
                continue
            if status_repo.mode != "draft-pr" or not status_repo.is_status_repo:
                continue
            try:
                provider = self._provider(status_repo)
                publisher = self._publisher(status_repo, provider, self.refs[status_repo_key])
                self.store.retarget_status_alias(alias, status_repo_key)
                self._recover_status_tickets(alias, status_repo_key, publisher, entry)
                self._record_scan_state(alias, scan_result, stamp)
                fingerprint, body, data = build_alias_report(config, self.store, alias, now=stamp)
                state = self.store.get_status_report_state(alias) or {}
                if state.get("last_written_fingerprint") != fingerprint:
                    last = state.get("last_written_at")
                    interval_ok = True
                    if last:
                        try:
                            interval_ok = (
                                stamp - datetime.fromisoformat(str(last).replace("Z", "+00:00")).timestamp()
                                >= entry.min_interval_seconds
                            )
                        except ValueError:
                            interval_ok = True
                    if interval_ok:
                        ticket = self.store.claim_status_report(
                            alias=alias,
                            status_repo_key=status_repo_key,
                            provider=entry.provider,
                            fingerprint=fingerprint,
                            snapshot=body,
                            now=stamp,
                        )
                        if ticket is not None:
                            result = publisher.finalize_status_report(ticket)
                            self._finish_status_ticket(ticket, result, summary)
                state = self.store.get_status_report_state(alias) or {}
                overview_number = state.get("overview_issue_number")
                if state.get("last_written_fingerprint") == fingerprint and overview_number is not None:
                    provider_type = config.provider_by_name(entry.provider).type
                    overview_event_key = f"overview:{fingerprint[:16]}"
                    overview_payload = build_status_webhook_payload(
                        "overview",
                        overview_event_key,
                        alias=alias,
                        status_repo_key=status_repo_key,
                        provider_type=provider_type,
                        status_repo_url=entry.repo,
                        overview_issue_number=int(overview_number),
                        data=data,
                    )
                    self._dispatch_status_webhook(
                        entry, publisher, "overview", overview_event_key, overview_payload
                    )
                self._run_status_tracks(
                    entry, status_repo_key, provider, publisher, data, summary, stamp
                )
            except Exception as exc:
                summary.errors.append(f"status report {alias}: {type(exc).__name__}: {exc}")

    def _publisher_for_ticket_factory(self) -> Any:
        class _PublisherProxy:
            def __init__(proxy_self) -> None:
                proxy_self.outer = self

            def mark_needs_human(proxy_self, ticket: Ticket, *, reason: str = "") -> Any:
                repo = proxy_self.outer.config.repo_by_key(ticket.repo_key)
                provider = proxy_self.outer._provider(repo)
                ref = proxy_self.outer.refs[repo.key]
                return proxy_self.outer._publisher(repo, provider, ref).mark_needs_human(ticket, reason=reason)

            def cleanup_terminal(proxy_self, ticket: Ticket, *, reason: str = "") -> Any:
                repo = proxy_self.outer.config.repo_by_key(ticket.repo_key)
                provider = proxy_self.outer._provider(repo)
                ref = proxy_self.outer.refs[repo.key]
                return proxy_self.outer._publisher(repo, provider, ref).cleanup_terminal(ticket, reason=reason)

        return _PublisherProxy()

    def _retro_workspaces(self) -> Any:
        repo = self.config.repo_by_key(self.config.retro.target_repo)
        provider = self._provider(repo)
        ref = self.refs[repo.key]
        return self._workspace_manager(repo, provider, ref)

    def _retro_worker(self) -> Any:
        worker = self._worker()
        if self.config.agent.sandbox != "podman" and self.proxy is None:
            return worker
        proxy = self._ensure_proxy()
        if proxy is None:
            return worker

        class RetroWorker:
            def run(self, workspace: Path, prompt: str, artifact_dir: Path, **kwargs: Any) -> Any:
                token = proxy.issue_token(routes={"model"})
                try:
                    write_pi_models_config(
                        Path(workspace) / "home",
                        api_protocol=self_agent.api_protocol,
                        model=self_agent.model,
                        model_proxy_url=self_agent.model_proxy_url,
                    )
                    if self_config.agent.sandbox == "podman":
                        grant_worker_workspace_access(
                            Path(workspace),
                            container_uid=self_config.agent.container_uid,
                            container_gid=self_config.agent.container_gid,
                            recursive=True,
                        )
                    env = build_worker_env(
                        dict(os.environ),
                        container_sandbox_home=Path("/run/steward/home"),
                        role="pi",
                        model_proxy_url=self_agent.model_proxy_url,
                        proxy_token=token,
                        secret_values=_all_secrets(self_config),
                        agent_provider=self_agent.provider,
                        agent_model=self_agent.model,
                    )
                    kwargs["env"] = env
                    return worker.run(workspace, prompt, artifact_dir, **kwargs)
                finally:
                    # Retro has the same worker-exit revocation boundary as
                    # issue/ci-fix/review/reply workers.
                    proxy.revoke_token(token)

        self_agent = self.config.agent
        self_config = self.config
        return RetroWorker()

    def _retro_publisher(self) -> Any:
        repo = self.config.repo_by_key(self.config.retro.target_repo)
        provider = self._provider(repo)
        ref = self.refs[repo.key]
        return self._publisher(repo, provider, ref)

    def run_forever(self) -> None:
        while True:
            try:
                self.run_once()
            except Exception:
                pass
            time.sleep(max(1, self.config.server.poll_interval_seconds))


def _iso_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


_DEP_JSON_BLOCKS = frozenset(
    {"dependencies", "devDependencies", "optionalDependencies", "peerDependencies", "engines", "overrides"}
)


def _dep_package_json_confined(
    provider: Any,
    ref: RepoRef,
    cr: Any,
    changed_paths: list[str],
    max_bytes: int,
) -> dict[str, bool]:
    """Decide per changed package.json whether only dependency blocks changed.

    Compares top-level keys between the file at the target-branch head (base)
    and at the change-request head. Any unparseable or missing side counts as
    not confined, which only widens the review (mixed), never narrows it.
    """
    result: dict[str, bool] = {}
    json_paths = [
        path for path in changed_paths if path.replace("\\", "/").rsplit("/", 1)[-1] == "package.json"
    ]
    if not json_paths:
        return result
    try:
        base_sha = provider.get_branch_head(ref, cr.target_branch)
    except ProviderError:
        base_sha = None
    for path in json_paths:
        result[path] = False
        if not base_sha:
            continue
        try:
            head_bytes = provider.get_file_at_ref(ref, path, cr.head_sha, max_bytes=max_bytes)
            base_bytes = provider.get_file_at_ref(ref, path, base_sha, max_bytes=max_bytes)
        except (ProviderError, ProviderUnsupported):
            continue
        if head_bytes is None or base_bytes is None:
            continue
        try:
            head = json.loads(head_bytes.decode("utf-8"))
            base = json.loads(base_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(head, dict) or not isinstance(base, dict):
            continue
        differing = {key for key in set(head) | set(base) if head.get(key) != base.get(key)}
        result[path] = differing <= _DEP_JSON_BLOCKS
    return result


def _dep_fetch_manifests(
    provider: Any,
    ref: RepoRef,
    paths: tuple[str, ...],
    head_sha: str,
    max_bytes: int,
) -> tuple[dict[str, str], list[str]]:
    manifests: dict[str, str] = {}
    errors: list[str] = []
    for path in paths:
        try:
            data = provider.get_file_at_ref(ref, path, head_sha, max_bytes=max_bytes)
        except (ProviderError, ProviderUnsupported) as exc:
            # Exception class only: provider messages may echo request URLs.
            errors.append(f"{path}: {type(exc).__name__}")
            continue
        if data is None:
            errors.append(f"{path}: missing at {head_sha}")
            continue
        manifests[path] = data.decode("utf-8", errors="replace")
    return manifests, errors


def _dep_check_dict(check: Any) -> dict[str, Any]:
    return {
        "group": check.group,
        "check": check.check,
        "status": check.status,
        "detail": check.detail,
        "versions": {package: list(versions) for package, versions in check.versions.items()},
    }


def _dep_render_checks(checks: list[Any], read_errors: list[str]) -> str:
    lines: list[str] = [f"- [unverifiable] manifest read: {error}" for error in read_errors]
    for check in checks:
        versions = ", ".join(
            f"{package}={'|'.join(versions) if versions else 'absent'}" for package, versions in sorted(check.versions.items())
        )
        suffix = f" ({versions})" if versions else ""
        lines.append(f"- [{check.status}] {check.group}/{check.check}: {check.detail}{suffix}")
    return "\n".join(lines) if lines else "- no deterministic checks configured"


def _dep_render_constraints(dep: Any) -> str:
    if not dep.groups:
        return "none"
    lines: list[str] = []
    for group in dep.groups:
        engines = ", ".join(f"{key} -> {package}" for key, package in group.engines) or "none"
        lines.append(f"- {group.name}: aligned set {', '.join(group.packages)}; engines: {engines}")
    return "\n".join(lines)


__all__ = [
    "RunSummary",
    "StewardDaemon",
    "WriterLock",
    "WriterLockError",
    "acquire_lock",
]
