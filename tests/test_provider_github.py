from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import pytest

from steward.models import Check, RepoRef, ReviewComment
from steward.providers.base import (
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderUnsupported,
    sanitize_error,
)
from steward.providers.github import GitHubProvider
from steward.providers.http import HttpxClient


def repo_ref(path: str = "o/r") -> RepoRef:
    return RepoRef(
        provider_name="github",
        provider_type="github",
        host="github.com",
        path=path,
        web_url=f"https://github.com/{path}",
    )


class Router:
    def __init__(self) -> None:
        self.routes: list[tuple[str, str, Any]] = []
        self.requests: list[httpx.Request] = []

    def add(self, method: str, pattern: str, responder: Any) -> None:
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
                ok = path == pattern or request.url.raw_path.decode().split("?")[0] == pattern
            if ok:
                result = responder(request) if callable(responder) else responder
                if isinstance(result, httpx.Response):
                    return result
                if isinstance(result, tuple):
                    status, payload = result[0], result[1]
                    headers = result[2] if len(result) > 2 else None
                    if isinstance(payload, (dict, list)):
                        return httpx.Response(status, json=payload, headers=headers)
                    return httpx.Response(status, text=str(payload), headers=headers)
                if isinstance(result, (dict, list)):
                    return httpx.Response(200, json=result)
                return httpx.Response(200, text=str(result))
        return httpx.Response(404, json={"message": f"unrouted {request.method} {path}"})


def make_provider(
    router: Router,
    *,
    token: str | None = "token",
    url: str = "https://github.com",
    api_base: str = "https://api.github.com",
    bot_login: str | None = "steward-bot",
    **kwargs: Any,
) -> GitHubProvider:
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    client = HttpxClient(base_url=api_base, headers=headers, transport=httpx.MockTransport(router.handler))
    provider = GitHubProvider(name="github", url=url, token=token, client=client, **kwargs)
    if bot_login is not None:
        provider._bot_login = bot_login
    return provider


def test_list_open_issues_excludes_pull_requests_and_paginates():
    router = Router()

    def page1(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {"number": 1, "title": "pr", "body": "", "state": "open", "pull_request": {}, "user": {"login": "a"}},
                {"number": 2, "title": "issue", "body": "b", "state": "open", "pull_request": None, "labels": [{"name": "steward:ready"}], "user": {"login": "a"}, "updated_at": "2026-01-01T00:00:00Z", "html_url": "https://github.com/o/r/issues/2"},
            ],
            headers={"Link": '<https://api.github.com/repos/o/r/issues?page=2&per_page=100>; rel="next"'},
        )

    def page2(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[{"number": 3, "title": "issue3", "body": "c", "state": "open", "user": {"login": "b"}}],
        )

    router.add("GET", "/repos/o/r/issues", lambda req: page1(req) if req.url.params.get("page") != "2" else page2(req))
    provider = make_provider(router)
    issues = provider.list_open_issues(repo_ref())
    assert [i.number for i in issues] == [2, 3]
    assert issues[0].labels == ("steward:ready",)
    assert issues[0].author == "a"


def test_get_issue_label_event_paginates_to_latest_page():
    router = Router()

    def events(req: httpx.Request) -> httpx.Response:
        if req.url.params.get("page") == "2":
            return httpx.Response(
                200,
                json=[
                    {"id": 20, "event": "labeled", "label": {"name": "steward:ready"}, "actor": {"login": "writer"}, "created_at": "2026-01-02T00:00:00Z"},
                ],
            )
        return httpx.Response(
            200,
            json=[
                {"id": 10, "event": "labeled", "label": {"name": "steward:ready"}, "actor": {"login": "triage"}, "created_at": "2026-01-01T00:00:00Z"},
            ],
            headers={"Link": '<https://api.github.com/repos/o/r/issues/7/events?page=2&per_page=100>; rel="next"'},
        )

    router.add("GET", "/repos/o/r/issues/7/events", events)
    provider = make_provider(router)
    event = provider.get_issue_label_event(repo_ref(), 7, "steward:ready")
    assert event is not None
    assert event.event_id == "20"
    assert event.actor == "writer"
    assert event.label == "steward:ready"
    assert event.created_at == "2026-01-02T00:00:00Z"


