# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- GitHub Actions CI (`.github/workflows/ci.yml`): unprivileged (`permissions: contents: read`, no secrets on pull_request runs) pytest run on Python 3.12 and 3.13 with a PostgreSQL 16 service container so the PostgreSQL store tests execute instead of skipping; a real rootless-podman sandbox job built from the production worker Containerfile; and live-provider E2E jobs for disposable Gitea (service container), GitLab CE with a shell runner (docker compose), and GitHub (owner-configured secret, non-PR events only). Provisioning lives in `tests/e2e/ci/`.
- Initial Steward MVP runtime: provider adapters, scoped model/OSV proxy, sandboxed Pi RPC workers, work-keyed SQLite/PostgreSQL storage, fail-closed Publisher, scanner/reconciler, maintenance/retro flows, orchestrator, CLI, systemd unit, and adversarial/unit test suites.
- Review-driven hardening for provider protocol correctness, outbound payload neutralization, crash recovery, reset/adopt-head authorization, retry backoff, and proxy-token lifecycle.
- Gated live-provider E2E harness for disposable Gitea/GitLab deployments and a private GitHub test repository, including a real GitLab shell-runner pipeline and GitHub Actions/log validation.
- Opt-in dependency-update compatibility review: `dependency_bots` (top-level bot author lists, keyed by provider type) and `repos[].dependency_review` (`enabled`, `authors`, `post_comment`, `groups`, `max_manifest_paths`, `max_manifest_bytes`). For change requests authored by configured bot accounts and touching only dependency manifests/lockfiles, Steward records an evidence-based `compatible` / `incompatible` / `unverifiable` verdict from deterministic alignment and constraint checks. Disabled by default (`enabled: false`; enabling requires `review: true`); `post_comment` defaults to `false`, so the verdict stays on the local ticket. The verdict is advisory only and never approves or merges.

- Initial repository policy and documentation set: `AGENTS.md`, five-language README files, `CONTRIBUTING.md`, `SECURITY.md`, `ROADMAP.md`, issue/PR templates, and code of conduct.
- Approved Steward design spec, implementation plan, and deployment/onboarding/pilot/drycc/retro runbooks.
- Initial Steward overview page on the OmAgents documentation website in English, Simplified Chinese, Japanese, Korean, and Turkish.
- Steward repository links in the OmAgents organization profile and documentation ownership guides.
