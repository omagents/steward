# Live provider E2E

- `live_provider_smoke.py`: standalone real-API/CI harness for disposable Gitea, GitLab CE (+ shell runner), and GitHub repositories.
- `test_live_providers.py`: pytest wrapper, skipped unless `STEWARD_RUN_PROVIDER_E2E=1` and provider env vars are configured.

Read `docs/runbooks/provider-e2e.md` before running. These tests create real issues, branches, PRs/MRs, comments and CI jobs. Never point them at production repositories.

Quick run:

```bash
STEWARD_E2E_PROVIDERS=gitea,gitlab,github \
PYTHONPATH=src .omagents/venv/bin/python tests/e2e/live_provider_smoke.py
```

In GitHub Actions, `.github/workflows/ci.yml` runs each provider leg as its own job; `ci/` holds the disposable-service provisioning (`provision-gitea.sh`, `provision-gitlab.sh`, `docker-compose.gitlab.yaml`). See `docs/runbooks/provider-e2e.md` → “在 GitHub Actions 中运行”.
