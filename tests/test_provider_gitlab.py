from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from steward.models import RepoRef, ReviewComment
from steward.providers.base import ProviderError, ProviderUnsupported
from steward.providers.gitlab import GitLabProvider
from steward.providers.http import HttpxClient


def repo_ref(path: str = "o/r") -> RepoRef:
    return RepoRef(
        provider_name="gitlab",
        provider_type="gitlab",
        host="gitlab.example.com",
        path=path,
        web_url=f"https://gitlab.example.com/{path}",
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
                    if payload is None:
                        return httpx.Response(status, content=b"null", headers={"Content-Type": "application/json", **(headers or {})})
                    if isinstance(payload, (dict, list)):
                        return httpx.Response(status, json=payload, headers=headers)
                    return httpx.Response(status, text=str(payload), headers=headers)
                if isinstance(result, (dict, list)):
                    return httpx.Response(200, json=result)
                return httpx.Response(200, text=str(result))
        return httpx.Response(404, json={"message": f"unrouted {request.method} {path}"})


def make_provider(router: Router, *, token: str = "glpat-token", bot_login: str | None = "steward-bot", **kwargs: Any) -> GitLabProvider:
    client = HttpxClient(
        base_url="https://gitlab.example.com",
        headers={"PRIVATE-TOKEN": token},
        transport=httpx.MockTransport(router.handler),
    )
    provider = GitLabProvider(name="gitlab", url="https://gitlab.example.com", token=token, client=client, **kwargs)
    if bot_login is not None:
        provider._bot_login = bot_login
    return provider


def test_nested_project_path_and_branch_head_encoding():
    router = Router()

    def project(req: httpx.Request) -> httpx.Response:
        assert b"/projects/group%2Fsub%2Frepo" in req.url.raw_path
        return httpx.Response(200, json={"id": 1, "path_with_namespace": "group/sub/repo"})

    router.add("GET", "/projects/group/sub/repo", project)
    provider = make_provider(router)
    assert provider.get_repo(repo_ref("group/sub/repo"))["id"] == 1

    router2 = Router()

    def branch(req: httpx.Request) -> httpx.Response:
        assert b"/repository/branches/steward%2Fissue-12-123" in req.url.raw_path
        return httpx.Response(200, json={"name": "steward/issue-12-123", "commit": {"id": "abc"}})

    router2.add("GET", lambda r: "/repository/branches/" in r.url.raw_path.decode(), branch)
    assert make_provider(router2).get_branch_head(repo_ref(), "steward/issue-12-123") == "abc"

    router3 = Router()
    router3.add("GET", lambda r: "/repository/branches/" in r.url.raw_path.decode(), [{"name": "other", "commit": {"id": "x"}}])
    assert make_provider(router3).get_branch_head(repo_ref(), "steward/issue-12-123") is None


def test_draft_prefix_rules_no_draft_field_and_readback():
    router = Router()
    created: list[dict] = []

    def create_mr(req: httpx.Request) -> httpx.Response:
        payload = json.loads(req.content)
        created.append(payload)
        return httpx.Response(201, json={
            "iid": 9, "title": payload["title"], "description": payload["description"], "state": "opened", "draft": True,
            "source_branch": payload["source_branch"], "target_branch": payload["target_branch"], "sha": "abc",
            "source_project_id": 1, "target_project_id": 1, "labels": [], "author": {"username": "bot"},
        })

    router.add("POST", "/projects/o/r/merge_requests", create_mr)
    provider = make_provider(router)
    cr = provider.create_change_request(
        repo_ref(), source_branch="steward/issue-1-1", target_branch="main",
        title="WIP: Draft: my title", body="b", draft=True,
    )
    assert created[0]["title"] == "Draft: my title"
    assert "draft" not in created[0]
    assert cr.draft is True

    router_bad = Router()
    router_bad.add("POST", "/projects/o/r/merge_requests", lambda req: httpx.Response(201, json={
        "iid": 9, "title": json.loads(req.content)["title"], "description": "", "state": "opened", "draft": False,
        "source_branch": "b", "target_branch": "main", "sha": "abc", "source_project_id": 1, "target_project_id": 1,
    }))
    with pytest.raises(ProviderUnsupported):
        make_provider(router_bad).create_change_request(repo_ref(), source_branch="b", target_branch="main", title="x", body="", draft=True)

    # ready strips all prefixes iteratively
    router2 = Router()
    state = {"title": "WIP: [WIP] (Draft) [Draft] Mixed Title", "draft": True}

    def get_mr(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "iid": 9, "title": state["title"], "description": "", "state": "opened", "draft": state["draft"],
            "source_branch": "b", "target_branch": "main", "sha": "abc", "source_project_id": 1, "target_project_id": 1,
            "labels": [], "author": {"username": "bot"},
        })

    def put_mr(req: httpx.Request) -> httpx.Response:
        payload = json.loads(req.content)
        assert "draft" not in payload
        state["title"] = payload["title"]
        state["draft"] = state["title"].startswith("Draft: ")
        return get_mr(req)

    router2.add("GET", "/projects/o/r/merge_requests/9", get_mr)
    router2.add("PUT", "/projects/o/r/merge_requests/9", put_mr)
    make_provider(router2).mark_ready_for_review(repo_ref(), 9)
    put_requests = [r for r in router2.requests if r.method == "PUT"]
    assert json.loads(put_requests[0].content)["title"] == "Mixed Title"

    # convert to draft prefixes Draft and readback mismatch fails closed
    router3 = Router()
    state3 = {"title": "Plain Title", "draft": False}

    def get_mr3(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "iid": 9, "title": state3["title"], "description": "", "state": "opened", "draft": state3["draft"],
            "source_branch": "b", "target_branch": "main", "sha": "abc", "source_project_id": 1, "target_project_id": 1,
            "labels": [], "author": {"username": "bot"},
        })

    def put_mr3(req: httpx.Request) -> httpx.Response:
        payload = json.loads(req.content)
        assert "draft" not in payload
        state3["title"] = payload["title"]
        state3["draft"] = True
        return get_mr3(req)

    router3.add("GET", "/projects/o/r/merge_requests/9", get_mr3)
    router3.add("PUT", "/projects/o/r/merge_requests/9", put_mr3)
    make_provider(router3).convert_to_draft(repo_ref(), 9)
    assert json.loads([r for r in router3.requests if r.method == "PUT"][0].content)["title"] == "Draft: Plain Title"

    router4 = Router()
    router4.add("GET", "/projects/o/r/merge_requests/9", lambda req: httpx.Response(200, json={
        "iid": 9, "title": "Draft: x", "description": "", "state": "opened", "draft": True,
        "source_branch": "b", "target_branch": "main", "sha": "abc", "source_project_id": 1, "target_project_id": 1,
    }))
    router4.add("PUT", "/projects/o/r/merge_requests/9", lambda req: httpx.Response(200, json={"iid": 9, "draft": True}))
    with pytest.raises(ProviderUnsupported):
        make_provider(router4).mark_ready_for_review(repo_ref(), 9)


