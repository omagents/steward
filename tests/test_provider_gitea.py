from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from steward.models import RepoRef, ReviewComment
from steward.providers.base import ProviderAuthError, ProviderError, ProviderUnsupported
from steward.providers.gitea import GiteaProvider
from steward.providers.http import HttpxClient


def repo_ref(path: str = "o/r") -> RepoRef:
    return RepoRef(
        provider_name="gitea",
        provider_type="gitea",
        host="gitea.example.com",
        path=path,
        web_url=f"https://gitea.example.com/{path}",
    )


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
                ok = pattern(request)
            elif pattern.endswith("*"):
                ok = path.startswith(pattern[:-1])
            else:
                ok = path == pattern
            if ok:
                result = responder(request) if callable(responder) else responder
                if isinstance(result, httpx.Response):
                    return result
                if isinstance(result, tuple):
                    status = result[0]
                    payload = result[1]
                    headers = result[2] if len(result) > 2 else None
                    if isinstance(payload, (dict, list)):
                        return httpx.Response(status, json=payload, headers=headers)
                    return httpx.Response(status, text=str(payload), headers=headers)
                if isinstance(result, (dict, list)):
                    return httpx.Response(200, json=result)
                return httpx.Response(200, text=str(result))
        return httpx.Response(404, json={"message": f"unrouted {request.method} {path}"})


def make_provider(router: Router, *, token: str = "gitea-token", bot_login: str | None = "steward-bot", **kwargs: Any) -> GiteaProvider:
    client = HttpxClient(
        base_url="https://gitea.example.com",
        headers={"Authorization": f"token {token}"},
        transport=httpx.MockTransport(router.handler),
    )
    provider = GiteaProvider(name="gitea", url="https://gitea.example.com", token=token, client=client, **kwargs)
    if bot_login is not None:
        provider._bot_login = bot_login
    return provider


def test_list_open_issues_excludes_pulls_and_paginates():
    router = Router()

    def issues(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("type") == "issues"
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"number": 3, "title": "third", "body": "", "state": "open", "user": {"login": "b"}}])
        return httpx.Response(200, json=[
            {"number": 1, "title": "pr", "body": "", "state": "open", "pull_request": {}, "user": {"login": "a"}},
            {"number": 2, "title": "real issue", "body": "", "state": "open", "pull_request": None, "user": {"login": "a"}},
        ])

    router.add("GET", "/repos/o/r/issues", issues)
    issues_list = make_provider(router).list_open_issues(repo_ref())
    assert [i.number for i in issues_list] == [2, 3]


def test_get_issue_label_event_fully_paginates_and_uses_add_body():
    router = Router()

    def timeline(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page")
        if page == "2":
            return httpx.Response(200, json=[
                {"id": 22, "type": "label", "body": "", "label": {"name": "steward:ready"}, "user": {"login": "writer"}, "created_at": "2026-01-03T00:00:00Z"},
            ])
        if page == "3":
            return httpx.Response(200, json=[
                {"id": 23, "type": "label", "body": "1", "label": {"name": "steward:ready"}, "user": {"login": "writer"}, "created_at": "2026-01-04T00:00:00Z"},
            ])
        return httpx.Response(200, json=[
            {"id": 20, "type": "label", "body": "1", "label": {"name": "steward:ready"}, "user": {"login": "triage"}, "created_at": "2026-01-01T00:00:00Z"},
        ])

    router.add("GET", "/repos/o/r/issues/7/timeline", timeline)
    event = make_provider(router).get_issue_label_event(repo_ref(), 7, "steward:ready")
    assert event is not None
    assert event.event_id == "23"
    assert event.actor == "writer"
    assert event.created_at == "2026-01-04T00:00:00Z"


def test_can_actor_write_rejects_readonly_and_self_bot():
    router = Router()

    def perm(request: httpx.Request) -> httpx.Response:
        actor = request.url.path.split("/")[-2]
        mapping = {
            "writer": "write",
            "owner": "owner",
            "admin": "admin",
            "reader": "read",
            "triage": "triage",
            "absent": None,
        }
        if actor == "absent":
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json={"permission": mapping.get(actor, "read")})

    router.add("GET", lambda r: "/collaborators/" in r.url.path and r.url.path.endswith("/permission"), perm)
    provider = make_provider(router, bot_login="steward-bot")
    assert provider.can_actor_write(repo_ref(), "writer")
    assert provider.can_actor_write(repo_ref(), "owner")
    assert provider.can_actor_write(repo_ref(), "admin")
    for bad in ("reader", "triage", "absent", "steward-bot", ""):
        assert provider.can_actor_write(repo_ref(), bad) is False


