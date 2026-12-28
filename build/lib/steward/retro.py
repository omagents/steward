from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Sequence

from steward.prompts import (
    TEMPLATE_REQUIRED,
    PromptTooLarge,
    build_repo_memory_block,
    load_template,
    render_prompt,
    trim_text,
)
from steward.state import PublishOutcome, RunSummary, make_work_key, protected_paths_touched, transition
from steward.store import Ticket, utcnow


@dataclass
class RetroDecision:
    action: str
    memory: dict[str, Any] | None = None
    summary: str = ""


def parse_retro_output(text: str) -> RetroDecision:
    try:
        payload = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"retro output is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("retro output must be a JSON object")
    extra = set(payload) - {"action", "memory", "summary"}
    if extra:
        raise ValueError(f"retro output has unexpected fields: {', '.join(sorted(extra))}")
    action = payload.get("action")
    if action not in {"memory", "patch", "no_change"}:
        raise ValueError(f"retro action must be memory, patch or no_change: {action!r}")
    memory = payload.get("memory")
    summary = str(payload.get("summary") or "")
    if action == "patch":
        if memory not in (None, {}):
            raise ValueError("retro patch action must not include memory")
        return RetroDecision(action="patch", memory=None, summary=summary)
    if action == "no_change":
        if memory not in (None, {}):
            raise ValueError("retro no_change action must not include memory")
        return RetroDecision(action="no_change", memory=None, summary=summary)
    if not isinstance(memory, dict):
        raise ValueError("retro memory action requires a memory object")
    if not memory.get("content"):
        raise ValueError("retro memory requires non-empty content")
    scope = str(memory.get("scope") or "repo")
    if scope not in {"global", "repo"}:
        raise ValueError("retro memory scope must be global or repo")
    memory = dict(memory)
    memory["scope"] = scope
    memory["content"] = str(memory["content"])
    return RetroDecision(action="memory", memory=memory, summary=summary)


def apply_retro_guard(files: Sequence[str]) -> list[str]:
    rejected: list[str] = []
    for raw_path in files:
        path = str(raw_path).replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        folded = path.casefold()
        segments = folded.split("/")
        if (
            not path
            or folded.startswith("/")
            or any(segment in {"", ".", ".."} for segment in segments)
            or any(ord(ch) < 32 for ch in path)
        ):
            rejected.append(raw_path)
            continue
        if not (folded.startswith("prompts/") or folded.startswith("docs/")):
            rejected.append(raw_path)
            continue
        if protected_paths_touched([path]):
            rejected.append(raw_path)
            continue
        if folded in {"pyproject.toml", "config/steward.example.yaml"} or folded.startswith("config/"):
            rejected.append(raw_path)
            continue
    return rejected


def _history_summary(store: Any, target_repo_key: str) -> str:
    tickets = [
        ticket
        for ticket in store.list_tickets(repo_key=target_repo_key)
        if not ticket.tracking_only
    ]
    tickets.sort(key=lambda ticket: ticket.id if ticket.id is not None else 0, reverse=True)
    lines = []
    for ticket in tickets[:30]:
        lines.append(
            f"- {ticket.created_at or ''} kind={ticket.kind} status={ticket.status} work_key={ticket.work_key}"
        )
    return trim_text("\n".join(lines), 4000, marker="[... earlier history truncated ...]")


def _approved_memory_summary(store: Any, target_repo_key: str) -> str:
    entries = [
        entry
        for entry in store.memory_list(pending=False)
        if entry.approved and (entry.scope == "global" or entry.repo_key == target_repo_key)
    ]
    if not entries:
        return "No approved memory entries."
    rendered = store.memory_render_markdown(entries)
    return trim_text(rendered, 4000, marker="[... memory truncated ...]")