def test_issue_label_event_can_write_and_edit_provenance():
    router = Router()
    router.add("GET", "/projects/o/r/issues/7/resource_label_events", lambda req: httpx.Response(200, json=[
        {"id": 1, "action": "add", "label": {"name": "steward:ready"}, "user": {"username": "writer"}, "created_at": "2026-01-01T00:00:00Z"},
        {"id": 2, "action": "remove", "label": {"name": "steward:ready"}, "user": {"username": "other"}, "created_at": "2026-01-02T00:00:00Z"},
        {"id": 3, "action": "add", "label": {"name": "steward:ready"}, "user": {"username": "writer"}, "created_at": "2026-01-03T00:00:00Z"},
    ]))
    event = make_provider(router).get_issue_label_event(repo_ref(), 7, "steward:ready")
    assert event.event_id == "3"
    assert event.actor == "writer"
    assert event.created_at == "2026-01-03T00:00:00Z"

    router2 = Router()
    router2.add("GET", "/projects/o/r/members/all", lambda req: httpx.Response(200, json=[
        {"username": "dev", "access_level": 30},
        {"username": "reporter", "access_level": 20},
        {"username": "owner", "access_level": 50},
    ]))
    provider2 = make_provider(router2, bot_login="steward-bot")
    assert provider2.can_actor_write(repo_ref(), "dev")
    assert provider2.can_actor_write(repo_ref(), "owner")
    for bad in ("reporter", "absent", "steward-bot", ""):
        assert provider2.can_actor_write(repo_ref(), bad) is False

    router3 = Router()
    since = "2026-01-01T00:00:00Z"
    router3.add("GET", "/projects/o/r/issues/7", {"iid": 7, "title": "t", "description": "d", "state": "opened", "updated_at": "2026-01-04T00:00:00Z"})
    notes_requested: list[httpx.Request] = []

    def notes(req: httpx.Request) -> httpx.Response:
        notes_requested.append(req)
        assert req.url.params.get("activity_filter") == "only_activity"
        return httpx.Response(200, json=[
            {"id": 1, "system": True, "body": "changed the description", "author": {"username": "bob"}, "created_at": "2026-01-02T00:00:00Z"},
            {"id": 2, "system": True, "body": "changed title from **a** to **b**", "author": {"username": "eve"}, "created_at": "2026-01-03T00:00:00Z"},
            {"id": 3, "system": True, "body": "added 1 commit", "author": {"username": "bot"}, "created_at": "2026-01-03T01:00:00Z"},
            {"id": 4, "system": False, "body": "human comment", "author": {"username": "bob"}, "created_at": "2026-01-03T02:00:00Z"},
        ])

    router3.add("GET", "/projects/o/r/issues/7/notes", notes)
    prov = make_provider(router3).get_issue_edit_provenance(repo_ref(), 7, since=since)
    fields = {(e.field, e.editor) for e in prov.edits}
    assert ("body", "bob") in fields
    assert ("title", "eve") in fields
    assert not any(e.editor == "bot" for e in prov.edits)
    assert prov.unexplained_update is False

    # query error while updated_at > since fails closed
    router4 = Router()
    router4.add("GET", "/projects/o/r/issues/7", {"iid": 7, "title": "t", "description": "d", "state": "opened", "updated_at": "2026-01-04T00:00:00Z"})
    router4.add("GET", "/projects/o/r/issues/7/notes", (500, {"message": "boom"}))
    prov4 = make_provider(router4).get_issue_edit_provenance(repo_ref(), 7, since=since)
    assert prov4.unexplained_update is True

    # list_issue_comments excludes system notes
    router5 = Router()
    router5.add("GET", "/projects/o/r/issues/7/notes", [
        {"id": 1, "system": True, "body": "changed title", "author": {"username": "x"}, "created_at": "2026-01-01T00:00:00Z"},
        {"id": 2, "system": False, "body": "hello", "author": {"username": "y"}, "created_at": "2026-01-01T00:00:00Z"},
    ])
    comments = make_provider(router5).list_issue_comments(repo_ref(), 7)
    assert [c.id for c in comments] == ["2"]


