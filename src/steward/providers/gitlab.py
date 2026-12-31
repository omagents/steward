from __future__ import annotations

import fnmatch
import json
import re
from datetime import datetime, timezone
from typing import Any, Sequence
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
_DRAFT_PREFIXES = ("Draft:", "WIP:", "[Draft]", "[WIP]", "(Draft)", "(WIP)")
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


def _strip_draft_prefixes(title: str) -> str:
    current = title or ""
    for _ in range(50):
        changed = False
        for prefix in _DRAFT_PREFIXES:
            if current.casefold().startswith(prefix.casefold()):
                current = current[len(prefix) :].lstrip()
                changed = True
                break
        if not changed:
            break
    return current


def _title_is_draft(title: str) -> bool:
    lowered = (title or "").lstrip().casefold()
    return any(lowered.startswith(prefix.casefold()) for prefix in _DRAFT_PREFIXES)


def _matches(name: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) or name == pattern for pattern in patterns)


class GitLabProvider(SCMProvider):
    type_name = "gitlab"
    capabilities = frozenset(
        {
            "issues",
            "change_requests",
            "checks",
            "logs",
            "draft",
            "labels",
            "comments",
        }
    )
    git_username = "oauth2"

    def __init__(
        self,
        *,
        name: str,
        url: str,
        token: str | None = None,
        api_url: str | None = None,
        client: Any = None,
        provider_config: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(name=name, url=url, token=token, api_url=api_url, client=client)
        self.api_base = api_url or (url.rstrip("/") + "/api/v4")
        if client is None:
            headers = {"Accept": "application/json"}
            if token:
                headers["PRIVATE-TOKEN"] = token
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
            raise ProviderError(f"malformed GitLab repository URL: {url!r}")
        path = parsed.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        if "/" not in path:
            raise ProviderError(f"malformed GitLab repository URL: {url!r}")
        return parsed.hostname.lower(), path

    def get_git_credentials(self, repo: RepoRef) -> tuple[str, str]:
        if not self.token:
            raise ProviderAuthError("GitLab provider has no token")
        return "oauth2", self.token

    def check_auth(self) -> ProviderUser:
        data = self._request("GET", "/user").json()
        login = data.get("username") or data.get("login")
        if not login:
            raise ProviderAuthError("GitLab /user response missing username")
        self._bot_login = str(login)
        return ProviderUser(login=str(login))

    def _self_login(self) -> str:
        if self._bot_login is None:
            self.check_auth()
        return self._bot_login or ""

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        return self._http.request(method, path, **kwargs)

    def _project(self, repo: RepoRef) -> str:
        return quote(repo.path, safe="")

    def _p(self, repo: RepoRef, suffix: str) -> str:
        return f"/projects/{self._project(repo)}{suffix}"

    def _next_link(self, headers: Any) -> str | None:
        link = headers.get("Link") or headers.get("link")
        if not link:
            return None
        match = _LINK_NEXT.search(link)
        return match.group(1) if match else None

    def _paginate(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        per_page: int = 100,
        safe: bool = False,
    ) -> Any:
        items: list[Any] = []
        seen: set[str] = set()
        page = 1
        next_url: str | None = None
        complete = True
        base_params = dict(params or {})
        for _ in range(200):
            try:
                if next_url is not None:
                    response = self._request("GET", next_url)
                else:
                    request_params = {**base_params, "per_page": per_page, "page": page}
                    response = self._request("GET", path, params=request_params)
            except (ProviderRateLimitError, ProviderAuthError):
                raise
            except ProviderError:
                if safe:
                    complete = False
                    break
                raise
            try:
                data = response.json()
            except Exception:
                if safe:
                    complete = False
                    break
                raise ProviderError("GitLab returned invalid JSON")
            if data is None:
                page_items: list[Any] = []
            elif isinstance(data, list):
                page_items = data
            elif isinstance(data, dict):
                page_items = data.get("data") or data.get("items") or []
            else:
                if safe:
                    complete = False
                    break
                raise ProviderError("GitLab returned unexpected pagination payload")
            if not isinstance(page_items, list):
                page_items = []
            if not page_items:
                break
            signature = json.dumps(page_items, sort_keys=True, default=str)
            if signature in seen:
                if safe:
                    complete = False
                break
            seen.add(signature)
            items.extend(page_items)
            total_pages_raw = response.headers.get("X-Total-Pages")
            if total_pages_raw:
                try:
                    if page >= int(total_pages_raw):
                        break
                except ValueError:
                    pass
            next_header = response.headers.get("X-Next-Page")
            if next_header is not None and next_header.strip() == "":
                break
            link_next = self._next_link(response.headers)
            if link_next:
                next_url = link_next
                page += 1
                continue
            if next_header and next_header.strip().isdigit():
                page = int(next_header.strip())
                next_url = None
                continue
            page += 1
            next_url = None
        else:
            complete = False
        if safe:
            return items, complete
        return items

    # ------------------------------------------------------------------- issues
    def _issue_from_json(self, data: dict[str, Any]) -> Issue:
        labels = []
        for label in data.get("labels") or []:
            if isinstance(label, dict) and label.get("name"):
                labels.append(str(label["name"]))
            elif isinstance(label, str):
                labels.append(label)
        author = data.get("author") or {}
        return Issue(
            number=int(data.get("iid") or data.get("number") or 0),
            title=str(data.get("title") or ""),
            body=str(data.get("description") or data.get("body") or ""),
            state="open" if str(data.get("state") or "opened") in {"opened", "open"} else str(data.get("state")),
            labels=tuple(labels),
            author=str(author.get("username") or author.get("login") or ""),
            web_url=str(data.get("web_url") or ""),
            updated_at=str(data.get("updated_at") or ""),
            last_edited_at=data.get("last_edited_at"),
            last_editor=(
                (data.get("last_edited_by") or {}).get("username")
                if isinstance(data.get("last_edited_by"), dict)
                else None
            ),
        )

    def get_repo(self, repo: RepoRef) -> dict[str, Any]:
        return self._request("GET", self._p(repo, "")).json()

    def get_default_branch(self, repo: RepoRef) -> str:
        return str(self.get_repo(repo).get("default_branch") or "main")

    def list_open_issues(
        self, repo: RepoRef, *, label: str | None = None, state: str = "open"
    ) -> list[Issue]:
        params: dict[str, Any] = {"state": "opened" if state == "open" else "all"}
        if label:
            params["labels"] = label
        raw = self._paginate(self._p(repo, "/issues"), params=params)
        issues: list[Issue] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            if "pull_request" in item or "merge_request" in item:
                continue
            issues.append(self._issue_from_json(item))
        return issues

    def get_issue(self, repo: RepoRef, number: int) -> Issue:
        return self._issue_from_json(self._request("GET", self._p(repo, f"/issues/{number}")).json())

    def create_issue(self, repo: RepoRef, *, title: str, body: str) -> Issue:
        data = self._request(
            "POST", self._p(repo, "/issues"), json={"title": title, "description": body}
        ).json()
        return self._issue_from_json(data)

    def update_issue_body(self, repo: RepoRef, number: int, body: str) -> None:
        self._request("PUT", self._p(repo, f"/issues/{number}"), json={"description": body})

    def close_issue(self, repo: RepoRef, number: int) -> None:
        self._request("PUT", self._p(repo, f"/issues/{number}"), json={"state_event": "close"})

    def _comment_from_json(self, data: dict[str, Any]) -> Comment:
        author = data.get("author") or {}
        return Comment(
            id=str(data.get("id") or ""),
            body=str(data.get("body") or ""),
            author=str(author.get("username") or author.get("login") or ""),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or data.get("created_at") or ""),
        )

    def _user_notes(self, repo: RepoRef, path: str, *, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        raw = self._paginate(self._p(repo, path), params=params)
        return [item for item in raw if isinstance(item, dict) and not item.get("system")]

    def list_issue_comments(self, repo: RepoRef, number: int) -> list[Comment]:
        notes = self._user_notes(repo, f"/issues/{number}/notes")
        return [self._comment_from_json(item) for item in notes]

    def get_issue_label_event(self, repo: RepoRef, number: int, label: str) -> LabelEvent | None:
        events = self._paginate(
            self._p(repo, f"/issues/{number}/resource_label_events"),
            params={"action": "add"},
        )
        matches: list[LabelEvent] = []
        for event in events:
            if not isinstance(event, dict):
                continue
            if str(event.get("action") or "") != "add":
                continue
            label_data = event.get("label") or {}
            name = label_data.get("name") if isinstance(label_data, dict) else label_data
            if name != label:
                continue
            user = event.get("user") or event.get("author") or {}
            actor = user.get("username") or user.get("login") if isinstance(user, dict) else None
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
        try:
            members = self._paginate(
                self._p(repo, "/members/all"),
                params={"query": actor},
            )
        except ProviderRateLimitError:
            raise
        except ProviderAuthError:
            return False
        except ProviderError as exc:
            if getattr(exc, "status_code", None) == 404:
                return False
            raise
        for member in members:
            if not isinstance(member, dict):
                continue
            username = str(member.get("username") or member.get("login") or "")
            if username.casefold() != actor.casefold():
                continue
            try:
                access_level = int(member.get("access_level") or 0)
            except (TypeError, ValueError):
                access_level = 0
            return access_level >= 30
        return False

    def get_issue_edit_provenance(self, repo: RepoRef, number: int, *, since: str) -> EditProvenance:
        issue = self.get_issue(repo, number)
        query_ok = True
        try:
            raw = self._paginate(
                self._p(repo, f"/issues/{number}/notes"),
                params={"activity_filter": "only_activity"},
            )
        except (ProviderRateLimitError, ProviderAuthError):
            raise
        except ProviderError:
            raw = []
            query_ok = False
        edits: list[IssueEdit] = []
        for note in raw:
            if not isinstance(note, dict) or not note.get("system"):
                continue
            created_at = str(note.get("created_at") or "")
            if not _after(created_at, since):
                continue
            body_text = str(note.get("body") or "").casefold()
            if "changed title" in body_text:
                field = "title"
            elif "changed the description" in body_text or "changed description" in body_text:
                field = "body"
            else:
                continue
            author = note.get("author") or {}
            login = author.get("username") or author.get("login") if isinstance(author, dict) else None
            edits.append(IssueEdit(field=field, editor=str(login) if login else None, edited_at=created_at))
        unexplained = (not query_ok) and _after(issue.updated_at, since)
        return EditProvenance(supported=not unexplained, edits=tuple(edits), unexplained_update=unexplained)

    def post_issue_comment(self, repo: RepoRef, number: int, body: str) -> None:
        self._request("POST", self._p(repo, f"/issues/{number}/notes"), json={"body": body})

    def add_issue_label(self, repo: RepoRef, number: int, label: str) -> None:
        self._request("PUT", self._p(repo, f"/issues/{number}"), json={"add_labels": label})

    def remove_issue_label(self, repo: RepoRef, number: int, label: str) -> None:
        response = self._request(
            "PUT",
            self._p(repo, f"/issues/{number}"),
            json={"remove_labels": label},
            raise_for_status=False,
        )
        if response.status_code in {200, 204, 404}:
            return
        if response.status_code >= 400:
            self._http.raise_for_status(response)

    # --------------------------------------------------------- change requests
    def _cr_from_json(self, data: dict[str, Any]) -> ChangeRequest:
        source_project_id = data.get("source_project_id")
        target_project_id = data.get("target_project_id")
        if source_project_id is None or target_project_id is None:
            is_fork = True
        else:
            is_fork = source_project_id != target_project_id
        source_project = data.get("source_project") or {}
        head_repo = ""
        if isinstance(source_project, dict):
            head_repo = str(source_project.get("path_with_namespace") or source_project.get("full_path") or "")
        if not head_repo and source_project_id is not None:
            head_repo = str(source_project_id)
        labels = []
        for label in data.get("labels") or []:
            if isinstance(label, dict) and label.get("name"):
                labels.append(str(label["name"]))
            elif isinstance(label, str):
                labels.append(label)
        author = data.get("author") or {}
        raw_state = str(data.get("state") or "opened")
        merged = raw_state == "merged" or data.get("merged_at") is not None
        if raw_state in {"opened", "open"}:
            state = "open"
        elif raw_state in {"closed", "merged"}:
            state = "closed"
        else:
            state = raw_state
        draft = bool(data["draft"]) if "draft" in data else _title_is_draft(str(data.get("title") or ""))
        if data.get("work_in_progress") is True:
            draft = True
        head_sha = str(data.get("sha") or ((data.get("diff_refs") or {}).get("head_sha")) or "")
        return ChangeRequest(
            number=int(data.get("iid") or data.get("number") or 0),
            title=str(data.get("title") or ""),
            body=str(data.get("description") or data.get("body") or ""),
            state=state,
            draft=draft,
            source_branch=str(data.get("source_branch") or ""),
            target_branch=str(data.get("target_branch") or ""),
            head_sha=head_sha,
            labels=tuple(labels),
            author=str(author.get("username") or author.get("login") or ""),
            web_url=str(data.get("web_url") or ""),
            is_fork=is_fork,
            author_association="",
            head_repo=head_repo,
            merged=merged,
        )

    def list_open_change_requests(self, repo: RepoRef) -> list[ChangeRequest]:
        raw = self._paginate(self._p(repo, "/merge_requests"), params={"state": "opened"})
        return [self._cr_from_json(item) for item in raw if isinstance(item, dict)]

    def find_change_request_by_branch(
        self, repo: RepoRef, source_branch: str, *, state: str = "all"
    ) -> ChangeRequest | None:
        raw = self._paginate(
            self._p(repo, "/merge_requests"),
            params={"state": state, "source_branch": source_branch},
        )
        for item in raw:
            if not isinstance(item, dict):
                continue
            source_pid = item.get("source_project_id")
            target_pid = item.get("target_project_id")
            if source_pid is None or target_pid is None or source_pid != target_pid:
                continue
            cr = self._cr_from_json(item)
            if cr.source_branch != source_branch:
                continue
            return cr
        return None

    def get_change_request(self, repo: RepoRef, number: int) -> ChangeRequest:
        return self._cr_from_json(self._request("GET", self._p(repo, f"/merge_requests/{number}")).json())

    def list_change_request_comments(self, repo: RepoRef, number: int) -> list[Comment]:
        notes = self._user_notes(repo, f"/merge_requests/{number}/notes")
        return [self._comment_from_json(item) for item in notes]

    def list_change_request_reviews(self, repo: RepoRef, number: int) -> list[dict[str, Any]]:
        bot = self._self_login()
        notes = self._user_notes(repo, f"/merge_requests/{number}/notes")
        results: list[dict[str, Any]] = []
        for item in notes:
            author_data = item.get("author") or {}
            author = str(author_data.get("username") or author_data.get("login") or "")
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
            self._p(repo, f"/repository/files/{encoded}/raw"),
            params={"ref": ref},
            max_bytes=max_bytes,
            raise_for_status=False,
        )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            self._http.raise_for_status(response)
            raise ProviderUnsupported(f"GitLab file HTTP {response.status_code}")
        return response.content

    def get_branch_head(self, repo: RepoRef, branch: str) -> str | None:
        response = self._request(
            "GET",
            self._p(repo, f"/repository/branches/{quote(branch, safe='')}"),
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
            sha = commit.get("id") or commit.get("sha")
            if isinstance(sha, str) and sha:
                return sha
        return None

    def get_change_request_files(self, repo: RepoRef, number: int) -> list[ChangedFile]:
        entries = self._paginate(self._p(repo, f"/merge_requests/{number}/diffs"), per_page=20)
        files: list[ChangedFile] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            diff = str(entry.get("diff") or "")
            additions = sum(1 for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))
            deletions = sum(1 for line in diff.splitlines() if line.startswith("-") and not line.startswith("---"))
            files.append(
                ChangedFile(
                    path=str(entry.get("new_path") or entry.get("old_path") or ""),
                    additions=additions,
                    deletions=deletions,
                )
            )
        return files

    def get_change_request_diff(self, repo: RepoRef, number: int, *, max_bytes: int = 60000) -> DiffResult:
        mr = self._request("GET", self._p(repo, f"/merge_requests/{number}")).json()
        entries = self._paginate(self._p(repo, f"/merge_requests/{number}/diffs"), per_page=20)
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("collapsed") or entry.get("too_large"):
                raise ProviderUnsupported("GitLab MR diff is collapsed or too large")
        changes_count = mr.get("changes_count") if isinstance(mr, dict) else None
        if changes_count is not None:
            if isinstance(changes_count, str):
                stripped = changes_count.strip()
                if stripped.endswith("+") or not stripped.isdigit():
                    raise ProviderUnsupported("GitLab MR diff exceeds complete changes_count")
                expected_count = int(stripped)
            elif isinstance(changes_count, int):
                expected_count = changes_count
            else:
                raise ProviderUnsupported("GitLab MR changes_count is invalid")
            if expected_count != len(entries):
                raise ProviderUnsupported("GitLab MR diff file count does not match changes_count")
        chunks: list[str] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            old_path = str(entry.get("old_path") or entry.get("new_path") or "")
            new_path = str(entry.get("new_path") or old_path)
            diff_body = str(entry.get("diff") or "")
            chunks.append(f"diff --git a/{old_path} b/{new_path}\n--- a/{old_path}\n+++ b/{new_path}\n{diff_body}\n")
        text = "".join(chunks)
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
        clean = _strip_draft_prefixes(title)
        final_title = ("Draft: " + clean) if draft else clean
        payload = {
            "source_branch": source_branch,
            "target_branch": target_branch,
            "title": final_title,
            "description": body,
        }
        response = self._request("POST", self._p(repo, "/merge_requests"), json=payload)
        cr = self._cr_from_json(response.json())
        if cr.draft is not draft:
            raise ProviderUnsupported(
                f"GitLab draft state mismatch after create: expected {draft}, got {cr.draft}",
                change_request=cr,
            )
        return cr

    def mark_ready_for_review(self, repo: RepoRef, number: int) -> None:
        current = self.get_change_request(repo, number)
        clean = _strip_draft_prefixes(current.title)
        self._request("PUT", self._p(repo, f"/merge_requests/{number}"), json={"title": clean})
        readback = self.get_change_request(repo, number)
        if readback.draft is not False:
            raise ProviderUnsupported("GitLab MR still draft after mark ready", change_request=readback)

    def convert_to_draft(self, repo: RepoRef, number: int) -> None:
        current = self.get_change_request(repo, number)
        clean = _strip_draft_prefixes(current.title)
        final_title = "Draft: " + clean
        self._request("PUT", self._p(repo, f"/merge_requests/{number}"), json={"title": final_title})
        readback = self.get_change_request(repo, number)
        if readback.draft is not True:
            raise ProviderUnsupported("GitLab MR not draft after convert", change_request=readback)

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
        self._request("POST", self._p(repo, f"/merge_requests/{number}/notes"), json={"body": combined})

    def post_change_request_comment(self, repo: RepoRef, number: int, body: str) -> None:
        self._request("POST", self._p(repo, f"/merge_requests/{number}/notes"), json={"body": body})

    def add_change_request_label(self, repo: RepoRef, number: int, label: str) -> None:
        self._request("PUT", self._p(repo, f"/merge_requests/{number}"), json={"add_labels": label})

    def remove_change_request_label(self, repo: RepoRef, number: int, label: str) -> None:
        response = self._request(
            "PUT",
            self._p(repo, f"/merge_requests/{number}"),
            json={"remove_labels": label},
            raise_for_status=False,
        )
        if response.status_code in {200, 204, 404}:
            return
        if response.status_code >= 400:
            self._http.raise_for_status(response)

    # ------------------------------------------------------------------- checks
    def _pending_checkset(
        self,
        reason: str,
        *,
        required_checks: Sequence[str],
        approval_gated_checks: Sequence[str],
        non_blocking_checks: Sequence[str],
    ) -> CheckSet:
        check = Check(
            name="pipeline",
            state=reason,
            bucket="pending",
            external_id=reason,
            kind="pipeline",
        )
        return aggregate_checks(
            [check],
            complete=True,
            required_checks=required_checks,
            approval_gated_checks=approval_gated_checks,
            non_blocking_checks=non_blocking_checks,
        )

    def _select_pipeline(
        self, repo: RepoRef, ref: str, change_request_number: int | None
    ) -> tuple[dict[str, Any] | None, str]:
        if change_request_number is not None:
            mr = self._request("GET", self._p(repo, f"/merge_requests/{change_request_number}")).json()
            diff_refs = mr.get("diff_refs") or {}
            head_sha = diff_refs.get("head_sha")
            if not head_sha or head_sha != ref:
                return None, "stale-head"
            head_pipeline = mr.get("head_pipeline") or {}
            if not isinstance(head_pipeline, dict) or head_pipeline.get("id") is None:
                return None, "missing-head-pipeline"
            pipeline_id = head_pipeline.get("id")
            pipeline_sha = head_pipeline.get("sha")
            if pipeline_sha != ref:
                pipeline_ref = str(head_pipeline.get("ref") or "")
                merge_ref = f"refs/merge-requests/{change_request_number}/merge"
                if pipeline_ref == merge_ref and pipeline_sha:
                    commit = self._request(
                        "GET", self._p(repo, f"/repository/commits/{quote(str(pipeline_sha), safe='')}")
                    ).json()
                    parents = [
                        parent.get("id")
                        for parent in (commit.get("parents") or [])
                        if isinstance(parent, dict)
                    ]
                    if ref not in parents:
                        return None, "stale-merge-pipeline"
                else:
                    return None, "stale-head-pipeline"
            pipeline = dict(head_pipeline)
            if not pipeline.get("status"):
                detail = self._request("GET", self._p(repo, f"/pipelines/{pipeline_id}")).json()
                if isinstance(detail, dict):
                    pipeline.update(detail)
            return pipeline, "ok"
        response = self._request("GET", self._p(repo, "/pipelines"), params={"sha": ref, "per_page": 1})
        data = response.json()
        if not isinstance(data, list) or not data:
            return None, "missing-branch-pipeline"
        latest = data[0]
        if not isinstance(latest, dict):
            return None, "invalid-branch-pipeline"
        if latest.get("sha") != ref:
            return None, "stale-branch-pipeline"
        pipeline = dict(latest)
        if not pipeline.get("status") and pipeline.get("id") is not None:
            detail = self._request("GET", self._p(repo, f"/pipelines/{pipeline['id']}")).json()
            if isinstance(detail, dict):
                pipeline.update(detail)
        return pipeline, "ok"

    def _map_pipeline_status(self, status: str) -> str:
        value = status.lower()
        if value == "success":
            return "pass"
        if value in {"failed", "canceled", "cancelled"}:
            return "fail"
        if value in {"skipped", "manual"}:
            return "skip"
        if value in {"created", "pending", "preparing", "waiting_for_callback", "running", "scheduled", "blocked", "waiting_for_resource"}:
            return "pending"
        return "unknown"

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
        try:
            pipeline, reason = self._select_pipeline(repo, ref, change_request_number)
        except ProviderRateLimitError:
            raise
        except ProviderError:
            return self._pending_checkset(
                "pipeline-unavailable",
                required_checks=required_checks,
                approval_gated_checks=approval_gated_checks,
                non_blocking_checks=non_blocking_checks,
            )
        if pipeline is None:
            return self._pending_checkset(
                reason,
                required_checks=required_checks,
                approval_gated_checks=approval_gated_checks,
                non_blocking_checks=non_blocking_checks,
            )
        pipeline_id = pipeline.get("id")
        pipeline_status = str(pipeline.get("status") or "").lower()
        if pipeline_id is None:
            return self._pending_checkset(
                "missing-pipeline-id",
                required_checks=required_checks,
                approval_gated_checks=approval_gated_checks,
                non_blocking_checks=non_blocking_checks,
            )
        jobs, jobs_complete = self._paginate(
            self._p(repo, f"/pipelines/{pipeline_id}/jobs"), safe=True
        )
        bridges, bridges_complete = self._paginate(
            self._p(repo, f"/pipelines/{pipeline_id}/bridges"), safe=True
        )
        complete = bool(jobs_complete and bridges_complete)
        checks: list[Check] = []
        for job in jobs:
            if not isinstance(job, dict):
                continue
            status_value = str(job.get("status") or "").lower()
            allow_failure = bool(job.get("allow_failure", False))
            waiting_for_approval = False
            if status_value == "success":
                bucket = "pass"
            elif status_value == "failed":
                if allow_failure and pipeline_status != "failed":
                    bucket = "skip"
                else:
                    bucket = "fail"
            elif status_value in {"canceled", "cancelled"}:
                bucket = "fail"
            elif status_value == "skipped":
                bucket = "skip"
            elif status_value == "manual":
                if allow_failure:
                    bucket = "skip"
                else:
                    bucket = "pending"
                    waiting_for_approval = True
            elif status_value == "blocked":
                bucket = "pending"
                waiting_for_approval = True
            elif status_value == "waiting_for_resource":
                bucket = "pending"
                waiting_for_approval = False
            elif status_value in {
                "created",
                "pending",
                "preparing",
                "waiting_for_callback",
                "running",
                "scheduled",
            }:
                bucket = "pending"
            else:
                bucket = "unknown"
                complete = False
            checks.append(
                Check(
                    name=str(job.get("name") or job.get("stage") or f"job-{job.get('id')}"),
                    state=status_value or "unknown",
                    bucket=bucket,
                    details_url=job.get("web_url"),
                    external_id=str(job.get("id") or ""),
                    kind="job",
                    allow_failure=allow_failure,
                    waiting_for_approval=waiting_for_approval,
                )
            )
        for bridge in bridges:
            if not isinstance(bridge, dict):
                continue
            downstream = bridge.get("downstream_pipeline")
            name = str(bridge.get("name") or f"bridge-{bridge.get('id')}")
            if isinstance(downstream, dict) and downstream.get("status"):
                d_status = str(downstream.get("status") or "").lower()
                bucket = self._map_pipeline_status(d_status)
                if bucket == "unknown":
                    complete = False
                waiting = d_status == "blocked"
                checks.append(
                    Check(
                        name=name,
                        state=d_status,
                        bucket=bucket,
                        external_id=f"bridge:{bridge.get('id')}:{downstream.get('id')}",
                        kind="bridge",
                        waiting_for_approval=waiting,
                    )
                )
            else:
                b_status = str(bridge.get("status") or "").lower()
                if b_status in {"failed", "canceled", "cancelled"}:
                    checks.append(
                        Check(
                            name=name,
                            state=b_status,
                            bucket="fail",
                            external_id=f"bridge:{bridge.get('id')}",
                            kind="bridge",
                        )
                    )
                elif b_status in {"skipped"}:
                    checks.append(
                        Check(
                            name=name,
                            state=b_status,
                            bucket="skip",
                            external_id=f"bridge:{bridge.get('id')}",
                            kind="bridge",
                        )
                    )
                else:
                    checks.append(
                        Check(
                            name=name,
                            state=f"unresolved:{b_status}",
                            bucket="pending",
                            external_id=f"bridge:{bridge.get('id')}",
                            kind="bridge",
                        )
                    )
                    complete = False

        # Pipeline status guard.
        if pipeline_status in {"failed", "canceled", "cancelled"} and not any(
            check.bucket == "fail" for check in checks
        ):
            checks.append(
                Check(
                    name="pipeline",
                    state=pipeline_status,
                    bucket="fail",
                    external_id=str(pipeline_id),
                    kind="pipeline",
                )
            )
        if pipeline_status == "waiting_for_resource":
            waiting_checks = [check for check in checks if check.state == "waiting_for_resource"]
            if not waiting_checks or not all(
                _matches(check.name, non_blocking_checks) for check in waiting_checks
            ):
                if not any(check.bucket == "pending" for check in checks):
                    checks.append(
                        Check(
                            name="pipeline",
                            state=pipeline_status,
                            bucket="pending",
                            external_id=str(pipeline_id),
                            kind="pipeline",
                        )
                    )
        if pipeline_status in {"manual", "blocked"} and not checks:
            checks.append(
                Check(
                    name="pipeline",
                    state=pipeline_status,
                    bucket="pending",
                    external_id=str(pipeline_id),
                    kind="pipeline",
                )
            )
        if not checks and pipeline_status not in {"success", "skipped"}:
            bucket = "fail" if pipeline_status in {"failed", "canceled", "cancelled"} else "pending"
            checks.append(
                Check(
                    name="pipeline",
                    state=pipeline_status or "unknown",
                    bucket=bucket,
                    external_id=str(pipeline_id),
                    kind="pipeline",
                )
            )

        return aggregate_checks(
            checks,
            complete=complete,
            required_checks=required_checks,
            approval_gated_checks=approval_gated_checks,
            non_blocking_checks=non_blocking_checks,
        )

    def get_check_log(self, repo: RepoRef, check: Check, *, max_lines: int = 300) -> str | None:
        if check.kind != "job":
            return None
        job_id = str(check.external_id or "")
        if not job_id.isdigit():
            return None
        response = self._request(
            "GET",
            self._p(repo, f"/jobs/{job_id}/trace"),
            raise_for_status=False,
        )
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            return None
        text = response.text
        lines = text.splitlines()
        return "\n".join(lines[-max_lines:]) if max_lines > 0 else ""

    def probe_repo_capabilities(self, repo: RepoRef) -> dict[str, Any]:
        errors: list[str] = []
        warnings: list[str] = []
        result: dict[str, Any] = {"errors": errors, "warnings": warnings, "ok": True}
        try:
            project = self.get_repo(repo)
            result["project"] = {
                "default_branch": project.get("default_branch"),
                "ci_job_token_scope_enabled": project.get("ci_job_token_scope_enabled"),
            }
        except ProviderRateLimitError:
            raise
        except ProviderError as exc:
            errors.append(sanitize_provider_error(f"project probe: {exc}", self))
            result["ok"] = False
            return result
        protected = self._request(
            "GET",
            self._p(repo, "/protected_tags"),
            raise_for_status=False,
        )
        if protected.status_code in {403, 404}:
            warnings.append("verify protected tags and restricted CI_JOB_TOKEN scope manually")
            result["protected_tags"] = "unknown"
        elif protected.status_code >= 400:
            warnings.append("unable to list protected tags")
            result["protected_tags"] = "unknown"
        else:
            result["protected_tags"] = protected.json()
        return result
