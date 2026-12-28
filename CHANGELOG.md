# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Initial Steward MVP runtime: provider adapters, scoped model/OSV proxy, sandboxed Pi RPC workers, work-keyed SQLite/PostgreSQL storage, fail-closed Publisher, scanner/reconciler, maintenance/retro flows, orchestrator, CLI, systemd unit, and adversarial/unit test suites.
- Review-driven hardening for provider protocol correctness, outbound payload neutralization, crash recovery, reset/adopt-head authorization, retry backoff, and proxy-token lifecycle.
- Gated live-provider E2E harness for disposable Gitea/GitLab deployments and a private GitHub test repository, including a real GitLab shell-runner pipeline and GitHub Actions/log validation.

- Initial repository policy and documentation set: `AGENTS.md`, five-language README files, `CONTRIBUTING.md`, `SECURITY.md`, `ROADMAP.md`, issue/PR templates, and code of conduct.
- Approved Steward design spec, implementation plan, and deployment/onboarding/pilot/drycc/retro runbooks.
- Initial Steward overview page on the OmAgents documentation website in English, Simplified Chinese, Japanese, Korean, and Turkish.
- Steward repository links in the OmAgents organization profile and documentation ownership guides.
