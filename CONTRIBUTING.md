# Contributing to Steward

Thanks for your interest in contributing. Steward is a self-hosted multi-repository maintenance agent for GitHub, Gitea, and GitLab. It is designed to run Pi workers in an untrusted sandbox while a trusted daemon-side Publisher performs all repository writes.

## Current Project State

The repository currently contains the approved design spec, implementation plan, and operational runbooks. Runtime code has not been implemented yet. Implementation starts from **Task 1** in [`docs/plans/2026-12-27-steward-implementation.md`](docs/plans/2026-12-27-steward-implementation.md).

Until the implementation tasks land, contributions should focus on documentation consistency, plan/spec review, and website synchronization. Do not present planned behavior as implemented.

## Development Setup (after implementation begins)

The implementation plan targets Python 3.12 and uses `httpx`, `PyYAML`, `SQLAlchemy`, optional `psycopg` (PostgreSQL extra), optional `PyJWT[crypto]` (GitHub App extra), stdlib `sqlite3`, `git`, Pi JSON-RPC, `podman` for worker sandboxing, and `pytest`.

Task 1 creates `pyproject.toml` and the initial package layout. After it exists, install the development dependencies in a virtual environment and run the test suite as specified by the project metadata. Keep tests deterministic and offline unless a task explicitly defines a live verification step.

## Project Structure

```text
steward/
├── docs/
│   ├── specs/2026-12-27-steward-design.md
│   ├── plans/2026-12-27-steward-implementation.md
│   └── runbooks/
├── .github/
├── AGENTS.md
├── CHANGELOG.md
├── CONTRIBUTING.md
├── README.md (plus zh-cn, ja, ko, tr translations)
├── ROADMAP.md
└── SECURITY.md
```

The planned runtime layout (`src/steward/`, `providers/`, `containers/worker/`, `prompts/`, `tests/`) is defined in the implementation plan.

## Safety and Review Rules

Read [`AGENTS.md`](AGENTS.md) and the design spec's non-negotiable safety invariants before changing any behavior. In particular:

- **Untrusted worker, trusted publisher:** workers must never receive SCM tokens, daemon secrets, real model credentials, or host-loopback internet.
- **No repository CI execution by Steward:** platform CI remains external; Steward only reads results and logs.
- **Fail closed:** authorization, head, diff, label, and sanitization checks must fail closed. Do not weaken a safety invariant to make a test pass.
- **Draft only:** Steward never approves or merges; it only publishes draft change requests and transitions ready when fresh required checks pass.
- **Work keys and recovery:** preserve deterministic idempotency, stable work keys, and crash reconciliation.
- **Retro boundaries:** retro may propose prompts/docs changes and pending memory only; it cannot modify core code, tests/evaluators, CI configuration, credentials, sandbox/security settings, or repository modes.

## Documentation Changes

- Update `README.md`, `README.zh-cn.md`, `README.ja.md`, `README.ko.md`, and `README.tr.md` together in the same change.
- Update `AGENTS.md` when structure, conventions, or safety boundaries change.
- Add user-visible changes to `CHANGELOG.md`.
- Update affected `docs/specs/`, `docs/plans/`, and `docs/runbooks/` files with code.
- User-facing documentation also lives in the sibling `omagents/omagents.github.io` repository. Update the matching Steward topic in all five languages together with behavior/configuration changes, following that repository's `AGENTS.md`.
- Keep agent-facing text (code, comments, logs, prompts, tests) in English; localized user documentation follows the five-language rule.

## Submitting Changes

1. Create a focused branch.
2. Make minimal, scoped changes with tests where implementation exists.
3. Run the applicable checks and record actual results; report unrun checks as "not verified".
4. Update all affected README translations, runbooks, changelog, and website pages.
5. Review the complete diff, then open a pull request with verification output and any unconfirmed environments clearly identified.

## Reporting Issues

Use [GitHub Issues](https://github.com/omagents/steward/issues) to report bugs or request features. Include the relevant Steward version/commit, provider type and version, configuration shape with secrets redacted, and reproduction steps.

## License

MIT. See [LICENSE](LICENSE).
