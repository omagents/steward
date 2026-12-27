# Roadmap

This roadmap describes the current design-phase plan and evidence-driven candidates, not a promised version schedule. Detailed requirements and acceptance gates live in [`docs/specs/2026-12-27-steward-design.md`](docs/specs/2026-12-27-steward-design.md) and [`docs/plans/2026-12-27-steward-implementation.md`](docs/plans/2026-12-27-steward-implementation.md).

## Current State

- **Design approved:** self-hosted single-machine daemon for GitHub, Gitea, and GitLab using Pi RPC workers in a Podman sandbox and a trusted daemon-side Publisher.
- **Core workflows defined:** issue implementation, `steward:reply` triage, bounded platform-CI repair, green-CI ready transition, trusted PR/MR review, security updates, janitor cleanup, and gated retro learning.
- **Safety model fixed:** untrusted workers never receive SCM or daemon secrets; platform CI stays external; every write passes fresh fail-closed validation; change requests remain draft and require human merge.
- **Runtime not implemented:** implementation begins at Task 1 of the implementation plan.

## Delivery Phases

1. **Phase 0 — safety and state invariants:** config/models/state, default-deny environment, work-key ticket store, crash recovery, and idempotency tests.
2. **Phase 1 — provider contract:** GitHub, Gitea, and GitLab adapters with normalized models, capability probes, pagination/check semantics, and cross-provider contract fixtures.
3. **Phase 2 — openstor MVP:** Podman sandbox, Pi RPC worker, trusted Publisher, waiting-CI reconciliation, deployment/onboarding runbooks, and adversarial acceptance suite.
4. **Phase 3 — maintenance and evolution:** security updates, janitor, retro memory approval, evaluation gates, and gated self-improvement proposals.

No live `draft-pr` writes are permitted until the adversarial acceptance suite in Task 14 passes.

## Evidence-Driven Candidates

- Strengthen crash-recovery and duplicate-work suppression across polls, retries, and interrupted tickets.
- Broaden provider contract tests against live target versions while keeping default tests offline and deterministic.
- Improve operator diagnostics (`doctor`, `validate-config`, ticket/memory operations) without weakening fail-closed behavior.
- Expand evaluation-gated retro proposals and keep prompts/docs/runbooks synchronized across all five website languages.
- Add optional PostgreSQL concurrency/migration coverage only after single-writer SQLite behavior is proven.

## Compatibility and Documentation

User-facing documentation is published at [omagents.github.io](https://omagents.github.io/topics/steward/) in English, Simplified Chinese, Japanese, Korean, and Turkish. Code-coupled specs, plans, and runbooks remain in this repository and must stay synchronized with behavior changes.
