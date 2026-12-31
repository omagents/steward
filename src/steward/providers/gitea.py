from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timezone
from typing import Any, Collection, Sequence
from urllib.parse import quote, urlparse

import httpx

from steward.models import (
    ChangeRequest,
    ChangedFile,
    Check,
    CheckSet,
    Comment,
    DiffResult,
    EditProvenance,
    Issue,
    IssueEdit,
    LabelEvent,
    ProviderUser,
    RepoRef,
    ReviewComment,
    aggregate_checks,
)
from steward.providers.base import (
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderUnsupported,
    SCMProvider,
    sanitize_provider_error,
)
from steward.providers.http import HttpxClient

_REVIEW_MARKER = re.compile(
    r"<!--\s*steward:(review|dep-review)\s+head=([0-9a-fA-F]+)(?:\s+verdict=([a-z]+))?\s*-->",
    re.IGNORECASE,
)


def _parse_ts(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _after(value: str | None, since: str | None) -> bool:
    a = _parse_ts(value)
    b = _parse_ts(since)
    if a is None or b is None:
        return False
    return a > b


def _strip_wip_prefixes(title: str, prefixes: Sequence[str]) -> str:
    current = title or ""
    for _ in range(50):
        changed = False
        for prefix in prefixes:
            if prefix and current.casefold().startswith(prefix.casefold()):
                current = current[len(prefix) :].lstrip()
                changed = True
                break
        if not changed:
            break
    return current


class GiteaProvider(SCMProvider):
    type_name = "gitea"
    capabilities = frozenset(
        {
            "issues",
            "change_requests",
            "checks",
            "draft",
            "labels",
            "comments",
        }
    )
    git_username = "token"

    def __init__(
        self,
        *,
        name: str,
        url: str,
        token: str | None = None,
        api_url: str | None = None,
        client: Any = None,
        wip_prefixes: Sequence[str] | None = None,
        provider_config: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(name=name, url=url, token=token, api_url=api_url, client=client)
        if provider_config is not None and getattr(provider_config, "wip_prefixes", None):
            wip_prefixes = provider_config.wip_prefixes
        self.wip_prefixes = tuple(wip_prefixes or ("WIP: ", "[WIP] "))
        self.api_base = api_url or (url.rstrip("/") + "/api/v1")
        if client is None:
            headers = {"Accept": "application/json"}
            if token:
                headers["Authorization"] = f"token {token}"
            client = HttpxClient(base_url=self.api_base, headers=headers, secrets=self.active_secrets)
        self._http: HttpxClient = client
        if hasattr(self._http, "secrets"):
            try:
                self._http.secrets = self.active_secrets
            except Exception:
                pass
        self._bot_login: str | None = None

    @classmethod
    def parse_repo_url(cls, url: str) -> tuple[str, str]:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ProviderError(f"malformed Gitea repository URL: {url!r}")
        path = parsed.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        if len(path.split("/")) < 2:
            raise ProviderError(f"malformed Gitea repository URL: {url!r}")
        return parsed.hostname.lower(), path

    def get_git_credentials(self, repo: RepoRef) -> tuple[str, str]:
        if not self.token:
            raise ProviderAuthError("Gitea provider has no token")
        return "token", self.token

    def check_auth(self) -> ProviderUser:
        response = self._request("GET", "/user")
        login = response.json().get("login")
        if not login:
            raise ProviderAuthError("Gitea /user response missing login")
        self._bot_login = str(login)
        return ProviderUser(login=str(login))

    def _self_login(self) -> str:
        if self._bot_login is None:
            self.check_auth()
        return self._bot_login or ""

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        return self._http.request(method, path, **kwargs)

    def _repo_path(self, repo: RepoRef) -> str:
        return f"/repos/{repo.path}"

    def _paginate_items(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        limit: int = 50,
    ) -> list[Any]:
        items: list[Any] = []
        seen_pages: set[str] = set()
        base_params = dict(params or {})
        total_count: int | None = None
        for page in range(1, 101):
            request_params = {**base_params, "page": page, "limit": limit}
            response = self._request("GET", path, params=request_params)
            data = response.json()
            if data is None:
                page_items: list[Any] = []
            elif isinstance(data, list):
                page_items = data
            elif isinstance(data, dict):
                page_items = data.get("data") or data.get("items") or []
            else:
                page_items = []
            if not isinstance(page_items, list) or not page_items:
                break
            signature = json.dumps(page_items, sort_keys=True, default=str)
            if signature in seen_pages:
                break
            seen_pages.add(signature)
            items.extend(page_items)
            raw_total = response.headers.get("X-Total-Count")
            if raw_total is not None:
                try:
                    total_count = int(raw_total)
                except ValueError:
                    total_count = None
            if total_count is not None and len(items) >= total_count:
                break
        return items

    # ------------------------------------------------------------------- issues
    def _issue_from_json(self, data: dict[str, Any]) -> Issue:
        labels = []
        for label in data.get("labels") or []:
            if isinstance(label, dict) and label.get("name"):
                labels.append(str(label["name"]))
            elif isinstance(label, str):
                labels.append(label)
        user = data.get("user") or {}
        return Issue(
            number=int(data["number"]),
            title=str(data.get("title") or ""),
            body=str(data.get("body") or ""),
            state=str(data.get("state") or "open"),
            labels=tuple(labels),
            author=str(user.get("login") or ""),
            web_url=str(data.get("html_url") or ""),
            updated_at=str(data.get("updated_at") or ""),
        )

    def get_repo(self, repo: RepoRef) -> dict[str, Any]:
        return self._request("GET", self._repo_path(repo)).json()

    def get_default_branch(self, repo: RepoRef) -> str:
        return str(self.get_repo(repo).get("default_branch") or "main")

    def list_open_issues(
        self, repo: RepoRef, *, label: str | None = None, state: str = "open"
    ) -> list[Issue]:
        params: dict[str, Any] = {"state": "open" if state == "open" else "all", "type": "issues"}
        if label:
            params["labels"] = label
        raw = self._paginate_items(f"{self._repo_path(repo)}/issues", params=params)
        issues: list[Issue] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            if item.get("pull_request") is not None:
                continue
            issues.append(self._issue_from_json(item))
        return issues

    def get_issue(self, repo: RepoRef, number: int) -> Issue:
        data = self._request("GET", f"{self._repo_path(repo)}/issues/{number}").json()
        issue = self._issue_from_json(data)
        if isinstance(data, dict) and data.get("pull_request") is not None:
            from dataclasses import replace as _replace

            issue = _replace(issue, is_pull_request=True)
        return issue

    def create_issue(self, repo: RepoRef, *, title: str, body: str) -> Issue:
        data = self._request(
            "POST", f"{self._repo_path(repo)}/issues", json={"title": title, "body": body}
        ).json()
        return self._issue_from_json(data)

    def update_issue_body(self, repo: RepoRef, number: int, body: str) -> None:
        self._request("PATCH", f"{self._repo_path(repo)}/issues/{number}", json={"body": body})

    def close_issue(self, repo: RepoRef, number: int) -> None:
        self._request("PATCH", f"{self._repo_path(repo)}/issues/{number}", json={"state": "closed"})

    def _comment_from_json(self, data: dict[str, Any]) -> Comment:
        user = data.get("user") or {}
        return Comment(
            id=str(data.get("id") or ""),
            body=str(data.get("body") or ""),
            author=str(user.get("login") or ""),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or data.get("created_at") or ""),
        )

    def list_issue_comments(self, repo: RepoRef, number: int) -> list[Comment]:
        raw = self._paginate_items(f"{self._repo_path(repo)}/issues/{number}/comments")
        return [self._comment_from_json(item) for item in raw if isinstance(item, dict)]

    def get_issue_label_event(self, repo: RepoRef, number: int, label: str) -> LabelEvent | None:
        timeline = self._paginate_items(f"{self._repo_path(repo)}/issues/{number}/timeline")
        matches: list[LabelEvent] = []
        for event in timeline:
            if not isinstance(event, dict):
                continue
            event_type = str(event.get("type") or "")
            if event_type not in {"label", "label_added", "label_added_to_issue"}:
                continue
            if str(event.get("body") or "") != "1":
                continue
            label_data = event.get("label") or {}
            name = label_data.get("name") if isinstance(label_data, dict) else label_data
            if name != label:
                continue
            user = event.get("user") or {}
            actor = user.get("login") if isinstance(user, dict) else None
            matches.append(
                LabelEvent(
                    event_id=str(event.get("id") or ""),
                    label=label,
                    actor=str(actor or ""),
                    created_at=str(event.get("created_at") or ""),
                )
            )
        if not matches:
            return None
        matches.sort(key=lambda item: (_parse_ts(item.created_at) or 0.0, item.event_id))
        return matches[-1]

    def can_actor_write(self, repo: RepoRef, actor: str) -> bool:
        if not actor:
            return False
        bot = self._self_login()
        if bot and actor.casefold() == bot.casefold():
            return False
        response = self._request(
            "GET",
            f"{self._repo_path(repo)}/collaborators/{quote(actor, safe='')}/permission",
            raise_for_status=False,
        )
        if response.status_code == 404:
            return False
        if response.status_code >= 400:
            self._http.raise_for_status(response)
        data = response.json()
        permission = data.get("permission") if isinstance(data, dict) else None
        if permission is None and isinstance(data, dict):
            permissions = data.get("permissions") or {}
            if isinstance(permissions, dict):
                for key in ("admin", "write", "push"):
                    if permissions.get(key):
                        permission = key
                        break
        return permission in {"write", "admin", "owner", "push"}

    def get_issue_edit_provenance(self, repo: RepoRef, number: int, *, since: str) -> EditProvenance:
        issue = self.get_issue(repo, number)
        timeline = self._paginate_items(f"{self._repo_path(repo)}/issues/{number}/timeline")
        edits: list[IssueEdit] = []
        for event in timeline:
            if not isinstance(event, dict) or event.get("type") != "change_title":
                continue
            created_at = str(event.get("created_at") or "")
            if not _after(created_at, since):
                continue
            user = event.get("user") or {}
            editor = user.get("login") if isinstance(user, dict) else None
            edits.append(IssueEdit(field="title", editor=str(editor) if editor else None, edited_at=created_at))
        unexplained = _after(issue.updated_at, since)
        return EditProvenance(
            supported=not unexplained,
            edits=tuple(edits),
            unexplained_update=unexplained,
        )

    def post_issue_comment(self, repo: RepoRef, number: int, body: str) -> None:
        self._request("POST", f"{self._repo_path(repo)}/issues/{number}/comments", json={"body": body})

    def _resolve_label_id(self, repo: RepoRef, number: int, label: str) -> int | None:
        try:
            response = self._request("GET", f"{self._repo_path(repo)}/issues/{number}/labels")
            labels = response.json()
        except ProviderRateLimitError:
            raise
        except ProviderError:
            labels = []
        if isinstance(labels, list):
            for item in labels:
                if isinstance(item, dict) and item.get("name") == label and item.get("id") is not None:
                    return int(item["id"])
        try:
            repo_labels = self._paginate_items(f"{self._repo_path(repo)}/labels")
        except ProviderRateLimitError:
            raise
        except ProviderError:
            repo_labels = []
        for item in repo_labels:
            if isinstance(item, dict) and item.get("name") == label and item.get("id") is not None:
                return int(item["id"])
        owner = repo.path.split("/")[0]
        try:
            org_labels = self._paginate_items(f"/orgs/{quote(owner, safe='')}/labels")
        except ProviderRateLimitError:
            raise
        except ProviderError:
            org_labels = []
        for item in org_labels:
            if isinstance(item, dict) and item.get("name") == label and item.get("id") is not None:
                return int(item["id"])
        return None

    def add_issue_label(self, repo: RepoRef, number: int, label: str) -> None:
        label_id = self._resolve_label_id(repo, number, label)
        if label_id is None:
            raise ProviderError(f"Gitea label not found: {label}")
        self._request("POST", f"{self._repo_path(repo)}/issues/{number}/labels", json={"labels": [label_id]})

    def remove_issue_label(self, repo: RepoRef, number: int, label: str) -> None:
        label_id = self._resolve_label_id(repo, number, label)
        if label_id is None:
            return
        response = self._request(
            "DELETE",
            f"{self._repo_path(repo)}/issues/{number}/labels/{label_id}",
            raise_for_status=False,
        )
        if response.status_code in {200, 204, 404}:
            return
        if response.status_code >= 400:
            self._http.raise_for_status(response)

    # --------------------------------------------------------- change requests
    def _cr_from_json(self, data: dict[str, Any]) -> ChangeRequest:
        head = data.get("head") or {}
        base = data.get("base") or {}
        head_repo_id = head.get("repo_id")
        base_repo_id = base.get("repo_id")
        if head_repo_id is None and isinstance(head.get("repo"), dict):
            head_repo_id = head["repo"].get("id")
        if base_repo_id is None and isinstance(base.get("repo"), dict):
            base_repo_id = base["repo"].get("id")
        if head_repo_id is None or base_repo_id is None:
            is_fork = True
        else:
            is_fork = head_repo_id != base_repo_id
        head_full = ""
        for candidate in (head.get("repo"), base.get("repo")):
            if isinstance(candidate, dict) and candidate.get("full_name"):
                head_full = str(candidate["full_name"])
                break
        labels = []
        for label in data.get("labels") or []:
            if isinstance(label, dict) and label.get("name"):
                labels.append(str(label["name"]))
            elif isinstance(label, str):
                labels.append(label)
        user = data.get("user") or {}
        return ChangeRequest(
            number=int(data["number"]),
            title=str(data.get("title") or ""),
            body=str(data.get("body") or ""),
            state=str(data.get("state") or "open"),
            draft=bool(data.get("draft", False)),
            source_branch=str(head.get("ref") or ""),
            target_branch=str(base.get("ref") or ""),
            head_sha=str(head.get("sha") or ""),
            labels=tuple(labels),
            author=str(user.get("login") or ""),
            web_url=str(data.get("html_url") or ""),
            is_fork=is_fork,
            author_association=str(data.get("author_association") or ""),
            head_repo=head_full,
            merged=bool(data.get("merged")) or data.get("merged_at") is not None,
        )

    def list_open_change_requests(self, repo: RepoRef) -> list[ChangeRequest]:
        raw = self._paginate_items(f"{self._repo_path(repo)}/pulls", params={"state": "open"})
        return [self._cr_from_json(item) for item in raw if isinstance(item, dict)]

    def find_change_request_by_branch(
        self, repo: RepoRef, source_branch: str, *, state: str = "all"
    ) -> ChangeRequest | None:
        raw = self._paginate_items(f"{self._repo_path(repo)}/pulls", params={"state": state})
        for item in raw:
            if not isinstance(item, dict):
                continue
            cr = self._cr_from_json(item)
            if cr.is_fork:
                continue
            if cr.source_branch != source_branch:
                continue
            return cr
        return None

    def get_change_request(self, repo: RepoRef, number: int) -> ChangeRequest:
        return self._cr_from_json(self._request("GET", f"{self._repo_path(repo)}/pulls/{number}").json())

    def list_change_request_comments(self, repo: RepoRef, number: int) -> list[Comment]:
        raw = self._paginate_items(f"{self._repo_path(repo)}/issues/{number}/comments")
        return [self._comment_from_json(item) for item in raw if isinstance(item, dict)]

    def list_change_request_reviews(self, repo: RepoRef, number: int) -> list[dict[str, Any]]:
        bot = self._self_login()
        raw = self._paginate_items(f"{self._repo_path(repo)}/issues/{number}/comments")
        results: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            user = item.get("user") or {}
            author = str(user.get("login") or "")
            body = str(item.get("body") or "")
            marker = _REVIEW_MARKER.search(body)
            if not marker:
                continue
            if not bot or author.casefold() != bot.casefold():
                continue
            results.append(
                {
                    "id": str(item.get("id") or ""),
                    "author": author,
                    "commit_id": "",
                    "body": body,
                    "marker": marker.group(0),
                    "kind": (marker.group(1) or "review").lower(),
                    "head": marker.group(2),
                    "verdict": marker.group(3),
                }
            )
        return results

    def get_file_at_ref(self, repo: RepoRef, path: str, ref: str, *, max_bytes: int = 1048576) -> bytes | None:
        encoded = "/".join(quote(segment, safe="") for segment in path.split("/"))
        response = self._http.stream_capped(
            "GET",
            f"{self._repo_path(repo)}/contents/{encoded}",
            params={"ref": ref},
            max_bytes=max_bytes,
            raise_for_status=False,
        )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            self._http.raise_for_status(response)
            raise ProviderUnsupported(f"Gitea contents HTTP {response.status_code}")
        payload = response.json()
        if isinstance(payload, list):
            # A directory listing, not a file entry: reject rather than guess.
            raise ProviderUnsupported("Gitea contents path is a directory, not a file")
        if not isinstance(payload, dict):
            raise ProviderUnsupported("Gitea contents payload is not a file entry")
        encoding = str(payload.get("encoding") or "").lower()
        content = payload.get("content")
        if not isinstance(content, str) or not content:
            raise ProviderUnsupported("Gitea contents payload has no content")
        if encoding and encoding != "base64":
            raise ProviderUnsupported(f"Gitea contents encoding {encoding!r} is unsupported")
        try:
            data = base64.b64decode("".join(content.split()), validate=True)
        except ValueError as exc:
            raise ProviderUnsupported(f"Gitea contents payload is not valid base64: {exc}") from exc
        if len(data) > max_bytes:
            raise ProviderUnsupported(
                f"file {path!r} at {ref} exceeds max_bytes ({len(data)} > {max_bytes})"
            )
        return data

    def get_branch_head(self, repo: RepoRef, branch: str) -> str | None:
        encoded = "/".join(quote(segment, safe="") for segment in branch.split("/"))
        response = self._request(
            "GET",
            f"{self._repo_path(repo)}/branches/{encoded}",
            raise_for_status=False,
        )
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            self._http.raise_for_status(response)
        data = response.json()
        if not isinstance(data, dict) or data.get("name") != branch:
            return None
        commit = data.get("commit") or {}
        if isinstance(commit, dict):
            sha = commit.get("sha") or commit.get("id")
            if isinstance(sha, str) and sha:
                return sha
        return None

    def get_change_request_files(self, repo: RepoRef, number: int) -> list[ChangedFile]:
        raw = self._paginate_items(f"{self._repo_path(repo)}/pulls/{number}/files")
        files: list[ChangedFile] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            files.append(
                ChangedFile(
                    path=str(item.get("filename") or item.get("path") or ""),
                    additions=int(item.get("additions") or 0),
                    deletions=int(item.get("deletions") or 0),
                )
            )
        return files

    def get_change_request_diff(self, repo: RepoRef, number: int, *, max_bytes: int = 60000) -> DiffResult:
        try:
            response = self._request("GET", f"{self._repo_path(repo)}/pulls/{number}.diff")
        except ProviderError as exc:
            status = getattr(exc, "status_code", None)
            if status in {404, 406, 413, 415, 422}:
                raise ProviderUnsupported("Gitea raw diff unavailable") from exc
            raise
        text = response.text if isinstance(response, httpx.Response) else str(getattr(response, "text", ""))
        if not text.strip():
            raise ProviderUnsupported("Gitea raw diff unavailable")
        encoded = text.encode("utf-8")
        if len(encoded) > max_bytes:
            return DiffResult(text=encoded[:max_bytes].decode("utf-8", errors="ignore"), truncated=True)
        return DiffResult(text=text, truncated=False)

    def _check_draft_readback(self, cr: ChangeRequest, expected: bool) -> None:
        if cr.draft is not expected:
            raise ProviderUnsupported(
                f"Gitea draft state mismatch: expected {expected}, got {cr.draft}",
                change_request=cr,
            )

    def create_change_request(
        self,
        repo: RepoRef,
        *,
        source_branch: str,
        target_branch: str,
        title: str,
        body: str,
        draft: bool = True,
    ) -> ChangeRequest:
        clean_title = _strip_wip_prefixes(title, self.wip_prefixes)
        final_title = (self.wip_prefixes[0] + clean_title) if draft else clean_title
        payload = {
            "title": final_title,
            "body": body,
            "head": source_branch,
            "base": target_branch,
        }
        response = self._request("POST", f"{self._repo_path(repo)}/pulls", json=payload)
        cr = self._cr_from_json(response.json())
        self._check_draft_readback(cr, draft)
        return cr

    def mark_ready_for_review(self, repo: RepoRef, number: int) -> None:
        current = self.get_change_request(repo, number)
        clean_title = _strip_wip_prefixes(current.title, self.wip_prefixes)
        self._request("PATCH", f"{self._repo_path(repo)}/pulls/{number}", json={"title": clean_title})
        readback = self.get_change_request(repo, number)
        if readback.draft is not False:
            raise ProviderUnsupported("Gitea PR still draft after mark ready", change_request=readback)

    def convert_to_draft(self, repo: RepoRef, number: int) -> None:
        current = self.get_change_request(repo, number)
        clean_title = _strip_wip_prefixes(current.title, self.wip_prefixes)
        final_title = self.wip_prefixes[0] + clean_title if not current.title.casefold().startswith(
            self.wip_prefixes[0].casefold()
        ) else current.title
        self._request("PATCH", f"{self._repo_path(repo)}/pulls/{number}", json={"title": final_title})
        readback = self.get_change_request(repo, number)
        if readback.draft is not True:
            raise ProviderUnsupported("Gitea PR not draft after convert", change_request=readback)

    def submit_change_request_review(
        self,
        repo: RepoRef,
        number: int,
        *,
        body: str,
        expected_head_sha: str,
        event: str = "comment",
        comments: Sequence[ReviewComment] = (),
    ) -> None:
        self.validate_review_event(event)
        lines = [body]
        if f"expected_head_sha: {expected_head_sha}" not in body:
            lines.extend(["", f"expected_head_sha: {expected_head_sha}"])
        if event == "request_changes" and "Verdict: request_changes" not in body:
            lines.append("Verdict: request_changes")
        if comments:
            lines.append("Findings:")
            for comment in comments:
                lines.append(f"- {comment.path}:{comment.line} [{comment.severity}] {comment.body}")
        combined = "\n".join(lines)
        self._request("POST", f"{self._repo_path(repo)}/issues/{number}/comments", json={"body": combined})

    def post_change_request_comment(self, repo: RepoRef, number: int, body: str) -> None:
        self._request("POST", f"{self._repo_path(repo)}/issues/{number}/comments", json={"body": body})

    def add_change_request_label(self, repo: RepoRef, number: int, label: str) -> None:
        self.add_issue_label(repo, number, label)

    def remove_change_request_label(self, repo: RepoRef, number: int, label: str) -> None:
        self.remove_issue_label(repo, number, label)

    # ------------------------------------------------------------------- checks
    def _fetch_statuses(self, repo: RepoRef, ref: str) -> tuple[list[dict[str, Any]], bool]:
        path = f"{self._repo_path(repo)}/commits/{quote(ref, safe='')}/statuses"
        items: list[dict[str, Any]] = []
        seen_pages: set[str] = set()
        complete = True
        total_count: int | None = None
        for page in range(1, 101):
            try:
                response = self._request("GET", path, params={"page": page, "limit": 50})
            except (ProviderRateLimitError, ProviderAuthError):
                raise
            except ProviderError:
                complete = False
                break
            try:
                data = response.json()
            except Exception:
                complete = False
                break
            if data is None:
                page_items: list[Any] = []
            elif isinstance(data, list):
                page_items = data
            elif isinstance(data, dict):
                page_items = data.get("statuses") or []
            else:
                complete = False
                break
            raw_total = response.headers.get("X-Total-Count")
            if raw_total is not None:
                try:
                    total_count = int(raw_total)
                except ValueError:
                    total_count = None
                    complete = False
            if not page_items:
                if total_count is not None and len(items) < total_count:
                    complete = False
                break
            signature = json.dumps(page_items, sort_keys=True, default=str)
            if signature in seen_pages:
                complete = False
                break
            seen_pages.add(signature)
            items.extend(item for item in page_items if isinstance(item, dict))
            if total_count is not None and len(items) >= total_count:
                break
        else:
            complete = False
        if total_count is not None and len(items) != total_count:
            complete = False
        return items, complete

    def list_checks(
        self,
        repo: RepoRef,
        ref: str,
        *,
        change_request_number: int | None = None,
        required_checks: Sequence[str] = (),
        approval_gated_checks: Sequence[str] = (),
        non_blocking_checks: Sequence[str] = (),
    ) -> CheckSet:
        raw_statuses, complete = self._fetch_statuses(repo, ref)
        latest: dict[str, tuple[tuple[float, int], dict[str, Any]]] = {}
        for item in raw_statuses:
            context = str(item.get("context") or item.get("name") or "")
            created = _parse_ts(item.get("created_at") or item.get("updated_at")) or 0.0
            try:
                item_id = int(item.get("id") or 0)
            except (TypeError, ValueError):
                item_id = 0
            rank = (created, item_id)
            if context not in latest or rank >= latest[context][0]:
                latest[context] = (rank, item)
        checks: list[Check] = []
        for context, (_rank, item) in latest.items():
            status_value = str(item.get("status") or "").lower()
            if status_value == "success":
                bucket = "pass"
            elif status_value in {"error", "failure", "warning"}:
                bucket = "fail"
            elif status_value in {"pending", "running"}:
                bucket = "pending"
            else:
                bucket = "unknown"
                complete = False
            checks.append(
                Check(
                    name=context,
                    state=status_value or "unknown",
                    bucket=bucket,
                    details_url=item.get("target_url"),
                    external_id=str(item.get("id") or f"{context}:{status_value}"),
                    kind="status",
                )
            )
        return aggregate_checks(
            checks,
            complete=complete,
            required_checks=required_checks,
            approval_gated_checks=approval_gated_checks,
            non_blocking_checks=non_blocking_checks,
        )

    def probe_repo_capabilities(self, repo: RepoRef) -> dict[str, Any]:
        errors: list[str] = []
        warnings: list[str] = []
        result: dict[str, Any] = {"errors": errors, "warnings": warnings, "ok": True}
        version = None
        try:
            version = self._request("GET", "/version").json()
            result["version"] = version
        except (ProviderRateLimitError,):
            raise
        except ProviderError as exc:
            warnings.append(sanitize_provider_error(f"version probe: {exc}", self))
        try:
            info = self.get_repo(repo)
            default_branch = str(info.get("default_branch") or "main")
            result["repo"] = {"default_branch": default_branch}
            self._request(
                "GET",
                f"{self._repo_path(repo)}/commits/{quote(default_branch, safe='')}/statuses",
                params={"limit": 1},
            )
            result["statuses"] = True
        except ProviderRateLimitError:
            raise
        except ProviderError as exc:
            errors.append(sanitize_provider_error(f"repo probe: {exc}", self))
            result["ok"] = False
        return result

    def get_check_log(self, repo: RepoRef, check: Check, *, max_lines: int = 300) -> str | None:
        return None
