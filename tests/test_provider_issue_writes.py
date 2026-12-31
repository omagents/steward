"""Issue write methods and is_pull_request flags across the three adapters."""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from steward.models import RepoRef
from steward.providers.gitea import GiteaProvider
from steward.providers.github import GitHubProvider
from steward.providers.gitlab import GitLabProvider
from steward.providers.http import HttpxClient


class Router:
    def __init__(self) -> None:
        self.routes: list[tuple[str, Any, Any]] = []
        self.requests: list[httpx.Request] = []

    def add(self, method: str, pattern: Any, responder: Any) -> None:
        self.routes.append((method.upper(), pattern, responder))

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        for method, pattern, responder in self.routes:
            if method != request.method:
                continue
            if callable(pattern):
                ok = bool(pattern(request))
            elif pattern.endswith("*"):
                ok = path.startswith(pattern[:-1])
            else:
                ok = path == pattern
            if ok:
                return httpx.Response(200, json=responder(request) if callable(responder) else responder) if isinstance(
                    responder(request) if callable(responder) else responder, (dict, list)
                ) else httpx.Response(200, text=str(responder))
        return httpx.Response(404, json={"message": f"unrouted {request.method} {path}"})


def _ref(name: str) -> RepoRef:
    host = {"github": "github.com", "gitea": "gitea.example.com", "gitlab": "gitlab.example.com"}[name]
    return RepoRef(provider_name=name, provider_type=name, host=host, path="o/r", web_url=f"https://{host}/o/r")


def github_provider(router: Router) -> GitHubProvider:
    router.add("POST", "/repos/o/r/issues", {"number": 5, "title": "T", "body": "B", "state": "open", "labels": [], "user": {"login": "steward-bot"}})
    router.add("PATCH", "/repos/o/r/issues/5", {"number": 5, "title": "T", "body": "B2", "state": "closed", "labels": [], "user": {"login": "steward-bot"}})
    router.add("GET", "/repos/o/r/issues/5", lambda req: {
        "number": 5, "title": "T", "body": "B", "state": "open", "labels": [], "user": {"login": "steward-bot"},
        **({"pull_request": {"url": "x"}} if "pr" in req.url.params else {}),
    })
    router.add("GET", "/repos/o/r/issues", [{"number": 5, "title": "T", "body": "B", "state": "open", "labels": [], "user": {"login": "steward-bot"}}])
    return GitHubProvider(
        name="github", url="https://github.com", token="t",
        client=HttpxClient(base_url="https://api.github.com", transport=httpx.MockTransport(router.handler)),
    )


def gitea_provider(router: Router) -> GiteaProvider:
    router.add("POST", "/api/v1/repos/o/r/issues", {"number": 5, "title": "T", "body": "B", "state": "open", "labels": [], "user": {"login": "steward-bot"}})
    router.add("PATCH", "/api/v1/repos/o/r/issues/5", {"number": 5, "title": "T", "body": "B2", "state": "closed", "labels": [], "user": {"login": "steward-bot"}})
    router.add("GET", "/api/v1/repos/o/r/issues/5", lambda req: {
        "number": 5, "title": "T", "body": "B", "state": "open", "labels": [], "user": {"login": "steward-bot"},
        **({"pull_request": {"url": "x"}} if "pr" in req.url.params else {}),
    })
    router.add("GET", "/api/v1/repos/o/r/issues", [{"number": 5, "title": "T", "body": "B", "state": "open", "labels": [], "user": {"login": "steward-bot"}}])
    return GiteaProvider(
        name="gitea", url="https://gitea.example.com", token="t",
        client=HttpxClient(base_url="https://gitea.example.com/api/v1", transport=httpx.MockTransport(router.handler)),
    )


