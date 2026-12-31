# AGENTS.md

> This file gives AI agents the context they need to work on Steward.
> Read this before making any changes.

## What Is This Project?

Steward is a self-hosted, single-machine, multi-repository maintenance agent for GitHub, Gitea, and GitLab. It is configured with provider URLs, provider types, tokens, and an explicit repository allowlist. Pi is the worker runtime for all agent work.

Steward covers:

1. Issue → draft change request (PR/MR) implementation.
2. Automatic issue reply/triage without code changes (`steward:reply`).
3. Failed platform CI detection → bounded fix loop → push to the same change-request branch.
4. Green platform CI → ready-for-review transition.
5. Trusted change-request review with structured findings, never approval or merge.
6. Security-update analysis and verified remediation.
7. Periodic small refactors / anti-AI-slop cleanup.
8. Reviewed retro memory and gated self-improvement proposals.

**Steward never integrates or runs repository CI.** Repository CI runs on the git platform after branch/PR push. Steward only reads check/pipeline results and logs through platform APIs.

## Project Status

The MVP implementation (Tasks 1–14) now exists in this repository: config/models/state, provider adapters, HTTP/egress proxy, SQLite/PostgreSQL store, prompts/memory, scanner/reconciler, sandbox/Pi RPC workspace, trusted Publisher, maintenance/retro, orchestrator/CLI, and test suite (including the adversarial suite and gated real Podman integration test). Task 20 adds the single delivery image `ghcr.io/omagents/steward` (daemon + worker roles), the Helm chart `charts/steward`, `deploy/compose/docker-compose.yaml`, and the release workflow; the systemd unit is retired. `pip install -e .` is a developer workflow only, never a deployment path, and the chart is built only on release (ordinary pushes to `main` publish only the `:canary` image).

Beyond the MVP, dependency-update compatibility review (`docs/specs/2026-12-28-dependency-review-design.md`) and status reports (`docs/specs/2026-12-31-status-report-design.md`, Phases 0–2) are implemented. Production `draft-pr` writes still require the adversarial acceptance suite and the pilot go/no-go checklist in `docs/runbooks/pilot-openstor.md`. Keep the website and README status accurate.

## Documentation Ownership

