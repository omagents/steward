from __future__ import annotations

import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from steward.gitops import (
    DAEMON_GIT_CONFIG_ARGS,
    GitOperationError,
    daemon_git_env,
    prepare_git_network_env,
    run_git_checked,
)
from steward.models import ChangeRequest, CheckSet, Issue, ReviewComment
from steward.providers.base import (
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderUnsupported,
)
from steward.sandbox import PatchSet, SandboxError, parse_patch_text
from steward.sanitize import OutboundSanitizationError, detect_secrets
from steward.state import (
    PublishOutcome,
    attempt_marker,
    make_work_key,
    protected_paths_touched,
)
from steward.store import Store, Ticket, utcnow
from steward.validation import (
    ValidationContext,
    issue_content_hash,
    prepare_outbound_text,
    validate_patch_for_publication,
    validate_write,
)


class PublicationRejected(RuntimeError):
    pass


@dataclass
class PublishResult:
    outcome: PublishOutcome | str
    reason: str = ""
    branch: str = ""
    number: int | None = None
    head_sha: str = ""
    retry_after_seconds: float | None = None


def parse_review_output(
    text: str,
    *,
    diff_truncated: bool = False,
) -> tuple[str, str, list[ReviewComment]]:
    import json

    try:
        payload = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return "comment", (text or "").strip()[:4000], []
    if not isinstance(payload, dict):
        return "comment", (text or "").strip()[:4000], []
    verdict = payload.get("verdict")
    if verdict not in {"comment", "request_changes"}:
        verdict = "comment"
    if diff_truncated:
        verdict = "comment"
    if verdict == "approve":
        verdict = "comment"
    summary = str(payload.get("summary") or "")
    comments: list[ReviewComment] = []
    findings = payload.get("findings")
    if isinstance(findings, list):
        for item in findings:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "")
            if not path:
                continue
            try:
                line = int(item.get("line") or 0)
            except (TypeError, ValueError):
                line = 0
            body = str(item.get("body") or "")
            if not body:
                continue
            severity = str(item.get("severity") or "info")
            side = str(item.get("side") or "RIGHT")
            comments.append(ReviewComment(path=path, line=line, body=body, severity=severity, side=side))
    return str(verdict), summary, comments


def parse_dep_review_output(
    text: str,
    *,
    forced_incompatible: bool = False,
    forced_unverifiable: bool = False,
    unverifiable: bool = False,
) -> tuple[str, str, list[ReviewComment]]:
    """Parse a dependency-review worker reply into (verdict, summary, findings).

    The verdict is one of compatible / incompatible / unverifiable. Anything
    else, including approve and request_changes, is unverifiable. Facts
    dominate the worker in both directions (spec §5.1): an unreadable or
    truncated input forces unverifiable; otherwise any failed deterministic
    check forces incompatible, and any unverifiable check bars compatible.
    The worker can never move a verdict past the facts.
    """
    import json

    try:
        payload = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return "unverifiable", (text or "").strip()[:4000], []
    if not isinstance(payload, dict):
        return "unverifiable", (text or "").strip()[:4000], []
    verdict = payload.get("verdict")
    if verdict not in {"compatible", "incompatible", "unverifiable"}:
        verdict = "unverifiable"
    if unverifiable:
        verdict = "unverifiable"
    elif forced_incompatible:
        verdict = "incompatible"
    elif forced_unverifiable and verdict == "compatible":
        verdict = "unverifiable"
    summary = str(payload.get("summary") or "")
    comments: list[ReviewComment] = []
    findings = payload.get("findings")
    if isinstance(findings, list):
        for item in findings:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "")
            if not path:
                continue
            try:
                line = int(item.get("line") or 0)
            except (TypeError, ValueError):
                line = 0
            body = str(item.get("body") or "")
            if not body:
                continue
            severity = str(item.get("severity") or "info")
            side = str(item.get("side") or "RIGHT")
            comments.append(ReviewComment(path=path, line=line, body=body, severity=severity, side=side))
    return str(verdict), summary, comments


