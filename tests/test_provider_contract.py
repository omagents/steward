from __future__ import annotations

from typing import Any

import httpx
import pytest

import steward.providers  # noqa: F401 - triggers registration
from steward.models import ChangeRequest, CheckSet, DiffResult, RepoRef
from steward.providers import available_types, SCMProvider
from steward.providers.base import ProviderError, ProviderUnsupported
from steward.providers.http import HttpxClient


REQUIRED_METHODS = [
    "check_auth",
    "get_git_credentials",
    "active_secrets",
    "can_actor_write",
    "get_repo",
    "get_default_branch",
    "list_open_issues",
    "get_issue",
    "list_issue_comments",
    "get_issue_label_event",
    "get_issue_edit_provenance",
    "post_issue_comment",
    "add_issue_label",
    "remove_issue_label",
    "list_open_change_requests",
    "find_change_request_by_branch",
    "get_change_request",
    "list_change_request_comments",
    "list_change_request_reviews",
    "get_branch_head",
    "get_change_request_files",
    "get_change_request_diff",
    "create_change_request",
    "mark_ready_for_review",
    "convert_to_draft",
    "submit_change_request_review",
    "post_change_request_comment",
    "add_change_request_label",
    "remove_change_request_label",
    "list_checks",
    "get_check_log",
    "probe_repo_capabilities",
]


def refs():
    return {
        "github": RepoRef("github", "github", "github.com", "o/r", "https://github.com/o/r"),
        "gitea": RepoRef("gitea", "gitea", "gitea.example.com", "o/r", "https://gitea.example.com/o/r"),
        "gitlab": RepoRef("gitlab", "gitlab", "gitlab.example.com", "o/r", "https://gitlab.example.com/o/r"),
    }