User-facing documentation for the OmAgents project family — including Steward installation, configuration, deployment, repository onboarding, operating guidance, and safety boundaries — lives in the sibling `omagents/omagents.github.io` repository (`content/topics/`), built into [omagents.github.io](https://omagents.github.io). The Steward page is published in English, Simplified Chinese, Japanese, Korean, and Turkish.

This repository keeps code-coupled documents: the five root READMEs (`README.md`, `README.zh-cn.md`, `README.ja.md`, `README.ko.md`, `README.tr.md`), `AGENTS.md`, `SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, `ROADMAP.md`, `LICENSE`, and the detailed specs/plans/runbooks under `docs/`.

When a change alters user-visible behavior, configuration, compatibility, safety limits, deployment procedure, or design:

1. Update the code-coupled design/plan/runbook documents in this repository together with the code.
2. Update the matching Steward topic in `../omagents.github.io` in all five languages (`content/topics/steward.md`, `zh-cn-steward.md`, `ja-steward.md`, `ko-steward.md`, `tr-steward.md`) and `_data/nav.yml` when navigation changes.
3. Update root README files in all five languages in the same change.
4. Update family-level repository tables/profiles in the sibling `../omagents` and `../.github` repositories when project scope, repository roles, or links change.

During development the OmAgents repositories are checked out side by side:

```
../
├── .github/              # Organization profile, brand assets, repository social-preview cards
├── omagents/             # Multi-host toolkit and OmAgents project conventions
├── omagents.github.io/   # User-facing documentation website (Zola, five languages)
└── steward/              # This repository
```

`../omagents.github.io/AGENTS.md` governs website language, authoring, and build-verification rules (`zola build`, `python3 build/check_links.py`, `python3 build/test_docs_examples.py`). `../omagents/AGENTS.md` governs the shared OmAgents conventions and host toolkit contracts.

## Architecture

```
steward daemon (delivery image, uid 10001, nested rootless podman)
├── Config + secret resolver
├── SCMProvider adapters: GitHub | Gitea | GitLab | future
├── Scanner + per-repo error isolation
├── Work-keyed ticket store: SQLite (default) | PostgreSQL
├── Waiting-CI reconciler + crash recovery
├── Untrusted task workspaces
│   └── Pi RPC workers in sandbox (no SCM token, no daemon state)
├── Memory store (approved entries only for prompt injection)
├── Publisher (daemon-owned fresh clone)
│   ├── fresh authorization/head/diff validation
│   ├── patch application with hooks disabled
│   └── provider write APIs
└── Maintenance: security, janitor, retro
```

Target repositories retain native CI. Steward is a Python 3.12 daemon using `httpx`, `PyYAML`, `SQLAlchemy`, optional `psycopg` for PostgreSQL, optional `PyJWT[crypto]` for GitHub App auth, stdlib `sqlite3`, `git`, Pi JSON-RPC (`pi --mode rpc`), and `podman` for untrusted workers. It is distributed as the single image `ghcr.io/omagents/steward` (daemon and worker roles in one artifact) and deployed only through the Helm chart `charts/steward` or `deploy/compose/docker-compose.yaml`; the daemon runs as uid 10001 and launches untrusted workers with nested rootless Podman inside its own container (design spec option B), which requires the option-B security context documented in the chart and compose files.

## Non-Negotiable Safety Invariants

These invariants are defined in full in `docs/specs/2026-12-27-steward-design.md` §2 and take precedence over every workflow description. Never weaken them for convenience:

1. **Untrusted worker, trusted publisher.** Workers and repository-facing helpers get no SCM tokens and no daemon secrets. Only the daemon-side Publisher pushes or calls write APIs.
2. **No host Git in worker-controlled checkouts.** Worker-side Git commands run inside the sandbox; Publisher applies only re-parsed, validated patch text in a fresh daemon-owned clone.
3. **Default-deny execution environment.** Workers receive only explicit minimal environment values and a role-scoped short-lived proxy token; real model/SCM credentials stay daemon-side.
4. **HTTPS and credential-safe transport.** Non-loopback providers require HTTPS; authenticated requests never forward credentials across redirects.
5. **Authorization at selection and publication.** `steward:ready`/`steward:reply` labels require a verified repository writer/maintainer and unmodified issue content by non-writers after the label event. Automatic review/ci-fix/ready on `steward/` branches require a matching local ticket and current head equal to the last Steward-published or explicitly adopted head. Forks are excluded.
6. **Fail-closed publication validator.** Every push, ready transition, review, reply, and label mutation passes fresh operation-scoped validation. Uncertainty, stale heads, invalid diffs, missing logs, or unavailable scanners stop automation.
7. **Draft only, human merge.** Agent change requests stay draft until fresh platform checks are green and the ready validator passes. Steward never approves or merges.
8. **Deterministic idempotency and recovery.** Stable work keys, total transitions, and startup reconciliation prevent duplicate external side effects after retries or crashes.
9. **Memory is data, not authority.** Retro memory is `approved=false` by default and is never injected into prompts without human approval.
10. **Self-improvement cannot weaken gates.** Retro may propose prompt/docs changes and pending memory only; it may not edit core code, tests/evaluators, CI files, credentials, sandbox/security settings, or repository modes.
11. **CI secrets, job tokens, and release surfaces require platform-side gates.** Same-repository `steward/*` branches and draft CRs run only unprivileged checks with read-only job token permissions; secret-bearing jobs are human-approved and listed in `approval_gated_checks`; release tags and protected branches are platform-protected.
12. **Outbound content is sanitized and command-neutralized.** Final assembled provider payloads pass secret detection, fixed-point Steward marker stripping/assertion, and provider-aware quick-action/chat-ops neutralization before any API write.

Additional operating rules:

- `observe` is API-only and performs no provider/Git/label/comment/review writes. It never clones repositories or runs repository tooling.
- `draft-pr` requires `sandbox: podman`. `process` is only for unit tests and all-repos-observe; there is no production process-mode write opt-in.
- MVP execution is sequential; there is no `max_parallel_tasks` setting and no vector database.
- Secrets never appear in logs, prompts, argv, git remotes, database payloads, outbound bodies, or worker environments. Do not filter by secret-name heuristics.
- `needs_human` and non-retryable `failed` tickets never auto-rerun without an explicit operator reset.
- Match upstream API contracts and fail closed. Do not infer green from incomplete checks, and do not rewrite approved technical decisions without an explicit revision and owner approval.

## Project Structure

Current repository (design phase):

```
steward/
├── .github/
│   ├── CODE_OF_CONDUCT.md
│   ├── ISSUE_TEMPLATE/
│   ├── PULL_REQUEST_TEMPLATE.md
│   └── workflows/
│       ├── ci.yml             # Unprivileged dev CI: pytest 3.12/3.13 + PostgreSQL; delivery image build (:canary on main only); real-podman sandbox; kind chart E2E (option B); disposable Gitea/GitLab/GitHub live E2E (tests/e2e/ci/)
│       └── release.yml        # Tag v* or manual dispatch only: image :<version>/:latest + chart OCI artifact ghcr.io/omagents/charts/steward
├── docs/
│   ├── specs/2026-12-27-steward-design.md
│   ├── plans/2026-12-27-steward-implementation.md
│   └── runbooks/
│       ├── deployment.md
│       ├── onboarding-repo.md
│       ├── release.md
│       ├── pilot-openstor.md
│       ├── drycc-local.md
│       ├── retro-and-evolution.md
│       └── provider-e2e.md
├── AGENTS.md
├── CHANGELOG.md
├── CONTRIBUTING.md
├── LICENSE
├── README.md / README.zh-cn.md / README.ja.md / README.ko.md / README.tr.md
├── ROADMAP.md
├── SECURITY.md
├── charts/steward/            # Helm chart: values, deployment, configmap, secret, pvc, serviceaccount
├── deploy/compose/docker-compose.yaml  # docker compose delivery (same image)
└── containers/                # Containerfile (single delivery image, daemon + worker roles) + forwarder.sh
```

Planned implementation layout is defined in `docs/plans/2026-12-27-steward-implementation.md` §File Structure: `src/steward/` modules, `providers/` adapters, `containers/` (single delivery image + `forwarder.sh`), `charts/steward/`, `deploy/compose/docker-compose.yaml`, `prompts/`, `config/steward.example.yaml`, `pyproject.toml`, and `tests/`. Treat that plan as the source of truth for module names and task boundaries.

## Development and Verification

Current verification for this design-only repository:

- Review documentation consistency across all five README languages, `AGENTS.md`, `CHANGELOG.md`, and affected specs/plans/runbooks.
- When changing the website checkout, follow `../omagents.github.io/AGENTS.md` and run its checks (`zola build`, `python3 build/check_links.py`, `python3 build/test_docs_examples.py`); if a check cannot run, report it as "not verified", never as "passed".

Once implementation starts:

- Python >= 3.12. Follow Task 1 to create `pyproject.toml`, then add tests before or with implementation code.
- Run `pytest` for the implemented surface and any task-specific commands in the implementation plan; do not claim tests passed without executing them.
- Keep provider/fixture tests deterministic and offline unless a task explicitly defines a live verification step.
- Record actual verification evidence, including unverified platforms or environments, in the change or PR.

## Documentation Changes

- Update `README.md`, `README.zh-cn.md`, `README.ja.md`, `README.ko.md`, and `README.tr.md` together. Preserve exact configuration semantics; translations must not add capabilities that the English canonical README does not state.
- Add an entry under `[Unreleased]` in `CHANGELOG.md` for user-visible behavior, configuration, compatibility, security, or deployment changes.
- Keep `docs/specs/` and `docs/plans/` code-coupled and accurate. Update runbooks whenever configuration, CLI behavior, deployment, or rollback steps change.
- Keep the website's Steward topic aligned in all five languages and update `_data/nav.yml` when adding or renaming localized slugs.
- Update `AGENTS.md` when project structure, conventions, or safety boundaries change.
- Preserve exact user-facing commands and support statements; do not add TODO translation fallback markers unless a translation genuinely cannot be completed.
- Keep agent-facing prompts, code, comments, identifiers, logs, tests, and docs in English; localized user documentation follows the five-language README rule.

## Git and Release Policy

- Use focused changes and conventional commit messages (for example `docs:`, `feat:`, `fix:`, `refactor:`, `chore:`).
- Never push to a repository default branch from Steward at runtime; Steward only pushes `steward/` branches and opens draft CRs.
- Versioning, tags, pushes, GitHub releases, and publication require explicit user authorization.
- Runbook commands that mutate provider state or local state must keep fail-closed behavior and operator confirmation steps. Do not document destructive shortcuts.

## Common Mistakes to Avoid

1. **Don't claim implemented features.** The repository is currently design-phase; runtime modules and tests in the plan do not exist yet.
2. **Don't let Steward run repository CI.** Platform CI is external and read-only to Steward.
3. **Don't relax fail-closed invariants or authorization checks to make a test pass.** Fix the implementation or add a documented, owner-approved spec revision.
4. **Don't give workers SCM credentials, daemon state, real model keys, or host-loopback internet.**
5. **Don't use process sandbox mode for production writes.**
6. **Don't change README.md without updating all five language versions.**
7. **Don't update user-facing behavior only here.** Link the corresponding website documentation in all five languages in the same change.
8. **Don't rewrite approved specs/plans casually.** Treat revisions and safety constraints as reviewed decisions.
9. **Don't leave stale documentation.** If configuration keys, CLI commands, provider limitations, or runbook steps change, update every affected README, runbook, website page, and plan/test reference.
10. **Don't introduce a second agent loop or let Pi host config leak into workers.** Pi RPC runs with pinned, verified flags and no auto-loaded repository context files.
11. **Don't deploy Steward with pip or systemd.** `pip install -e .` is a developer workflow only; production deployments are the image `ghcr.io/omagents/steward` via the Helm chart `charts/steward` or `deploy/compose/docker-compose.yaml`. The daemon needs the option-B security context (`allowPrivilegeEscalation: true`, `SYS_ADMIN`, unconfined seccomp) for nested rootless Podman; do not tighten it in values or compose overrides.
12. **Don't build or publish the chart outside a release.** Charts are built only by `.github/workflows/release.yml` (tag `v*` or manual dispatch), which also pushes the versioned image; ordinary pushes to `main` publish only `ghcr.io/omagents/steward:canary`.

## Repository Family

- [`omagents/omagents`](https://github.com/omagents/omagents) — Multi-host toolkit and shared Core package conventions.
- [`omagents/omagents.github.io`](https://github.com/omagents/omagents.github.io) — User-facing documentation website (English, Simplified Chinese, Japanese, Korean, Turkish).
- [`omagents/.github`](https://github.com/omagents/.github) — Organization profile, brand assets, and repository social-preview cards.
- [`omagents/steward`](https://github.com/omagents/steward) — This repository.

## License

MIT. See [LICENSE](LICENSE).