def test_get_issue_edit_provenance_title_edits_and_fail_closed_body():
    since = "2026-01-01T00:00:00Z"
    router = Router()
    router.add("GET", "/repos/o/r/issues/7", {"number": 7, "title": "t", "body": "b", "state": "open", "updated_at": "2026-01-01T00:00:00Z"})
    router.add("GET", "/repos/o/r/issues/7/timeline", [
        {"id": 1, "type": "label", "body": "1", "label": {"name": "steward:in-progress"}, "user": {"login": "bot"}, "created_at": "2026-01-02T00:00:00Z"},
        {"id": 2, "type": "change_title", "body": "", "user": {"login": "eve"}, "created_at": "2026-01-03T00:00:00Z"},
    ])
    prov = make_provider(router).get_issue_edit_provenance(repo_ref(), 7, since=since)
    assert prov.supported is True
    assert any(e.field == "title" and e.editor == "eve" for e in prov.edits)
    assert prov.unexplained_update is False

    router2 = Router()
    router2.add("GET", "/repos/o/r/issues/7", {"number": 7, "title": "t", "body": "b", "state": "open", "updated_at": "2026-01-05T00:00:00Z"})
    router2.add("GET", "/repos/o/r/issues/7/timeline", [])
    prov2 = make_provider(router2).get_issue_edit_provenance(repo_ref(), 7, since=since)
    assert prov2.unexplained_update is True
    assert prov2.supported is False


def test_labels_use_numeric_ids_and_missing_label_is_idempotent():
    router = Router()
    router.add("GET", "/repos/o/r/issues/7/labels", [{"id": 42, "name": "steward:reply"}])
    router.add("GET", "/repos/o/r/labels", [{"id": 43, "name": "steward:ready"}, {"id": 42, "name": "steward:reply"}])
    seen_posts: list[dict] = []
    router.add(
        "POST",
        "/repos/o/r/issues/7/labels",
        lambda req: (seen_posts.append(json.loads(req.content)) or httpx.Response(200, json=[])),
    )
    router.add("DELETE", lambda r: "/labels/" in r.url.path, httpx.Response(204))
    provider = make_provider(router)
    provider.add_issue_label(repo_ref(), 7, "steward:ready")
    provider.remove_issue_label(repo_ref(), 7, "steward:reply")
    provider.remove_issue_label(repo_ref(), 7, "missing-label")
    assert seen_posts == [{"labels": [43]}]
    deletes = [r for r in router.requests if r.method == "DELETE"]
    assert len(deletes) == 1
    assert deletes[0].url.path.endswith("/issues/7/labels/42")
    assert "steward%3Areply" not in str(deletes[0].url)


def test_branch_head_preserves_slash_and_checks_name():
    router = Router()

    def branch(request: httpx.Request) -> httpx.Response:
        raw = request.url.raw_path.decode().split("?")[0]
        assert raw.endswith("/branches/steward/issue-12-123")
        return httpx.Response(200, json={"name": "steward/issue-12-123", "commit": {"id": "abc123"}})

    router.add("GET", lambda r: "/branches/" in r.url.path, branch)
    assert make_provider(router).get_branch_head(repo_ref(), "steward/issue-12-123") == "abc123"

    router2 = Router()
    router2.add("GET", lambda r: "/branches/" in r.url.path, [{"name": "steward/issue-12-123-other", "commit": {"id": "bad"}}])
    assert make_provider(router2).get_branch_head(repo_ref(), "steward/issue-12-123") is None

    router3 = Router()
    router3.add("GET", lambda r: "/branches/" in r.url.path, (404, {"message": "Not Found"}))
    assert make_provider(router3).get_branch_head(repo_ref(), "steward/issue-12-123") is None