def test_can_actor_write_permissions_and_self_bot():
    router = Router()

    def perm(request: httpx.Request) -> httpx.Response:
        actor = request.url.path.split("/")[-2]
        mapping = {
            "writer": (200, {"permission": "write"}),
            "maint": (200, {"permission": "maintain"}),
            "admin": (200, {"permission": "admin"}),
            "triage": (200, {"permission": "triage"}),
            "reader": (200, {"permission": "read"}),
            "none": (200, {"permission": "none"}),
            "absent": (404, {"message": "Not Found"}),
        }
        status, payload = mapping.get(actor, (404, {"message": "Not Found"}))
        return httpx.Response(status, json=payload)

    router.add("GET", lambda r: "/collaborators/" in r.url.path and r.url.path.endswith("/permission"), perm)
    provider = make_provider(router, bot_login="steward-bot")
    assert provider.can_actor_write(repo_ref(), "writer") is True
    assert provider.can_actor_write(repo_ref(), "maint") is True
    assert provider.can_actor_write(repo_ref(), "admin") is True
    for bad in ("triage", "reader", "none", "absent", "steward-bot", ""):
        assert provider.can_actor_write(repo_ref(), bad) is False


def test_get_issue_edit_provenance_detects_body_and_title_edits_and_fails_closed():
    since = "2026-01-01T00:00:00Z"
    router = Router()

    def graphql(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        query = payload["query"]
        if "userContentEdits" in query:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            "issue": {
                                "updatedAt": "2026-01-03T00:00:00Z",
                                "lastEditedAt": "2026-01-02T00:00:00Z",
                                "userContentEdits": {
                                    "pageInfo": {"hasPreviousPage": False},
                                    "nodes": [
                                        {"editedAt": "2026-01-02T00:00:00Z", "editor": {"login": "bob"}}
                                    ],
                                },
                            }
                        }
                    }
                },
            )
        return httpx.Response(200, json={"errors": [{"message": "boom"}]})

    def events(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {"id": 1, "event": "labeled", "label": {"name": "steward:in-progress"}, "actor": {"login": "bot"}, "created_at": "2026-01-02T01:00:00Z"},
                {"id": 2, "event": "commented", "actor": {"login": "carol"}, "created_at": "2026-01-02T02:00:00Z"},
                {"id": 3, "event": "renamed", "actor": {"login": "eve"}, "created_at": "2026-01-03T00:00:00Z"},
            ],
        )

    router.add("POST", "/graphql", graphql)
    router.add("GET", "/repos/o/r/issues/7/events", events)
    router.add("GET", "/repos/o/r/issues/7", {"updated_at": "2026-01-03T00:00:00Z", "state": "open"})
    provider = make_provider(router)
    prov = provider.get_issue_edit_provenance(repo_ref(), 7, since=since)
    assert prov.supported is True
    fields = {(e.field, e.editor) for e in prov.edits}
    assert ("body", "bob") in fields
    assert ("title", "eve") in fields
    assert not any(e.editor in {"bot", "carol"} for e in prov.edits)
    assert prov.unexplained_update is False

    # truncated GraphQL history -> fail closed
    router2 = Router()

    def graphql_trunc(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "repository": {
                        "issue": {
                            "updatedAt": "2026-01-03T00:00:00Z",
                            "lastEditedAt": "2026-01-02T00:00:00Z",
                            "userContentEdits": {
                                "pageInfo": {"hasPreviousPage": True},
                                "nodes": [],
                            },
                        }
                    }
                }
            },
        )

    router2.add("POST", "/graphql", graphql_trunc)
    router2.add("GET", "/repos/o/r/issues/7/events", [])
    prov2 = make_provider(router2).get_issue_edit_provenance(repo_ref(), 7, since=since)
    assert prov2.unexplained_update is True

    # GraphQL error while updated_at > since -> unexplained_update
    router3 = Router()
    router3.add("POST", "/graphql", lambda req: httpx.Response(200, json={"errors": [{"message": "nope"}]}))
    router3.add("GET", "/repos/o/r/issues/7", {"updated_at": "2026-01-03T00:00:00Z", "state": "open"})
    router3.add("GET", "/repos/o/r/issues/7/events", [])
    prov3 = make_provider(router3).get_issue_edit_provenance(repo_ref(), 7, since=since)
    assert prov3.unexplained_update is True


