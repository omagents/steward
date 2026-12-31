from __future__ import annotations

import base64
import binascii
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Collection, Sequence
from urllib.parse import quote, urljoin, urlparse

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
from steward.providers.http import HttpxClient, fetch_presigned_log
from steward.sanitize import sanitize_error

_REVIEW_MARKER = re.compile(
    r"<!--\s*steward:(review|dep-review)\s+head=([0-9a-fA-F]+)(?:\s+verdict=([a-z]+))?\s*-->",
    re.IGNORECASE,
)
_WORKFLOW_RUN = re.compile(r"/actions/runs/(\d+)/job/(\d+)")
_LINK_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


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


def _next_link(headers: Any) -> str | None:
    link = headers.get("Link") or headers.get("link")
    if not link:
        return None
    match = _LINK_NEXT.search(link)
    return match.group(1) if match else None


def replace_issue_flag(issue: Issue) -> Issue:
    from dataclasses import replace as _replace

    return _replace(issue, is_pull_request=True)


class GitHubProvider(SCMProvider):
    type_name = "github"
    capabilities = frozenset(
        {
            "issues",
            "change_requests",
            "checks",
            "logs",
            "draft",
            "labels",
            "comments",
            "inline_reviews",
            "server_enforced_review_head",
        }
    )
    git_username = "x-access-token"

    def __init__(
        self,
        *,
        name: str,
        url: str,
        token: str | None = None,
        api_url: str | None = None,
        client: Any = None,
        auth_type: str = "token",
        app_id: int | None = None,
        installation_id: int | None = None,
        private_key: str | None = None,
        provider_config: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(name=name, url=url, token=token, api_url=api_url, client=client)
        if provider_config is not None and getattr(provider_config, "auth_type", None):
            auth_type = provider_config.auth_type
        if auth_type == "token" and app_id and installation_id and private_key and token is None:
            auth_type = "github_app"
        self.auth_type = auth_type
        self.app_id = app_id
        self.installation_id = installation_id
        self.private_key = private_key
        parsed = urlparse(url)
        self.api_base = api_url or (
            "https://api.github.com"
            if (parsed.hostname or "").lower() == "github.com"
            else url.rstrip("/") + "/api/v3"
        )
        if client is None:
            headers = {"Accept": "application/vnd.github+json"}
            if self.auth_type == "token" and token:
                headers["Authorization"] = f"Bearer {token}"
            client = HttpxClient(base_url=self.api_base, headers=headers, secrets=self.active_secrets)
        self._http: HttpxClient = client
        if hasattr(self._http, "secrets"):
            try:
                self._http.secrets = self.active_secrets
            except Exception:
                pass
        self._bot_login: str | None = None
        self._installation_token: str | None = None
        self._installation_token_expires_at: float = 0.0
        self._minted_tokens: list[str] = []
        self._token_lock = threading.RLock()

    # ------------------------------------------------------------------ registry
    @classmethod
    def parse_repo_url(cls, url: str) -> tuple[str, str]:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ProviderError(f"malformed GitHub repository URL: {url!r}")
        path = parsed.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        parts = path.split("/")
        if len(parts) < 2 or not all(parts[:2]):
            raise ProviderError(f"malformed GitHub repository URL: {url!r}")
        return parsed.hostname.lower(), "/".join(parts)

    @property
    def graphql_url(self) -> str:
        host = (urlparse(self.url).hostname or "").lower()
        if host == "github.com":
            return "https://api.github.com/graphql"
        return self.url.rstrip("/") + "/api/graphql"

    # --------------------------------------------------------------------- auth
    def _create_app_jwt(self) -> str:
        try:
            import jwt  # type: ignore
        except ImportError as exc:
            raise ProviderAuthError("PyJWT is required for auth_type: github_app") from exc
        now = int(time.time())
        payload = {"iat": now - 60, "exp": now + 540, "iss": str(self.app_id)}
        return jwt.encode(payload, self.private_key or "", algorithm="RS256")

    def _ensure_installation_token(self, *, force: bool = False) -> str:
        with self._token_lock:
            now = time.time()
            if (
                not force
                and self._installation_token
                and now < self._installation_token_expires_at - 300
            ):
                return self._installation_token
            jwt_token = self._create_app_jwt()
            response = self._http.post(
                f"/app/installations/{self.installation_id}/access_tokens",
                headers={
                    "Authorization": f"Bearer {jwt_token}",
                    "Accept": "application/vnd.github+json",
                },
            )
            data = response.json()
            token = data.get("token")
            if not isinstance(token, str) or not token:
                raise ProviderAuthError("GitHub App installation token response missing token")
            expires_at = _parse_ts(data.get("expires_at"))
            self._installation_token = token
            self._installation_token_expires_at = expires_at if expires_at is not None else now + 3600
            if token not in self._minted_tokens:
                self._minted_tokens.append(token)
            return token

    def active_secrets(self) -> Collection[str]:
        with self._token_lock:
            values = set(self._minted_tokens)
            if self.token:
                values.add(self.token)
            if self.private_key:
                values.add(self.private_key)
            return tuple(values)

    def get_git_credentials(self, repo: RepoRef) -> tuple[str, str]:
        if self.auth_type == "github_app":
            return "x-access-token", self._ensure_installation_token()
        if not self.token:
            raise ProviderAuthError("GitHub provider has no token")
        return "x-access-token", self.token

    def check_auth(self) -> ProviderUser:
        if self.auth_type == "github_app":
            # /app requires the App JWT, not an installation access token.
            response = self._http.get(
                "/app",
                headers={
                    "Authorization": f"Bearer {self._create_app_jwt()}",
                    "Accept": "application/vnd.github+json",
                },
            )
            self._ensure_installation_token()
            slug = response.json().get("slug")
            if not slug:
                raise ProviderAuthError("GitHub App /app response missing slug")
            login = f"{slug}[bot]"
            self._bot_login = login
            return ProviderUser(login=login)
        response = self._request("GET", "/user")
        login = response.json().get("login")
        if not login:
            raise ProviderAuthError("GitHub /user response missing login")
        self._bot_login = login
        return ProviderUser(login=login)

    def _self_login(self) -> str:
        if self._bot_login is None:
            self.check_auth()
        return self._bot_login or ""

    # ------------------------------------------------------------------ requests
    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}) or {})
        if self.auth_type == "github_app":
            token = self._ensure_installation_token()
            headers["Authorization"] = f"Bearer {token}"
        return self._http.request(method, path, headers=headers, **kwargs)

    def _get_list(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        list_key: str | None = None,
    ) -> list[Any]:
        items: list[Any] = []
        base_params = dict(params or {})
        per_page = int(base_params.pop("per_page", 100))
        page = int(base_params.pop("page", 1))
        next_url: str | None = None
        for _ in range(200):
            if next_url is not None:
                response = self._request("GET", next_url, headers=headers or {})
            else:
                request_params = {**base_params, "per_page": per_page, "page": page}
                response = self._request("GET", path, params=request_params, headers=headers or {})
            data = response.json()
            if list_key is not None and isinstance(data, dict):
                page_items = data.get(list_key) or []
            elif isinstance(data, list):
                page_items = data
            else:
                page_items = []
            if not isinstance(page_items, list):
                page_items = []
            items.extend(page_items)
            nxt = _next_link(response.headers)
            if nxt:
                next_url = urljoin(str(response.url), nxt)
                page += 1
                continue
            if len(page_items) < per_page:
                break
            page += 1
            next_url = None
        return items

    def _repo_path(self, repo: RepoRef) -> str:
        return f"/repos/{repo.path}"

    # ------------------------------------------------------------------- issues
    def _issue_from_json(self, data: dict[str, Any]) -> Issue:
        labels = []
        for label in data.get("labels") or []:
            if isinstance(label, dict):
                if label.get("name"):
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
            last_edited_at=data.get("last_edited_at"),
            last_editor=(
                (data.get("last_editor") or {}).get("login")
                if isinstance(data.get("last_editor"), dict)
                else data.get("last_editor")
            ),
        )

    def get_repo(self, repo: RepoRef) -> dict[str, Any]:
        return self._request("GET", self._repo_path(repo)).json()

    def get_default_branch(self, repo: RepoRef) -> str:
        return str(self.get_repo(repo).get("default_branch") or "main")

    def list_open_issues(
        self, repo: RepoRef, *, label: str | None = None, state: str = "open"
    ) -> list[Issue]:
        params: dict[str, Any] = {"state": "open" if state == "open" else "all", "per_page": 100}
        if label:
            params["labels"] = label
        raw = self._get_list(f"{self._repo_path(repo)}/issues", params=params)
        issues: list[Issue] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            if item.get("pull_request") is not None:
                continue
            issues.append(self._issue_from_json(item))
        return issues

    def get_issue(self, repo: RepoRef, number: int) -> Issue:
        response = self._request("GET", f"{self._repo_path(repo)}/issues/{number}")
        data = response.json()
        issue = self._issue_from_json(data)
        if isinstance(data, dict) and data.get("pull_request") is not None:
            issue = replace_issue_flag(issue)
        return issue

    def create_issue(self, repo: RepoRef, *, title: str, body: str) -> Issue:
        response = self._request(
            "POST",
            f"{self._repo_path(repo)}/issues",
            json={"title": title, "body": body},
        )
        return self._issue_from_json(response.json())

    def update_issue_body(self, repo: RepoRef, number: int, body: str) -> None:
        self._request(
            "PATCH",
            f"{self._repo_path(repo)}/issues/{number}",
            json={"body": body},
        )

    def close_issue(self, repo: RepoRef, number: int) -> None:
        self._request(
            "PATCH",
            f"{self._repo_path(repo)}/issues/{number}",
            json={"state": "closed"},
        )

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
        raw = self._get_list(f"{self._repo_path(repo)}/issues/{number}/comments")
        return [self._comment_from_json(item) for item in raw if isinstance(item, dict)]

    def get_issue_label_event(self, repo: RepoRef, number: int, label: str) -> LabelEvent | None:
        events = self._get_list(f"{self._repo_path(repo)}/issues/{number}/events")
        matches: list[LabelEvent] = []
        for event in events:
            if not isinstance(event, dict):
                continue
            if event.get("event") != "labeled":
                continue
            label_data = event.get("label") or {}
            name = label_data.get("name") if isinstance(label_data, dict) else label_data
            if name != label:
                continue
            actor = event.get("actor") or {}
            actor_login = actor.get("login") if isinstance(actor, dict) else None
            matches.append(
                LabelEvent(
                    event_id=str(event.get("id") or ""),
                    label=label,
                    actor=str(actor_login or ""),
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
        login = self._self_login()
        if not login or actor.casefold() == login.casefold():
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
        return data.get("permission") in {"write", "maintain", "admin"}

    def _graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        response = self._request("POST", self.graphql_url, headers=headers, json={"query": query, "variables": variables})
        payload = response.json()
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if errors:
            raise ProviderError(sanitize_provider_error(f"GitHub GraphQL error: {errors}", self))
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise ProviderError("GitHub GraphQL response missing data")
        return data

    def get_issue_edit_provenance(self, repo: RepoRef, number: int, *, since: str) -> EditProvenance:
        owner, name = (repo.path.split("/", 1) + [""])[:2]
        edits: list[IssueEdit] = []
        unexplained = False
        updated_at = ""
        last_edited_at = ""
        has_previous = False
        body_nodes: list[dict[str, Any]] = []
        graphql_ok = False

        query = (
            "query($owner:String!,$name:String!,$number:Int!){"
            "repository(owner:$owner,name:$name){issue(number:$number){"
            "updatedAt lastEditedAt userContentEdits(last:20){pageInfo{hasPreviousPage} nodes{editedAt editor{login}}}"
            "}}}"
        )
        try:
            data = self._graphql(query, {"owner": owner, "name": name, "number": number})
            issue_data = ((data.get("repository") or {}).get("issue")) or {}
            graphql_ok = bool(issue_data)
            if issue_data:
                updated_at = str(issue_data.get("updatedAt") or "")
                last_edited_at = str(issue_data.get("lastEditedAt") or "")
                content_edits = issue_data.get("userContentEdits") or {}
                page_info = content_edits.get("pageInfo") or {}
                has_previous = bool(page_info.get("hasPreviousPage"))
                body_nodes = [n for n in (content_edits.get("nodes") or []) if isinstance(n, dict)]
        except Exception:
            graphql_ok = False

        if not graphql_ok:
            try:
                issue = self.get_issue(repo, number)
                updated_at = issue.updated_at
            except Exception:
                unexplained = True

        if graphql_ok:
            matched_after = False
            for node in body_nodes:
                edited_at = str(node.get("editedAt") or "")
                if _after(edited_at, since):
                    matched_after = True
                    editor = node.get("editor")
                    login = editor.get("login") if isinstance(editor, dict) else None
                    edits.append(IssueEdit(field="body", editor=login, edited_at=edited_at))
            if _after(last_edited_at, since):
                # A truncated edit history can hide earlier non-writer edits even
                # when one post-authorization edit is visible.
                if has_previous or not matched_after or not body_nodes:
                    unexplained = True
        elif _after(updated_at, since):
            unexplained = True

        # Title edits come from REST issue events.
        try:
            events = self._get_list(f"{self._repo_path(repo)}/issues/{number}/events")
        except ProviderRateLimitError:
            raise
        except ProviderError:
            if _after(updated_at, since):
                unexplained = True
            events = []
        for event in events:
            if not isinstance(event, dict) or event.get("event") != "renamed":
                continue
            created_at = str(event.get("created_at") or "")
            if not _after(created_at, since):
                continue
            actor = event.get("actor") or {}
            login = actor.get("login") if isinstance(actor, dict) else None
            edits.append(IssueEdit(field="title", editor=login, edited_at=created_at))

        if not graphql_ok and not _after(updated_at, since) and not unexplained:
            # GraphQL failed; since issue was not updated after authorization, body is clean.
            pass

        return EditProvenance(supported=True, edits=tuple(edits), unexplained_update=unexplained)

    def post_issue_comment(self, repo: RepoRef, number: int, body: str) -> None:
        self._request("POST", f"{self._repo_path(repo)}/issues/{number}/comments", json={"body": body})

    def add_issue_label(self, repo: RepoRef, number: int, label: str) -> None:
        self._request("POST", f"{self._repo_path(repo)}/issues/{number}/labels", json={"labels": [label]})

    def remove_issue_label(self, repo: RepoRef, number: int, label: str) -> None:
        response = self._request(
            "DELETE",
            f"{self._repo_path(repo)}/issues/{number}/labels/{quote(label, safe='')}",
            raise_for_status=False,
        )
        if response.status_code == 404:
            return
        if response.status_code >= 400:
            self._http.raise_for_status(response)

    # --------------------------------------------------------- change requests
    def _cr_from_json(self, data: dict[str, Any]) -> ChangeRequest:
        head = data.get("head") or {}
        base = data.get("base") or {}
        head_repo = head.get("repo") if isinstance(head.get("repo"), dict) else None
        base_repo = base.get("repo") if isinstance(base.get("repo"), dict) else None
        head_full = (head_repo or {}).get("full_name") or ""
        base_full = (base_repo or {}).get("full_name") or ""
        is_fork = not head_full or not base_full or head_full.casefold() != base_full.casefold()
        labels = []
        for label in data.get("labels") or []:
            if isinstance(label, dict) and label.get("name"):
                labels.append(str(label["name"]))
            elif isinstance(label, str):
                labels.append(label)
        user = data.get("user") or {}
        merged = bool(data.get("merged")) or data.get("merged_at") is not None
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
            head_repo=str(head_full),
            merged=merged,
        )

    def list_open_change_requests(self, repo: RepoRef) -> list[ChangeRequest]:
        raw = self._get_list(f"{self._repo_path(repo)}/pulls", params={"state": "open", "per_page": 100})
        return [self._cr_from_json(item) for item in raw if isinstance(item, dict)]

    def find_change_request_by_branch(
        self, repo: RepoRef, source_branch: str, *, state: str = "all"
    ) -> ChangeRequest | None:
        owner = repo.path.split("/")[0]
        raw = self._get_list(
            f"{self._repo_path(repo)}/pulls",
            params={"state": state, "head": f"{owner}:{source_branch}", "per_page": 100},
        )
        base_full = repo.path
        for item in raw:
            if not isinstance(item, dict):
                continue
            cr = self._cr_from_json(item)
            if cr.is_fork:
                continue
            if cr.source_branch != source_branch:
                continue
            if cr.head_repo.casefold() != base_full.casefold():
                continue
            return cr
        return None

    def get_change_request(self, repo: RepoRef, number: int) -> ChangeRequest:
        response = self._request("GET", f"{self._repo_path(repo)}/pulls/{number}")
        return self._cr_from_json(response.json())

    def list_change_request_comments(self, repo: RepoRef, number: int) -> list[Comment]:
        raw = self._get_list(f"{self._repo_path(repo)}/issues/{number}/comments")
        return [self._comment_from_json(item) for item in raw if isinstance(item, dict)]

    def list_change_request_reviews(self, repo: RepoRef, number: int) -> list[dict[str, Any]]:
        raw = self._get_list(f"{self._repo_path(repo)}/pulls/{number}/reviews")
        results: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            user = item.get("user") or {}
            body = str(item.get("body") or "")
            marker = _REVIEW_MARKER.search(body)
            results.append(
                {
                    "id": str(item.get("id") or ""),
                    "author": str(user.get("login") or ""),
                    "commit_id": str(item.get("commit_id") or ""),
                    "body": body,
                    "state": str(item.get("state") or ""),
                    "marker": marker.group(0) if marker else None,
                    "kind": (marker.group(1) or "review").lower() if marker else None,
                    "head": marker.group(2) if marker else None,
                    "verdict": marker.group(3) if marker else None,
                }
            )
        return results

    def get_branch_head(self, repo: RepoRef, branch: str) -> str | None:
        response = self._request(
            "GET",
            f"{self._repo_path(repo)}/branches/{quote(branch, safe='')}",
            raise_for_status=False,
        )
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            self._http.raise_for_status(response)
        data = response.json()
        if not isinstance(data, dict):
            return None
        if data.get("name") != branch:
            return None
        commit = data.get("commit") or {}
        sha = commit.get("sha") if isinstance(commit, dict) else None
        return str(sha) if isinstance(sha, str) and sha else None

    def get_change_request_files(self, repo: RepoRef, number: int) -> list[ChangedFile]:
        raw = self._get_list(f"{self._repo_path(repo)}/pulls/{number}/files")
        files: list[ChangedFile] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            files.append(
                ChangedFile(
                    path=str(item.get("filename") or ""),
                    additions=int(item.get("additions") or 0),
                    deletions=int(item.get("deletions") or 0),
                )
            )
        return files

    def get_file_at_ref(self, repo: RepoRef, path: str, ref: str, *, max_bytes: int = 1048576) -> bytes | None:
        encoded = "/".join(quote(segment, safe="") for segment in path.split("/"))
        response = self._http.stream_capped(
            "GET",
            f"{self._repo_path(repo)}/contents/{encoded}",
            params={"ref": ref},
            headers={"Accept": "application/vnd.github.raw+json"},
            max_bytes=max_bytes,
            raise_for_status=False,
        )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            self._http.raise_for_status(response)
            raise ProviderUnsupported(f"GitHub contents HTTP {response.status_code}")
        # The raw media type is "application/vnd.github.raw+json" (note: it
        # contains "json"); only the object form is a JSON document. Decide on
        # the exact media type, never on a substring.
        media = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if media == "application/json" or media.endswith("object+json"):
            payload = response.json()
            if not isinstance(payload, dict):
                raise ProviderUnsupported("GitHub contents payload is not an object")
            if payload.get("encoding") != "base64" or not isinstance(payload.get("content"), str):
                raise ProviderUnsupported("GitHub contents payload has no decodable content")
            try:
                data = base64.b64decode("".join(payload["content"].split()), validate=True)
            except (ValueError, binascii.Error) as exc:
                raise ProviderUnsupported(f"GitHub contents payload is not valid base64: {exc}") from exc
            if len(data) > max_bytes:
                raise ProviderUnsupported(
                    f"file {path!r} at {ref} exceeds max_bytes ({len(data)} > {max_bytes})"
                )
        else:
            data = response.content
        return data

    def get_change_request_diff(self, repo: RepoRef, number: int, *, max_bytes: int = 60000) -> DiffResult:
        try:
            response = self._request(
                "GET",
                f"{self._repo_path(repo)}/pulls/{number}",
                headers={"Accept": "application/vnd.github.v3.diff"},
            )
        except ProviderError as exc:
            status = getattr(exc, "status_code", None)
            if status in {406, 413, 422}:
                raise ProviderUnsupported(f"GitHub diff unavailable (HTTP {status})") from exc
            raise
        text = response.text if isinstance(response, httpx.Response) else str(getattr(response, "text", ""))
        encoded = text.encode("utf-8")
        if len(encoded) > max_bytes:
            return DiffResult(text=encoded[:max_bytes].decode("utf-8", errors="ignore"), truncated=True)
        return DiffResult(text=text, truncated=False)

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
        payload = {
            "title": title,
            "body": body,
            "head": source_branch,
            "base": target_branch,
            "draft": draft,
        }
        response = self._request("POST", f"{self._repo_path(repo)}/pulls", json=payload)
        return self._cr_from_json(response.json())

    def _pull_request_node_id(self, repo: RepoRef, number: int) -> str:
        owner, name = (repo.path.split("/", 1) + [""])[:2]
        data = self._graphql(
            "query($owner:String!,$name:String!,$number:Int!){"
            "repository(owner:$owner,name:$name){pullRequest(number:$number){id}}}",
            {"owner": owner, "name": name, "number": number},
        )
        try:
            node_id = data["repository"]["pullRequest"]["id"]
        except (KeyError, TypeError) as exc:
            raise ProviderError("GitHub GraphQL response missing pull request node id") from exc
        if not isinstance(node_id, str) or not node_id:
            raise ProviderError("GitHub GraphQL response missing pull request node id")
        return node_id

    def mark_ready_for_review(self, repo: RepoRef, number: int) -> None:
        node_id = self._pull_request_node_id(repo, number)
        data = self._graphql(
            "mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id})"
            "{pullRequest{isDraft}}}",
            {"id": node_id},
        )
        payload = data.get("markPullRequestReadyForReview")
        if not payload or (payload.get("pullRequest") or {}).get("isDraft") is True:
            raise ProviderError("GitHub markPullRequestReadyForReview failed")

    def convert_to_draft(self, repo: RepoRef, number: int) -> None:
        node_id = self._pull_request_node_id(repo, number)
        data = self._graphql(
            "mutation($id:ID!){convertPullRequestToDraft(input:{pullRequestId:$id})"
            "{pullRequest{isDraft}}}",
            {"id": node_id},
        )
        payload = data.get("convertPullRequestToDraft")
        if not payload or (payload.get("pullRequest") or {}).get("isDraft") is False:
            raise ProviderError("GitHub convertPullRequestToDraft failed")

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
        cr = self.get_change_request(repo, number)
        bot_login = self._self_login()
        mapped_event = "COMMENT" if event == "comment" else "REQUEST_CHANGES"
        if event == "request_changes" and bot_login and cr.author.casefold() == bot_login.casefold():
            mapped_event = "COMMENT"
            body = f"{body}\n\nVerdict: request_changes (submitted as comment on bot-authored pull request)"
        payload: dict[str, Any] = {
            "commit_id": expected_head_sha,
            "event": mapped_event,
            "body": body,
        }
        if comments:
            payload["comments"] = [
                {
                    "path": comment.path,
                    "line": comment.line,
                    "side": comment.side,
                    "body": f"[{comment.severity}] {comment.body}",
                }
                for comment in comments
            ]
        path = f"{self._repo_path(repo)}/pulls/{number}/reviews"
        try:
            self._request("POST", path, json=payload)
        except ProviderError as exc:
            if getattr(exc, "status_code", None) != 422 or "comments" not in payload:
                raise
            flattened = "\n".join(
                f"- {comment.path}:{comment.line} [{comment.severity}] {comment.body}"
                for comment in comments
            )
            fallback_body = body + ("\n\nFindings:\n" + flattened if flattened else "")
            fallback = {
                "commit_id": expected_head_sha,
                "event": mapped_event,
                "body": fallback_body,
            }
            self._request("POST", path, json=fallback)

    def post_change_request_comment(self, repo: RepoRef, number: int, body: str) -> None:
        self._request("POST", f"{self._repo_path(repo)}/issues/{number}/comments", json={"body": body})

    def add_change_request_label(self, repo: RepoRef, number: int, label: str) -> None:
        self._request("POST", f"{self._repo_path(repo)}/issues/{number}/labels", json={"labels": [label]})

    def remove_change_request_label(self, repo: RepoRef, number: int, label: str) -> None:
        response = self._request(
            "DELETE",
            f"{self._repo_path(repo)}/issues/{number}/labels/{quote(label, safe='')}",
            raise_for_status=False,
        )
        if response.status_code == 404:
            return
        if response.status_code >= 400:
            self._http.raise_for_status(response)

    # ------------------------------------------------------------------- checks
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
        complete = True
        checks: list[Check] = []
        encrypted_ref = quote(ref, safe="")
        try:
            raw_runs = self._get_list(
                f"{self._repo_path(repo)}/commits/{encrypted_ref}/check-runs",
                params={"per_page": 100, "filter": "all"},
                list_key="check_runs",
            )
        except (ProviderAuthError, ProviderRateLimitError):
            raise
        except ProviderError:
            raw_runs = []
            complete = False

        dedup: dict[tuple[Any, ...], tuple[tuple[int, int], dict[str, Any]]] = {}
        for run in raw_runs:
            if not isinstance(run, dict):
                continue
            suite_id = ((run.get("check_suite") or {}).get("id"))
            app = run.get("app") or {}
            app_key = app.get("id") if isinstance(app, dict) and app.get("id") is not None else (app.get("slug") if isinstance(app, dict) else None)
            urls = " ".join(str(run.get(k) or "") for k in ("details_url", "html_url"))
            match = _WORKFLOW_RUN.search(urls)
            workflow_run_id = match.group(1) if match else None
            key = (suite_id, workflow_run_id, run.get("name"), app_key)
            attempt = int(run.get("run_attempt") or 1)
            check_id = int(run.get("id") or 0)
            rank = (attempt, check_id)
            if key not in dedup or rank > dedup[key][0]:
                dedup[key] = (rank, run)

        for _rank, run in dedup.values():
            name = str(run.get("name") or "")
            status = str(run.get("status") or "")
            conclusion = run.get("conclusion")
            waiting_for_approval = False
            if status == "completed":
                normalized = str(conclusion or "").lower()
                if normalized == "success":
                    bucket = "pass"
                elif normalized in {"neutral", "skipped"}:
                    bucket = "skip"
                elif normalized in {"failure", "cancelled", "timed_out", "action_required", "stale"}:
                    bucket = "fail"
                else:
                    bucket = "unknown"
                    complete = False
            elif status in {"queued", "in_progress", "pending", "requested"}:
                bucket = "pending"
            elif status == "waiting":
                bucket = "pending"
                waiting_for_approval = True
            else:
                bucket = "unknown"
                complete = False
            details_url = run.get("details_url") or run.get("html_url")
            suite_id = (run.get("check_suite") or {}).get("id")
            app = run.get("app") or {}
            app_key = app.get("id") if isinstance(app, dict) else None
            external_id = ":".join(
                str(part)
                for part in (
                    run.get("id"),
                    run.get("run_attempt", 1),
                    suite_id,
                    app_key,
                )
                if part is not None
            )
            checks.append(
                Check(
                    name=name,
                    state=f"{status}/{conclusion}" if conclusion else status,
                    bucket=bucket,
                    details_url=str(details_url) if details_url else None,
                    external_id=external_id,
                    kind="check_run",
                    waiting_for_approval=waiting_for_approval,
                )
            )

        # Commit statuses
        try:
            status_response = self._request(
                "GET",
                f"{self._repo_path(repo)}/commits/{encrypted_ref}/status",
                params={"per_page": 100},
                raise_for_status=False,
            )
            if status_response.status_code == 404:
                status_data = {}
            elif status_response.status_code >= 400:
                # classify rate-limit/auth normally
                try:
                    self._http.raise_for_status(status_response)
                except (ProviderRateLimitError, ProviderAuthError):
                    raise
                except ProviderError:
                    status_data = {}
                    complete = False
            else:
                status_data = status_response.json()
            if isinstance(status_data, list):
                statuses = status_data
                total_count = len(statuses)
            elif isinstance(status_data, dict):
                statuses = status_data.get("statuses") or []
                total_count = status_data.get("total_count", len(statuses))
            else:
                statuses = []
                total_count = 0
            if total_count > len(statuses):
                try:
                    statuses = self._get_list(
                        f"{self._repo_path(repo)}/commits/{encrypted_ref}/status",
                        params={"per_page": 100},
                        list_key="statuses",
                    )
                except (ProviderRateLimitError, ProviderAuthError):
                    raise
                except ProviderError:
                    complete = False
            if total_count > len(statuses):
                complete = False
            if total_count == 0:
                statuses = []
            if "statuses" not in (status_data if isinstance(status_data, dict) else {}) and not isinstance(status_data, list):
                if status_data:
                    complete = False
            for status_item in statuses:
                if not isinstance(status_item, dict):
                    continue
                state_value = str(status_item.get("state") or "").lower()
                if state_value == "success":
                    bucket = "pass"
                elif state_value in {"error", "failure"}:
                    bucket = "fail"
                elif state_value == "pending":
                    bucket = "pending"
                else:
                    bucket = "unknown"
                    complete = False
                context = str(status_item.get("context") or status_item.get("description") or "")
                checks.append(
                    Check(
                        name=context,
                        state=state_value or "unknown",
                        bucket=bucket,
                        details_url=status_item.get("target_url"),
                        external_id=str(status_item.get("id") or f"{context}:{state_value}"),
                        kind="status",
                    )
                )
        except (ProviderRateLimitError, ProviderAuthError):
            raise
        except ProviderError:
            complete = False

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
        try:
            info = self.get_repo(repo)
            result["repo"] = {"default_branch": info.get("default_branch")}
            default_branch = str(info.get("default_branch") or "main")
            head = self.get_branch_head(repo, default_branch) or default_branch
            result["default_head"] = head
        except (ProviderError, ProviderAuthError) as exc:
            errors.append(sanitize_provider_error(f"repo metadata: {exc}", self))
            result["ok"] = False
            return result

        try:
            self._request("GET", f"{self._repo_path(repo)}/commits/{quote(head, safe='')}/check-runs", params={"per_page": 1})
            result["checks"] = True
        except (ProviderAuthError, ProviderRateLimitError, ProviderError) as exc:
            errors.append(sanitize_provider_error(f"check-runs: {exc}", self))
            result["checks"] = False
            result["ok"] = False

        try:
            self._request("GET", f"{self._repo_path(repo)}/commits/{quote(head, safe='')}/status")
            result["statuses"] = True
        except ProviderRateLimitError:
            raise
        except ProviderError as exc:
            errors.append(sanitize_provider_error(f"commit statuses: {exc}", self))
            result["statuses"] = False
            result["ok"] = False

        try:
            self._request("GET", f"{self._repo_path(repo)}/actions/runs", params={"per_page": 1})
            result["actions"] = True
        except ProviderRateLimitError:
            raise
        except ProviderError as exc:
            errors.append(sanitize_provider_error(f"actions runs: {exc}", self))
            result["actions"] = False
            result["ok"] = False

        workflow_response = self._request(
            "GET",
            f"{self._repo_path(repo)}/actions/permissions/workflow",
            raise_for_status=False,
        )
        if workflow_response.status_code in {403, 404}:
            warnings.append(
                "cannot read repository Actions workflow permissions; verify default_workflow_permissions=read "
                "and can_approve_pull_request_reviews=false manually"
            )
            result["workflow_permissions"] = "unknown"
        elif workflow_response.status_code >= 400:
            try:
                self._http.raise_for_status(workflow_response)
            except ProviderRateLimitError:
                raise
            except ProviderError as exc:
                errors.append(sanitize_provider_error(f"actions permissions: {exc}", self))
                result["workflow_permissions"] = "error"
                result["ok"] = False
        else:
            data = workflow_response.json()
            result["workflow_permissions"] = data
            default_perm = data.get("default_workflow_permissions")
            can_approve = data.get("can_approve_pull_request_reviews")
            if default_perm != "read" or can_approve is True:
                errors.append(
                    "repository Actions default workflow permissions must be 'read' and "
                    "can_approve_pull_request_reviews must be false"
                )
                result["ok"] = False
        return result

    def get_check_log(self, repo: RepoRef, check: Check, *, max_lines: int = 300) -> str | None:
        if not check.details_url:
            return None
        expected = urlparse(self.url)
        candidate = urlparse(check.details_url)
        if (candidate.scheme, (candidate.hostname or "").lower(), candidate.port) != (
            expected.scheme,
            (expected.hostname or "").lower(),
            expected.port,
        ):
            return None
        pattern = re.compile(rf"^/{re.escape(repo.path)}/actions/runs/\d+/job/(\d+)(?:/.*)?$")
        match = pattern.match(candidate.path)
        if not match:
            return None
        job_id = match.group(1)
        try:
            response = self._request(
                "GET",
                f"{self._repo_path(repo)}/actions/jobs/{job_id}/logs",
                raise_for_status=False,
                follow_same_origin_redirects=False,
            )
        except ProviderError:
            return None
        if response.status_code in {301, 302, 303, 307, 308}:
            location = response.headers.get("Location")
            if not location:
                return None
            try:
                text = fetch_presigned_log(location, max_bytes=2_000_000)
            except ProviderError:
                return None
        elif response.status_code == 200:
            text = response.text
        else:
            return None
        lines = text.splitlines()
        return "\n".join(lines[-max_lines:]) if max_lines > 0 else ""