def test_diff_requires_raw_diff_and_truncates():
    router = Router()
    router.add("GET", "/repos/o/r/pulls/1.diff", (404, {"message": "not found"}))
    with pytest.raises(ProviderUnsupported):
        make_provider(router).get_change_request_diff(repo_ref(), 1)

    router2 = Router()
    router2.add("GET", "/repos/o/r/pulls/1.diff", (200, ""))
    with pytest.raises(ProviderUnsupported):
        make_provider(router2).get_change_request_diff(repo_ref(), 1)

    router3 = Router()
    router3.add("GET", "/repos/o/r/pulls/2.diff", (200, "héllo world"))
    res = make_provider(router3).get_change_request_diff(repo_ref(), 2, max_bytes=4)
    assert res.truncated is True
    assert len(res.text.encode("utf-8")) <= 4


def test_review_flattens_comment_and_rejects_approve():
    router = Router()
    posts: list[dict] = []
    router.add(
        "POST",
        "/repos/o/r/issues/5/comments",
        lambda req: (posts.append(json.loads(req.content)) or httpx.Response(201, json={"id": 1})),
    )
    provider = make_provider(router)
    provider.submit_change_request_review(
        repo_ref(),
        5,
        body="summary",
        expected_head_sha="head123",
        event="request_changes",
        comments=[ReviewComment(path="a.go", line=10, body="bad thing", severity="high")],
    )
    body = posts[0]["body"]
    assert "head123" in body
    assert "a.go" in body and "bad thing" in body
    with pytest.raises(ProviderUnsupported):
        provider.submit_change_request_review(repo_ref(), 5, body="x", expected_head_sha="head123", event="approve")


def test_list_change_request_reviews_bot_markers_from_paginated_comments():
    router = Router()

    def comments(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[
                {"id": 2, "body": "done\n<!-- steward:review head=def456 -->", "user": {"login": "steward-bot"}, "created_at": "2026-01-02T00:00:00Z", "updated_at": "2026-01-02T00:00:00Z"},
            ])
        return httpx.Response(200, json=[
            {"id": 1, "body": "<!-- steward:review head=abc -->", "user": {"login": "eve"}, "created_at": "2026-01-01T00:00:00Z"},
        ])

    router.add("GET", "/repos/o/r/issues/5/comments", comments)
    reviews = make_provider(router).list_change_request_reviews(repo_ref(), 5)
    assert [r["author"] for r in reviews] == ["steward-bot"]
    assert reviews[0]["head"] == "def456"