def _mr_payload(*, sha="head1", head_pipeline=None, iid=5, changes_count=None):
    data = {
        "iid": iid,
        "title": "MR",
        "description": "body",
        "state": "opened",
        "draft": True,
        "source_branch": "steward/x",
        "target_branch": "main",
        "sha": sha,
        "diff_refs": {"head_sha": sha},
        "source_project_id": 1,
        "target_project_id": 1,
        "labels": [],
        "author": {"username": "bot"},
    }
    if head_pipeline is not None:
        data["head_pipeline"] = head_pipeline
    if changes_count is not None:
        data["changes_count"] = changes_count
    return data


def _paged(payload):
    if not isinstance(payload, list):
        return payload
    def responder(req):
        page = int(req.url.params.get("page", "1"))
        return httpx.Response(200, json=payload if page == 1 else [])
    return responder


def _pipeline_router(mr, jobs, bridges=None, pipeline=None, commit=None):
    router = Router()
    router.add("GET", "/projects/o/r/merge_requests/5", mr)
    router.add("GET", lambda r: "/pipelines/" in r.url.path and r.url.path.endswith("/jobs"), _paged(jobs))
    router.add("GET", lambda r: "/pipelines/" in r.url.path and r.url.path.endswith("/bridges"), _paged(bridges if bridges is not None else []))
    if pipeline is not None:
        router.add("GET", lambda r: "/pipelines/" in r.url.path and r.url.path.split("/")[-1].isdigit(), pipeline)
    if commit is not None:
        router.add("GET", lambda r: "/repository/commits/" in r.url.path, commit)
    return router


