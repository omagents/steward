from __future__ import annotations

import os

import pytest

from tests.e2e.live_provider_smoke import run_gitea, run_gitea_status_report, run_github, run_gitlab

pytestmark = pytest.mark.skipif(
    os.environ.get("STEWARD_RUN_PROVIDER_E2E") != "1",
    reason="live provider E2E requires STEWARD_RUN_PROVIDER_E2E=1 and disposable services/repositories",
)


def test_live_gitea_provider():
    if not os.environ.get("STEWARD_E2E_GITEA_TOKEN"):
        pytest.skip("Gitea E2E environment not configured")
    result = run_gitea()
    assert result["checks"] == "pass"


def test_live_gitea_status_report():
    if not os.environ.get("STEWARD_E2E_GITEA_STATUS_REPO"):
        pytest.skip("Gitea status-report E2E environment not configured")
    result = run_gitea_status_report()
    assert result["checks"] == "pass"


def test_live_gitlab_provider():
    if not os.environ.get("STEWARD_E2E_GITLAB_TOKEN"):
        pytest.skip("GitLab E2E environment not configured")
    result = run_gitlab()
    assert result["checks"] == "pass"


def test_live_github_provider():
    if not os.environ.get("GITHUB_TOKEN") or not os.environ.get("STEWARD_E2E_GITHUB_REPO"):
        pytest.skip("GitHub E2E environment not configured")
    result = run_github()
    assert result["checks"] == "pass"
    assert result["log"] is True
