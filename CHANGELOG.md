# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.1] - 2026-12-31

### Fixed

- Worker runtime hardening from the real kimi-flash pilot rehearsal on disposable Gitea:
  - delivery image creates `/run/steward` so per-task `home`/`cache`/`tmp` mounts resolve;
  - worker forwarder runs the worker command in the foreground so Pi JSON-RPC stdin is preserved, and podman runs with `-i`;
  - rootless worker workspace and egress socket receive POSIX ACL grants for the mapped worker UID/GID (including a default ACL that survives the generated Pi config), and workspace ACLs are regranted after the models config is written;
  - the host-side podman process keeps the daemon's `HOME`/`XDG_*`/`TMPDIR`, non-secret container environment is passed explicitly while the scoped proxy token stays inherited by name;
  - the fresh per-task `home` is mounted writable because Pi 1.12 creates its own lock/state files there;
  - the Pi RPC client keeps stdin open until `agent_settled` and extracts assistant text from the JSONL event stream instead of publishing raw RPC records (fixes reply/PR/review bodies).

## [0.3.0] - 2026-12-31

### Added

- Status report webhook sink (status-report spec Revision 8, Phase 3): an alias may declare an optional `webhook` (`url` secret reference, `format: slack|json`, `events` subset of `overview`, `track_open`, `track_close`). The daemon posts one message per state change at most once (Migration 4 `status_webhook_events`), built from operator-trusted identifiers and counts only, through the outbound sanitization pipeline with the webhook URL treated as a secret. Egress is daemon-side to the exact configured URL only (https for non-loopback hosts, redirects never followed, 10 s timeout, 16 KiB response cap); workers gain no new route or secret. `steward status` and `steward doctor` show webhook format/events and failed deliveries without the URL; `validate_write(operation="status-webhook")` guards delivery. The Gitea live-provider E2E now delivers real webhook events to a loopback HTTP sink.

## [0.2.0] - 2026-12-31

### Added

- Status report Phase 0 (spec 2026-12-31 §9): `status_reports` configuration with fail-closed validation, `RepoConfig.is_status_repo` and status-repository exclusion from scanners, daemon loops and doctor probes, Migration 3 (`repo_scan_state`, `status_report_state`, `status_track_state`, `tickets.needs_human_reason`), `ScanResult.errors_by_repo`, the currency predicate `ticket_is_current`, the change-detection fingerprint, the overview renderer (untrusted-text redaction pipeline, Markdown/HTML escaping, body budget, links built from configured URLs) and the read-only `steward status` command. No provider writes in this phase.
- Status report Phases 1–2 (spec 2026-12-31 §5–§8): the status pass at the end of a full `steward run` cycle creates or rewrites one overview issue per alias in its dedicated status repository and opens one tracking issue per item that needs a human; tracking issues close when the item no longer needs a human and stay closed after a human closes them. Monotonic per-alias and per-target write sequences, fingerprint-based change detection, `min_interval_seconds` deferral, marker-bound recovery, alias-retarget resets, `steward status` retired/orphaned issue listing, `steward doctor` overview state, `steward ticket reset` logical-target guard for status tickets, and `is_pull_request` on `Issue`. New provider methods `create_issue`, `update_issue_body`, `close_issue` and `list_open_issues(state=)` for GitHub, Gitea and GitLab. Reports are outbound only: Steward never reads comments back. The Gitea live-provider E2E job now also runs the status pass against a disposable private status repository (`tests/e2e/live_provider_smoke.py::run_gitea_status_report`).

## [0.1.0] - 2026-12-31

### Added

