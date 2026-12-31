# Release acceptance and publication

The declared release gates are the repository's own CI and release workflows:

- `.github/workflows/ci.yml`
  - `pytest` on Python 3.12 and 3.13 with a PostgreSQL 16 service container (`pytest -q`).
  - `image`: build `containers/Containerfile` (single delivery image), smoke both roles (`pi --version`, `steward --help`, prompt templates load), and push `:canary` on `main`.
  - `podman sandbox`: run `tests/integration` against the built delivery image with real rootless Podman and real git.
  - `e2e-gitea`: live provider leg with a disposable Gitea 1.22.6, including the status-report pass against a disposable private status repository (`run_gitea_status_report`).
  - `e2e-gitlab`: live provider leg with disposable GitLab CE 17.5.2 and a shell runner (non-PR events only).
  - `e2e-github`: live provider leg against a dedicated test repository (owner secret; non-PR events only).
  - `e2e-chart`: install `charts/steward` on kind with the image built in the run and run `steward doctor` (nested rootless Podman, option B).
- `.github/workflows/release.yml`: on a `v*` tag (or manual dispatch), build and push `ghcr.io/omagents/steward:<version>` and `:latest`, and package and push `oci://ghcr.io/omagents/charts/steward:<version>`.
- Website repository `../omagents.github.io`: `zola build`, `python3 build/check_links.py`, `python3 build/test_docs_examples.py`.
- Repository hygiene: `config/steward.example.yaml` validates with placeholder environment values; `steward status` renders a sample overview.

Production `draft-pr` remains gated by the pilot go/no-go checklist in `docs/runbooks/pilot-openstor.md`. That is a deployment prerequisite for enabling writes on real repositories, not a release blocker: the release ships the code, packaging and documentation.

## Publication steps

1. Bump the version in `pyproject.toml`, `src/steward/__init__.py` and `charts/steward/Chart.yaml`; move the `CHANGELOG.md` entries under the dated version heading; update the five README release lines.
2. Push the release commit to `main` and wait for all eight CI jobs to pass.
3. Tag `v<version>` and push the tag; wait for the `release` workflow to succeed.
4. Verify anonymous pulls of the image and the chart, then create the GitHub Release with the chart package asset and highlights.
5. Update the website maturity copy (homepage, topic pages in five languages, contract test) once the release is public, then rebuild and rerun the website checks.

## Acceptance record — v0.2.0 (2026-12-31)

Local gates on the release commit:

- SQLite offline suite: `334 passed, 4 skipped` (skips: live provider E2E, real Podman integration, PostgreSQL-gated tests).
- PostgreSQL 16 (disposable container, cleaned up): `338 passed`.
- Delivery image built from `containers/Containerfile` (`sha256:1ac83eb2c56a…`); both roles smoke-tested (`pi --version` → `1.12.0`, `steward --help`, prompt templates load).
- Real rootless Podman integration: `STEWARD_RUN_SANDBOX_TESTS=1 pytest tests/integration -q` → `1 passed`.
- Live Gitea 1.22.6 (disposable container, cleaned up): `tests/e2e/test_live_providers.py -k gitea` → `2 passed` (provider leg + status-report leg).
- Helm: `helm lint charts/steward` → `0 failed`; `helm template -f tests/e2e/ci/kind-values.yaml` renders.
- Example configuration validates (`configuration valid: 3 provider(s), 1 repositor(y/ies)`); `steward status` sample output reviewed.
- Website checks: `zola build`, `check_links.py`, `test_docs_examples.py` → OK.

CI on `main` and the release workflow results are recorded in the release PR/summary and the GitHub Release for `v0.2.0`.

## Acceptance record — v0.3.0 (2026-12-31)

Scope: status report webhook sink (status-report spec Revision 8, Phase 3).

Local gates on the release commit:

- SQLite offline suite: `361 passed, 4 skipped` (including `tests/test_status_webhook.py`, 27 tests).
- PostgreSQL 16 (disposable container, cleaned up): `365 passed`.
- Delivery image built from `containers/Containerfile` (`sha256:61ab05d3a3b3…`); both roles smoke-tested.
- Real rootless Podman integration: `STEWARD_RUN_SANDBOX_TESTS=1 pytest tests/integration -q` → `1 passed`.
- Live Gitea 1.22.6 (disposable container, cleaned up): `tests/e2e/test_live_providers.py -k gitea` → `2 passed`; the status-report leg delivered real webhook events to a loopback HTTP sink (overview, track open, track close, idle silence, human-close silence, no secret in any payload) and asserted all deliveries recorded as delivered.
- Helm: `helm lint charts/steward` → `0 failed`; `helm template -f tests/e2e/ci/kind-values.yaml` renders.
- Example configuration validates (`configuration valid: 3 provider(s), 1 repositor(y/ies)`).
- Website checks: `zola build`, `check_links.py`, `test_docs_examples.py` → OK.

CI on `main` and the release workflow results are recorded in the release summary and the GitHub Release for `v0.3.0`.

## Acceptance record — v0.3.1 (2026-12-31)

Scope: worker runtime hardening found by the real kimi-flash Gitea rehearsal (parent spec Revision 37).

Local gates on the release commit:

- SQLite offline suite: `371 passed, 4 skipped` (includes 25 sandbox/worker tests and 4 worker-output tests).
- PostgreSQL 16 (disposable container, cleaned up): `375 passed`.
- Delivery image rebuilt from `containers/Containerfile`; both roles smoke-tested; `/run/steward` verified inside the image.
- Real rootless Podman integration: `2 passed` (sandbox isolation/extraction + worker ACL write test).
- Helm: `helm lint charts/steward` clean; `helm template -f tests/e2e/ci/kind-values.yaml` renders.
- Real Gitea 1.22.6 + kimi-flash rehearsal (disposable, cleaned up): issue → Draft PR with correct diff, `test` status → Ready transition, structured review comment, and reply flow all succeeded; details in `docs/runbooks/pilot-openstor.md` §10.

CI on `main` and the release workflow results are recorded in the release summary and the GitHub Release for `v0.3.1`.