def run_retro_once(
    config: Any,
    providers: Any,
    store: Any,
    workspaces: Any,
    worker: Any,
    publisher: Any,
    *,
    now: float | None = None,
    retry_ticket: Ticket | None = None,
) -> RunSummary:
    summary = RunSummary()
    if not getattr(config.retro, "enabled", False):
        return summary
    try:
        target = config.repo_by_key(config.retro.target_repo)
    except Exception as exc:
        summary.errors.append(f"retro target repository missing: {exc}")
        return summary
    if target.mode == "observe":
        # API-only no-op for emergency global-observe rollback.
        return summary
    if config.agent.sandbox != "podman":
        summary.errors.append("retro requires agent.sandbox: podman")
        return summary
    if not target.required_checks:
        summary.errors.append("retro target requires non-empty required_checks")
        return summary
    now_ts = now if now is not None else time.time()
    period = str(int(now_ts) // (config.retro.interval_days * 86400))
    work_key = retry_ticket.work_key if retry_ticket is not None else make_work_key("retro", target.key, period=period)
    if retry_ticket is None and store.has_work_key(work_key):
        return summary
    summary.scanned += 1
    if retry_ticket is not None:
        ticket = retry_ticket
        period = str((ticket.payload or {}).get("period") or period)
    else:
        ticket = Ticket(
            work_key=work_key,
            provider=target.provider,
            repo_key=target.key,
            kind="retro",
            number=None,
            target_branch="main",
            status="running",
            attempt=0,
            origin_kind="retro",
            payload={"period": period},
        )
        claimed = store.claim(ticket)
        if claimed.outcome != "claimed" or claimed.ticket is None:
            return summary
        ticket = claimed.ticket
        summary.claimed += 1

    def mark_terminal(status: str, reason: str = "") -> None:
        nonlocal ticket
        ticket = store.update(replace(ticket, status=status, checkpoint=status, updated_at=utcnow())) or ticket
        if status == "needs_human":
            summary.needs_human += 1
        elif status in {"done", "waiting_ci"}:
            summary.completed += 1
        if reason:
            summary.errors.append(reason)

    workspace: Path | None = None
    try:
        history = _history_summary(store, target.key)
        memory_summary = _approved_memory_summary(store, target.key)
        values = {
            "repo_url": target.url,
            "history": history,
            "memory_summary": memory_summary,
        }
        try:
            prompt = render_prompt(
                load_template("retro.md"),
                values,
                TEMPLATE_REQUIRED["retro.md"],
                max_bytes=target.max_prompt_bytes,
            )
        except PromptTooLarge as exc:
            mark_terminal("needs_human", f"retro prompt too large: {exc}")
            return summary

        if hasattr(workspaces, "prepare_workspace"):
            workspace = workspaces.prepare_workspace(ticket, target, "", "main")
        elif hasattr(workspaces, "prepare_empty_workspace"):
            workspace = workspaces.prepare_empty_workspace(work_key)
        else:
            workspace = Path(workspaces) / work_key
            workspace.mkdir(parents=True, exist_ok=True)
        artifact_dir = Path(workspace) / "artifacts"
        run_kwargs: dict[str, Any] = {}
        if getattr(worker, "default_env", None) is not None:
            run_kwargs["env"] = worker.default_env
        worker_result = worker.run(workspace, prompt, artifact_dir, **run_kwargs)
        if (
            getattr(worker_result, "timed_out", False)
            or getattr(worker_result, "budget_exceeded", False)
            or int(getattr(worker_result, "exit_code", 1)) != 0
        ):
            mark_terminal("needs_human", "retro worker failed or exceeded budget")
            return summary
        stdout_path = Path(getattr(worker_result, "stdout_path", artifact_dir / "stdout.log"))
        try:
            raw_output = stdout_path.read_text(encoding="utf-8")[: target.max_prompt_bytes]
        except OSError as exc:
            mark_terminal("needs_human", f"retro output unreadable: {exc}")
            return summary
        try:
            decision = parse_retro_output(raw_output)
        except ValueError as exc:
            mark_terminal("needs_human", f"retro output rejected: {exc}")
            return summary

        patch_set = None
        if hasattr(workspaces, "extract_patch"):
            base_sha = getattr(workspaces, "last_base_sha", "HEAD") or "HEAD"
            try:
                patch_set = workspaces.extract_patch(workspace, base_sha)
            except Exception as exc:
                if decision.action == "patch":
                    mark_terminal("needs_human", f"retro patch extraction failed: {exc}")
                    return summary
                patch_set = None
        has_diff = bool(patch_set is not None and getattr(patch_set, "text", "").strip())

        if decision.action == "patch":
            if not has_diff or patch_set is None:
                mark_terminal("needs_human", "retro patch action requires non-empty workspace diff")
                return summary
            rejected = apply_retro_guard(patch_set.files)
            if rejected:
                mark_terminal("needs_human", f"retro guard rejected paths: {', '.join(rejected)}")
                return summary
            if hasattr(publisher, "finalize_retro"):
                result = publisher.finalize_retro(
                    ticket,
                    patch=patch_set,
                    title="Retrospective proposals",
                    body=decision.summary or "Automated retrospective proposal.",
                    commit_message="docs: apply retrospective proposal",
                )
            else:
                result = publisher.finalize_primary(
                    ticket,
                    patch=patch_set,
                    title="Retrospective proposals",
                    body=decision.summary or "Automated retrospective proposal.",
                    commit_message="docs: apply retrospective proposal",
                )
            outcome = result.outcome.value if hasattr(result.outcome, "value") else str(result.outcome)
            status = transition("retro", outcome)
            if outcome == "published":
                target_status = status.value if status is not None else "waiting_ci"
                ticket = store.update(
                    replace(
                        ticket,
                        status=target_status,
                        checkpoint=target_status,
                        cr_number=getattr(result, "number", None),
                        source_branch=getattr(result, "branch", "") or ticket.source_branch,
                        published_head_sha=getattr(result, "head_sha", "") or ticket.published_head_sha,
                        published_at=utcnow() if getattr(result, "head_sha", None) else ticket.published_at,
                        head_sha=getattr(result, "head_sha", "") or ticket.head_sha,
                    )
                ) or ticket
                summary.completed += 1
            elif outcome == "done":
                mark_terminal("done")
            else:
                target_status = status.value if status is not None else "needs_human"
                if target_status == "superseded":
                    target_status = "needs_human"
                mark_terminal(target_status, f"retro publication returned {outcome}: {getattr(result, 'reason', '')}")
            return summary

        if has_diff:
            mark_terminal("needs_human", f"retro {decision.action} action requires an empty workspace diff")
            return summary

        if decision.action == "memory" and decision.memory:
            memory = decision.memory
            existing = [
                entry for entry in store.memory_list() if entry.source_ticket == work_key
            ]
            if not existing:
                scope = memory.get("scope", "repo")
                repo_key = "" if scope == "global" else str(memory.get("repo_key") or target.key)
                tags = memory.get("tags") or ()
                if isinstance(tags, str):
                    tags = (tags,)
                store.memory_add(
                    scope=scope,
                    provider=target.provider,
                    repo_key=repo_key,
                    kind=str(memory.get("kind") or "retro"),
                    content=str(memory["content"]),
                    tags=tuple(str(tag) for tag in tags),
                    source_ticket=work_key,
                    confidence=float(memory.get("confidence") or 1.0),
                    approved=False,
                )
        mark_terminal("done")
        return summary
    except Exception as exc:
        try:
            mark_terminal("needs_human", f"retro failed: {exc}")
        except Exception:
            summary.errors.append(f"retro failed: {exc}")
        return summary


__all__ = [
    "RetroDecision",
    "apply_retro_guard",
    "parse_retro_output",
    "run_retro_once",
]