def test_checks_primary_statuses_pagination_mapping_and_guards():
    def statuses_router(pages: dict[int, Any], headers: dict[str, str] | None = None, fail_page: int | None = None):
        router = Router()

        def responder(request: httpx.Request) -> httpx.Response:
            page = int(request.url.params.get("page", "1"))
            if fail_page is not None and page == fail_page:
                return httpx.Response(500, json={"message": "boom"})
            payload = pages.get(page, [])
            return httpx.Response(200, json=payload, headers=headers or {})

        router.add("GET", lambda r: r.url.path.endswith("/statuses"), responder)
        return router

    pages = {
        1: [
            {"id": 1, "context": "tests", "status": "pending", "created_at": "2026-01-01T00:00:00Z"},
            {"id": 2, "context": "lint", "status": "warning", "created_at": "2026-01-01T00:00:00Z"},
        ],
        2: [
            {"id": 3, "context": "tests", "status": "success", "created_at": "2026-01-02T00:00:00Z"},
            {"id": 4, "context": "build", "status": "error", "created_at": "2026-01-02T00:00:00Z"},
        ],
    }
    cs = make_provider(statuses_router(pages)).list_checks(repo_ref(), "sha1")
    assert cs.complete is True
    # latest per context: tests success, lint warning->fail, build error->fail
    by_name = {c.name: c for c in cs.checks}
    assert by_name["tests"].bucket == "pass"
    assert by_name["lint"].bucket == "fail"
    assert by_name["build"].bucket == "fail"
    assert cs.overall_bucket == "fail"
    status_requests = [r for r in make_provider(statuses_router(pages)).client.requests] if False else []
    # null statuses -> empty unknown CheckSet
    router_null = Router()
    router_null.add("GET", lambda r: r.url.path.endswith("/statuses"), lambda req: httpx.Response(200, content=b"null", headers={"Content-Type": "application/json"}))
    cs_null = make_provider(router_null).list_checks(repo_ref(), "sha1")
    assert cs_null.checks == ()
    assert cs_null.overall_bucket == "unknown"
    assert cs_null.complete is True

    # page 2 error -> incomplete pending
    cs_err = make_provider(statuses_router(pages, fail_page=2)).list_checks(repo_ref(), "sha1")
    assert cs_err.complete is False
    assert cs_err.overall_bucket == "pending"

    # duplicate page -> no-progress guard, incomplete pending
    router_dup = Router()
    router_dup.add("GET", lambda r: r.url.path.endswith("/statuses"), [{"id": 1, "context": "tests", "status": "success", "created_at": "2026-01-01T00:00:00Z"}])
    cs_dup = make_provider(router_dup).list_checks(repo_ref(), "sha1")
    assert cs_dup.complete is False
    assert cs_dup.overall_bucket == "pending"

    # X-Total-Count verification: claims 3 items but only 1 returned, next page empty -> incomplete
    router_total = Router()

    def total_responder(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "1":
            return httpx.Response(200, json=[{"id": 1, "context": "tests", "status": "success"}], headers={"X-Total-Count": "3"})
        return httpx.Response(200, json=[])

    router_total.add("GET", lambda r: r.url.path.endswith("/statuses"), total_responder)
    cs_total = make_provider(router_total).list_checks(repo_ref(), "sha1")
    assert cs_total.complete is False
    assert cs_total.overall_bucket == "pending"

    # non_blocking support
    router_nb = statuses_router({1: [
        {"id": 1, "context": "tests", "status": "success"},
        {"id": 2, "context": "flaky", "status": "error"},
    ], 2: []})
    cs_nb = make_provider(router_nb).list_checks(repo_ref(), "sha1", non_blocking_checks=["flaky"])
    assert cs_nb.overall_bucket == "pass"


def test_draft_prefix_rules_edit_payload_and_readback_checks():
    router = Router()
    created: list[dict] = []

    def create_pr(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        created.append(payload)
        return httpx.Response(201, json={
            "number": 9, "title": payload["title"], "body": payload["body"], "state": "open", "draft": True,
            "head": {"ref": payload["head"], "sha": "abc", "repo_id": 1},
            "base": {"ref": "main", "repo_id": 1},
            "user": {"login": "bot"},
        })

    router.add("POST", "/repos/o/r/pulls", create_pr)
    provider = make_provider(router, wip_prefixes=("WIP: ", "[WIP] "))
    cr = provider.create_change_request(
        repo_ref(), source_branch="steward/issue-1-1", target_branch="main",
        title="[WIP] untrusted title", body="b", draft=True,
    )
    assert created[0]["title"] == "WIP: untrusted title"
    assert "draft" not in created[0]
    assert cr.draft is True

    router_bad = Router()
    router_bad.add("POST", "/repos/o/r/pulls", lambda req: httpx.Response(201, json={
        "number": 9, "title": "WIP: x", "body": "", "state": "open", "draft": False,
        "head": {"ref": "b", "sha": "abc", "repo_id": 1}, "base": {"ref": "main", "repo_id": 1},
    }))
    with pytest.raises(ProviderUnsupported):
        make_provider(router_bad).create_change_request(repo_ref(), source_branch="b", target_branch="main", title="x", body="", draft=True)

    # ready strips all prefixes iteratively; edit payload has no draft
    router2 = Router()
    patches: list[dict] = []
    state2 = {"draft": True, "title": "WIP: title"}

    def get_pr2(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "number": 9, "title": state2["title"], "body": "", "state": "open", "draft": state2["draft"],
            "head": {"ref": "b", "sha": "abc", "repo_id": 1}, "base": {"ref": "main", "repo_id": 1},
        })

    def patch_pr2(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        patches.append(payload)
        state2["title"] = payload.get("title", state2["title"])
        state2["draft"] = False
        return get_pr2(request)

    router2.add("GET", "/repos/o/r/pulls/9", get_pr2)
    router2.add("PATCH", "/repos/o/r/pulls/9", patch_pr2)
    prov2 = make_provider(router2, wip_prefixes=("WIP: ", "[WIP] "))
    prov2.mark_ready_for_review(repo_ref(), 9)
    assert patches[0]["title"] == "title"
    assert "draft" not in patches[0]

    # combined multi-prefix title ready strip
    router3 = Router()
    state3 = {"draft": True, "title": "WIP: [WIP] Mixed Case Title"}

    def get_pr3(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "number": 9, "title": state3["title"], "body": "", "state": "open", "draft": state3["draft"],
            "head": {"ref": "b", "sha": "abc", "repo_id": 1}, "base": {"ref": "main", "repo_id": 1},
        })

    def patch_pr3(request: httpx.Request) -> httpx.Response:
        state3["title"] = json.loads(request.content)["title"]
        state3["draft"] = False
        return get_pr3(request)

    router3.add("GET", "/repos/o/r/pulls/9", get_pr3)
    router3.add("PATCH", "/repos/o/r/pulls/9", patch_pr3)
    make_provider(router3).mark_ready_for_review(repo_ref(), 9)
    patch3 = [r for r in router3.requests if r.method == "PATCH"][0]
    assert json.loads(patch3.content)["title"] == "Mixed Case Title"

    # readback mismatch fails closed
    router4 = Router()
    router4.add("GET", "/repos/o/r/pulls/9", lambda req: httpx.Response(200, json={
        "number": 9, "title": "WIP: title", "body": "", "state": "open", "draft": True,
        "head": {"ref": "b", "sha": "abc", "repo_id": 1}, "base": {"ref": "main", "repo_id": 1},
    }))
    router4.add("PATCH", "/repos/o/r/pulls/9", lambda req: httpx.Response(200, json={"number": 9, "draft": True}))
    with pytest.raises(ProviderUnsupported):
        make_provider(router4).mark_ready_for_review(repo_ref(), 9)

    # convert to draft readback mismatch
    router5 = Router()
    router5.add("GET", "/repos/o/r/pulls/9", lambda req: httpx.Response(200, json={
        "number": 9, "title": "title", "body": "", "state": "open", "draft": False,
        "head": {"ref": "b", "sha": "abc", "repo_id": 1}, "base": {"ref": "main", "repo_id": 1},
    }))
    router5.add("PATCH", "/repos/o/r/pulls/9", lambda req: httpx.Response(200, json={"number": 9, "draft": False}))
    with pytest.raises(ProviderUnsupported):
        make_provider(router5).convert_to_draft(repo_ref(), 9)


def test_find_change_request_by_branch_paginates_and_filters_forks():
    router = Router()

    def pulls(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("state") == "all"
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[
                {"number": 2, "title": "ours", "body": "", "state": "closed", "draft": True, "merged": True,
                 "head": {"ref": "steward/x", "sha": "good", "repo_id": 1},
                 "base": {"ref": "main", "repo_id": 1}, "user": {"login": "bot"}},
            ])
        return httpx.Response(200, json=[
            {"number": 1, "title": "fork", "body": "", "state": "closed", "draft": True, "merged": False,
             "head": {"ref": "steward/x", "sha": "bad", "repo_id": 99},
             "base": {"ref": "main", "repo_id": 1}, "user": {"login": "eve"}},
        ])

    router.add("GET", "/repos/o/r/pulls", pulls)
    cr = make_provider(router).find_change_request_by_branch(repo_ref(), "steward/x")
    assert cr is not None
    assert cr.number == 2
    assert cr.is_fork is False
    assert cr.merged is True


def test_get_check_log_is_none():
    provider = make_provider(Router())
    from steward.models import Check

    assert provider.get_check_log(repo_ref(), Check(name="x", state="x", bucket="fail")) is None