def gitlab_provider(router: Router) -> GitLabProvider:
    def issue(req: httpx.Request) -> dict[str, Any]:
        return {"iid": 5, "title": "T", "description": "B", "state": "opened", "labels": [], "author": {"username": "steward-bot"}}

    router.add("POST", lambda req: req.url.path.endswith("/issues"), issue)
    router.add("PUT", lambda req: req.url.path.endswith("/issues/5"), issue)
    router.add("GET", lambda req: req.url.path.endswith("/issues/5"), issue)
    router.add("GET", lambda req: req.url.path.endswith("/issues") and not req.url.path.endswith("/issues/5"), [issue(httpx.Request("GET", "https://x"))])
    return GitLabProvider(
        name="gitlab", url="https://gitlab.example.com", token="t",
        client=HttpxClient(base_url="https://gitlab.example.com/api/v4", transport=httpx.MockTransport(router.handler)),
    )


def test_github_issue_write_methods():
    router = Router()
    provider = github_provider(router)
    ref = _ref("github")
    created = provider.create_issue(ref, title="T", body="B")
    assert created.number == 5
    provider.update_issue_body(ref, 5, "B2")
    provider.close_issue(ref, 5)
    posts = [r for r in router.requests if r.method in {"POST", "PATCH"}]
    assert [json.loads(r.content) for r in posts] == [
        {"title": "T", "body": "B"},
        {"body": "B2"},
        {"state": "closed"},
    ]
    assert provider.get_issue(ref, 5).is_pull_request is False
    router.requests.clear()
    provider.list_open_issues(ref, state="all")
    assert router.requests[0].url.params["state"] == "all"


def test_gitea_issue_write_methods():
    router = Router()
    provider = gitea_provider(router)
    ref = _ref("gitea")
    created = provider.create_issue(ref, title="T", body="B")
    assert created.number == 5
    provider.update_issue_body(ref, 5, "B2")
    provider.close_issue(ref, 5)
    writes = [r for r in router.requests if r.method in {"POST", "PATCH"}]
    assert [json.loads(r.content) for r in writes] == [
        {"title": "T", "body": "B"},
        {"body": "B2"},
        {"state": "closed"},
    ]
    router.requests.clear()
    provider.list_open_issues(ref, state="all")
    assert router.requests[0].url.params["state"] == "all"


def test_gitlab_issue_write_methods():
    router = Router()
    provider = gitlab_provider(router)
    ref = _ref("gitlab")
    created = provider.create_issue(ref, title="T", body="B")
    assert created.number == 5
    provider.update_issue_body(ref, 5, "B2")
    provider.close_issue(ref, 5)
    writes = [r for r in router.requests if r.method in {"POST", "PUT"}]
    assert [json.loads(r.content) for r in writes] == [
        {"title": "T", "description": "B"},
        {"description": "B2"},
        {"state_event": "close"},
    ]
    router.requests.clear()
    provider.list_open_issues(ref, state="all")
    assert router.requests[0].url.params["state"] == "all"


def test_get_issue_flags_pull_requests_for_github_and_gitea():
    router = Router()
    router.add("GET", "/repos/o/r/issues/6", {
        "number": 6, "title": "PR", "body": "B", "state": "open", "labels": [],
        "user": {"login": "steward-bot"}, "pull_request": {"url": "https://x"},
    })
    router.add("GET", "/api/v1/repos/o/r/issues/6", {
        "number": 6, "title": "PR", "body": "B", "state": "open", "labels": [],
        "user": {"login": "steward-bot"}, "pull_request": {"url": "https://x"},
    })
    gh = GitHubProvider(
        name="github", url="https://github.com", token="t",
        client=HttpxClient(base_url="https://api.github.com", transport=httpx.MockTransport(router.handler)),
    )
    gt = GiteaProvider(
        name="gitea", url="https://gitea.example.com", token="t",
        client=HttpxClient(base_url="https://gitea.example.com/api/v1", transport=httpx.MockTransport(router.handler)),
    )
    assert gh.get_issue(_ref("github"), 6).is_pull_request is True
    assert gt.get_issue(_ref("gitea"), 6).is_pull_request is True