def test_review_payload_commit_id_side_inline_fallback_and_bot_downgrade():
    router = Router()
    payloads: list[dict] = []

    def get_pr(request: httpx.Request) -> httpx.Response:
        author = request.url.path.split("/")[-1]
        return {
            "number": int(author),
            "title": "t",
            "body": "b",
            "state": "open",
            "draft": True,
            "head": {"ref": "steward/x", "sha": "head1", "repo": {"full_name": "o/r"}},
            "base": {"ref": "main", "repo": {"full_name": "o/r"}},
            "user": {"login": "alice"},
        }

    def post_review(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        payloads.append(payload)
        if len(payloads) == 1 and payload.get("comments"):
            return httpx.Response(422, json={"message": "invalid inline location"})
        return httpx.Response(200, json={"id": 1})

    router.add("GET", lambda r: r.url.path.startswith("/repos/o/r/pulls/") and r.url.path.split("/")[-1].isdigit(), get_pr)
    router.add("POST", lambda r: r.url.path.endswith("/reviews"), post_review)
    router.add("GET", "/user", {"login": "steward-bot"})
    provider = make_provider(router, bot_login=None)
    provider.submit_change_request_review(
        repo_ref(),
        5,
        body="summary",
        expected_head_sha="head1",
        event="request_changes",
        comments=[ReviewComment(path="a.py", line=3, body="finding", severity="high", side="RIGHT")],
    )
    assert payloads[0]["commit_id"] == "head1"
    assert payloads[0]["event"] == "REQUEST_CHANGES"
    assert payloads[0]["comments"][0]["path"] == "a.py"
    assert payloads[0]["comments"][0]["side"] == "RIGHT"
    assert "comments" not in payloads[1]
    assert "a.py" in payloads[1]["body"]

    # approve rejected before any HTTP
    with pytest.raises(ProviderUnsupported):
        provider.submit_change_request_review(repo_ref(), 5, body="x", expected_head_sha="head1", event="approve")

    # bot-authored PR: request_changes downgraded to COMMENT with verdict in body
    router2 = Router()
    seen: list[dict] = []
    router2.add("GET", "/repos/o/r/pulls/6", {
        "number": 6, "title": "t", "body": "b", "state": "open", "draft": True,
        "head": {"ref": "steward/x", "sha": "h", "repo": {"full_name": "o/r"}},
        "base": {"ref": "main", "repo": {"full_name": "o/r"}},
        "user": {"login": "steward-bot"},
    })
    router2.add("GET", "/user", {"login": "steward-bot"})
    router2.add("POST", lambda r: r.url.path.endswith("/reviews"), lambda req: (seen.append(json.loads(req.content)) or httpx.Response(200, json={})))
    provider2 = make_provider(router2, bot_login=None)
    provider2.submit_change_request_review(repo_ref(), 6, body="sum", expected_head_sha="h", event="request_changes")
    assert seen[0]["event"] == "COMMENT"
    assert "request_changes" in seen[0]["body"].lower() or "request changes" in seen[0]["body"].lower()


def test_change_request_diff_406_unsupported_and_truncation():
    router = Router()
    router.add("GET", "/repos/o/r/pulls/1", lambda req: httpx.Response(406, text="too large"))
    provider = make_provider(router)
    with pytest.raises(ProviderUnsupported):
        provider.get_change_request_diff(repo_ref(), 1)

    router2 = Router()

    def diff(request: httpx.Request) -> httpx.Response:
        assert request.headers["Accept"] == "application/vnd.github.v3.diff"
        return httpx.Response(200, text="héllo world")

    router2.add("GET", "/repos/o/r/pulls/2", diff)
    result = make_provider(router2).get_change_request_diff(repo_ref(), 2, max_bytes=4)
    assert result.truncated is True
    assert len(result.text.encode("utf-8")) <= 4


def test_reviews_recovery_marker_and_branch_head_exact_match():
    router = Router()
    router.add("GET", "/repos/o/r/pulls/3/reviews", [
        {"id": 1, "user": {"login": "steward-bot"}, "commit_id": "abc", "body": "ok\n<!-- steward:review head=abc -->", "state": "COMMENTED"}
    ])
    reviews = make_provider(router).list_change_request_reviews(repo_ref(), 3)
    assert reviews[0]["author"] == "steward-bot"
    assert reviews[0]["commit_id"] == "abc"
    assert "steward:review head=abc" in reviews[0]["body"]

    branch = "steward/issue-1"
    encoded = quote(branch, safe="")
    router2 = Router()

    def branch_handler(request: httpx.Request) -> httpx.Response:
        assert encoded in request.url.raw_path.decode()
        return {"name": branch, "commit": {"sha": "deadbeef"}}

    router2.add("GET", lambda r: "/branches/" in r.url.path, branch_handler)
    assert make_provider(router2).get_branch_head(repo_ref(), branch) == "deadbeef"

    router3 = Router()
    router3.add("GET", lambda r: "/branches/" in r.url.path, [{"name": "steward/issue-1-other", "commit": {"sha": "bad"}}])
    assert make_provider(router3).get_branch_head(repo_ref(), branch) is None

    router4 = Router()
    router4.add("GET", lambda r: "/branches/" in r.url.path, (404, {"message": "Not Found"}))
    assert make_provider(router4).get_branch_head(repo_ref(), branch) is None


def test_find_change_request_by_branch_excludes_forks_and_sets_merged():
    router = Router()

    def pulls(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("state") == "all"
        assert request.url.params.get("head") == "o:steward/x"
        return httpx.Response(
            200,
            json=[
                {
                    "number": 1, "title": "fork", "body": "", "state": "closed",
                    "head": {"ref": "steward/x", "sha": "bad", "repo": {"full_name": "other/r"}},
                    "base": {"ref": "main", "repo": {"full_name": "o/r"}},
                    "user": {"login": "eve"}, "draft": True, "merged_at": None,
                },
                {
                    "number": 2, "title": "ours", "body": "", "state": "closed",
                    "head": {"ref": "steward/x", "sha": "good", "repo": {"full_name": "o/r"}},
                    "base": {"ref": "main", "repo": {"full_name": "o/r"}},
                    "user": {"login": "steward-bot"}, "draft": True, "merged_at": None,
                    "author_association": "NONE",
                },
            ],
        )

    router.add("GET", "/repos/o/r/pulls", pulls)
    cr = make_provider(router).find_change_request_by_branch(repo_ref(), "steward/x")
    assert cr is not None
    assert cr.number == 2
    assert cr.is_fork is False
    assert cr.merged is False
    assert cr.head_repo == "o/r"


def _check_run(name, *, id=1, status="completed", conclusion="success", suite=10, workflow_run=100, attempt=1, app_id=1):
    return {
        "id": id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "check_suite": {"id": suite},
        "app": {"id": app_id, "slug": "github-actions"},
        "details_url": f"https://github.com/o/r/actions/runs/{workflow_run}/job/{id}",
        "html_url": f"https://github.com/o/r/actions/runs/{workflow_run}/job/{id}",
        "run_attempt": attempt,
    }


def test_list_checks_mapping_dedup_aggregation_fingerprint():
    def base_router(check_runs, statuses=None, status_total=None):
        router = Router()
        router.add("GET", lambda r: "/check-runs" in r.url.path, {"total_count": len(check_runs), "check_runs": check_runs})
        payload = {"state": "success", "statuses": statuses or [], "total_count": status_total if status_total is not None else len(statuses or [])}
        router.add("GET", lambda r: r.url.path.endswith("/status"), payload)
        return router

    router = base_router(
        [
            _check_run("tests", id=1, status="completed", conclusion="success"),
            _check_run("lint", id=2, status="queued"),
            _check_run("deploy", id=3, status="waiting", conclusion=None),
        ]
    )
    cs = make_provider(router).list_checks(repo_ref(), "sha1")
    assert cs.overall_bucket == "pending"
    assert any(c.name == "deploy" and c.waiting_for_approval for c in cs.checks)

    cs2 = make_provider(base_router([
        _check_run("tests", id=1),
        _check_run("deploy", id=3, status="waiting", conclusion=None),
    ])).list_checks(repo_ref(), "sha1", approval_gated_checks=["deploy"], required_checks=["tests"])
    assert cs2.overall_bucket == "pass"

    cs_unconfigured = make_provider(base_router([
        _check_run("tests", id=1),
        _check_run("deploy", id=3, status="waiting", conclusion=None),
    ])).list_checks(repo_ref(), "sha1", required_checks=["tests"])
    assert cs_unconfigured.overall_bucket == "pending"

    cs_skip = make_provider(base_router([
        _check_run("tests", id=1),
        _check_run("opt", id=2, status="completed", conclusion="skipped"),
    ])).list_checks(repo_ref(), "sha1", required_checks=["tests"])
    assert cs_skip.overall_bucket == "pass"
    cs_skip_only = make_provider(base_router([
        _check_run("opt", id=2, status="completed", conclusion="skipped"),
    ])).list_checks(repo_ref(), "sha1")
    assert cs_skip_only.overall_bucket == "skip"

    cs_fail = make_provider(base_router([
        _check_run("tests", id=1),
        _check_run("lint", id=2, status="completed", conclusion="failure"),
    ])).list_checks(repo_ref(), "sha1", required_checks=["tests"])
    assert cs_fail.overall_bucket == "fail"
    assert base_router([_check_run("tests", id=1)], statuses=[]) is not None
    # empty combined status total_count=0 is ignored
    cs_empty_status = make_provider(base_router([_check_run("tests", id=1)], statuses=[], status_total=0)).list_checks(
        repo_ref(), "sha1", required_checks=["tests"]
    )
    assert cs_empty_status.overall_bucket == "pass"
    # commit status error -> fail
    cs_status_error = make_provider(base_router([_check_run("tests", id=1)], statuses=[{"id": 5, "context": "ci/old", "state": "error"}])).list_checks(
        repo_ref(), "sha1", required_checks=["tests"]
    )
    assert cs_status_error.overall_bucket == "fail"

    # dedup same workflow run keeps latest attempt; distinct workflow runs both retained
    dedup = make_provider(base_router([
        _check_run("build", id=1, workflow_run=100, attempt=1),
        _check_run("build", id=2, workflow_run=100, attempt=2),
        _check_run("other", id=3, workflow_run=200, attempt=1),
    ])).list_checks(repo_ref(), "sha1")
    names = [c.name for c in dedup.checks]
    assert names.count("build") == 1
    assert names.count("other") == 1
    build = next(c for c in dedup.checks if c.name == "build")
    assert "2" in (build.external_id or "")

    # same-head re-run changes fingerprint
    fp1 = make_provider(base_router([_check_run("tests", id=1, workflow_run=100, attempt=1)])).list_checks(repo_ref(), "sha1").fingerprint
    fp2 = make_provider(base_router([_check_run("tests", id=2, workflow_run=100, attempt=2)])).list_checks(repo_ref(), "sha1").fingerprint
    assert fp1 != fp2

    # page-2 failure: incomplete fetch => complete false / pending
    router_page_err = Router()
    router_page_err.add(
        "GET",
        lambda r: "/check-runs" in r.url.path,
        lambda req: httpx.Response(
            200,
            json={"total_count": 2, "check_runs": [_check_run("tests", id=1)]},
            headers={"Link": '<https://api.github.com/repos/o/r/commits/sha1/check-runs?page=2>; rel="next"'},
        ) if req.url.params.get("page") != "2" else httpx.Response(500, json={"message": "boom"}),
    )
    router_page_err.add("GET", lambda r: r.url.path.endswith("/status"), {"total_count": 0, "statuses": []})
    cs_incomplete = make_provider(router_page_err).list_checks(repo_ref(), "sha1")
    assert cs_incomplete.complete is False
    assert cs_incomplete.overall_bucket == "pending"


def test_list_checks_403_check_runs_raises_auth_error():
    router = Router()
    router.add("GET", lambda r: "/check-runs" in r.url.path, (403, {"message": "Resource not accessible by integration"}))
    with pytest.raises(ProviderAuthError):
        make_provider(router).list_checks(repo_ref(), "sha1")


def test_get_check_log_actions_redirect_and_non_actions(monkeypatch):
    router = Router()
    router.add("GET", "/repos/o/r/actions/jobs/55/logs", (302, "redirect", {"Location": "https://signed.example/log"}))
    provider = make_provider(router)
    calls = []

    def fake_fetch(url, **kwargs):
        calls.append((url, kwargs))
        return "\n".join(f"line{i}" for i in range(1, 11))

    import steward.providers.github as gh

    monkeypatch.setattr(gh, "fetch_presigned_log", fake_fetch)
    check = Check(
        name="test",
        state="completed/failure",
        bucket="fail",
        details_url="https://github.com/o/r/actions/runs/9/job/55",
        external_id="1:1",
        kind="check_run",
    )
    log = provider.get_check_log(repo_ref(), check, max_lines=3)
    assert log is not None
    assert log.splitlines() == ["line8", "line9", "line10"]
    assert calls[0][0] == "https://signed.example/log"

    # non-Actions external check returns None without hitting Actions API
    before = len(router.requests)
    external = Check(name="circle", state="x", bucket="fail", details_url="https://circleci.com/foo", kind="check_run")
    assert provider.get_check_log(repo_ref(), external) is None
    assert len(router.requests) == before

    # oversized/rejected redirect -> None
    monkeypatch.setattr(gh, "fetch_presigned_log", lambda *a, **k: (_ for _ in ()).throw(ProviderError("too big")))
    assert provider.get_check_log(repo_ref(), check) is None


def test_remove_label_404_is_idempotent():
    router = Router()
    router.add("DELETE", lambda r: "/labels/" in r.url.path, (404, {"message": "Not Found"}))
    make_provider(router).remove_issue_label(repo_ref(), 7, "steward:reply")


def test_create_pull_request_sends_draft_and_normalizes_fields():
    router = Router()
    seen: list[dict] = []

    def create(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            201,
            json={
                "number": 9,
                "title": "T",
                "body": "B",
                "state": "open",
                "draft": True,
                "head": {"ref": "steward/issue-7-1", "sha": "abc", "repo": {"full_name": "o/r"}},
                "base": {"ref": "main", "repo": {"full_name": "o/r"}},
                "user": {"login": "steward-bot"},
                "labels": [{"name": "x"}],
                "author_association": "NONE",
                "merged_at": None,
            },
        )

    router.add("POST", "/repos/o/r/pulls", create)
    cr = make_provider(router).create_change_request(
        repo_ref(), source_branch="steward/issue-7-1", target_branch="main", title="T", body="B", draft=True
    )
    assert seen[0]["draft"] is True
    assert seen[0]["head"] == "steward/issue-7-1"
    assert cr.number == 9
    assert cr.is_fork is False
    assert cr.head_repo == "o/r"
    assert cr.author_association == "NONE"
    assert cr.merged is False
    assert cr.labels == ("x",)


def test_probe_repo_capabilities_workflow_permissions_and_check_auth():
    def build(workflow_response):
        router = Router()
        router.add("GET", "/repos/o/r", {"default_branch": "main"})
        router.add("GET", "/repos/o/r/branches/main", {"name": "main", "commit": {"sha": "headsha"}})
        router.add("GET", lambda r: "/check-runs" in r.url.path, {"total_count": 0, "check_runs": []})
        router.add("GET", lambda r: r.url.path.endswith("/status"), {"total_count": 0, "statuses": []})
        router.add("GET", "/repos/o/r/actions/runs", {"total_count": 0, "workflow_runs": []})
        router.add("GET", "/repos/o/r/actions/permissions/workflow", workflow_response)
        return router

    ok_router = build({"default_workflow_permissions": "read", "can_approve_pull_request_reviews": False})
    result = make_provider(ok_router).probe_repo_capabilities(repo_ref())
    assert result["ok"] is True

    bad_router = build({"default_workflow_permissions": "write", "can_approve_pull_request_reviews": False})
    result_bad = make_provider(bad_router).probe_repo_capabilities(repo_ref())
    assert result_bad["ok"] is False
    assert any("workflow" in e.lower() for e in result_bad["errors"])

    approve_router = build({"default_workflow_permissions": "read", "can_approve_pull_request_reviews": True})
    assert make_provider(approve_router).probe_repo_capabilities(repo_ref())["ok"] is False

    warn_router = build((403, {"message": "forbidden"}))
    result_warn = make_provider(warn_router).probe_repo_capabilities(repo_ref())
    assert result_warn["ok"] is True
    assert result_warn["warnings"]

    perm_router = Router()
    perm_router.add("GET", "/repos/o/r", {"default_branch": "main"})
    perm_router.add("GET", "/repos/o/r/branches/main", {"name": "main", "commit": {"sha": "headsha"}})
    perm_router.add("GET", lambda r: "/check-runs" in r.url.path, (403, {"message": "Resource not accessible by integration"}))
    result_403 = make_provider(perm_router).probe_repo_capabilities(repo_ref())
    assert result_403["ok"] is False
    assert any("check-runs" in e for e in result_403["errors"])


def test_github_app_token_mint_cache_refresh_and_active_secrets(monkeypatch):
    router = Router()
    minted = []

    def mint(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/access_tokens")
        minted.append(request.headers.get("Authorization"))
        token = "ghs_first_token_value_1234567890" if len(minted) == 1 else "ghs_second_token_value_1234567890"
        return httpx.Response(201, json={"token": token, "expires_at": "2099-01-01T00:00:00Z"})

    router.add("POST", lambda r: r.url.path.endswith("/access_tokens"), mint)
    router.add("GET", "/app", {"slug": "steward-app"})
    client = HttpxClient(base_url="https://api.github.com", headers={"Accept": "application/vnd.github+json"}, transport=httpx.MockTransport(router.handler))
    provider = GitHubProvider(
        name="github",
        url="https://github.com",
        token=None,
        client=client,
        app_id=123,
        installation_id=456,
        private_key="PRIVATE-KEY-SECRET",
    )
    monkeypatch.setattr(provider, "_create_app_jwt", lambda: "jwt-token")
    user = provider.check_auth()
    assert user.login == "steward-app[bot]"
    assert len(minted) == 1
    assert minted[0] == "Bearer jwt-token"
    assert provider.check_auth().login == "steward-app[bot]"
    assert len(minted) == 1

    provider._installation_token_expires_at = time.time() + 100
    username, password = provider.get_git_credentials(repo_ref())
    assert username == "x-access-token"
    assert password == "ghs_second_token_value_1234567890"
    assert len(minted) == 2

    secrets = provider.active_secrets()
    assert "PRIVATE-KEY-SECRET" in secrets
    assert "ghs_first_token_value_1234567890" in secrets
    assert "ghs_second_token_value_1234567890" in secrets
    cleaned = sanitize_error("failed with ghs_second_token_value_1234567890", secrets)
    assert "ghs_second_token_value_1234567890" not in cleaned


def test_graphql_ready_draft_endpoints_and_errors():
    router = Router()

    def graphql(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        query = payload["query"]
        if "pullRequest(number" in query and "mutation" not in query:
            return httpx.Response(200, json={"data": {"repository": {"pullRequest": {"id": "PR_node_1"}}}})
        if "markPullRequestReadyForReview" in query:
            assert payload["variables"]["id"] == "PR_node_1"
            return httpx.Response(200, json={"data": {"markPullRequestReadyForReview": {"pullRequest": {"isDraft": False}}}})
        if "convertPullRequestToDraft" in query:
            return httpx.Response(200, json={"data": {"convertPullRequestToDraft": {"pullRequest": {"isDraft": True}}}})
        return httpx.Response(200, json={"errors": [{"message": "bad"}]})

    router.add("POST", "/graphql", graphql)
    provider = make_provider(router, url="https://github.com", api_base="https://api.github.com", bot_login="bot")
    provider.mark_ready_for_review(repo_ref(), 4)
    provider.convert_to_draft(repo_ref(), 4)
    graphql_requests = [r for r in router.requests if r.url.path == "/graphql"]
    assert len(graphql_requests) == 4
    assert all(str(r.url) == "https://api.github.com/graphql" for r in graphql_requests)

    # GHES endpoint {url}/api/graphql
    router2 = Router()

    def ghes_graphql(req: httpx.Request) -> httpx.Response:
        query = json.loads(req.content)["query"]
        if "markPullRequestReadyForReview" in query:
            return httpx.Response(200, json={"data": {"markPullRequestReadyForReview": {"pullRequest": {"isDraft": False}}}})
        return httpx.Response(200, json={"data": {"repository": {"pullRequest": {"id": "n"}}}})

    router2.add("POST", lambda r: r.url.path == "/api/graphql", ghes_graphql)
    provider2 = make_provider(
        router2,
        url="https://ghe.example.com",
        api_base="https://ghe.example.com/api/v3",
    )
    provider2.mark_ready_for_review(repo_ref(), 1)
    assert any(str(r.url) == "https://ghe.example.com/api/graphql" for r in router2.requests)

    # GraphQL error fails closed
    router3 = Router()
    router3.add("POST", "/graphql", {"errors": [{"message": "nope"}]})
    with pytest.raises(ProviderError):
        make_provider(router3).mark_ready_for_review(repo_ref(), 1)


def test_graphql_truncated_history_is_unexplained_even_with_matching_edit():
    router = Router()
    router.add("POST", "/graphql", lambda req: httpx.Response(200, json={
        "data": {"repository": {"issue": {
            "updatedAt": "2026-01-03T00:00:00Z",
            "lastEditedAt": "2026-01-02T00:00:00Z",
            "userContentEdits": {
                "pageInfo": {"hasPreviousPage": True},
                "nodes": [{"editedAt": "2026-01-02T00:00:00Z", "editor": {"login": "bob"}}],
            },
        }}}
    }))
    router.add("GET", "/repos/o/r/issues/7/events", [])
    prov = make_provider(router).get_issue_edit_provenance(repo_ref(), 7, since="2026-01-01T00:00:00Z")
    assert prov.unexplained_update is True


def test_github_app_check_auth_uses_jwt_for_app_endpoint(monkeypatch):
    router = Router()
    seen = {}

    def mint(req):
        return httpx.Response(201, json={"token": "ghs_installation_token", "expires_at": "2099-01-01T00:00:00Z"})

    def app(req):
        seen["app_auth"] = req.headers.get("Authorization")
        return httpx.Response(200, json={"slug": "steward-app"})

    router.add("POST", lambda r: r.url.path.endswith("/access_tokens"), mint)
    router.add("GET", "/app", app)
    client = HttpxClient(base_url="https://api.github.com", transport=httpx.MockTransport(router.handler))
    provider = GitHubProvider(
        name="github", url="https://github.com", token=None, client=client,
        app_id=1, installation_id=2, private_key="private-key",
    )
    monkeypatch.setattr(provider, "_create_app_jwt", lambda: "app-jwt")
    assert provider.check_auth().login == "steward-app[bot]"
    assert seen["app_auth"] == "Bearer app-jwt"


def test_commit_statuses_paginate_and_verify_total_count():
    router = Router()
    router.add("GET", lambda r: "/check-runs" in r.url.path, {"total_count": 0, "check_runs": []})

    def status(req):
        if req.url.params.get("page") == "2":
            return httpx.Response(200, json={"state": "failure", "total_count": 2, "statuses": [
                {"id": 2, "context": "required", "state": "failure"}
            ]})
        return httpx.Response(200, json={"state": "success", "total_count": 2, "statuses": [
            {"id": 1, "context": "other", "state": "success"}
        ]}, headers={"Link": '<https://api.github.com/repos/o/r/commits/sha/status?page=2>; rel="next"'})

    router.add("GET", lambda r: r.url.path.endswith("/status"), status)
    cs = make_provider(router).list_checks(repo_ref(), "sha", required_checks=["required"])
    assert cs.complete is True
    assert cs.overall_bucket == "fail"
    assert any(c.name == "required" and c.bucket == "fail" for c in cs.checks)