def test_checks_pipeline_head_selection_and_stale_pending():
    # happy path MR head pipeline
    router = _pipeline_router(
        _mr_payload(head_pipeline={"id": 77, "status": "success", "sha": "head1"}),
        jobs=[{"id": 1, "name": "tests", "status": "success", "allow_failure": False}],
    )
    cs = make_provider(router).list_checks(repo_ref(), "head1", change_request_number=5, required_checks=["tests"])
    assert cs.complete is True
    assert cs.overall_bucket == "pass"

    # stale head_pipeline sha differs and not merge ref -> pending
    router_stale = _pipeline_router(
        _mr_payload(head_pipeline={"id": 77, "status": "success", "sha": "oldsha"}),
        jobs=[{"id": 1, "name": "tests", "status": "success"}],
    )
    cs_stale = make_provider(router_stale).list_checks(repo_ref(), "head1", change_request_number=5)
    assert cs_stale.overall_bucket == "pending"
    assert not any("/jobs" in r.url.path for r in router_stale.requests)

    # merged-results pipeline: sha differs, ref is merge ref, merge commit parents include head1 -> accept
    merge_sha = "mergecommit"
    router_merge = _pipeline_router(
        _mr_payload(head_pipeline={"id": 78, "status": "success", "sha": merge_sha, "ref": "refs/merge-requests/5/merge"}),
        jobs=[{"id": 1, "name": "tests", "status": "success"}],
        commit={"id": merge_sha, "parents": [{"id": "head1"}, {"id": "main"}], "title": "merge"},
    )
    cs_merge = make_provider(router_merge).list_checks(repo_ref(), "head1", change_request_number=5)
    assert cs_merge.overall_bucket == "pass"

    # merge commit parent does not include head1 -> pending
    router_merge_bad = _pipeline_router(
        _mr_payload(head_pipeline={"id": 78, "status": "success", "sha": merge_sha, "ref": "refs/merge-requests/5/merge"}),
        jobs=[{"id": 1, "name": "tests", "status": "success"}],
        commit={"id": merge_sha, "parents": [{"id": "other"}], "title": "merge"},
    )
    assert make_provider(router_merge_bad).list_checks(repo_ref(), "head1", change_request_number=5).overall_bucket == "pending"

    # branch pipeline with different sha remains pending
    router_branch = Router()
    router_branch.add("GET", "/projects/o/r/pipelines", [{"id": 80, "sha": "other", "status": "success"}])
    assert make_provider(router_branch).list_checks(repo_ref(), "head1").overall_bucket == "pending"

    # MR head differs from requested ref -> pending
    router_mr_stale = _pipeline_router(
        _mr_payload(sha="newer", head_pipeline={"id": 77, "status": "success", "sha": "newer"}),
        jobs=[{"id": 1, "name": "tests", "status": "success"}],
    )
    assert make_provider(router_mr_stale).list_checks(repo_ref(), "head1", change_request_number=5).overall_bucket == "pending"


