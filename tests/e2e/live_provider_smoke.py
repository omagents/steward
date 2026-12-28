#!/usr/bin/env python3
"""Live, disposable-provider E2E checks for Steward adapters.

Run against explicitly provisioned test services/repositories only. This script
creates real issues, branches, CRs, comments, labels and CI jobs; it never runs
against production repositories. Secrets come from environment variables and
are never printed or placed in Git remotes/argv.

See docs/runbooks/provider-e2e.md for the exact service bootstrap procedure.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

from steward.config import ProviderConfig
from steward.models import ReviewComment
from steward.providers.gitea import GiteaProvider
from steward.providers.github import GitHubProvider
from steward.providers.gitlab import GitLabProvider
from steward.providers.http import HttpxClient
from steward.providers.registry import build_repo_ref

ASKPASS = """#!/bin/sh
case "${1:-}" in
  *Username*|*username*) printf '%s\\n' "${E2E_GIT_USERNAME}" ;;
  *Password*|*password*) printf '%s\\n' "${E2E_GIT_PASSWORD}" ;;
  *) exit 1 ;;
esac
"""


def required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"missing required environment variable: {name}")
    return value


def api_client(url: str, token: str, provider_type: str) -> HttpxClient:
    if provider_type == "github":
        base = "https://api.github.com"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    elif provider_type == "gitea":
        base = url.rstrip("/") + "/api/v1"
        headers = {"Authorization": f"token {token}"}
    elif provider_type == "gitlab":
        base = url.rstrip("/") + "/api/v4"
        headers = {"PRIVATE-TOKEN": token}
    else:
        raise ValueError(provider_type)
    return HttpxClient(base_url=base, headers=headers, secrets=lambda: (token,))


def git_push(
    *,
    url: str,
    username: str,
    password: str,
    branch: str,
    files: dict[str, str],
) -> str:
    with tempfile.TemporaryDirectory(prefix="steward-live-e2e-") as tmp:
        root = Path(tmp)
        askpass = root / "askpass.sh"
        askpass.write_text(ASKPASS, encoding="utf-8")
        askpass.chmod(0o700)
        env = {
            **os.environ,
            "E2E_GIT_USERNAME": username,
            "E2E_GIT_PASSWORD": password,
            "GIT_ASKPASS": str(askpass),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "Steward E2E",
            "GIT_AUTHOR_EMAIL": "steward-e2e@example.invalid",
            "GIT_COMMITTER_NAME": "Steward E2E",
            "GIT_COMMITTER_EMAIL": "steward-e2e@example.invalid",
        }
        repo = root / "repo"

        def run(*args: str, cwd: Path | None = None) -> str:
            result = subprocess.run(
                list(args), cwd=str(cwd) if cwd else None, env=env,
                capture_output=True, text=True, timeout=120,
            )
            if result.returncode:
                raise RuntimeError(f"git command failed: {args[:3]}: {result.stderr[-500:]}")
            return result.stdout.strip()

        run("git", "clone", "--quiet", url, str(repo))
        run("git", "checkout", "-q", "-b", branch, cwd=repo)
        for relative, content in files.items():
            target = repo / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        run("git", "add", "-A", cwd=repo)
        run("git", "commit", "-q", "-m", "test: live provider E2E", cwd=repo)
        run("git", "push", "-q", "-u", "origin", branch, cwd=repo)
        return run("git", "rev-parse", "HEAD", cwd=repo)


def issue_and_label(
    *,
    provider_type: str,
    url: str,
    repo_path: str,
    token: str,
    writer_token: str,
    title: str,
) -> int:
    encoded = repo_path.replace("/", "%2F")
    with httpx.Client(timeout=60) as client:
        if provider_type == "gitea":
            base = url.rstrip("/") + "/api/v1"
            headers = {"Authorization": f"token {token}"}
            writer_headers = {"Authorization": f"token {writer_token}"}
            label_url = f"{base}/repos/{repo_path}/labels"
            existing = client.get(label_url, headers=headers)
            labels = existing.json() if existing.status_code == 200 else []
            label = next((item for item in labels if item.get("name") == "steward:ready"), None)
            if label is None:
                response = client.post(label_url, headers=headers, json={"name": "steward:ready", "color": "#00aa00"})
                response.raise_for_status()
                label = response.json()
            response = client.post(
                f"{base}/repos/{repo_path}/issues", headers=headers,
                json={"title": title, "body": "Disposable provider E2E validation"},
            )
            response.raise_for_status()
            number = response.json()["number"]
            response = client.post(
                f"{base}/repos/{repo_path}/issues/{number}/labels", headers=writer_headers,
                json={"labels": [label["id"]]},
            )
            response.raise_for_status()
            return number
        if provider_type == "gitlab":
            base = url.rstrip("/") + "/api/v4"
            headers = {"PRIVATE-TOKEN": token}
            writer_headers = {"PRIVATE-TOKEN": writer_token}
            project = client.get(f"{base}/projects/{encoded}", headers=headers)
            project.raise_for_status()
            pid = project.json()["id"]
            response = client.post(f"{base}/projects/{pid}/labels", headers=headers, json={"name": "steward:ready", "color": "#00aa00"})
            if response.status_code not in (201, 409):
                response.raise_for_status()
            response = client.post(
                f"{base}/projects/{pid}/issues", headers=headers,
                json={"title": title, "description": "Disposable provider E2E validation"},
            )
            response.raise_for_status()
            number = response.json()["iid"]
            response = client.put(
                f"{base}/projects/{pid}/issues/{number}", headers=writer_headers,
                json={"add_labels": "steward:ready"},
            )
            response.raise_for_status()
            return number
        base = "https://api.github.com"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        response = client.post(f"{base}/repos/{repo_path}/labels", headers=headers, json={"name": "steward:ready", "color": "00aa00"})
        if response.status_code not in (201, 422):
            response.raise_for_status()
        response = client.post(
            f"{base}/repos/{repo_path}/issues", headers=headers,
            json={"title": title, "body": "Disposable provider E2E validation", "labels": ["steward:ready"]},
        )
        response.raise_for_status()
        return response.json()["number"]


def wait_github_actions(repo_path: str, branch: str) -> None:
    run_id = ""
    # Actions registration is asynchronous. Keep this bounded, then let gh's
    # blocking watch command verify the actual run result.
    for _ in range(60):
        run = subprocess.run(
            ["gh", "run", "list", "--repo", repo_path, "--branch", branch, "--limit", "1", "--json", "databaseId", "--jq", ".[0].databaseId"],
            capture_output=True, text=True, timeout=60,
        )
        run_id = run.stdout.strip()
        if run_id:
            break
        time.sleep(1)
    if not run_id:
        raise RuntimeError(f"no GitHub Actions run found for {branch}")
    watched = subprocess.run(
        ["gh", "run", "watch", run_id, "--repo", repo_path, "--exit-status"],
        capture_output=True, text=True, timeout=600,
    )
    if watched.returncode:
        raise RuntimeError(f"GitHub Actions run failed: {watched.stdout[-1000:]}{watched.stderr[-500:]}")


def next_gitlab_job_id(url: str, token: str, repo_path: str) -> int:
    encoded = repo_path.replace("/", "%2F")
    with httpx.Client(base_url=url.rstrip("/") + "/api/v4", headers={"PRIVATE-TOKEN": token}, timeout=60) as client:
        response = client.get(
            f"/projects/{encoded}/jobs",
            params={"per_page": 1, "order_by": "id", "sort": "desc"},
        )
        response.raise_for_status()
        jobs = response.json()
        return (int(jobs[0]["id"]) + 1) if jobs else 1


def wait_gitlab_job(url: str, token: str, repo_path: str, head_sha: str, job_id: int | None = None) -> None:
    encoded = repo_path.replace("/", "%2F")
    if job_id is None:
        raise RuntimeError("wait_gitlab_job requires the job id allocated before push")
    # Backend-agnostic wait on the pre-allocated job id through the Jobs API.
    # (The local podman topology used to tail the runner container's log, which
    # does not exist when the runner is a compose service.) The exact job id
    # keeps previous pipelines from satisfying this wait; the commit id is
    # checked against the pushed head as a second guard.
    deadline = time.monotonic() + 600
    last = ""
    with httpx.Client(base_url=url.rstrip("/") + "/api/v4", headers={"PRIVATE-TOKEN": token}, timeout=60) as client:
        while time.monotonic() < deadline:
            response = client.get(f"/projects/{encoded}/jobs/{job_id}")
            if response.status_code == 200:
                job = response.json()
                commit_id = str((job.get("commit") or {}).get("id") or "")
                status = str(job.get("status") or "")
                last = f"status={status} commit={commit_id[:12]}"
                if commit_id and head_sha and commit_id != head_sha:
                    raise RuntimeError(f"GitLab job {job_id} is for {commit_id}, not {head_sha}")
                if status == "success":
                    return
                if status in {"failed", "canceled", "skipped"}:
                    trace = ""
                    if status == "failed":
                        trace_response = client.get(f"/projects/{encoded}/jobs/{job_id}/trace")
                        if trace_response.status_code == 200:
                            trace = trace_response.text[-2000:]
                    raise RuntimeError(
                        f"GitLab job {job_id} ended with {status}: {job.get('web_url')} ({last})\n"
                        f"--- job trace (tail) ---\n{trace}"
                    )
            time.sleep(5)
    raise RuntimeError(f"GitLab job {job_id} did not succeed within the deadline ({last})")


def run_gitea() -> dict[str, Any]:
    url = required("STEWARD_E2E_GITEA_URL")
    token = required("STEWARD_E2E_GITEA_TOKEN")
    writer = required("STEWARD_E2E_GITEA_WRITER_TOKEN")
    repo_path = required("STEWARD_E2E_GITEA_REPO")
    branch = f"steward/e2e-{int(time.time())}"
    issue_and_label(provider_type="gitea", url=url, repo_path=repo_path, token=token, writer_token=writer, title=f"E2E {branch}")
    git_push(url=f"{url}/{repo_path}.git", username="e2e-writer", password=writer, branch=branch, files={"e2e.txt": "hello gitea\n"})
    provider = GiteaProvider(name="e2e", url=url, token=token, client=api_client(url, token, "gitea"))
    ref = build_repo_ref(ProviderConfig(name="e2e", type="gitea", url=url, token=token), f"{url}/{repo_path}")
    issues = provider.list_open_issues(ref)
    assert issues
    event = provider.get_issue_label_event(ref, issues[0].number, "steward:ready")
    assert event and event.actor == "e2e-writer"
    assert provider.can_actor_write(ref, "e2e-writer")
    assert not provider.can_actor_write(ref, provider.check_auth().login)
    cr = provider.create_change_request(ref, source_branch=branch, target_branch="main", title="E2E change", body="disposable", draft=True)
    assert cr.draft and not cr.is_fork
    assert provider.get_change_request_diff(ref, cr.number).text
    with httpx.Client(base_url=url.rstrip("/") + "/api/v1", headers={"Authorization": f"token {token}"}, timeout=60) as client:
        response = client.post(f"/repos/{repo_path}/statuses/{cr.head_sha}", json={"context": "test", "state": "success", "target_url": url + "/e2e/status"})
        response.raise_for_status()
    checks = provider.list_checks(ref, cr.head_sha, required_checks=["test"])
    assert checks.complete and checks.overall_bucket == "pass", checks
    provider.submit_change_request_review(ref, cr.number, body=f"E2E\n<!-- steward:review head={cr.head_sha} -->", expected_head_sha=cr.head_sha, comments=[ReviewComment("e2e.txt", 1, "ok")])
    assert provider.list_change_request_reviews(ref, cr.number)
    provider.mark_ready_for_review(ref, cr.number)
    assert provider.get_change_request(ref, cr.number).draft is False
    return {"provider": "gitea", "issue": issues[0].number, "cr": cr.number, "checks": checks.overall_bucket}


def wait_gitlab_head_pipeline(url: str, token: str, repo_path: str, number: int, head_sha: str) -> None:
    encoded = repo_path.replace("/", "%2F")
    deadline = time.monotonic() + 180
    last = ""
    with httpx.Client(base_url=url.rstrip("/") + "/api/v4", headers={"PRIVATE-TOKEN": token}, timeout=60) as client:
        while time.monotonic() < deadline:
            response = client.get(f"/projects/{encoded}/merge_requests/{number}")
            if response.status_code == 200:
                pipeline = (response.json().get("head_pipeline") or {})
                status = str(pipeline.get("status") or "")
                last = f"head_pipeline status={status} sha={str(pipeline.get('sha') or '')[:12]}"
                if str(pipeline.get("sha") or "") == head_sha and status in {"success", "failed", "canceled", "skipped"}:
                    return
            time.sleep(5)
    raise RuntimeError(f"GitLab MR {number} head pipeline did not settle within the deadline ({last})")


def wait_gitlab_diff(url: str, token: str, repo_path: str, number: int) -> None:
    encoded = repo_path.replace("/", "%2F")
    # Diffs are generated asynchronously: the endpoint may answer 500 while
    # generating and 200 with an empty list before any diff exists, so wait for
    # a non-empty list, not just a non-error status.
    deadline = time.monotonic() + 180
    last = ""
    with httpx.Client(base_url=url.rstrip("/") + "/api/v4", headers={"PRIVATE-TOKEN": token}, timeout=60) as client:
        while time.monotonic() < deadline:
            response = client.get(f"/projects/{encoded}/merge_requests/{number}/diffs", params={"per_page": 20})
            if response.status_code == 200:
                try:
                    count = len(response.json())
                except ValueError:
                    count = 0
                last = f"HTTP 200, {count} diffs"
                if count > 0:
                    return
            else:
                last = f"HTTP {response.status_code}"
            time.sleep(3)
    raise RuntimeError(f"GitLab MR {number} diff did not become available within the deadline ({last})")


def run_gitlab() -> dict[str, Any]:
    url = required("STEWARD_E2E_GITLAB_URL")
    token = required("STEWARD_E2E_GITLAB_TOKEN")
    writer = required("STEWARD_E2E_GITLAB_WRITER_TOKEN")
    repo_path = required("STEWARD_E2E_GITLAB_REPO")
    branch = f"steward/e2e-{int(time.time())}"
    issue_and_label(provider_type="gitlab", url=url, repo_path=repo_path, token=token, writer_token=writer, title=f"E2E {branch}")
    next_job_id = next_gitlab_job_id(url, token, repo_path)
    head = git_push(url=f"{url}/{repo_path}.git", username="oauth2", password=token, branch=branch, files={
        "e2e.txt": "hello gitlab\n",
        ".gitlab-ci.yml": "test:\n  stage: test\n  script:\n    - echo 'steward e2e pipeline passed'\n",
    })
    wait_gitlab_job(url, token, repo_path, head, job_id=next_job_id)
    provider = GitLabProvider(name="e2e", url=url, token=token, client=api_client(url, token, "gitlab"))
    ref = build_repo_ref(ProviderConfig(name="e2e", type="gitlab", url=url, token=token), f"{url}/{repo_path}")
    issues = provider.list_open_issues(ref)
    assert issues
    event = provider.get_issue_label_event(ref, issues[0].number, "steward:ready")
    assert event and event.actor == "e2e-writer"
    assert provider.can_actor_write(ref, "e2e-writer")
    cr = provider.create_change_request(ref, source_branch=branch, target_branch="main", title="E2E change", body="disposable", draft=True)
    assert cr.draft and not cr.is_fork
    wait_gitlab_diff(url, token, repo_path, cr.number)
    assert provider.get_change_request_diff(ref, cr.number).text
    # GitLab attaches the branch pipeline to the MR's head_pipeline asynchronously;
    # list_checks reports 'missing-head-pipeline' until it appears.
    wait_gitlab_head_pipeline(url, token, repo_path, cr.number, cr.head_sha)
    checks = provider.list_checks(ref, cr.head_sha, change_request_number=cr.number, required_checks=["test"])
    assert checks.complete and checks.overall_bucket == "pass", checks
    provider.submit_change_request_review(ref, cr.number, body=f"E2E\n<!-- steward:review head={cr.head_sha} -->", expected_head_sha=cr.head_sha, comments=[ReviewComment("e2e.txt", 1, "ok")])
    assert provider.list_change_request_reviews(ref, cr.number)
    provider.mark_ready_for_review(ref, cr.number)
    assert provider.get_change_request(ref, cr.number).draft is False
    return {"provider": "gitlab", "issue": issues[0].number, "cr": cr.number, "checks": checks.overall_bucket}


def run_github() -> dict[str, Any]:
    token = required("GITHUB_TOKEN")
    repo_path = required("STEWARD_E2E_GITHUB_REPO")
    url = "https://github.com"
    branch = f"steward/e2e-{int(time.time())}"
    issue_and_label(provider_type="github", url=url, repo_path=repo_path, token=token, writer_token=token, title=f"E2E {branch}")
    git_push(url=f"{url}/{repo_path}.git", username="x-access-token", password=token, branch=branch, files={
        "e2e.txt": "hello github\n",
        ".github/workflows/e2e.yml": "name: e2e\non: [push, pull_request]\npermissions:\n  contents: read\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v4\n      - run: echo 'steward e2e pipeline passed'\n",
    })
    wait_github_actions(repo_path, branch)
    provider = GitHubProvider(name="github", url=url, token=token, client=api_client(url, token, "github"))
    ref = build_repo_ref(ProviderConfig(name="github", type="github", url=url, token=token), f"{url}/{repo_path}")
    issues = provider.list_open_issues(ref)
    assert issues
    event = provider.get_issue_label_event(ref, issues[0].number, "steward:ready")
    assert event and event.actor == provider.check_auth().login
    assert not provider.can_actor_write(ref, provider.check_auth().login)
    cr = provider.create_change_request(ref, source_branch=branch, target_branch="main", title="E2E change", body="disposable", draft=True)
    assert cr.draft and not cr.is_fork
    assert provider.get_change_request_diff(ref, cr.number).text
    checks = provider.list_checks(ref, cr.head_sha, required_checks=["test"])
    assert checks.complete and checks.overall_bucket == "pass", checks
    log = next((provider.get_check_log(ref, check, max_lines=5) for check in checks.checks if check.name == "test"), None)
    assert log
    provider.submit_change_request_review(ref, cr.number, body=f"E2E\n<!-- steward:review head={cr.head_sha} -->", expected_head_sha=cr.head_sha, comments=[ReviewComment("e2e.txt", 1, "ok")])
    assert provider.list_change_request_reviews(ref, cr.number)
    assert provider.probe_repo_capabilities(ref)["ok"]
    provider.mark_ready_for_review(ref, cr.number)
    assert provider.get_change_request(ref, cr.number).draft is False
    return {"provider": "github", "issue": issues[0].number, "cr": cr.number, "checks": checks.overall_bucket, "log": True}


def main() -> int:
    selected = os.environ.get("STEWARD_E2E_PROVIDERS", "gitea,gitlab,github").split(",")
    report = []
    for name in selected:
        name = name.strip()
        if name == "gitea":
            report.append(run_gitea())
        elif name == "gitlab":
            report.append(run_gitlab())
        elif name == "github":
            report.append(run_github())
        elif name:
            raise RuntimeError(f"unknown provider: {name}")
    print(json.dumps({"ok": True, "results": report}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