def make_providers():
    def gitlab_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if "/merge_requests/1/diffs" in path:
            return httpx.Response(200, json=[{"old_path": "a", "new_path": "a", "diff": "@@\n+x"}])
        if path.endswith("/merge_requests/1"):
            return httpx.Response(200, json={
                "iid": 1, "title": "MR", "description": "b", "state": "opened", "draft": True,
                "source_branch": "steward/x", "target_branch": "main", "sha": "ref",
                "source_project_id": 1, "target_project_id": 1, "labels": [], "author": {"username": "bot"},
                "changes_count": 1, "head_pipeline": {"id": 1, "sha": "ref", "status": "success"},
            })
        if path.endswith("/jobs") or path.endswith("/bridges"):
            return httpx.Response(200, json=[])
        if path.endswith("/pipelines"):
            return httpx.Response(200, json=[{"id": 1, "sha": "ref", "status": "success"}])
        if "/merge_requests/1/notes" in path:
            page = req.url.params.get("page", "1")
            if page == "2":
                return httpx.Response(200, json=[{"id": 201, "system": False, "body": "<!-- steward:review head=abc -->", "author": {"username": "steward-bot"}}])
            if page == "1":
                items = [{"id": i, "system": False, "body": "x", "author": {"username": "eve"}} for i in range(100)]
                items[0]["body"] = "<!-- steward:review head=dead -->"
                return httpx.Response(200, json=items)
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": "unrouted"})

    def gitea_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/issues/1/comments"):
            page = req.url.params.get("page", "1")
            if page == "2":
                return httpx.Response(200, json=[{"id": 201, "body": "done\n<!-- steward:review head=abc -->", "user": {"login": "steward-bot"}}])
            if page == "1":
                items = [{"id": i, "body": "x", "user": {"login": "eve"}} for i in range(100)]
                items[0]["body"] = "<!-- steward:review head=dead -->"
                return httpx.Response(200, json=items)
            return httpx.Response(200, json=[])
        if path.endswith("/statuses"):
            return httpx.Response(200, json=[])
        if path.endswith("/pulls/1.diff"):
            return httpx.Response(200, text="diff --git a/a b/a\n+x")
        if path.endswith("/pulls/1"):
            return httpx.Response(200, json={
                "number": 1, "title": "T", "body": "b", "state": "open", "draft": True,
                "head": {"ref": "steward/x", "sha": "ref", "repo_id": 1},
                "base": {"ref": "main", "repo_id": 1}, "user": {"login": "bot"}, "merged": False,
            })
        return httpx.Response(404, json={"message": "unrouted"})

    def github_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if "/check-runs" in path:
            return httpx.Response(200, json={"total_count": 0, "check_runs": []})
        if path.endswith("/status"):
            return httpx.Response(200, json={"total_count": 0, "statuses": []})
        if "/pulls/1/reviews" in path:
            page = req.url.params.get("page", "1")
            if page == "2":
                return httpx.Response(200, json=[{"id": 201, "user": {"login": "steward-bot"}, "commit_id": "abc", "body": "<!-- steward:review head=abc -->"}])
            if page == "1":
                items = [{"id": i, "user": {"login": "eve"}, "commit_id": "x", "body": "x"} for i in range(100)]
                items[0]["body"] = "<!-- steward:review head=dead -->"
                return httpx.Response(200, json=items)
            return httpx.Response(200, json=[])
        if path.endswith("/pulls/1"):
            return httpx.Response(200, text="diff --git a/a b/a\n+x", headers={"Content-Type": "text/plain"})
        if path.endswith("/pulls/1"):
            return httpx.Response(200, json={})
        if path.endswith("/pulls/1") and req.headers.get("Accept") == "application/vnd.github.v3.diff":
            return httpx.Response(200, text="diff")
        return httpx.Response(404, json={"message": f"unrouted {path}"})

    # GitHub diff uses same path with Accept header; return diff text for any GET /pulls/1
    def github_handler2(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/pulls/1") and req.method == "GET":
            if "diff" in (req.headers.get("Accept") or ""):
                return httpx.Response(200, text="diff --git a/a b/a\n+x")
            return httpx.Response(200, json={
                "number": 1, "title": "PR", "body": "b", "state": "open", "draft": True,
                "head": {"ref": "steward/x", "sha": "ref", "repo": {"full_name": "o/r"}},
                "base": {"ref": "main", "repo": {"full_name": "o/r"}},
                "user": {"login": "bot"}, "author_association": "NONE", "merged_at": None,
            })
        return github_handler(req)

    from steward.providers.gitea import GiteaProvider
    from steward.providers.github import GitHubProvider
    from steward.providers.gitlab import GitLabProvider

    providers = {
        "github": GitHubProvider(
            name="github", url="https://github.com", token="t",
            client=HttpxClient(base_url="https://api.github.com", transport=httpx.MockTransport(github_handler2)),
        ),
        "gitea": GiteaProvider(
            name="gitea", url="https://gitea.example.com", token="t",
            client=HttpxClient(base_url="https://gitea.example.com", transport=httpx.MockTransport(gitea_handler)),
        ),
        "gitlab": GitLabProvider(
            name="gitlab", url="https://gitlab.example.com", token="t",
            client=HttpxClient(base_url="https://gitlab.example.com", transport=httpx.MockTransport(gitlab_handler)),
        ),
    }
    providers["github"]._bot_login = "steward-bot"
    providers["gitea"]._bot_login = "steward-bot"
    providers["gitlab"]._bot_login = "steward-bot"
    return providers


def test_available_types_registers_exactly_three_providers():
    assert available_types() == ["gitea", "github", "gitlab"]
    providers = make_providers()
    for name, provider in providers.items():
        assert isinstance(provider, SCMProvider)
        assert provider.type_name == name
        assert isinstance(provider.capabilities, frozenset)
        for method in REQUIRED_METHODS:
            assert callable(getattr(provider, method, None)), f"{name} missing {method}"


def test_malformed_repo_url_raises_provider_error():
    providers = make_providers()
    for name, provider in providers.items():
        with pytest.raises(ProviderError):
            type(provider).parse_repo_url("not a url")


def test_adapters_return_normalized_checkset_diffresult_and_change_request():
    providers = make_providers()
    ref_map = refs()
    for name, provider in providers.items():
        cs = provider.list_checks(ref_map[name], "ref", change_request_number=1)
        assert isinstance(cs, CheckSet)
        assert isinstance(cs.complete, bool)
        assert cs.overall_bucket in {"pass", "fail", "pending", "skip", "unknown"}
        diff = provider.get_change_request_diff(ref_map[name], 1)
        assert isinstance(diff, DiffResult)
        assert diff.text
        cr = provider.get_change_request(ref_map[name], 1)
        assert isinstance(cr, ChangeRequest)
        assert isinstance(cr.is_fork, bool)
        assert cr.is_fork is False
        assert hasattr(cr, "author_association")
        assert hasattr(cr, "head_repo")
        assert cr.merged is False


def test_approve_is_rejected_uniformly_before_any_http():
    providers = make_providers()
    ref_map = refs()
    for name, provider in providers.items():
        with pytest.raises(ProviderUnsupported):
            provider.submit_change_request_review(
                ref_map[name], 1, body="x", expected_head_sha="ref", event="approve"
            )


def test_review_listing_is_paginated_and_spoofing_filtered():
    providers = make_providers()
    ref_map = refs()
    for name, provider in providers.items():
        reviews = provider.list_change_request_reviews(ref_map[name], 1)
        markers = [(r.get("author"), r.get("head")) for r in reviews if r.get("head")]
        assert ("steward-bot", "abc") in markers, (name, markers)
        assert all(author == "steward-bot" for author, _head in markers if name != "github" or author == "steward-bot")
        if name in {"gitea", "gitlab"}:
            assert not any(head == "dead" for _author, head in markers)
        # GitHub returns author metadata; spoofed head is attributed to eve, not the bot.
        if name == "github":
            assert any(r.get("author") == "eve" and r.get("head") == "dead" for r in reviews)
            assert not any(r.get("author") == "steward-bot" and r.get("head") == "dead" for r in reviews)