def test_checks_jobs_pagination_mapping_approval_and_waiting_resource():
    # page2 failed job included
    def jobs_pages(req: httpx.Request) -> httpx.Response:
        page = req.url.params.get("page", "1")
        if page == "1":
            return httpx.Response(200, json=[{"id": 1, "name": "tests", "status": "success", "allow_failure": False}])
        if page == "2":
            return httpx.Response(200, json=[{"id": 2, "name": "lint", "status": "failed", "allow_failure": False}])
        return httpx.Response(200, json=[])

    router = Router()
    router.add("GET", "/projects/o/r/merge_requests/5", _mr_payload(head_pipeline={"id": 77, "status": "failed", "sha": "head1"}))
    router.add("GET", lambda r: r.url.path.endswith("/jobs"), jobs_pages)
    router.add("GET", lambda r: r.url.path.endswith("/bridges"), [])
    cs = make_provider(router).list_checks(repo_ref(), "head1", change_request_number=5)
    assert cs.complete is True
    assert cs.overall_bucket == "fail"

    # pagination error -> incomplete pending
    def jobs_error(req: httpx.Request) -> httpx.Response:
        page = req.url.params.get("page", "1")
        if page == "2":
            return httpx.Response(500, json={"message": "boom"})
        if page == "1":
            return httpx.Response(200, json=[{"id": 1, "name": "tests", "status": "success"}])
        return httpx.Response(200, json=[])

    router_err = Router()
    router_err.add("GET", "/projects/o/r/merge_requests/5", _mr_payload(head_pipeline={"id": 77, "status": "success", "sha": "head1"}))
    router_err.add("GET", lambda r: r.url.path.endswith("/jobs"), jobs_error)
    router_err.add("GET", lambda r: r.url.path.endswith("/bridges"), [])
    cs_err = make_provider(router_err).list_checks(repo_ref(), "head1", change_request_number=5)
    assert cs_err.complete is False
    assert cs_err.overall_bucket == "pending"

    # optional manual allow_failure does not block successful pipeline
    router_opt = _pipeline_router(
        _mr_payload(head_pipeline={"id": 77, "status": "success", "sha": "head1"}),
        jobs=[
            {"id": 1, "name": "tests", "status": "success", "allow_failure": False},
            {"id": 2, "name": "manual-opt", "status": "manual", "allow_failure": True},
        ],
    )
    assert make_provider(router_opt).list_checks(repo_ref(), "head1", change_request_number=5, required_checks=["tests"]).overall_bucket == "pass"

    # allow_failure failed job with pipeline success -> skip
    router_allow = _pipeline_router(
        _mr_payload(head_pipeline={"id": 77, "status": "success", "sha": "head1"}),
        jobs=[
            {"id": 1, "name": "tests", "status": "success", "allow_failure": False},
            {"id": 2, "name": "optional", "status": "failed", "allow_failure": True},
        ],
    )
    cs_allow = make_provider(router_allow).list_checks(repo_ref(), "head1", change_request_number=5, required_checks=["tests"])
    assert next(c for c in cs_allow.checks if c.name == "optional").bucket == "skip"
    assert cs_allow.overall_bucket == "pass"

    # blocking manual matched by approval_gated_checks allows pass (tests pass) and fail (tests fail)
    for test_status, expected in (("success", "pass"), ("failed", "fail")):
        router_gated = _pipeline_router(
            _mr_payload(head_pipeline={"id": 77, "status": "manual", "sha": "head1"}),
            jobs=[
                {"id": 1, "name": "tests", "status": test_status, "allow_failure": False},
                {"id": 2, "name": "deploy-prod", "status": "manual", "allow_failure": False},
            ],
        )
        cs_gated = make_provider(router_gated).list_checks(
            repo_ref(), "head1", change_request_number=5, required_checks=["tests"], approval_gated_checks=["deploy-prod"]
        )
        assert cs_gated.overall_bucket == expected

    # unmatched blocking manual remains pending
    router_manual = _pipeline_router(
        _mr_payload(head_pipeline={"id": 77, "status": "manual", "sha": "head1"}),
        jobs=[
            {"id": 1, "name": "tests", "status": "success", "allow_failure": False},
            {"id": 2, "name": "deploy-prod", "status": "manual", "allow_failure": False},
        ],
    )
    assert make_provider(router_manual).list_checks(repo_ref(), "head1", change_request_number=5).overall_bucket == "pending"

    # blocked protected deployment approval matched by approval_gated
    router_blocked = _pipeline_router(
        _mr_payload(head_pipeline={"id": 77, "status": "blocked", "sha": "head1"}),
        jobs=[
            {"id": 1, "name": "tests", "status": "success"},
            {"id": 2, "name": "deploy-prod", "status": "blocked", "allow_failure": False},
        ],
    )
    assert make_provider(router_blocked).list_checks(
        repo_ref(), "head1", change_request_number=5, approval_gated_checks=["deploy-prod"]
    ).overall_bucket == "pass"

    # waiting_for_resource: waiting_for_approval False, blocking even in approval_gated, exempt only via non_blocking
    router_wfr = _pipeline_router(
        _mr_payload(head_pipeline={"id": 77, "status": "waiting_for_resource", "sha": "head1"}),
        jobs=[
            {"id": 1, "name": "tests", "status": "success"},
            {"id": 2, "name": "resource-lock", "status": "waiting_for_resource"},
        ],
    )
    cs_wfr = make_provider(router_wfr).list_checks(
        repo_ref(), "head1", change_request_number=5, approval_gated_checks=["resource-lock"]
    )
    wfr_check = next(c for c in cs_wfr.checks if c.name == "resource-lock")
    assert wfr_check.waiting_for_approval is False
    assert cs_wfr.overall_bucket == "pending"
    cs_wfr_nb = make_provider(router_wfr).list_checks(
        repo_ref(), "head1", change_request_number=5, non_blocking_checks=["resource-lock"]
    )
    assert cs_wfr_nb.overall_bucket == "pass"

    # bridge-only pipeline with unresolved child is pending
    router_bridge = _pipeline_router(
        _mr_payload(head_pipeline={"id": 77, "status": "success", "sha": "head1"}),
        jobs=[],
        bridges=[{"id": 5, "name": "trigger-child", "status": "success", "downstream_pipeline": None}],
    )
    cs_bridge = make_provider(router_bridge).list_checks(repo_ref(), "head1", change_request_number=5)
    assert cs_bridge.overall_bucket == "pending"
    assert cs_bridge.complete is False

    # bridge with downstream success passes
    router_bridge_ok = _pipeline_router(
        _mr_payload(head_pipeline={"id": 77, "status": "success", "sha": "head1"}),
        jobs=[],
        bridges=[{"id": 5, "name": "trigger-child", "status": "success", "downstream_pipeline": {"id": 90, "status": "success", "sha": "head1"}}],
    )
    cs_bridge_ok = make_provider(router_bridge_ok).list_checks(repo_ref(), "head1", change_request_number=5)
    assert cs_bridge_ok.overall_bucket == "pass"

    # failed pipeline with zero jobs is fail/pending not green
    router_zero = _pipeline_router(
        _mr_payload(head_pipeline={"id": 77, "status": "failed", "sha": "head1"}),
        jobs=[],
    )
    cs_zero = make_provider(router_zero).list_checks(repo_ref(), "head1", change_request_number=5)
    assert cs_zero.overall_bucket in {"fail", "pending"}