- Delivery packaging (design spec Revision 33, deployment model B): the single image `ghcr.io/omagents/steward` (`containers/Containerfile`) that serves both the daemon (Python 3.12 + steward + rootless Podman, uid 10001) and the untrusted worker (Node + Pi + Git + `socat` + the `steward-forwarder` entrypoint); the Helm chart `charts/steward` (published on release as `oci://ghcr.io/omagents/charts/steward:<version>`); and `deploy/compose/docker-compose.yaml`. Both request the option-B security context required for nested rootless Podman inside the daemon container (`runAsNonRoot` uid/gid 10001, `allowPrivilegeEscalation: true`, `seccompProfile: Unconfined`, `capabilities.add: [SYS_ADMIN]`; compose also mounts `/dev/fuse`).
- Release workflow `.github/workflows/release.yml` (git tag `v*` or manual dispatch): builds and pushes `ghcr.io/omagents/steward:<version>` and `:latest` and packages/pushes the chart. Ordinary pushes to `main` publish only `ghcr.io/omagents/steward:canary` through the `image` CI job (pull requests build without pushing).
- Kind-based chart E2E job (`e2e-chart` in `.github/workflows/ci.yml`, non-PR events only): installs the chart with the image built in the same run and runs `steward doctor`, which exercises nested rootless Podman launching the worker image (the Pi RPC smoke).
- GitHub Actions CI (`.github/workflows/ci.yml`): unprivileged (`permissions: contents: read`, no secrets on pull_request runs) pytest run on Python 3.12 and 3.13 with a PostgreSQL 16 service container so the PostgreSQL store tests execute instead of skipping; a real rootless-podman sandbox job built from the production worker Containerfile; and live-provider E2E jobs for disposable Gitea (service container), GitLab CE with a shell runner (docker compose), and GitHub (owner-configured secret, non-PR events only). Provisioning lives in `tests/e2e/ci/`.
- Initial Steward MVP runtime: provider adapters, scoped model/OSV proxy, sandboxed Pi RPC workers, work-keyed SQLite/PostgreSQL storage, fail-closed Publisher, scanner/reconciler, maintenance/retro flows, orchestrator, CLI, systemd unit, and adversarial/unit test suites.
- Review-driven hardening for provider protocol correctness, outbound payload neutralization, crash recovery, reset/adopt-head authorization, retry backoff, and proxy-token lifecycle.
- Gated live-provider E2E harness for disposable Gitea/GitLab deployments and a private GitHub test repository, including a real GitLab shell-runner pipeline and GitHub Actions/log validation.
- Opt-in dependency-update compatibility review: `dependency_bots` (top-level bot author lists, keyed by provider type) and `repos[].dependency_review` (`enabled`, `authors`, `post_comment`, `groups`, `max_manifest_paths`, `max_manifest_bytes`). For change requests authored by configured bot accounts and touching only dependency manifests/lockfiles, Steward records an evidence-based `compatible` / `incompatible` / `unverifiable` verdict from deterministic alignment and constraint checks. Disabled by default (`enabled: false`; enabling requires `review: true`); `post_comment` defaults to `false`, so the verdict stays on the local ticket. The verdict is advisory only and never approves or merges.

### Changed

- Deployment model is now the image + Helm chart + docker compose only. The daemon runs in the delivery image and launches untrusted workers with nested rootless Podman inside its own container (option B); worker container storage lives under `/var/lib/steward` (`XDG_DATA_HOME`). `agent.image` in `steward.yaml` points to the same delivery image (pinned by digest in production), and the daemon needs registry egress to pull it into its nested storage (or a pre-seeded volume). The systemd unit (`templates/systemd/steward.service`) and pip-install-as-deployment are retired; `pip install -e .` remains a developer workflow only. The twelve safety invariants are unchanged.

- Initial repository policy and documentation set: `AGENTS.md`, five-language README files, `CONTRIBUTING.md`, `SECURITY.md`, `ROADMAP.md`, issue/PR templates, and code of conduct.
- Approved Steward design spec, implementation plan, and deployment/onboarding/pilot/drycc/retro runbooks.
- Initial Steward overview page on the OmAgents documentation website in English, Simplified Chinese, Japanese, Korean, and Turkish.
- Steward repository links in the OmAgents organization profile and documentation ownership guides.
