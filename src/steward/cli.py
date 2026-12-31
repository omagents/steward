from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Sequence

from steward.config import Config, ConfigError, load_config
from steward.orchestrator import StewardDaemon, WriterLockError, acquire_lock
from steward.providers.registry import create_provider
from steward.publish import Publisher
from steward.retro import run_retro_once
from steward.sandbox import ProcessRunner
from steward.state import make_work_key
from steward.store import Store, StoreMigrationError, Ticket, create_store


def _load(args: argparse.Namespace) -> Config:
    return load_config(args.config, env=dict(os.environ))


def _provider_for(config: Config, repo: Any) -> Any:
    for provider_cfg in config.providers:
        if provider_cfg.name == repo.provider:
            return create_provider(provider_cfg)
    raise ConfigError(f"provider not found for repository {repo.key}")


def cmd_validate_config(args: argparse.Namespace) -> int:
    try:
        config = _load(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    for warning in config.warnings:
        print(f"warning: {warning}")
    print(f"configuration valid: {len(config.providers)} provider(s), {len(config.repos)} repositor(y/ies)")
    return 0


def cmd_db_migrate(args: argparse.Namespace) -> int:
    try:
        config = _load(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    try:
        with acquire_lock(config.server.state_dir):
            store = create_store(config, writer=True)
            try:
                store.migrate()
                status = store.schema_status()
                print(f"schema migrated to version {status.applied_version}")
            finally:
                store.close()
    except (WriterLockError, StoreMigrationError) as exc:
        print(f"migration error: {exc}", file=sys.stderr)
        return 1
    return 0


def doctor_report(
    config: Config,
    *,
    providers: dict[str, Any] | None = None,
    store: Store | None = None,
    runner: Any = None,
    proxy_factory: Any = None,
    env: dict[str, str] | None = None,
) -> tuple[int, list[str]]:
    messages: list[str] = []
    errors: list[str] = []
    warnings: list[str] = []
    for warning in config.warnings:
        warnings.append(warning)
    own_store = store is None
    if store is None:
        try:
            store = create_store(config, writer=False)
        except Exception as exc:
            return 1, [f"storage error: {exc}"]
    try:
        schema_current = False
        try:
            status = store.schema_status()
            if not status.initialized or status.pending_versions:
                errors.append(
                    f"database schema is not migrated: applied={status.applied_version} "
                    f"target={status.target_version} pending={list(status.pending_versions)}; "
                    "run `steward db migrate`"
                )
            else:
                schema_current = True
                messages.append(f"database schema version {status.applied_version} is current")
        except StoreMigrationError as exc:
            errors.append(str(exc))
        provider_map = providers
        if provider_map is None:
            provider_map = {}
            for provider_cfg in config.providers:
                try:
                    provider_map[provider_cfg.name] = create_provider(provider_cfg)
                except Exception as exc:
                    errors.append(f"provider {provider_cfg.name}: {exc}")
        for provider_cfg in config.providers:
            provider = provider_map.get(provider_cfg.name)
            if provider is None:
                continue
            try:
                user = provider.check_auth()
                messages.append(f"provider {provider_cfg.name}: authenticated as {user.login}")
            except Exception as exc:
                errors.append(f"provider {provider_cfg.name} auth failed: {exc}")
        for repo in config.repos:
            if repo.is_status_repo:
                # Status repositories are report sinks; their CI is never probed.
                messages.append(f"repo {repo.key}: status repository (CI probe skipped)")
                if schema_current:
                    try:
                        for ticket in store.list_tickets(repo_key=repo.key):
                            if ticket.kind not in {"status-report", "status-track"}:
                                warnings.append(
                                    f"ticket {ticket.work_key} ({ticket.status}) is orphaned on status repository"
                                )
                    except Exception as exc:
                        warnings.append(f"repo {repo.key}: orphaned ticket scan failed: {exc}")
                continue
            provider_cfg = next((p for p in config.providers if p.name == repo.provider), None)
            provider = provider_map.get(repo.provider)
            if provider is None or provider_cfg is None:
                continue
            try:
                ref = __import__("steward.providers.registry", fromlist=["build_repo_ref"]).build_repo_ref(
                    provider_cfg, repo.url
                )
                probe = provider.probe_repo_capabilities(ref)
                if not probe.get("ok", True):
                    for err in probe.get("errors") or ["capability probe failed"]:
                        errors.append(f"repo {repo.key}: {err}")
                for warning in probe.get("warnings") or []:
                    warnings.append(f"repo {repo.key}: {warning}")
                version = probe.get("version")
                if provider_cfg.min_version and isinstance(version, dict):
                    actual = str(version.get("version") or "")
                    if actual and actual < provider_cfg.min_version:
                        errors.append(
                            f"provider {provider_cfg.name} version {actual} below min_version {provider_cfg.min_version}"
                        )
                messages.append(f"repo {repo.key}: probe completed")
            except Exception as exc:
                errors.append(f"repo {repo.key}: probe failed: {exc}")
        if config.status_reports and schema_current:
            for entry in config.status_reports:
                try:
                    state = store.get_status_report_state(entry.alias) or {}
                except Exception:
                    state = {}
                number = state.get("overview_issue_number")
                if number:
                    messages.append(
                        f"status report {entry.alias}: overview issue #{number}, "
                        f"last written {state.get('last_written_at') or 'never'}"
                    )
                else:
                    messages.append(
                        f"status report {entry.alias}: no overview issue yet (informational)"
                    )
                webhook = getattr(entry, "webhook", None)
                if webhook is not None:
                    messages.append(
                        f"status report {entry.alias}: webhook configured "
                        f"({webhook.format}; events: {', '.join(webhook.events)})"
                    )
                    try:
                        events = store.list_status_webhook_events(entry.alias)
                    except Exception:
                        events = []
                    failed = [event for event in events if event.get("status") == "failed"]
                    for event in failed[:3]:
                        warnings.append(
                            f"status report {entry.alias}: webhook event {event.get('event_key')} "
                            f"failed ({event.get('error') or event.get('http_status') or 'error'})"
                        )
        all_observe_process = all(
            repo.mode == "observe" for repo in config.repos if not repo.is_status_repo
        ) and config.agent.sandbox == "process"
        if all_observe_process:
            messages.append("observe-only process sandbox mode: skipping Podman/Pi smoke checks")
        else:
            doctor_runner = runner if runner is not None else ProcessRunner()
            try:
                result = doctor_runner.run(
                    ["podman", "run", "--rm", "--network=none", config.agent.image, "pi", "--help"],
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                    timeout=60,
                )
                flags = set()
                output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
                import re

                for match in re.finditer(r"--[a-zA-Z0-9-]+", output):
                    flags.add(match.group(0))
                mandatory = {
                    "--mode",
                    "--no-session",
                    "--no-context-files",
                    "--no-extensions",
                    "--no-skills",
                    "--tools",
                }
                missing = mandatory - flags
                if result.returncode != 0:
                    # Report the run failure itself; "flags missing" would be a
                    # misleading diagnosis when no help text was produced at all.
                    detail = output.strip().splitlines()[-1:] or ["no output"]
                    errors.append(
                        f"could not run 'pi --help' inside the pinned image "
                        f"(exit {result.returncode}): {detail[0][:300]}"
                    )
                elif missing:
                    errors.append("pinned Pi image is missing mandatory CLI/isolation flags: " + ", ".join(sorted(missing)))
                else:
                    messages.append("Pi CLI flags verified inside pinned image")
            except Exception as exc:
                errors.append(f"Pi CLI flag verification failed: {exc}")
            try:
                doctor_proxy_path = Path(config.egress_proxy.socket_path).parent / f"egress-doctor-{os.getpid()}.sock"
                from dataclasses import replace as dc_replace

                proxy_cfg = dc_replace(config.egress_proxy, socket_path=str(doctor_proxy_path))
                if proxy_factory is not None:
                    proxy = proxy_factory(proxy_cfg)
                else:
                    from steward.model_proxy import ModelProxy

                    proxy = ModelProxy(
                        proxy_cfg,
                        agent_provider=config.agent.provider,
                        agent_model=config.agent.model,
                        api_protocol=config.agent.api_protocol,
                        token_ttl_seconds=config.agent.proxy_token_ttl_seconds,
                    )
                proxy.start()
                try:
                    token = proxy.issue_token(routes={"model"})
                    proxy.revoke_token(token)
                finally:
                    proxy.stop()
                if doctor_proxy_path.exists():
                    try:
                        doctor_proxy_path.unlink()
                    except OSError:
                        pass
                messages.append("model proxy smoke check passed")
            except Exception as exc:
                errors.append(f"model proxy smoke check failed: {exc}")
        if config.retro.enabled:
            target = next((r for r in config.repos if r.key == config.retro.target_repo), None)
            if target is not None and target.mode == "observe":
                messages.append("retro target is observe: execution is an API-only no-op")
            elif target is not None:
                messages.append(f"retro target {target.key}: ensure required checks run on Draft PRs")
        for warning in warnings:
            messages.append(f"warning: {warning}")
        messages.extend(f"error: {error}" for error in errors)
        return (0 if not errors else 1), messages
    finally:
        if own_store:
            store.close()


def cmd_doctor(args: argparse.Namespace) -> int:
    try:
        config = _load(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    code, messages = doctor_report(config)
    for line in messages:
        print(line)
    return code


def cmd_status(args: argparse.Namespace) -> int:
    """Print the status report for one alias (or all) without writing anything."""
    from steward.status_report import build_alias_report, uncovered_repositories

    try:
        config = _load(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    if not config.status_reports:
        print("status_reports is not configured")
        return 0
    aliases = sorted(e.alias for e in config.status_reports)
    if args.alias:
        if args.alias not in aliases:
            print(f"unknown status report alias {args.alias!r}; configured: {', '.join(aliases)}", file=sys.stderr)
            return 2
        aliases = [args.alias]
    try:
        store = create_store(config, writer=False)
        try:
            schema = store.schema_status()
            if not schema.initialized or schema.pending_versions:
                print(
                    f"database schema pending migrations {list(schema.pending_versions)}; run `steward db migrate`",
                    file=sys.stderr,
                )
                return 1
            all_tracks = store.list_all_status_track_state()
            orphan_aliases = sorted(
                {str(row["alias"]) for row in all_tracks if str(row["alias"]) not in aliases and row.get("state") == "open"}
            )
            if args.json:
                payload = []
                for alias in aliases:
                    _fp, _body, data = build_alias_report(config, store, alias)
                    data["uncovered"] = uncovered_repositories(config, alias)
                    state = store.get_status_report_state(alias) or {}
                    data["retired_issues"] = state.get("retired_issues") or []
                    entry = config.status_report(alias)
                    webhook = getattr(entry, "webhook", None) if entry is not None else None
                    data["webhook"] = (
                        {"format": webhook.format, "events": list(webhook.events)}
                        if webhook is not None
                        else None
                    )
                    data["webhook_events"] = store.list_status_webhook_events(alias)
                    data["orphaned_tracking_issues"] = [
                        {"alias": row["alias"], "ticket_work_key": row["ticket_work_key"], "issue_number": row.get("issue_number")}
                        for row in all_tracks
                        if row.get("state") == "open" and (row["alias"] in orphan_aliases)
                    ]
                    payload.append(data)
                print(json.dumps(payload, indent=2, sort_keys=True))
                return 0
            for index, alias in enumerate(aliases):
                if index:
                    print()
                fp, body, _data = build_alias_report(config, store, alias)
                print(body, end="")
                print(f"fingerprint: {fp}")
                uncovered = uncovered_repositories(config, alias)
                if uncovered:
                    print("uncovered (not in the issue body): " + ", ".join(uncovered))
                state = store.get_status_report_state(alias) or {}
                retired = state.get("retired_issues") or []
                if retired:
                    print("retired issues (manual cleanup): " + ", ".join(f"#{n}" for n in retired))
                entry = config.status_report(alias)
                webhook = getattr(entry, "webhook", None) if entry is not None else None
                if webhook is not None:
                    print(
                        f"webhook: {webhook.format} (events: {', '.join(webhook.events)})"
                    )
                    for event in store.list_status_webhook_events(alias):
                        if event.get("status") == "failed":
                            reason = event.get("error") or (
                                f"HTTP {event.get('http_status')}" if event.get("http_status") else "error"
                            )
                            print(f"webhook delivery failed: {event.get('event_key')} ({reason})")
            if orphan_aliases:
                print("orphaned tracking issues (alias not configured; manual cleanup):")
                for row in all_tracks:
                    if str(row["alias"]) in orphan_aliases and row.get("state") == "open":
                        print(
                            f"- alias {row['alias']} ticket {row['ticket_work_key']} issue #{row.get('issue_number')}"
                        )
            return 0
        finally:
            store.close()
    except StoreMigrationError as exc:
        print(f"status error: {exc}", file=sys.stderr)
        return 1


def cmd_scan(args: argparse.Namespace) -> int:
    try:
        config = _load(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    kinds = {args.kind} if args.kind else None
    try:
        store = create_store(config, writer=False)
        try:
            status = store.schema_status()
            if not status.initialized or status.pending_versions:
                print(
                    f"database schema pending migrations {list(status.pending_versions)}; run `steward db migrate`",
                    file=sys.stderr,
                )
                return 1
            daemon = StewardDaemon(config, store=store)
            try:
                result = daemon.scan(kinds=kinds)
            finally:
                daemon.close()
            print(json.dumps({"items": [item.to_dict() for item in result.items], "errors": result.errors}))
            return 0 if not result.errors else 1
        finally:
            store.close()
    except StoreMigrationError as exc:
        print(f"scan error: {exc}", file=sys.stderr)
        return 1


def cmd_run(args: argparse.Namespace) -> int:
    try:
        config = _load(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    daemon = StewardDaemon(config)
    try:
        if args.once:
            summary = daemon.run_once()
            print(json.dumps(summary.to_dict()))
        else:
            daemon.run_forever()
    except WriterLockError as exc:
        print(f"lock error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"run error: {exc}", file=sys.stderr)
        return 1
    finally:
        daemon.close()
    return 0


def cmd_retro(args: argparse.Namespace) -> int:
    try:
        config = _load(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    if not args.once:
        print("retro requires --once", file=sys.stderr)
        return 2
    daemon = StewardDaemon(config)
    try:
        summary = daemon.run_once(kinds={"retro"})
        print(json.dumps(summary.to_dict()))
    except WriterLockError as exc:
        print(f"lock error: {exc}", file=sys.stderr)
        return 1
    finally:
        daemon.close()
    return 0


def cmd_ticket_list(args: argparse.Namespace) -> int:
    try:
        config = _load(args)
        store = create_store(config, writer=False)
        try:
            tickets = store.list_tickets()
        finally:
            store.close()
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for ticket in tickets:
        label = ticket.status
        if ticket.kind == "security" and (ticket.payload or {}).get("triage_only"):
            label += " triage-only (lockfile update required)"
        if ticket.kind == "dep-review":
            verdict = (ticket.payload or {}).get("verdict")
            label += f" verdict={verdict or '-'} head={ticket.head_sha or '-'}"
        print(
            f"{ticket.work_key}\t{ticket.kind}\t{ticket.status}\t{ticket.status}\t"
            f"attempt={ticket.attempt}\treset={ticket.reset_generation}\t{label}"
        )
    return 0


def _live_cr(config: Config, ticket: Ticket) -> Any | None:
    if ticket.cr_number is None:
        return None
    repo = config.repo_by_key(ticket.repo_key)
    provider = _provider_for(config, repo)
    from steward.providers.registry import build_repo_ref

    provider_cfg = next(p for p in config.providers if p.name == repo.provider)
    ref = build_repo_ref(provider_cfg, repo.url)
    return provider.get_change_request(ref, ticket.cr_number)


def _live_issue(config: Config, ticket: Ticket) -> Any | None:
    if ticket.number is None:
        return None
    repo = config.repo_by_key(ticket.repo_key)
    provider = _provider_for(config, repo)
    from steward.providers.registry import build_repo_ref

    provider_cfg = next(p for p in config.providers if p.name == repo.provider)
    ref = build_repo_ref(provider_cfg, repo.url)
    return provider.get_issue(ref, ticket.number)


def cmd_ticket_reset(args: argparse.Namespace) -> int:
    try:
        config = _load(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    try:
        with acquire_lock(config.server.state_dir):
            store = create_store(config, writer=True)
            try:
                ticket = store.get(args.work_key)
                if ticket is None:
                    print("ticket not found", file=sys.stderr)
                    return 1
                if ticket.status in {"queued", "running", "waiting_ci", "retry_wait", "interrupted"}:
                    print("cannot reset an active ticket", file=sys.stderr)
                    return 1
                plain_reset_allowed = ticket.status in {"needs_human", "failed", "superseded"}
                if ticket.kind == "reply" and ticket.status == "done" and not (ticket.payload or {}).get("request_id"):
                    plain_reset_allowed = True
                reopen = bool(args.reopen_closed_cr)
                cr = _live_cr(config, ticket) if ticket.cr_number is not None else None
                if ticket.cr_number is not None:
                    if cr is not None and (
                        "steward:needs-human" in cr.labels or "steward:skip" in cr.labels
                    ):
                        print("remove steward:needs-human/steward:skip labels before reset", file=sys.stderr)
                        return 1
                    if cr is not None and cr.state != "open":
                        if cr.merged:
                            print("cannot reopen a merged change request", file=sys.stderr)
                            return 1
                        if not reopen:
                            print(
                                "change request is closed; use --reopen-closed-cr on the parent ticket",
                                file=sys.stderr,
                            )
                            return 1
                if ticket.kind in {"issue", "reply"} and ticket.number is not None:
                    issue = _live_issue(config, ticket)
                    if issue is not None and (
                        "steward:needs-human" in issue.labels or "steward:skip" in issue.labels
                    ):
                        print("remove issue stop labels before reset", file=sys.stderr)
                        return 1
                if reopen:
                    if ticket.kind not in {"issue", "janitor", "security"}:
                        print("--reopen-closed-cr requires a parent issue/janitor/security ticket", file=sys.stderr)
                        return 1
                    if cr is None or cr.state != "closed" or cr.merged:
                        print("--reopen-closed-cr requires a live closed and unmerged change request", file=sys.stderr)
                        return 1
                    if ticket.kind == "issue":
                        issue = _live_issue(config, ticket)
                        if issue is None or issue.state not in {"open", "opened"}:
                            print("issue must be open for --reopen-closed-cr", file=sys.stderr)
                            return 1
                        if "steward:skip" in issue.labels or "steward:needs-human" in issue.labels:
                            print("remove issue stop labels before reset", file=sys.stderr)
                            return 1
                if not plain_reset_allowed and not reopen:
                    print("ticket is done; use --reopen-closed-cr to re-implement after a closed-unmerged CR", file=sys.stderr)
                    return 1
                if ticket.cr_number is not None and cr is not None and not reopen:
                    current = store.current_reset_generation(ticket.repo_key, "cr", str(ticket.cr_number))
                    if ticket.cr_reset_generation != current:
                        print("ticket belongs to an earlier reset generation", file=sys.stderr)
                        return 1
                    # require adopt-head when live head differs from last published/adopted head
                    last = store.get_last_published_ticket(ticket.repo_key, cr.number, ticket.source_branch)
                    if (
                        cr.source_branch.startswith("steward/")
                        and last is not None
                        and last.published_head_sha != cr.head_sha
                        and not args.adopt_head
                    ):
                        print("live head differs from published head; pass --adopt-head <sha>", file=sys.stderr)
                        return 1
                if ticket.cr_number is None or reopen:
                    target_id = str(ticket.number or ticket.work_key)
                    current = store.current_reset_generation(
                        ticket.repo_key, ticket.kind, target_id
                    )
                    if ticket.reset_generation != current:
                        print("ticket belongs to an earlier reset generation", file=sys.stderr)
                        return 1
                def _logical_target(candidate):
                    if candidate.kind == "status-report":
                        return ("status-report", (candidate.payload or {}).get("alias"))
                    if candidate.kind == "status-track":
                        payload = candidate.payload or {}
                        return ("status-track", payload.get("alias"), payload.get("token"))
                    return None

                active = []
                for other in store.list_tickets(repo_key=ticket.repo_key):
                    if other.work_key == ticket.work_key:
                        continue
                    if other.status not in {"queued", "running", "waiting_ci", "retry_wait", "interrupted"}:
                        continue
                    if ticket.kind in {"status-report", "status-track"}:
                        same_target = _logical_target(other) == _logical_target(ticket)
                    elif reopen:
                        same_target = (
                            (other.kind == ticket.kind and other.number == ticket.number)
                            or (ticket.cr_number is not None and other.cr_number == ticket.cr_number)
                        )
                    elif ticket.cr_number is not None:
                        same_target = other.cr_number == ticket.cr_number
                    else:
                        same_target = other.kind == ticket.kind and other.number == ticket.number
                    if same_target:
                        active.append(other)
                if active:
                    print("cannot reset while another ticket is active", file=sys.stderr)
                    return 1
                if args.adopt_head:
                    if cr is None or cr.head_sha != args.adopt_head:
                        print("--adopt-head must match live change request head", file=sys.stderr)
                        return 1
                    if cr.source_branch.startswith("steward/") and ticket.cr_number is not None:
                        last = store.get_last_published_ticket(ticket.repo_key, cr.number, cr.source_branch)
                        store.head_adoptions(
                            ticket.repo_key,
                            cr.number,
                            last.published_head_sha if last else ticket.published_head_sha,
                            args.adopt_head,
                            actor=os.environ.get("STEWARD_ACTOR", "operator"),
                            created_at=__import__("steward.store", fromlist=["utcnow"]).utcnow(),
                        )
                if reopen:
                    generation = store.next_reset_generation(
                        ticket.repo_key, ticket.kind, str(ticket.number)
                    )
                    print(f"reset accepted; new generation {generation}")
                    return 0
                if ticket.cr_number is not None and not reopen:
                    generation = store.next_reset_generation(
                        ticket.repo_key, "cr", str(ticket.cr_number)
                    )
                    if cr is not None and cr.draft:
                        last_for_head = store.get_last_published_ticket(
                            ticket.repo_key, cr.number, cr.source_branch
                        )
                        head = (
                            args.adopt_head
                            or (last_for_head.published_head_sha if last_for_head else None)
                            or cr.head_sha
                        )
                        root_kind = ticket.kind if ticket.kind in {"issue", "janitor", "security", "retro"} else (ticket.origin_kind or "issue")
                        if root_kind not in {"issue", "janitor", "security", "retro"}:
                            root_kind = "issue"
                        wait_key = f"ci-wait:{ticket.repo_key}:{cr.number}:{head}:r{generation}"
                        if store.get(wait_key) is None:
                            store.claim(
                                Ticket(
                                    work_key=wait_key,
                                    provider=ticket.provider,
                                    repo_key=ticket.repo_key,
                                    kind=root_kind,
                                    number=ticket.number,
                                    cr_number=cr.number,
                                    source_branch=cr.source_branch,
                                    target_branch=cr.target_branch,
                                    head_sha=head,
                                    published_head_sha=head,
                                    published_at=__import__("steward.store", fromlist=["utcnow"]).utcnow(),
                                    attempt=0,
                                    origin_kind=root_kind,
                                    tracking_only=True,
                                    status="waiting_ci",
                                    cr_reset_generation=generation,
                                )
                            )
                else:
                    target_id = str(ticket.number or ticket.work_key)
                    generation = store.next_reset_generation(ticket.repo_key, ticket.kind, target_id)
                # Clear only needs-human notifications for this logical target
                # (and the closed CR on reopen), including the named ticket.
                for other in store.list_tickets(repo_key=ticket.repo_key):
                    if not other.notification_pending or other.status != "needs_human":
                        continue
                    if ticket.kind in {"status-report", "status-track"}:
                        same_target = other.work_key == ticket.work_key
                    elif reopen:
                        same_target = (
                            (other.kind == ticket.kind and other.number == ticket.number)
                            or (ticket.cr_number is not None and other.cr_number == ticket.cr_number)
                        )
                    elif ticket.cr_number is not None:
                        same_target = other.cr_number == ticket.cr_number
                    else:
                        same_target = other.kind == ticket.kind and other.number == ticket.number
                    if same_target:
                        store.update(replace(other, notification_pending=False))
                print(f"reset accepted; new generation {generation}")
                return 0
            finally:
                store.close()
    except (WriterLockError, StoreMigrationError) as exc:
        print(f"reset error: {exc}", file=sys.stderr)
        return 1


def cmd_ticket_adopt_head(args: argparse.Namespace) -> int:
    try:
        config = _load(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    try:
        with acquire_lock(config.server.state_dir):
            store = create_store(config, writer=True)
            try:
                repo = config.repo_by_key(args.repo)
                provider = _provider_for(config, repo)
                from steward.providers.registry import build_repo_ref

                provider_cfg = next(p for p in config.providers if p.name == repo.provider)
                ref = build_repo_ref(provider_cfg, repo.url)
                cr = provider.get_change_request(ref, args.cr)
                if "steward:needs-human" in cr.labels or "steward:skip" in cr.labels:
                    print("remove steward:needs-human/steward:skip labels before adopt-head", file=sys.stderr)
                    return 1
                if cr.state != "open":
                    print("adopt-head requires an open change request", file=sys.stderr)
                    return 1
                if cr.is_fork or not cr.source_branch.startswith("steward/"):
                    print("adopt-head requires a same-repository steward/ change request", file=sys.stderr)
                    return 1
                if cr.head_sha != args.sha:
                    print("adopt-head SHA does not match live change request head", file=sys.stderr)
                    return 1
                matching = [
                    t
                    for t in store.list_tickets(repo_key=repo.key, cr_number=args.cr)
                    if t.source_branch == cr.source_branch and t.published_head_sha
                ]
                if not matching:
                    print("adopt-head requires an existing Steward-published ticket", file=sys.stderr)
                    return 1
                current_gen = store.current_reset_generation(repo.key, "cr", str(args.cr))
                for t in store.list_tickets(repo_key=repo.key, cr_number=args.cr):
                    if t.tracking_only and t.status in {"waiting_ci", "superseded"}:
                        continue
                    if t.cr_reset_generation != current_gen and current_gen > 0:
                        continue
                    if t.status in {"needs_human", "failed"}:
                        print("adopt-head rejected: current-generation needs_human/failed ticket exists", file=sys.stderr)
                        return 1
                    if t.status in {"queued", "running", "waiting_ci", "retry_wait", "interrupted"}:
                        print("adopt-head rejected: active ticket exists", file=sys.stderr)
                        return 1
                    if t.status == "superseded" and not t.tracking_only and t.kind not in {"ready", "review"}:
                        print("adopt-head rejected: superseded parent/ci-fix ticket exists", file=sys.stderr)
                        return 1
                previous = matching[0].published_head_sha
                adoption_id = store.head_adoptions(
                    repo.key,
                    args.cr,
                    previous,
                    args.sha,
                    actor=os.environ.get("STEWARD_ACTOR", "operator"),
                )
                for tracker in store.list_tickets(repo_key=repo.key, cr_number=args.cr, tracking_only=True):
                    if tracker.status in {"waiting_ci", "superseded"}:
                        store.update(replace(tracker, status="superseded"))
                if cr.draft:
                    wait_key = f"ci-wait:{repo.key}:{args.cr}:{args.sha}:a{adoption_id}"
                    store.claim(
                        Ticket(
                            work_key=wait_key,
                            provider=repo.provider,
                            repo_key=repo.key,
                            kind=matching[0].kind if matching[0].kind in {"issue", "janitor", "security", "retro"} else "issue",
                            number=matching[0].number,
                            cr_number=args.cr,
                            source_branch=cr.source_branch,
                            target_branch=cr.target_branch,
                            head_sha=args.sha,
                            published_head_sha=args.sha,
                            published_at=__import__("steward.store", fromlist=["utcnow"]).utcnow(),
                            attempt=0,
                            origin_kind=matching[0].kind if matching[0].kind in {"issue", "janitor", "security", "retro"} else "issue",
                            tracking_only=True,
                            status="waiting_ci",
                            cr_reset_generation=current_gen,
                        )
                    )
                print(f"adopted head {args.sha}")
                return 0
            finally:
                store.close()
    except Exception as exc:
        print(f"adopt-head error: {exc}", file=sys.stderr)
        return 1


def cmd_memory(args: argparse.Namespace) -> int:
    try:
        config = _load(args)
        store = create_store(config, writer=args.command in {"approve", "reject"})
        try:
            if store.schema_status().pending_versions:
                print("database schema pending migrations; run `steward db migrate`", file=sys.stderr)
                return 1
            if args.command == "search":
                entries = store.memory_search(args.query, repo_key=args.repo or "", limit=args.limit)
            elif args.command == "list":
                entries = store.memory_list(pending=True if args.pending else False)
            elif args.command == "approve":
                with acquire_lock(config.server.state_dir):
                    ok = store.memory_approve(args.id)
                print("approved" if ok else "not found")
                return 0 if ok else 1
            elif args.command == "reject":
                with acquire_lock(config.server.state_dir):
                    ok = store.memory_delete(args.id)
                print("rejected" if ok else "not found")
                return 0 if ok else 1
            elif args.command == "export":
                target = Path(args.dir)
                target.mkdir(parents=True, exist_ok=True)
                entries = store.memory_list()
                (target / "memory.md").write_text(store.memory_render_markdown(entries), encoding="utf-8")
                (target / "memory.json").write_text(
                    json.dumps(
                        [
                            {
                                "id": entry.id,
                                "scope": entry.scope,
                                "provider": entry.provider,
                                "repo_key": entry.repo_key,
                                "kind": entry.kind,
                                "content": entry.content,
                                "tags": list(entry.tags),
                                "source_ticket": entry.source_ticket,
                                "confidence": entry.confidence,
                                "approved": entry.approved,
                            }
                            for entry in entries
                        ],
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                print(f"exported {len(entries)} entries to {target}")
                return 0
            else:
                return 2
            for entry in entries:
                print(f"{entry.id}\t{entry.scope}\t{entry.approved}\t{entry.content}")
            return 0
        finally:
            store.close()
    except Exception as exc:
        print(f"memory error: {exc}", file=sys.stderr)
        return 1


def _add_config_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", default=argparse.SUPPRESS)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="steward")
    parser.add_argument("--config", default=os.environ.get("STEWARD_CONFIG", "config/steward.yaml"))
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("validate-config")
    _add_config_arg(p)
    p.set_defaults(func=cmd_validate_config)

    p = sub.add_parser("db")
    db_sub = p.add_subparsers(dest="db_command", required=True)
    m = db_sub.add_parser("migrate")
    _add_config_arg(m)
    m.set_defaults(func=cmd_db_migrate)

    p = sub.add_parser("doctor")
    _add_config_arg(p)
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("status")
    _add_config_arg(p)
    p.add_argument("--alias")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("scan")
    _add_config_arg(p)
    p.add_argument("--once", action="store_true")
    p.add_argument("--kind", choices=["issue", "reply", "ci-fix", "ready", "review", "dep-review", "janitor", "security", "retro"])
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("run")
    _add_config_arg(p)
    p.add_argument("--once", action="store_true")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("retro")
    _add_config_arg(p)
    p.add_argument("--once", action="store_true")
    p.set_defaults(func=cmd_retro)

    p = sub.add_parser("ticket")
    _add_config_arg(p)
    tsub = p.add_subparsers(dest="ticket_command", required=True)
    tl = tsub.add_parser("list")
    _add_config_arg(tl)
    tl.set_defaults(func=cmd_ticket_list)
    tr = tsub.add_parser("reset")
    _add_config_arg(tr)
    tr.add_argument("--work-key", required=True)
    tr.add_argument("--adopt-head")
    tr.add_argument("--reopen-closed-cr", action="store_true")
    tr.set_defaults(func=cmd_ticket_reset)
    ta = tsub.add_parser("adopt-head")
    _add_config_arg(ta)
    ta.add_argument("--repo", required=True)
    ta.add_argument("--cr", type=int, required=True)
    ta.add_argument("--sha", required=True)
    ta.set_defaults(func=cmd_ticket_adopt_head)

    p = sub.add_parser("memory")
    _add_config_arg(p)
    msub = p.add_subparsers(dest="command", required=True)
    ms = msub.add_parser("search")
    _add_config_arg(ms)
    ms.add_argument("query")
    ms.add_argument("--repo")
    ms.add_argument("--limit", type=int, default=5)
    ms.set_defaults(func=cmd_memory)
    ml = msub.add_parser("list")
    _add_config_arg(ml)
    ml.add_argument("--pending", action="store_true")
    ml.set_defaults(func=cmd_memory)
    ma = msub.add_parser("approve")
    _add_config_arg(ma)
    ma.add_argument("--id", required=True)
    ma.set_defaults(func=cmd_memory)
    mr = msub.add_parser("reject")
    _add_config_arg(mr)
    mr.add_argument("--id", required=True)
    mr.set_defaults(func=cmd_memory)
    me = msub.add_parser("export")
    _add_config_arg(me)
    me.add_argument("--dir", required=True)
    me.set_defaults(func=cmd_memory)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Support global --config both before and after subcommands.
    if not hasattr(args, "config"):
        args.config = os.environ.get("STEWARD_CONFIG", "config/steward.yaml")
    if getattr(args, "command", None) == "memory":
        # memory subparser reuses dest command; preserve config attribute
        pass
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