def test_diffs_pagination_overflow_and_truncation():
    router = Router()
    router.add("GET", "/projects/o/r/merge_requests/1", _mr_payload(changes_count=2))

    def diffs(req: httpx.Request) -> httpx.Response:
        assert req.url.params.get("per_page") == "20"
        if req.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"old_path": "b.go", "new_path": "b.go", "diff": "@@ b @@\n+x"}])
        return httpx.Response(200, json=[{"old_path": "a.go", "new_path": "a.go", "diff": "@@ a @@\n+y"}])

    router.add("GET", "/projects/o/r/merge_requests/1/diffs", diffs)
    res = make_provider(router).get_change_request_diff(repo_ref(), 1)
    assert "@@ a @@" in res.text and "@@ b @@" in res.text
    assert res.truncated is False

    router_trunc = Router()
    router_trunc.add("GET", "/projects/o/r/merge_requests/1", _mr_payload(changes_count=1))
    router_trunc.add("GET", "/projects/o/r/merge_requests/1/diffs", [{"old_path": "a.go", "new_path": "a.go", "diff": "héllo"}])
    res_t = make_provider(router_trunc).get_change_request_diff(repo_ref(), 1, max_bytes=2)
    assert res_t.truncated is True
    assert len(res_t.text.encode("utf-8")) <= 2

    for bad_entry in ({"collapsed": True, "diff": "x"}, {"too_large": True, "diff": "x"}):
        router_bad = Router()
        router_bad.add("GET", "/projects/o/r/merge_requests/1", _mr_payload(changes_count=1))
        router_bad.add("GET", "/projects/o/r/merge_requests/1/diffs", [bad_entry])
        with pytest.raises(ProviderUnsupported):
            make_provider(router_bad).get_change_request_diff(repo_ref(), 1)

    router_count = Router()
    router_count.add("GET", "/projects/o/r/merge_requests/1", _mr_payload(changes_count=3))
    router_count.add("GET", "/projects/o/r/merge_requests/1/diffs", [{"diff": "x"}])
    with pytest.raises(ProviderUnsupported):
        make_provider(router_count).get_change_request_diff(repo_ref(), 1)

    router_plus = Router()
    router_plus.add("GET", "/projects/o/r/merge_requests/1", _mr_payload(changes_count="1000+"))
    router_plus.add("GET", "/projects/o/r/merge_requests/1/diffs", [{"diff": "x"}])
    with pytest.raises(ProviderUnsupported):
        make_provider(router_plus).get_change_request_diff(repo_ref(), 1)