class Publisher:
    def __init__(
        self,
        *,
        config: Any,
        provider: Any,
        repo: Any,
        ref: Any,
        store: Store,
        runner: Any = None,
        podman_bin: str = "podman",
        askpass_dir: Path | None = None,
        extra_secrets: Sequence[str] = (),
    ) -> None:
        from steward.sandbox import ProcessRunner

        self.config = config
        self.provider = provider
        self.repo = repo
        self.ref = ref
        self.store = store
        self.runner = runner if runner is not None else ProcessRunner()
        self.podman_bin = podman_bin
        self.extra_secrets = tuple(extra_secrets)
        if askpass_dir is None:
            state_dir = Path(config.server.state_dir) if config is not None else Path(tempfile.gettempdir())
            askpass_dir = state_dir / "askpass"
        self.askpass_dir = Path(askpass_dir)

    # ------------------------------------------------------------------ secrets
    def _all_secrets(self) -> list[str]:
        values: set[str] = {secret for secret in self.extra_secrets if secret}
        provider = self.provider
        if provider is not None and hasattr(provider, "active_secrets"):
            try:
                values.update(str(s) for s in provider.active_secrets() if s)
            except Exception:
                pass
        cfg = self.config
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
        return sorted(values)

    @property
    def _provider_type(self) -> str:
        return str(getattr(self.provider, "type_name", "github"))

    @property
    def _deny_patterns(self) -> Sequence[str]:
        return tuple(getattr(self.repo, "chatops_deny_patterns", ()) or ())

    def _network_env(self) -> dict[str, str]:
        from urllib.parse import urlparse

        parsed = urlparse(self.ref.web_url)
        expected_origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme else self.ref.web_url
        return prepare_git_network_env(
            self.provider,
            self.ref,
            expected_origin,
            askpass_dir=self.askpass_dir,
            base_env=dict(os.environ),
        )

    def _local_env(self) -> dict[str, str]:
        return daemon_git_env(dict(os.environ))

    def _update_ticket(self, ticket: Ticket, **changes: Any) -> Ticket:
        current = self.store.get(ticket.work_key) or ticket
        updated = replace(current, **changes, updated_at=utcnow())
        saved = self.store.update(updated)
        return saved or updated

    def _coerce_patch(self, patch: PatchSet | str | None) -> PatchSet:
        if isinstance(patch, PatchSet):
            if not patch.text.strip():
                raise PublicationRejected("empty patch")
            return patch
        text = str(patch or "")
        if not text.strip():
            raise PublicationRejected("empty patch")
        try:
            return parse_patch_text(text)
        except SandboxError as exc:
            raise PublicationRejected(str(exc)) from exc

    def _classify_exception(self, exc: Exception, *, checkpointed: bool) -> PublishResult:
        if isinstance(exc, PublicationRejected):
            return PublishResult(PublishOutcome.needs_human, str(exc))
        if isinstance(exc, ProviderRateLimitError):
            outcome = PublishOutcome.interrupted if checkpointed else PublishOutcome.retry_wait
            return PublishResult(
                outcome, str(exc), retry_after_seconds=exc.retry_after_seconds
            )
        if isinstance(exc, ProviderUnsupported):
            return PublishResult(PublishOutcome.needs_human, str(exc))
        if isinstance(exc, ProviderAuthError):
            return PublishResult(PublishOutcome.needs_human, str(exc))
        if isinstance(exc, ProviderError):
            status = getattr(exc, "status_code", None)
            if status in {400, 401, 403, 404, 409, 422}:
                return PublishResult(PublishOutcome.needs_human, str(exc))
            outcome = PublishOutcome.interrupted if checkpointed else PublishOutcome.retry_wait
            return PublishResult(outcome, str(exc))
        if isinstance(exc, (GitOperationError, SandboxError, OutboundSanitizationError)):
            return PublishResult(
                PublishOutcome.interrupted if checkpointed else PublishOutcome.needs_human,
                str(exc),
            )
        if isinstance(exc, TimeoutError):
            return PublishResult(
                PublishOutcome.interrupted if checkpointed else PublishOutcome.retry_wait,
                str(exc),
            )
        return PublishResult(PublishOutcome.needs_human, str(exc))

    @staticmethod
    def _outcome_for_validation(reasons: Sequence[str]) -> PublishResult:
        text_value = " ".join(reasons).lower()
        if any(
            marker in text_value
            for marker in (
                "authorization",
                "label event",
                "stop label",
                "stale",
                "not open",
                "non-writer",
                "unexplained",
                "content changed",
                "not steward-published",
                "fork",
                "not allowlisted",
            )
        ):
            return PublishResult(PublishOutcome.superseded, "; ".join(reasons))
        return PublishResult(PublishOutcome.needs_human, "; ".join(reasons))

    # ---------------------------------------------------------------- git helpers
    def _git_output(self, argv: list[str], *, env: Mapping[str, str]) -> str:
        result = self.runner.run(argv, env=dict(env), timeout=120)
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace") if isinstance(result.stderr, bytes) else str(result.stderr)
            raise GitOperationError(stderr[:500] or f"git failed: {argv}")
        return result.stdout.decode("utf-8", errors="replace").strip()

    def prepare_publish_clone(
        self,
        ticket: Ticket,
        base_branch: str = "main",
        *,
        source_head_sha: str = "",
        branch: str = "",
    ) -> Path:
        clone_dir = Path(tempfile.mkdtemp(prefix="steward-publish-"))
        clone_url = self.ref.web_url
        env = self._network_env()
        clone_argv = [
            "git",
            *DAEMON_GIT_CONFIG_ARGS,
            "clone",
            "--origin",
            "origin",
            "--",
            clone_url,
            str(clone_dir),
        ]
        run_git_checked(
            self.runner,
            clone_argv,
            env=env,
            provider=self.provider,
            timeout=300,
        )
        local_env = self._local_env()
        origin = self._git_output(["git", "-C", str(clone_dir), "config", "--get", "remote.origin.url"], env=local_env)
        if origin != clone_url:
            raise GitOperationError("publish clone origin does not match configured provider URL")
        self.runner.run(
            ["git", "-C", str(clone_dir), "config", "--unset-all", "credential.helper"],
            env=local_env,
            timeout=30,
        )
        if source_head_sha:
            fetch_env = self._network_env()
            run_git_checked(
                self.runner,
                ["git", "-C", str(clone_dir), *DAEMON_GIT_CONFIG_ARGS, "fetch", "origin", source_head_sha],
                env=fetch_env,
                provider=self.provider,
                timeout=300,
            )
            run_git_checked(
                self.runner,
                ["git", "-C", str(clone_dir), "checkout", "--detach", source_head_sha],
                env=local_env,
                provider=self.provider,
                timeout=120,
            )
            head = self._git_output(["git", "-C", str(clone_dir), "rev-parse", "HEAD"], env=local_env)
            if head != source_head_sha:
                raise GitOperationError("publish clone source head mismatch")
        else:
            work_branch = branch or ticket.source_branch or f"steward-work-{ticket.id or 0}"
            run_git_checked(
                self.runner,
                ["git", "-C", str(clone_dir), "checkout", "-B", work_branch, f"origin/{base_branch}"],
                env=local_env,
                provider=self.provider,
                timeout=120,
            )
        return clone_dir

    @staticmethod
    def _parse_raw_z(data: bytes) -> list[tuple[str, str, str]]:
        tokens = data.split(b"\0")
        entries: list[tuple[str, str, str]] = []
        index = 0
        while index < len(tokens):
            token = tokens[index]
            index += 1
            if not token:
                continue
            if not token.startswith(b":"):
                continue
            fields = token[1:].split()
            if len(fields) < 5:
                continue
            old_mode = fields[0].decode("ascii", errors="replace")
            new_mode = fields[1].decode("ascii", errors="replace")
            status = fields[4].decode("ascii", errors="replace")
            path_bytes = tokens[index] if index < len(tokens) else b""
            index += 1
            path = path_bytes.decode("utf-8", errors="surrogateescape")
            entries.append((old_mode, new_mode, path))
            if status.startswith(("R", "C")):
                index += 1
        return entries

    @staticmethod
    def _parse_numstat_z(data: bytes) -> list[tuple[int, int, str]]:
        entries: list[tuple[int, int, str]] = []
        for token in data.split(b"\0"):
            if not token:
                continue
            parts = token.split(b"\t")
            if len(parts) < 3:
                continue
            adds_raw, dels_raw = parts[0], parts[1]
            path = b"\t".join(parts[2:]).decode("utf-8", errors="surrogateescape")
            if adds_raw == b"-" or dels_raw == b"-":
                entries.append((-1, -1, path))
                continue
            try:
                entries.append((int(adds_raw), int(dels_raw), path))
            except ValueError:
                continue
        return entries

    def _verify_diff(
        self,
        raw_bytes: bytes,
        numstat_bytes: bytes,
        *,
        require_changes: bool = True,
    ) -> None:
        raw_entries = self._parse_raw_z(raw_bytes)
        numstat_entries = self._parse_numstat_z(numstat_bytes)
        files: list[str] = []
        for old_mode, new_mode, path in raw_entries:
            if old_mode in {"120000", "160000"} or new_mode in {"120000", "160000"}:
                raise PublicationRejected(f"unsafe file mode in diff: {path}")
            if not path or path.startswith("/") or ".." in path.split("/") or ".git" in path.split("/"):
                raise PublicationRejected(f"unsafe path in diff: {path!r}")
            files.append(path)
        total = 0
        for adds, dels, path in numstat_entries:
            if adds < 0 or dels < 0:
                raise PublicationRejected(f"binary diff rejected: {path}")
            if not path or path.startswith("/") or ".." in path.split("/") or ".git" in path.split("/"):
                raise PublicationRejected(f"unsafe path in numstat: {path!r}")
            total += adds + dels
            if path not in files:
                files.append(path)
        if require_changes and not files:
            raise PublicationRejected("patch produced no repository changes")
        touched = protected_paths_touched(files, self.repo.protected_paths)
        if touched:
            raise PublicationRejected(f"protected paths touched: {', '.join(touched)}")
        if total > self.repo.max_changed_lines:
            raise PublicationRejected(
                f"diff exceeds max_changed_lines ({total} > {self.repo.max_changed_lines})"
            )

    def _verify_diff_commands(self, clone_dir: Path, diff_args: list[str], *, require_changes: bool) -> None:
        env = self._local_env()
        raw_result = self.runner.run(
            ["git", "-C", str(clone_dir), "-c", "core.quotepath=false", "diff", "--raw", "-z", "--no-renames", *diff_args],
            env=env,
            timeout=60,
        )
        numstat_result = self.runner.run(
            ["git", "-C", str(clone_dir), "-c", "core.quotepath=false", "diff", "--numstat", "-z", "--no-renames", *diff_args],
            env=env,
            timeout=60,
        )
        if raw_result.returncode != 0 or numstat_result.returncode != 0:
            raise PublicationRejected("unable to verify repository diff")
        self._verify_diff(raw_result.stdout, numstat_result.stdout, require_changes=require_changes)

    def _apply_commit_verify(
        self,
        clone_dir: Path,
        patch_set: PatchSet,
        base_branch: str,
        commit_message: str,
    ) -> str:
        env = self._local_env()
        result = self.runner.run(
            ["git", "-C", str(clone_dir), *DAEMON_GIT_CONFIG_ARGS, "apply", "--index", "--whitespace=nowarn", "-"],
            env=env,
            input_bytes=patch_set.text.encode("utf-8"),
            timeout=120,
        )
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace")
            raise PublicationRejected(f"git apply rejected patch: {stderr[:500]}")
        self._verify_diff_commands(clone_dir, ["--cached"], require_changes=True)
        commit_result = self.runner.run(
            [
                "git",
                "-C",
                str(clone_dir),
                "-c",
                "user.name=Steward",
                "-c",
                "user.email=steward@localhost",
                "-c",
                "core.hooksPath=/dev/null",
                "commit",
                "-m",
                commit_message,
            ],
            env=env,
            timeout=120,
        )
        if commit_result.returncode != 0:
            stderr = commit_result.stderr.decode("utf-8", errors="replace")
            raise PublicationRejected(f"git commit failed: {stderr[:500]}")
        new_head = self._git_output(["git", "-C", str(clone_dir), "rev-parse", "HEAD"], env=env)
        base_ref_result = self.runner.run(
            ["git", "-C", str(clone_dir), "rev-parse", f"origin/{base_branch}"],
            env=env,
            timeout=60,
        )
        if base_ref_result.returncode != 0:
            raise PublicationRejected("unable to resolve target base for three-dot validation")
        base_ref = base_ref_result.stdout.decode("utf-8").strip()
        merge_base = self._git_output(["git", "-C", str(clone_dir), "merge-base", base_ref, "HEAD"], env=env)
        self._verify_diff_commands(clone_dir, [f"{merge_base}..HEAD"], require_changes=True)
        return new_head

    def _push(self, clone_dir: Path, branch: str, *, expected_remote_head: str | None) -> None:
        env = self._network_env()
        push_argv = [
            "git",
            "-C",
            str(clone_dir),
            *DAEMON_GIT_CONFIG_ARGS,
            "push",
            "--porcelain",
            self.ref.web_url,
            f"HEAD:refs/heads/{branch}",
        ]
        run_git_checked(
            self.runner,
            push_argv,
            env=env,
            provider=self.provider,
            timeout=300,
        )

    # ------------------------------------------------------------------ outbound
    def _sanitize_text(
        self,
        text: str,
        *,
        is_title: bool = False,
        expected_marker: str | None = None,
        secrets: Sequence[str] | None = None,
    ) -> str:
        return prepare_outbound_text(
            text,
            provider_type=self._provider_type,
            is_title=is_title,
            deny_patterns=self._deny_patterns,
            secrets=self._all_secrets() if secrets is None else secrets,
            expected_marker=expected_marker,
        )

    # ------------------------------------------------------------------- labels
    def _label_target(self, ticket: Ticket) -> tuple[str, int]:
        cr_target = (
            ticket.tracking_only
            or ticket.kind in {"ci-fix", "ready", "review"}
            or (ticket.kind not in {"issue", "reply"} and ticket.cr_number is not None)
        )
        if cr_target and ticket.cr_number is not None:
            return "cr", ticket.cr_number
        if ticket.number is not None:
            return "issue", ticket.number
        if ticket.cr_number is not None:
            return "cr", ticket.cr_number
        raise PublicationRejected("ticket has no label target")

    def mark_in_progress(self, ticket: Ticket) -> PublishResult:
        try:
            if ticket.number is None:
                raise PublicationRejected("mark_in_progress requires issue number")
            issue = self.provider.get_issue(self.ref, ticket.number)
            validation = validate_write(
                ValidationContext(
                    operation="label",
                    provider=self.provider,
                    repo=self.repo,
                    ref=self.ref,
                    store=self.store,
                    ticket=ticket,
                    config=self.config,
                    issue=issue,
                )
            )
            if not validation.ok:
                return self._outcome_for_validation(validation.reasons)
            if ticket.kind in {"ci-fix", "ready", "review"} and ticket.cr_number is not None:
                self.provider.add_change_request_label(
                    self.ref, ticket.cr_number, self.repo.labels.in_progress
                )
            else:
                self.provider.add_issue_label(self.ref, ticket.number, self.repo.labels.in_progress)
            return PublishResult(PublishOutcome.done, "in-progress label added", branch=ticket.source_branch)
        except Exception as exc:
            return self._classify_exception(exc, checkpointed=False)

    def _validate_terminal_cleanup(self, ticket: Ticket) -> None:
        cr = None
        issue = None
        if ticket.cr_number is not None:
            cr = self.provider.get_change_request(self.ref, ticket.cr_number)
        elif ticket.number is not None:
            issue = self.provider.get_issue(self.ref, ticket.number)
        validation = validate_write(
            ValidationContext(
                operation="terminal",
                terminal_cleanup=True,
                provider=self.provider,
                repo=self.repo,
                ref=self.ref,
                store=self.store,
                ticket=ticket,
                config=self.config,
                cr=cr,
                issue=issue,
            )
        )
        if not validation.ok:
            raise PublicationRejected("; ".join(validation.reasons))

    def mark_needs_human(self, ticket: Ticket, *, reason: str = "") -> PublishResult:
        self._validate_terminal_cleanup(ticket)
        kind, number = self._label_target(ticket)
        if kind == "cr":
            self.provider.add_change_request_label(self.ref, number, self.repo.labels.needs_human)
            self.provider.remove_change_request_label(self.ref, number, self.repo.labels.in_progress)
        else:
            self.provider.add_issue_label(self.ref, number, self.repo.labels.needs_human)
            self.provider.remove_issue_label(self.ref, number, self.repo.labels.in_progress)
        return PublishResult(PublishOutcome.needs_human, reason or "needs human")

    def cleanup_terminal(self, ticket: Ticket, *, reason: str = "") -> PublishResult:
        self._validate_terminal_cleanup(ticket)
        kind, number = self._label_target(ticket)
        if kind == "cr":
            self.provider.remove_change_request_label(self.ref, number, self.repo.labels.in_progress)
        else:
            self.provider.remove_issue_label(self.ref, number, self.repo.labels.in_progress)
        return PublishResult(PublishOutcome.done, reason or "terminal cleanup")

    def finalize_exhausted(self, ticket: Ticket, *, reason: str = "max-attempts") -> PublishResult:
        try:
            self.mark_needs_human(ticket, reason=reason)
        except Exception:
            pass
        return PublishResult(PublishOutcome.needs_human, reason, branch=ticket.source_branch, number=ticket.cr_number)

    # ------------------------------------------------------------------- primary
    def _persist_created_cr(
        self,
        ticket: Ticket,
        cr: ChangeRequest,
        new_head: str,
        *,
        source_branch: str,
        base_branch: str,
        title: str,
        body: str,
        payload: dict[str, Any],
        checkpoint: str = "published",
    ) -> Ticket:
        generation = self.store.current_reset_generation(self.repo.key, "cr", str(cr.number))
        updated_payload = {
            **payload,
            "cr_number": cr.number,
            "published_title": title,
            "published_body": body,
            "pre_push": payload.get("pre_push", {}),
        }
        return self._update_ticket(
            ticket,
            cr_number=cr.number,
            cr_reset_generation=generation,
            source_branch=source_branch or cr.source_branch,
            target_branch=base_branch or cr.target_branch,
            published_head_sha=new_head,
            published_at=utcnow(),
            head_sha=new_head,
            checkpoint=checkpoint,
            payload=updated_payload,
        )

    def finalize_primary(
        self,
        ticket: Ticket,
        *,
        patch: PatchSet | str | None = None,
        issue: Issue | None = None,
        title: str = "",
        body: str = "",
        commit_message: str = "",
        base_branch: str | None = None,
        source_branch: str | None = None,
        workspace: Any = None,
    ) -> PublishResult:
        clone_dir: Path | None = None
        checkpointed = False
        try:
            if ticket.number is None:
                raise PublicationRejected("primary ticket missing issue number")
            if issue is None:
                issue = self.provider.get_issue(self.ref, ticket.number)
            base_branch = base_branch or ticket.target_branch or "main"
            source_branch = source_branch or ticket.source_branch
            if not source_branch:
                source_branch = f"steward/issue-{ticket.number}-{int(time.time())}"
                if ticket.reset_generation > 0:
                    source_branch = f"steward/issue-{ticket.number}-r{ticket.reset_generation}-{int(time.time())}"
            title = title or f"Issue #{issue.number}: {issue.title}"
            body = body or f"Implements issue #{issue.number}."
            commit_message = commit_message or f"fix: address issue #{issue.number}"
            secrets = self._all_secrets()
            title_s = self._sanitize_text(title, is_title=True, secrets=secrets)
            body_s = self._sanitize_text(body, is_title=False, secrets=secrets)
            commit_s = self._sanitize_text(commit_message, is_title=False, secrets=secrets)
            patch_set = self._coerce_patch(patch)
            validation = validate_write(
                ValidationContext(
                    operation="issue",
                    provider=self.provider,
                    repo=self.repo,
                    ref=self.ref,
                    store=self.store,
                    ticket=ticket,
                    config=self.config,
                    issue=issue,
                    patch=patch_set,
                    outbound_texts={
                        "title": title_s,
                        "body": body_s,
                        "commit_message": commit_s,
                        "patch": patch_set.text,
                    },
                    extra_secrets=secrets,
                )
            )
            if not validation.ok:
                return self._outcome_for_validation(validation.reasons)
            remote_head = self.provider.get_branch_head(self.ref, source_branch)
            if remote_head is not None:
                return PublishResult(
                    PublishOutcome.superseded,
                    "target source branch already exists",
                    branch=source_branch,
                )
            clone_dir = self.prepare_publish_clone(
                ticket, base_branch=base_branch, branch=source_branch
            )
            new_head = self._apply_commit_verify(clone_dir, patch_set, base_branch, commit_s)
            pre_payload = {
                **ticket.payload,
                "pre_push": {
                    "title": title_s,
                    "body": body_s,
                    "base_branch": base_branch,
                    "source_branch": source_branch,
                    "new_head": new_head,
                    "commit_message": commit_s,
                    "patch_files": list(patch_set.files),
                },
            }
            ticket = self._update_ticket(
                ticket,
                source_branch=source_branch,
                target_branch=base_branch,
                checkpoint="pre_push",
                payload=pre_payload,
            )
            checkpointed = True
            self._push(clone_dir, source_branch, expected_remote_head=None)
            ticket = self._update_ticket(
                ticket,
                published_head_sha=new_head,
                published_at=utcnow(),
                head_sha=new_head,
            )
            try:
                cr = self.provider.create_change_request(
                    self.ref,
                    source_branch=source_branch,
                    target_branch=base_branch,
                    title=title_s,
                    body=body_s,
                    draft=True,
                )
            except ProviderUnsupported as exc:
                cr = getattr(exc, "change_request", None)
                if cr is not None and getattr(cr, "number", None) is not None:
                    ticket = self._persist_created_cr(
                        ticket,
                        cr,
                        new_head,
                        source_branch=source_branch,
                        base_branch=base_branch,
                        title=title_s,
                        body=body_s,
                        payload=pre_payload,
                    )
                    try:
                        self.provider.add_change_request_label(
                            self.ref, cr.number, self.repo.labels.needs_human
                        )
                        self.provider.remove_change_request_label(
                            self.ref, cr.number, self.repo.labels.in_progress
                        )
                    except Exception:
                        pass
                    return PublishResult(
                        PublishOutcome.needs_human,
                        "created draft change request readback mismatch",
                        branch=source_branch,
                        number=cr.number,
                        head_sha=new_head,
                    )
                raise
            ticket = self._persist_created_cr(
                ticket,
                cr,
                new_head,
                source_branch=source_branch,
                base_branch=base_branch,
                title=title_s,
                body=body_s,
                payload=pre_payload,
            )
            return PublishResult(
                PublishOutcome.published,
                "",
                branch=source_branch,
                number=cr.number,
                head_sha=new_head,
            )
        except Exception as exc:
            return self._classify_exception(exc, checkpointed=checkpointed)
        finally:
            if clone_dir is not None:
                import shutil

                shutil.rmtree(clone_dir, ignore_errors=True)

    def finalize_retro(
        self,
        ticket: Ticket,
        *,
        patch: PatchSet | str | None = None,
        title: str = "Retrospective proposals",
        body: str = "Automated retrospective proposal.",
        commit_message: str = "docs: apply retrospective proposal",
        base_branch: str | None = None,
        source_branch: str | None = None,
    ) -> PublishResult:
        clone_dir: Path | None = None
        checkpointed = False
        try:
            from steward.retro import apply_retro_guard

            base_branch = base_branch or ticket.target_branch or "main"
            source_branch = source_branch or ticket.source_branch or f"steward/retro-{int(time.time())}"
            secrets = self._all_secrets()
            title_s = self._sanitize_text(title, is_title=True, secrets=secrets)
            body_s = self._sanitize_text(body, is_title=False, secrets=secrets)
            commit_s = self._sanitize_text(commit_message, is_title=False, secrets=secrets)
            patch_set = self._coerce_patch(patch)
            validation = validate_write(
                ValidationContext(
                    operation="retro",
                    provider=self.provider,
                    repo=self.repo,
                    ref=self.ref,
                    store=self.store,
                    ticket=ticket,
                    config=self.config,
                    patch=patch_set,
                    outbound_texts={"title": title_s, "body": body_s, "commit_message": commit_s},
                    extra_secrets=secrets,
                )
            )
            if not validation.ok:
                return self._outcome_for_validation(validation.reasons)
            rejected = apply_retro_guard(patch_set.files)
            if rejected:
                return PublishResult(
                    PublishOutcome.needs_human,
                    f"retro guard rejected paths: {', '.join(rejected)}",
                )
            reasons = validate_patch_for_publication(
                patch_set, repo=self.repo, ticket_kind="retro", secrets=secrets
            )
            if reasons:
                return PublishResult(PublishOutcome.needs_human, "; ".join(reasons))
            if self.provider.get_branch_head(self.ref, source_branch) is not None:
                return PublishResult(PublishOutcome.superseded, "retro branch already exists", branch=source_branch)
            clone_dir = self.prepare_publish_clone(ticket, base_branch=base_branch, branch=source_branch)
            new_head = self._apply_commit_verify(clone_dir, patch_set, base_branch, commit_s)
            pre_payload = {
                **ticket.payload,
                "pre_push": {
                    "title": title_s,
                    "body": body_s,
                    "base_branch": base_branch,
                    "source_branch": source_branch,
                    "new_head": new_head,
                    "commit_message": commit_s,
                    "patch_files": list(patch_set.files),
                },
            }
            ticket = self._update_ticket(
                ticket,
                source_branch=source_branch,
                target_branch=base_branch,
                checkpoint="pre_push",
                payload=pre_payload,
            )
            checkpointed = True
            self._push(clone_dir, source_branch, expected_remote_head=None)
            ticket = self._update_ticket(
                ticket,
                published_head_sha=new_head,
                published_at=utcnow(),
                head_sha=new_head,
            )
            cr = self.provider.create_change_request(
                self.ref,
                source_branch=source_branch,
                target_branch=base_branch,
                title=title_s,
                body=body_s,
                draft=True,
            )
            ticket = self._persist_created_cr(
                ticket,
                cr,
                new_head,
                source_branch=source_branch,
                base_branch=base_branch,
                title=title_s,
                body=body_s,
                payload=pre_payload,
            )
            return PublishResult(
                PublishOutcome.published,
                "",
                branch=source_branch,
                number=cr.number,
                head_sha=new_head,
            )
        except Exception as exc:
            return self._classify_exception(exc, checkpointed=checkpointed)
        finally:
            if clone_dir is not None:
                import shutil

                shutil.rmtree(clone_dir, ignore_errors=True)

    def recover_create_cr(self, ticket: Ticket) -> PublishResult:
        """Create only a missing Draft CR from a confirmed pre_push checkpoint.

        This never runs Pi, reapplies a patch, or pushes a branch. It is used by
        recovery_finalize after remote inspection proves the pushed head exists.
        """
        try:
            pre = (ticket.payload or {}).get("pre_push") or {}
            source_branch = str(pre.get("source_branch") or ticket.source_branch or "")
            new_head = str(pre.get("new_head") or "")
            base_branch = str(pre.get("base_branch") or ticket.target_branch or "main")
            if not source_branch or not new_head:
                raise PublicationRejected("incomplete pre_push checkpoint")
            remote_head = self.provider.get_branch_head(self.ref, source_branch)
            if remote_head != new_head:
                return PublishResult(
                    PublishOutcome.superseded,
                    "checkpoint head is not present on the remote branch",
                    branch=source_branch,
                )
            existing = self.provider.find_change_request_by_branch(
                self.ref, source_branch, state="all"
            )
            if existing is not None:
                generation = self.store.current_reset_generation(
                    self.repo.key, "cr", str(existing.number)
                )
                if existing.state != "open" or existing.merged:
                    self._update_ticket(ticket, cr_number=existing.number, status="done")
                    return PublishResult(
                        PublishOutcome.done,
                        "change request already closed/merged",
                        branch=source_branch,
                        number=existing.number,
                        head_sha=new_head,
                    )
                if not existing.draft:
                    self._update_ticket(
                        ticket,
                        cr_number=existing.number,
                        cr_reset_generation=generation,
                        source_branch=source_branch,
                        published_head_sha=new_head,
                        published_at=utcnow(),
                        head_sha=new_head,
                        checkpoint="published",
                    )
                    try:
                        self.provider.add_change_request_label(
                            self.ref, existing.number, self.repo.labels.needs_human
                        )
                        self.provider.remove_change_request_label(
                            self.ref, existing.number, self.repo.labels.in_progress
                        )
                    except Exception:
                        pass
                    return PublishResult(
                        PublishOutcome.needs_human,
                        "created change request is already non-draft",
                        branch=source_branch,
                        number=existing.number,
                        head_sha=new_head,
                    )
                self._update_ticket(
                    ticket,
                    cr_number=existing.number,
                    cr_reset_generation=generation,
                    source_branch=source_branch,
                    published_head_sha=new_head,
                    published_at=utcnow(),
                    head_sha=new_head,
                    checkpoint="published",
                )
                return PublishResult(
                    PublishOutcome.published,
                    "existing change request adopted",
                    branch=source_branch,
                    number=existing.number,
                    head_sha=new_head,
                )
            if ticket.kind != "issue":
                return PublishResult(
                    PublishOutcome.needs_human,
                    "missing CR recovery for non-issue ticket requires operator review",
                    branch=source_branch,
                )
            issue = self.provider.get_issue(self.ref, ticket.number)
            validation = validate_write(
                ValidationContext(
                    operation="issue",
                    provider=self.provider,
                    repo=self.repo,
                    ref=self.ref,
                    store=self.store,
                    ticket=ticket,
                    config=self.config,
                    issue=issue,
                )
            )
            if not validation.ok:
                return self._outcome_for_validation(validation.reasons)
            secrets = self._all_secrets()
            title_s = self._sanitize_text(
                str(pre.get("title") or ticket.work_key), is_title=True, secrets=secrets
            )
            body_s = self._sanitize_text(str(pre.get("body") or ""), secrets=secrets)
            cr = self.provider.create_change_request(
                self.ref,
                source_branch=source_branch,
                target_branch=base_branch,
                title=title_s,
                body=body_s,
                draft=True,
            )
            generation = self.store.current_reset_generation(
                self.repo.key, "cr", str(cr.number)
            )
            self._update_ticket(
                ticket,
                cr_number=cr.number,
                cr_reset_generation=generation,
                source_branch=source_branch,
                target_branch=base_branch,
                published_head_sha=new_head,
                published_at=utcnow(),
                head_sha=new_head,
                checkpoint="published",
            )
            return PublishResult(
                PublishOutcome.published,
                "missing Draft CR created from checkpoint",
                branch=source_branch,
                number=cr.number,
                head_sha=new_head,
            )
        except Exception as exc:
            return self._classify_exception(exc, checkpointed=True)

    # -------------------------------------------------------------------- ci-fix
    def _insert_ci_wait_ticket(self, ticket: Ticket, cr: ChangeRequest) -> None:
        generation = self.store.current_reset_generation(self.repo.key, "cr", str(cr.number))
        root_kind = ticket.origin_kind or "issue"
        if root_kind not in {"issue", "janitor", "security", "retro"}:
            root_kind = "issue"
        for candidate in self.store.list_tickets(repo_key=self.repo.key, cr_number=cr.number):
            if candidate.kind in {"issue", "janitor", "security", "retro"} and not candidate.tracking_only:
                root_kind = candidate.kind
                break
        ticket_id = ticket.id if ticket.id is not None else abs(hash(ticket.work_key)) % 10**9
        wait_key = f"ci-wait:{self.repo.key}:{cr.number}:{cr.head_sha}:s{ticket_id}"
        if self.store.get(wait_key) is None:
            self.store.claim(
                Ticket(
                    work_key=wait_key,
                    provider=ticket.provider,
                    repo_key=self.repo.key,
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

    def finalize_ci_fix(
        self,
        ticket: Ticket,
        *,
        patch: PatchSet | str | None = None,
        body: str = "",
        commit_message: str = "",
        attempt_comment: str | None = None,
    ) -> PublishResult:
        clone_dir: Path | None = None
        checkpointed = False
        try:
            if ticket.cr_number is None:
                raise PublicationRejected("ci-fix ticket missing change request number")
            cr = self.provider.get_change_request(self.ref, ticket.cr_number)
            all_tickets = self.store.list_tickets(repo_key=self.repo.key, cr_number=cr.number)
            if ticket.origin_kind == "retro" or any(
                t.kind == "retro" or t.origin_kind == "retro" for t in all_tickets
            ):
                return PublishResult(
                    PublishOutcome.needs_human,
                    "retro-originated change request cannot enter ci-fix",
                    branch=cr.source_branch,
                    number=cr.number,
                )
            if ticket.attempt > self.repo.max_attempts:
                return PublishResult(
                    PublishOutcome.needs_human,
                    "ci-fix attempt limit reached",
                    branch=cr.source_branch,
                    number=cr.number,
                )
            checks = self.provider.list_checks(
                self.ref,
                cr.head_sha,
                change_request_number=cr.number,
                required_checks=self.repo.required_checks,
                approval_gated_checks=self.repo.approval_gated_checks,
                non_blocking_checks=self.repo.non_blocking_checks,
            )
            if checks.complete and checks.overall_bucket == "pass":
                self._insert_ci_wait_ticket(ticket, cr)
                return PublishResult(
                    PublishOutcome.superseded,
                    "checks are green; ready tracking continues",
                    branch=cr.source_branch,
                    number=cr.number,
                    head_sha=cr.head_sha,
                )
            if checks.complete and checks.overall_bucket == "fail":
                pass
            else:
                return PublishResult(
                    PublishOutcome.retry_wait,
                    "checks are not a complete failure",
                    branch=cr.source_branch,
                    number=cr.number,
                )
            last = self.store.get_last_published_ticket(self.repo.key, cr.number, cr.source_branch)
            if last is None or last.published_head_sha != cr.head_sha:
                return PublishResult(
                    PublishOutcome.superseded,
                    "change request head is not Steward-published or adopted",
                    branch=cr.source_branch,
                    number=cr.number,
                )
            remote_head = self.provider.get_branch_head(self.ref, cr.source_branch)
            if remote_head != cr.head_sha:
                return PublishResult(
                    PublishOutcome.superseded,
                    "remote branch head does not match recorded source head",
                    branch=cr.source_branch,
                    number=cr.number,
                )
            patch_set = self._coerce_patch(patch)
            secrets = self._all_secrets()
            body_s = self._sanitize_text(body or f"Fix CI for change request #{cr.number}", secrets=secrets)
            commit_message = commit_message or f"fix: repair CI for change request #{cr.number}"
            commit_s = self._sanitize_text(commit_message, is_title=False, secrets=secrets)
            validation = validate_write(
                ValidationContext(
                    operation="ci-fix",
                    provider=self.provider,
                    repo=self.repo,
                    ref=self.ref,
                    store=self.store,
                    ticket=ticket,
                    config=self.config,
                    cr=cr,
                    checks=checks,
                    patch=patch_set,
                    outbound_texts={"body": body_s, "commit_message": commit_s, "patch": patch_set.text},
                    extra_secrets=secrets,
                )
            )
            if not validation.ok:
                return self._outcome_for_validation(validation.reasons)
            clone_dir = self.prepare_publish_clone(
                ticket,
                base_branch=cr.target_branch or "main",
                source_head_sha=cr.head_sha,
                branch=cr.source_branch,
            )
            new_head = self._apply_commit_verify(
                clone_dir,
                patch_set,
                cr.target_branch or "main",
                commit_s,
            )
            generation = ticket.cr_reset_generation or self.store.current_reset_generation(
                self.repo.key, "cr", str(cr.number)
            )
            marker = attempt_marker(generation, max(1, ticket.attempt))
            pre_payload = {
                **ticket.payload,
                "pre_push": {
                    "title": cr.title,
                    "body": cr.body,
                    "base_branch": cr.target_branch or "main",
                    "source_branch": cr.source_branch,
                    "new_head": new_head,
                    "commit_message": commit_s,
                    "patch_files": list(patch_set.files),
                    "cr_number": cr.number,
                },
            }
            ticket = self._update_ticket(
                ticket,
                cr_number=cr.number,
                source_branch=cr.source_branch,
                target_branch=cr.target_branch or "main",
                checkpoint="pre_push",
                payload=pre_payload,
            )
            checkpointed = True
            self._push(clone_dir, cr.source_branch, expected_remote_head=cr.head_sha)
            ticket = self._update_ticket(
                ticket,
                published_head_sha=new_head,
                published_at=utcnow(),
                head_sha=new_head,
            )
            comment_body = attempt_comment or f"CI fix attempt {max(1, ticket.attempt)} pushed ({new_head})."
            comment_s = self._sanitize_text(comment_body, expected_marker=marker, secrets=secrets)
            self.provider.post_change_request_comment(self.ref, cr.number, comment_s)
            ticket = self._update_ticket(
                ticket,
                checkpoint="published",
                payload={**pre_payload, "ci_fix_marker": marker, "cr_number": cr.number},
            )
            return PublishResult(
                PublishOutcome.published,
                "",
                branch=cr.source_branch,
                number=cr.number,
                head_sha=new_head,
            )
        except Exception as exc:
            return self._classify_exception(exc, checkpointed=checkpointed)
        finally:
            if clone_dir is not None:
                import shutil

                shutil.rmtree(clone_dir, ignore_errors=True)

    # --------------------------------------------------------------------- ready
    def finalize_ready(
        self,
        ticket: Ticket,
        *,
        cr: ChangeRequest | None = None,
        checks: CheckSet | None = None,
    ) -> PublishResult:
        checkpointed = False
        try:
            if cr is None:
                if ticket.cr_number is None:
                    raise PublicationRejected("ready ticket missing change request")
                cr = self.provider.get_change_request(self.ref, ticket.cr_number)
            if cr.state != "open" or cr.merged:
                return PublishResult(PublishOutcome.done, "change request already closed/merged", branch=cr.source_branch, number=cr.number, head_sha=cr.head_sha)
            if not cr.draft:
                return PublishResult(PublishOutcome.done, "change request already non-draft", branch=cr.source_branch, number=cr.number, head_sha=cr.head_sha)
            if checks is None:
                checks = self.provider.list_checks(
                    self.ref,
                    cr.head_sha,
                    change_request_number=cr.number,
                    required_checks=self.repo.required_checks,
                    approval_gated_checks=self.repo.approval_gated_checks,
                    non_blocking_checks=self.repo.non_blocking_checks,
                )
            validation = validate_write(
                ValidationContext(
                    operation="ready",
                    provider=self.provider,
                    repo=self.repo,
                    ref=self.ref,
                    store=self.store,
                    ticket=ticket,
                    config=self.config,
                    cr=cr,
                    checks=checks,
                    expected_head_sha=ticket.head_sha or None,
                )
            )
            if validation.ok:
                checkpointed = True
                self.provider.mark_ready_for_review(self.ref, cr.number)
                return PublishResult(
                    PublishOutcome.done,
                    "marked ready for review",
                    branch=cr.source_branch,
                    number=cr.number,
                    head_sha=cr.head_sha,
                )
            reasons_text = "; ".join(validation.reasons)
            if not checks.complete or checks.overall_bucket in {"pending", "unknown"}:
                expected_fp = (ticket.payload or {}).get("check_fingerprint")
                if expected_fp and expected_fp != checks.fingerprint:
                    return PublishResult(
                        PublishOutcome.superseded,
                        "stale ready attempt fingerprint",
                        branch=cr.source_branch,
                        number=cr.number,
                        head_sha=cr.head_sha,
                    )
                return PublishResult(
                    PublishOutcome.retry_wait,
                    reasons_text or "checks pending",
                    branch=cr.source_branch,
                    number=cr.number,
                    head_sha=cr.head_sha,
                )
            if checks.complete and checks.overall_bucket in {"fail", "skip"}:
                return PublishResult(
                    PublishOutcome.superseded,
                    f"checks are {checks.overall_bucket}",
                    branch=cr.source_branch,
                    number=cr.number,
                    head_sha=cr.head_sha,
                )
            lower = reasons_text.lower()
            if any(
                marker in lower
                for marker in ("stop label", "stale", "not open", "fork", "not allowlisted", "terminal ticket", "not steward-published")
            ):
                return PublishResult(
                    PublishOutcome.superseded,
                    reasons_text,
                    branch=cr.source_branch,
                    number=cr.number,
                    head_sha=cr.head_sha,
                )
            if any(
                marker in lower
                for marker in ("grace period", "required checks", "checks incomplete", "no checks", "no non-exempt", "transient")
            ):
                return PublishResult(
                    PublishOutcome.retry_wait,
                    reasons_text,
                    branch=cr.source_branch,
                    number=cr.number,
                    head_sha=cr.head_sha,
                )
            return self._outcome_for_validation(validation.reasons)
        except Exception as exc:
            return self._classify_exception(exc, checkpointed=checkpointed)

    # --------------------------------------------------------------------- reply
    def finalize_issue_reply(
        self,
        ticket: Ticket,
        *,
        body: str,
        issue: Issue | None = None,
    ) -> PublishResult:
        try:
            if issue is None:
                if ticket.number is None:
                    raise PublicationRejected("reply ticket missing issue number")
                issue = self.provider.get_issue(self.ref, ticket.number)
            validation = validate_write(
                ValidationContext(
                    operation="reply",
                    provider=self.provider,
                    repo=self.repo,
                    ref=self.ref,
                    store=self.store,
                    ticket=ticket,
                    config=self.config,
                    issue=issue,
                )
            )
            if not validation.ok:
                return self._outcome_for_validation(validation.reasons)
            request_id = str((ticket.payload or {}).get("request_id") or "")
            generation = ticket.reset_generation or int((ticket.payload or {}).get("reset_generation") or 0)
            marker = f"<!-- steward:reply request={request_id} gen={generation} -->"
            final_body = self._sanitize_text(body, expected_marker=marker)
            bot_login = None
            try:
                bot_login = self.provider.check_auth().login
            except ProviderError:
                bot_login = None
            existing_marker = False
            try:
                comments = self.provider.list_issue_comments(self.ref, issue.number)
            except ProviderError:
                comments = []
            for comment in comments:
                if bot_login and comment.author == bot_login and marker in comment.body:
                    existing_marker = True
                    break
            notification_pending = bool(ticket.notification_pending)
            if not existing_marker:
                try:
                    self.provider.post_issue_comment(self.ref, issue.number, final_body)
                except ProviderRateLimitError as exc:
                    return PublishResult(
                        PublishOutcome.interrupted,
                        str(exc),
                        branch=ticket.source_branch,
                        number=ticket.number,
                        retry_after_seconds=exc.retry_after_seconds,
                    )
                except Exception as exc:
                    return self._classify_exception(exc, checkpointed=True)
            try:
                self.provider.add_issue_label(self.ref, issue.number, self.repo.labels.replied)
                self.provider.remove_issue_label(self.ref, issue.number, self.repo.labels.reply)
                notification_pending = False
            except Exception:
                notification_pending = True
            self._update_ticket(ticket, notification_pending=notification_pending)
            return PublishResult(
                PublishOutcome.done,
                "reply posted",
                branch=ticket.source_branch,
                number=issue.number,
            )
        except Exception as exc:
            return self._classify_exception(exc, checkpointed=False)

    # -------------------------------------------------------------------- review
    def finalize_review(
        self,
        ticket: Ticket,
        *,
        body: str,
        comments: Sequence[ReviewComment] = (),
        event: str = "comment",
        expected_head_sha: str | None = None,
        cr: ChangeRequest | None = None,
    ) -> PublishResult:
        checkpointed = False
        try:
            if event not in {"comment", "request_changes"}:
                return PublishResult(
                    PublishOutcome.needs_human,
                    "review event must be comment or request_changes (never approve)",
                    number=ticket.cr_number,
                )
            if (ticket.payload or {}).get("diff_truncated") and event == "request_changes":
                event = "comment"
            if cr is None:
                if ticket.cr_number is None:
                    raise PublicationRejected("review ticket missing change request")
                cr = self.provider.get_change_request(self.ref, ticket.cr_number)
            expected = expected_head_sha or ticket.head_sha
            validation = validate_write(
                ValidationContext(
                    operation="review",
                    provider=self.provider,
                    repo=self.repo,
                    ref=self.ref,
                    store=self.store,
                    ticket=ticket,
                    config=self.config,
                    cr=cr,
                    expected_head_sha=expected,
                )
            )
            if not validation.ok:
                return self._outcome_for_validation(validation.reasons)
            bot_login = None
            try:
                bot_login = self.provider.check_auth().login
            except ProviderError:
                bot_login = None
            if expected:
                try:
                    reviews = self.provider.list_change_request_reviews(self.ref, cr.number)
                except ProviderError:
                    reviews = []
                for review in reviews:
                    if (
                        bot_login
                        and review.get("author") == bot_login
                        and (review.get("head") == expected or f"steward:review head={expected}" in str(review.get("body") or ""))
                    ):
                        return PublishResult(
                            PublishOutcome.done,
                            "review marker already exists",
                            branch=cr.source_branch,
                            number=cr.number,
                            head_sha=expected,
                        )
            marker = f"<!-- steward:review head={expected} -->" if expected else None
            server_enforced = "server_enforced_review_head" in getattr(
                self.provider, "capabilities", frozenset()
            )
            final_body = self._sanitize_text(body, expected_marker=marker if server_enforced else None)
            sanitized_comments: list[ReviewComment] = []
            for comment in comments:
                cleaned_body = self._sanitize_text(comment.body, is_title=False)
                cleaned_path = self._sanitize_text(comment.path, is_title=True)
                cleaned_severity = self._sanitize_text(comment.severity or "info", is_title=True)
                cleaned_side = comment.side if comment.side in {"LEFT", "RIGHT"} else "RIGHT"
                sanitized_comments.append(
                    replace(
                        comment,
                        path=cleaned_path,
                        severity=cleaned_severity,
                        side=cleaned_side,
                        body=cleaned_body,
                    )
                )
            comments_to_submit: Sequence[ReviewComment] = sanitized_comments
            if not server_enforced:
                # Gitea/GitLab flatten inline findings into a note. Assemble that
                # final note here, then run the complete outbound sanitizer on
                # the exact text the provider will receive (Invariant 12).
                lines = [body, "", f"expected_head_sha: {expected or cr.head_sha}"]
                if event == "request_changes":
                    lines.append("Verdict: request_changes")
                if sanitized_comments:
                    lines.append("Findings:")
                    for comment in sanitized_comments:
                        lines.append(
                            f"- {comment.path}:{comment.line} [{comment.severity}] {comment.body}"
                        )
                final_body = self._sanitize_text(
                    "\n".join(lines), expected_marker=marker
                )
                comments_to_submit = ()
            checkpointed = True
            self.provider.submit_change_request_review(
                self.ref,
                cr.number,
                body=final_body,
                expected_head_sha=expected or cr.head_sha,
                event=event,
                comments=comments_to_submit,
            )
            if not server_enforced:
                live = self.provider.get_change_request(self.ref, cr.number)
                if live.head_sha != (expected or cr.head_sha):
                    note_body = self._sanitize_text(
                        f"superseded: review was for {expected or cr.head_sha}, "
                        f"but the current head is {live.head_sha}.",
                        is_title=False,
                    )
                    self.provider.post_change_request_comment(self.ref, cr.number, note_body)
                    return PublishResult(
                        PublishOutcome.superseded,
                        "change request head moved during review submission",
                        branch=cr.source_branch,
                        number=cr.number,
                        head_sha=live.head_sha,
                    )
            return PublishResult(
                PublishOutcome.done,
                "review submitted",
                branch=cr.source_branch,
                number=cr.number,
                head_sha=expected or cr.head_sha,
            )
        except Exception as exc:
            return self._classify_exception(exc, checkpointed=checkpointed)


    def finalize_dep_review(
        self,
        ticket: Ticket,
        *,
        verdict: str,
        body: str,
        cr: ChangeRequest | None = None,
    ) -> PublishResult:
        """Record (and optionally post) one advisory dependency-review verdict.

        The only provider write is one review comment ending with the
        dep-review marker. Labels are never touched; the verdict never maps
        to approval (spec §6.3, §7).
        """
        checkpointed = False
        try:
            if verdict not in {"compatible", "incompatible", "unverifiable"}:
                return PublishResult(
                    PublishOutcome.needs_human,
                    f"dep-review verdict {verdict!r} is not compatible/incompatible/unverifiable (never approve)",
                    number=ticket.cr_number,
                )
            dep = getattr(self.repo, "dependency_review", None)
            if dep is None:
                return PublishResult(PublishOutcome.needs_human, "dependency review is not enabled", number=ticket.cr_number)
            if cr is None:
                if ticket.cr_number is None:
                    raise PublicationRejected("dep-review ticket missing change request")
                cr = self.provider.get_change_request(self.ref, ticket.cr_number)
            expected = ticket.head_sha
            validation = validate_write(
                ValidationContext(
                    operation="dep-review",
                    provider=self.provider,
                    repo=self.repo,
                    ref=self.ref,
                    store=self.store,
                    ticket=ticket,
                    config=self.config,
                    cr=cr,
                    expected_head_sha=expected,
                )
            )
            if not validation.ok:
                return self._outcome_for_validation(validation.reasons)
            marker = f"<!-- steward:dep-review head={expected} verdict={verdict} -->"
            bot_login = None
            try:
                bot_login = self.provider.check_auth().login
            except ProviderError:
                bot_login = None
            try:
                reviews = self.provider.list_change_request_reviews(self.ref, cr.number)
            except ProviderError:
                reviews = []
            for review in reviews:
                if (
                    bot_login
                    and review.get("author") == bot_login
                    and review.get("head") == expected
                    and (review.get("kind") == "dep-review" or marker.rsplit(" ", 1)[0] in str(review.get("body") or ""))
                ):
                    return PublishResult(
                        PublishOutcome.done,
                        "dep-review marker already exists",
                        branch=cr.source_branch,
                        number=cr.number,
                        head_sha=expected,
                    )
            server_enforced = "server_enforced_review_head" in getattr(
                self.provider, "capabilities", frozenset()
            )
            # The sanitizer strips every Steward marker unless the expected one
            # is named; name it on every provider so the verdict comment always
            # ends with the dep-review marker (idempotency and recovery, spec §8).
            final_body = self._sanitize_text(f"{body.rstrip()}\n\n{marker}", expected_marker=marker)
            if not dep.post_comment:
                self._update_ticket(
                    ticket,
                    payload={
                        **(ticket.payload or {}),
                        "verdict": verdict,
                        "dep_review_body": final_body,
                        "posted": False,
                    },
                )
                return PublishResult(
                    PublishOutcome.done,
                    "dep-review verdict recorded locally (post_comment disabled)",
                    branch=cr.source_branch,
                    number=cr.number,
                    head_sha=expected,
                )
            checkpointed = True
            self.provider.submit_change_request_review(
                self.ref,
                cr.number,
                body=final_body,
                expected_head_sha=expected,
                event="comment",
                comments=(),
            )
            self._update_ticket(
                ticket,
                payload={**(ticket.payload or {}), "verdict": verdict, "dep_review_body": final_body, "posted": True},
            )
            if not server_enforced:
                live = self.provider.get_change_request(self.ref, cr.number)
                if live.head_sha != expected:
                    note_body = self._sanitize_text(
                        f"superseded: dependency review was for {expected}, "
                        f"but the current head is {live.head_sha}.",
                        is_title=False,
                    )
                    self.provider.post_change_request_comment(self.ref, cr.number, note_body)
                    return PublishResult(
                        PublishOutcome.superseded,
                        "change request head moved during dep-review submission",
                        branch=cr.source_branch,
                        number=cr.number,
                        head_sha=live.head_sha,
                    )
            return PublishResult(
                PublishOutcome.done,
                "dep-review verdict posted",
                branch=cr.source_branch,
                number=cr.number,
                head_sha=expected,
            )
        except Exception as exc:
            return self._classify_exception(exc, checkpointed=checkpointed)


    # ------------------------------------------------------------------ status report

    _STATUS_REPORT_MARKER_RE = re.compile(
        r"<!--\s*steward:status-report\s+alias=(?P<alias>\S+)\s+seq=(?P<seq>\d+)\s+fp=(?P<fp>[0-9a-f]+)\s*-->"
    )

    def _status_bot_login(self) -> str:
        try:
            return str(self.provider.check_auth().login or "")
        except ProviderError:
            return ""

    def finalize_status_report(self, ticket: Ticket) -> PublishResult:
        """Publish the overview snapshot of one alias (spec 2026-12-31 §6.1)."""
        try:
            payload = ticket.payload or {}
            alias = str(payload.get("alias") or "")
            fingerprint = str(payload.get("fingerprint") or "")
            seq = int(payload.get("seq") or 0)
            snapshot = str(payload.get("snapshot") or "")
            status_cfg = self.config.status_report(alias) if hasattr(self.config, "status_report") else None
            if status_cfg is None:
                return PublishResult(PublishOutcome.needs_human, "unknown status report alias")
            stamp = float(payload.get("claimed_at") or time.time())
            marker = f"<!-- steward:status-report alias={alias} seq={seq} fp={fingerprint[:16]} -->"
            body = self._sanitize_text(snapshot, expected_marker=marker)
            title = self._sanitize_text(status_cfg.issue_title, is_title=True)
            validation = validate_write(
                ValidationContext(
                    operation="status-report",
                    provider=self.provider,
                    repo=self.repo,
                    ref=self.ref,
                    store=self.store,
                    ticket=ticket,
                    config=self.config,
                    outbound_texts={"title": title, "body": body},
                    now=stamp,
                )
            )
            if not validation.ok:
                return self._outcome_for_validation(validation.reasons)
            bot = self._status_bot_login()

            def _is_overview(issue: Issue) -> bool:
                return (
                    bool(bot)
                    and issue.author.casefold() == bot.casefold()
                    and not issue.is_pull_request
                    and f"steward:status-report alias={alias} " in (issue.body or "")
                )

            def _marker_of(issue: Issue) -> tuple[int, str] | None:
                match = self._STATUS_REPORT_MARKER_RE.search(issue.body or "")
                if match is None or match.group("alias") != alias:
                    return None
                return int(match.group("seq")), match.group("fp")

            state = self.store.get_status_report_state(alias) or {}
            number = state.get("overview_issue_number")
            live: Issue | None = None
            if number is None:
                try:
                    candidates = [
                        issue
                        for issue in self.provider.list_open_issues(self.ref, state="all")
                        if _is_overview(issue)
                    ]
                except ProviderError as exc:
                    return PublishResult(
                        PublishOutcome.needs_human,
                        f"overview discovery failed: {type(exc).__name__}: {exc}",
                    )
                if len(candidates) > 1:
                    return PublishResult(
                        PublishOutcome.needs_human, "multiple overview issues carry the alias marker", number=None
                    )
                if candidates:
                    live = candidates[0]
                    number = int(live.number)
                else:
                    created = self.provider.create_issue(self.ref, title=title, body=body)
                    number = int(created.number)
                    self.store.complete_status_report(
                        ticket.work_key,
                        alias=alias,
                        overview_issue_number=number,
                        fingerprint=fingerprint,
                        written_at=_iso_from_epoch(stamp),
                    )
                    return PublishResult(PublishOutcome.done, "overview issue created", number=number)
            if live is None:
                try:
                    live = self.provider.get_issue(self.ref, int(number))
                except ProviderError as exc:
                    return PublishResult(
                        PublishOutcome.needs_human,
                        f"overview issue unreadable: {type(exc).__name__}: {exc}",
                        number=int(number),
                    )
            if not _is_overview(live) or str(live.state or "open").lower() not in {"open", "opened"}:
                return PublishResult(
                    PublishOutcome.needs_human,
                    "overview issue is not an open bot-authored marker issue",
                    number=int(number),
                )
            remote = _marker_of(live)
            if payload.get("recovery"):
                if remote is None or remote[0] < seq:
                    pass  # republish the payload snapshot with the ticket's sequence
                elif remote[0] == seq:
                    if remote[1] != fingerprint[:16]:
                        return PublishResult(
                            PublishOutcome.needs_human,
                            "overview marker digest differs from the ticket snapshot",
                            number=int(number),
                        )
                    self.store.complete_status_report(
                        ticket.work_key,
                        alias=alias,
                        overview_issue_number=int(number),
                        fingerprint=fingerprint,
                        written_at=_iso_from_epoch(stamp),
                    )
                    return PublishResult(PublishOutcome.done, "overview already written", number=int(number))
                else:
                    return PublishResult(
                        PublishOutcome.needs_human,
                        "overview marker sequence is ahead of this ticket",
                        number=int(number),
                    )
            elif remote is not None and remote[0] > seq:
                return PublishResult(
                    PublishOutcome.needs_human,
                    "overview marker sequence is ahead of this ticket",
                    number=int(number),
                )
            self.provider.update_issue_body(self.ref, int(number), body)
            self.store.complete_status_report(
                ticket.work_key,
                alias=alias,
                overview_issue_number=int(number),
                fingerprint=fingerprint,
                written_at=_iso_from_epoch(stamp),
            )
            return PublishResult(PublishOutcome.done, "overview issue updated", number=int(number))
        except Exception as exc:
            return self._classify_exception(exc, checkpointed=False)

    def finalize_status_track(self, ticket: Ticket) -> PublishResult:
        """Open or close one tracking issue (spec 2026-12-31 §6.2)."""
        try:
            payload = ticket.payload or {}
            alias = str(payload.get("alias") or "")
            target_key = str(payload.get("ticket_work_key") or "")
            token = str(payload.get("token") or "")
            operation = str(payload.get("operation") or "")
            seq = int(payload.get("seq") or 0)
            status_cfg = self.config.status_report(alias) if hasattr(self.config, "status_report") else None
            if status_cfg is None:
                return PublishResult(PublishOutcome.needs_human, "unknown status report alias")
            stamp = float(payload.get("claimed_at") or time.time())
            marker = f"<!-- steward:status-track ticket={token} alias={alias} seq={seq} -->"
            if operation == "open":
                title = self._sanitize_text(str(payload.get("title") or ""), is_title=True)
                body = self._sanitize_text(str(payload.get("body") or ""), expected_marker=marker)
                outbound = {"title": title, "body": body}
            else:
                title, body = "", ""
                outbound = {}
            validation = validate_write(
                ValidationContext(
                    operation="status-track",
                    provider=self.provider,
                    repo=self.repo,
                    ref=self.ref,
                    store=self.store,
                    ticket=ticket,
                    config=self.config,
                    outbound_texts=outbound,
                    now=stamp,
                )
            )
            if not validation.ok:
                return self._outcome_for_validation(validation.reasons)
            bot = self._status_bot_login()

            def _matches(issue: Issue, *, level: str = "seq") -> bool:
                body_text = issue.body or ""
                if not (
                    bool(bot)
                    and issue.author.casefold() == bot.casefold()
                    and not issue.is_pull_request
                ):
                    return False
                if level == "seq":
                    return f"steward:status-track ticket={token} alias={alias} seq={seq}" in body_text
                return f"steward:status-track ticket={token} alias={alias}" in body_text

            if operation == "open":
                issue_number = payload.get("issue_number")
                if issue_number is None:
                    try:
                        candidates = [
                            issue
                            for issue in self.provider.list_open_issues(self.ref, state="all")
                            if _matches(issue)
                        ]
                    except ProviderError as exc:
                        return PublishResult(
                            PublishOutcome.needs_human,
                            f"tracking discovery failed: {type(exc).__name__}: {exc}",
                        )
                    if len(candidates) > 1:
                        return PublishResult(PublishOutcome.needs_human, "multiple tracking issues carry the marker")
                    if candidates:
                        issue_number = int(candidates[0].number)
                    else:
                        created = self.provider.create_issue(self.ref, title=title, body=body)
                        issue_number = int(created.number)
                self.store.complete_status_track(
                    ticket.work_key,
                    ticket_work_key=target_key,
                    alias=alias,
                    status_repo_key=self.repo.key,
                    state="open",
                    issue_number=int(issue_number),
                    token=token,
                    sequence=seq,
                )
                return PublishResult(PublishOutcome.done, "tracking issue open", number=int(issue_number))
            if operation == "close":
                row = self.store.get_status_track_state(target_key, alias) or {}
                number = row.get("issue_number")
                if number is not None:
                    try:
                        existing = self.provider.get_issue(self.ref, int(number))
                    except ProviderError as exc:
                        text = str(exc).lower()
                        if "404" not in text and "not found" not in text:
                            return PublishResult(
                                PublishOutcome.needs_human,
                                f"tracking issue unreadable: {type(exc).__name__}: {exc}",
                                number=int(number),
                            )
                    else:
                        if _matches(existing, level="token") and str(existing.state or "open").lower() in {"open", "opened"}:
                            self.provider.close_issue(self.ref, int(number))
                reason = str(payload.get("close_reason") or row.get("close_reason") or "resolved")
                self.store.complete_status_track(
                    ticket.work_key,
                    ticket_work_key=target_key,
                    alias=alias,
                    status_repo_key=self.repo.key,
                    state="closed",
                    close_reason=reason,
                    issue_number=number,
                    token=token,
                    sequence=seq,
                )
                return PublishResult(PublishOutcome.done, "tracking issue closed", number=number)
            return PublishResult(PublishOutcome.needs_human, "unknown status-track operation")
        except Exception as exc:
            return self._classify_exception(exc, checkpointed=False)


    # ------------------------------------------------------------------ status webhook

    def send_status_webhook(
        self,
        *,
        alias: str,
        event_key: str,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Deliver one status webhook event at most once (spec 2026-12-31 §6.8).

        Returns {"ok": bool, "http_status": int | None, "error": str | None}; the
        URL and any configured secret never appear in the returned error.
        """
        import httpx as _httpx

        def _finish(ok: bool, http_status: int | None, error: str | None) -> dict[str, Any]:
            try:
                self.store.finish_status_webhook_event(
                    alias, event_key, delivered=ok, http_status=http_status, error=error
                )
            except Exception:
                pass
            return {"ok": ok, "http_status": http_status, "error": error}

        status_cfg = self.config.status_report(alias) if hasattr(self.config, "status_report") else None
        webhook = getattr(status_cfg, "webhook", None) if status_cfg is not None else None
        if webhook is None:
            return _finish(False, None, "webhook not configured")
        try:
            from steward.status_report import format_status_webhook_request

            request_obj = format_status_webhook_request(payload, webhook.format)
            body = json.dumps(request_obj, ensure_ascii=False, separators=(",", ":"))
            validation = validate_write(
                ValidationContext(
                    operation="status-webhook",
                    provider=self.provider,
                    repo=self.repo,
                    ref=self.ref,
                    store=self.store,
                    config=self.config,
                    outbound_texts={"body": body},
                    status_alias=alias,
                    status_event=event_type,
                )
            )
            if not validation.ok:
                return _finish(False, None, "; ".join(validation.reasons)[:300])
            final_body = self._sanitize_text(body)
        except Exception as exc:
            return _finish(False, None, type(exc).__name__)
        http_status: int | None = None
        error: str | None = None
        try:
            with _httpx.Client(timeout=10.0, follow_redirects=False) as client:
                with client.stream(
                    "POST",
                    webhook.url,
                    content=final_body.encode("utf-8"),
                    headers={"Content-Type": "application/json", "User-Agent": "steward"},
                ) as response:
                    http_status = response.status_code
                    read = 0
                    for chunk in response.iter_bytes():
                        read += len(chunk)
                        if read >= 16384:
                            break
            if http_status is not None and 300 <= http_status < 400:
                error = f"redirect not followed (HTTP {http_status})"
            elif http_status is None or not (200 <= http_status < 300):
                error = f"HTTP {http_status}"
        except Exception as exc:
            error = type(exc).__name__
        return _finish(error is None, http_status, error)


def _iso_from_epoch(epoch: float) -> str:
    return (
        datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )


__all__ = [
    "PublicationRejected",
    "PublishResult",
    "Publisher",
    "parse_dep_review_output",
    "parse_review_output",
]