def test_reviews_and_find_mr_rules():
    router = Router()
    router.add("GET", "/projects/o/r/merge_requests/5/notes", lambda req: httpx.Response(200, json=[
        {"id": 1, "system": True, "body": "changed title", "author": {"username": "steward-bot"}},
        {"id": 2, "system": False, "body": "<!-- steward:review head=abc -->", "author": {"username": "eve"}},
        {"id": 3, "system": False, "body": "review\n<!-- steward:review head=def -->", "author": {"username": "steward-bot"}},
    ]))
    reviews = make_provider(router).list_change_request_reviews(repo_ref(), 5)
    assert [r["author"] for r in reviews] == ["steward-bot"]
    assert reviews[0]["head"] == "def"

    router_post = Router()
    posts: list[dict] = []
    router_post.add("POST", "/projects/o/r/merge_requests/5/notes", lambda req: (posts.append(json.loads(req.content)) or httpx.Response(201, json={"id": 1})))
    provider = make_provider(router_post)
    provider.submit_change_request_review(
        repo_ref(), 5, body="summary", expected_head_sha="head123", event="request_changes",
        comments=[ReviewComment(path="a.py", line=2, body="finding", severity="medium")],
    )
    assert "head123" in posts[0]["body"]
    assert "a.py" in posts[0]["body"]
    with pytest.raises(ProviderUnsupported):
        provider.submit_change_request_review(repo_ref(), 5, body="x", expected_head_sha="head123", event="approve")

    router_find = Router()
    router_find.add("GET", "/projects/o/r/merge_requests", lambda req: httpx.Response(200, json=[
        {"iid": 1, "title": "fork", "description": "", "state": "closed", "draft": True, "merged_at": None,
         "source_branch": "steward/x", "target_branch": "main", "sha": "bad", "source_project_id": 99, "target_project_id": 1},
        {"iid": 2, "title": "ours", "description": "", "state": "merged", "draft": True, "merged_at": "2026-01-01T00:00:00Z",
         "source_branch": "steward/x", "target_branch": "main", "sha": "good", "source_project_id": 1, "target_project_id": 1},
    ]))
    cr = make_provider(router_find).find_change_request_by_branch(repo_ref(), "steward/x")
    assert cr is not None
    assert cr.number == 2
    assert cr.is_fork is False
    assert cr.merged is True


def test_job_trace_tail_and_404_none():
    router = Router()
    router.add("GET", "/projects/o/r/jobs/9/trace", (200, "\n".join(f"l{i}" for i in range(1, 11))))
    router.add("GET", "/projects/o/r/jobs/404/trace", (404, "not found"))
    from steward.models import Check

    provider = make_provider(router)
    check = Check(name="job", state="failed", bucket="fail", external_id="9", kind="job")
    assert provider.get_check_log(repo_ref(), check, max_lines=3).splitlines() == ["l8", "l9", "l10"]
    missing = Check(name="job", state="failed", bucket="fail", external_id="404", kind="job")
    assert provider.get_check_log(repo_ref(), missing) is None


def test_label_mutations_use_put_resource_with_add_remove_fields():
    router = Router()
    calls = []

    def put(req):
        calls.append((req.url.path, json.loads(req.content)))
        return httpx.Response(200, json={})

    router.add("PUT", lambda r: r.url.path in {"/projects/o/r/issues/7", "/projects/o/r/merge_requests/8"}, put)
    provider = make_provider(router)
    provider.add_issue_label(repo_ref(), 7, "steward:ready")
    provider.remove_issue_label(repo_ref(), 7, "steward:ready")
    provider.add_change_request_label(repo_ref(), 8, "steward:in-progress")
    provider.remove_change_request_label(repo_ref(), 8, "steward:in-progress")
    assert calls == [
        ("/projects/o/r/issues/7", {"add_labels": "steward:ready"}),
        ("/projects/o/r/issues/7", {"remove_labels": "steward:ready"}),
        ("/projects/o/r/merge_requests/8", {"add_labels": "steward:in-progress"}),
        ("/projects/o/r/merge_requests/8", {"remove_labels": "steward:in-progress"}),
    ]
