"""Phase 3 webhook sink (spec 2026-12-31 Revision 8 §6.8)."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import yaml

from steward.config import (
    AgentConfig,
    Config,
    ConfigError,
    EgressProxyConfig,
    ProviderConfig,
    RepoConfig,
    RetroConfig,
    SecurityConfig,
    ServerConfig,
    StatusReportConfig,
    StatusWebhookConfig,
    StorageConfig,
    load_config,
    repo_key_for,
)
from steward.models import CheckSet, Issue
from steward.orchestrator import StewardDaemon
from steward.providers.base import ProviderError, ProviderUser, SCMProvider
from steward.providers.registry import build_repo_ref
from steward.publish import Publisher
from steward.store import SqliteStore, Ticket
from steward.validation import ValidationContext, validate_write

STATUS_URL = "https://github.com/drycc/steward-status"
TARGET_URL = "https://github.com/drycc/builder"
STATUS_KEY = repo_key_for("p", STATUS_URL)
TARGET_KEY = repo_key_for("p", TARGET_URL)
SECRET_URL = "https://hooks.example.com/services/T000/B000/SECRETTOKEN123"


def utc(offset: float = 0.0) -> str:
    return (
        (datetime.now(timezone.utc) + timedelta(seconds=offset))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


class StatusProvider(SCMProvider):
    type_name = "github"

    def __init__(self) -> None:
        super().__init__(name="p", url="https://github.com", token="scm-token")
        self.issues: dict[int, Issue] = {}

    @classmethod
    def parse_repo_url(cls, url: str) -> tuple[str, str]:
        return "github.com", "drycc/steward-status"

    def check_auth(self):
        return ProviderUser("steward-bot")

    def can_actor_write(self, repo, actor):
        return False

    def get_default_branch(self, repo):
        return "main"

    def list_open_change_requests(self, repo):
        return []

    def list_checks(self, repo, ref, **kwargs):
        return CheckSet(checks=(), complete=True, required=(), approval_gated=(), non_blocking=())

    def list_open_issues(self, repo, *, label=None, state="open"):
        rows = [i for i in self.issues.values() if not i.is_pull_request]
        if state == "open":
            rows = [i for i in rows if i.state == "open"]
        return sorted(rows, key=lambda i: i.number)

    def get_issue(self, repo, number):
        if number not in self.issues:
            from steward.providers.base import ProviderError

            raise ProviderError("404 not found")
        return self.issues[number]

    def create_issue(self, repo, *, title, body):
        number = max(self.issues, default=0) + 1
        issue = Issue(number=number, title=title, body=body, state="open", labels=(), author="steward-bot")
        self.issues[number] = issue
        return issue

    def update_issue_body(self, repo, number, body):
        self.issues[number] = replace(self.issues[number], body=body)

    def close_issue(self, repo, number):
        self.issues[number] = replace(self.issues[number], state="closed")


class Sink:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.responses: list[httpx.Response] = []

    def add_response(self, status_code: int = 200, chunks: tuple[bytes, ...] = (b"ok",)) -> None:
        self.responses.append(httpx.Response(status_code, content=b"".join(chunks)))


class FakeStreamResponse:
    def __init__(self, response: httpx.Response | Exception) -> None:
        self._response = response

    def __enter__(self):
        if isinstance(self._response, Exception):
            raise self._response
        return self

    def __exit__(self, *exc):
        return False

    @property
    def status_code(self) -> int:
        assert isinstance(self._response, httpx.Response)
        return self._response.status_code

    def iter_bytes(self):
        assert isinstance(self._response, httpx.Response)
        yield self._response.content


class FakeClient:
    sink: Sink | None = None
    instances: list[dict] = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        FakeClient.instances.append(kwargs)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stream(self, method, url, content=None, headers=None):
        sink = FakeClient.sink
        assert sink is not None
        sink.requests.append(
            {
                "method": method,
                "url": url,
                "content": content,
                "headers": dict(headers or {}),
                "follow_redirects": self.kwargs.get("follow_redirects"),
                "timeout": self.kwargs.get("timeout"),
            }
        )
        if not sink.responses:
            return FakeStreamResponse(httpx.Response(200, content=b"ok"))
        return FakeStreamResponse(sink.responses.pop(0))


@pytest.fixture
def sink(monkeypatch):
    s = Sink()
    FakeClient.sink = s
    FakeClient.instances = []
    monkeypatch.setattr(httpx, "Client", FakeClient)
    return s


def make_config(
    tmp_path: Path,
    *,
    webhook: StatusWebhookConfig | None = None,
    min_interval: int = 0,
) -> Config:
    provider = ProviderConfig(name="p", type="github", url="https://github.com", token="scm-token")
    return Config(
        version=1,
        server=ServerConfig(state_dir=str(tmp_path / "state")),
        storage=StorageConfig(sqlite_path=str(tmp_path / "state/state.db")),
        providers=(provider,),
        agent=AgentConfig(
            image="img@sha256:" + "a" * 64,
            sandbox="podman",
            container_uid=10001,
            container_gid=10001,
        ),
        egress_proxy=EgressProxyConfig(
            socket_path=str(tmp_path / "state/run/egress.sock"),
            model_upstream_url="https://api.openai.com",
            model_upstream_token="model-secret-token",
        ),
        retro=RetroConfig(enabled=False, target_repo="", interval_days=7),
        repos=(
            RepoConfig(url=STATUS_URL, provider="p", language="", mode="draft-pr", is_status_repo=True),
            RepoConfig(
                url=TARGET_URL,
                provider="p",
                language="python",
                mode="observe",
                status_report="drycc",
                security=SecurityConfig(ecosystem="pypi"),
            ),
        ),
        status_reports=(
            StatusReportConfig(
                alias="drycc",
                provider="p",
                repo=STATUS_URL,
                min_interval_seconds=min_interval,
                webhook=webhook,
            ),
        ),
    )


def setup(tmp_path: Path, *, webhook: StatusWebhookConfig | None = None):
    config = make_config(tmp_path, webhook=webhook)
    store = SqliteStore(config.storage.sqlite_path)
    store.migrate()
    provider = StatusProvider()
    daemon = StewardDaemon(
        config,
        store=store,
        providers={"p": provider},
        publisher_factory=lambda **kwargs: Publisher(**kwargs, podman_bin="podman"),
    )
    return config, store, provider, daemon


def add_ticket(store: SqliteStore, *, status: str = "needs_human", number: int = 7) -> Ticket:
    ticket = Ticket(
        work_key=f"issue:{TARGET_KEY}:{number}",
        provider="p",
        repo_key=TARGET_KEY,
        kind="issue",
        number=number,
        status=status,
        needs_human_reason="needs a human",
        payload={"repo_url": TARGET_URL},
    )
    return store.insert_ticket(ticket)


def run_pass(daemon: StewardDaemon, now: float) -> None:
    from steward.scan import ScanResult
    from steward.state import RunSummary

    daemon._run_status_reports(ScanResult(), RunSummary(), now=now)


# ------------------------------------------------------------------ config


def _raw(webhook: dict | None = None) -> dict:
    raw = {
        "version": 1,
        "server": {"name": "steward", "state_dir": "/tmp/st", "poll_interval_seconds": 60, "log_level": "info"},
        "storage": {"backend": "sqlite", "sqlite_path": "/tmp/st/state.db"},
        "providers": [
            {"name": "github", "type": "github", "url": "https://github.com", "token": "env:GH"},
        ],
        "agent": {"sandbox": "podman", "image": "img@sha256:" + "a" * 64},
        "egress_proxy": {
            "socket_path": "/tmp/st/run/egress.sock",
            "model_upstream_url": "https://api.openai.com",
            "model_upstream_token": "env:MK",
        },
        "repos": [
            {"url": "https://github.com/drycc/steward-status", "provider": "github", "mode": "draft-pr"},
            {"url": "https://github.com/drycc/builder", "provider": "github", "mode": "observe", "status_report": "drycc"},
        ],
        "status_reports": {
            "drycc": {"provider": "github", "repo": "https://github.com/drycc/steward-status"},
        },
    }
    if webhook is not None:
        raw["status_reports"]["drycc"]["webhook"] = webhook
    return raw


def _load(tmp_path: Path, data: dict):
    path = tmp_path / "steward.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return load_config(path, env={"GH": "ghp_" + "a" * 30, "MK": "mk-token", "HOOK": SECRET_URL})


def test_webhook_config_parses_defaults_and_hides_url(tmp_path):
    cfg = _load(tmp_path, _raw({"url": "env:HOOK"}))
    webhook = cfg.status_reports[0].webhook
    assert webhook is not None
    assert webhook.format == "slack"
    assert webhook.events == ("overview", "track_open", "track_close")
    assert webhook.url == SECRET_URL
    assert "SECRETTOKEN123" not in repr(webhook)
    assert "SECRETTOKEN123" not in repr(cfg)


def test_webhook_config_parses_json_format_and_event_subset(tmp_path):
    cfg = _load(
        tmp_path,
        _raw({"url": "env:HOOK", "format": "json", "events": ["track_open"], "query": None} if False else {"url": "env:HOOK", "format": "json", "events": ["track_open"]}),
    )
    webhook = cfg.status_reports[0].webhook
    assert webhook.format == "json"
    assert webhook.events == ("track_open",)


def test_webhook_config_allows_query_and_loopback_http(tmp_path):
    cfg = _load(tmp_path, _raw({"url": "https://hooks.example.com/x?token=abc"}))
    assert cfg.status_reports[0].webhook.url.endswith("?token=abc")
    cfg = _load(tmp_path, _raw({"url": "http://127.0.0.1:9000/hook"}))
    assert cfg.status_reports[0].webhook.url == "http://127.0.0.1:9000/hook"


@pytest.mark.parametrize(
    "webhook,message",
    [
        ({"url": "env:HOOK", "extra": 1}, "unknown"),
        ({"format": "slack"}, "url"),
        ({"url": "env:UNSET"}, "unset environment variable"),
        ({"url": "http://hooks.example.com/x"}, "HTTPS"),
        ({"url": "https://user:pw@hooks.example.com/x"}, "credentials"),
        ({"url": "https://hooks.example.com/x#frag"}, "fragment"),
        ({"url": "https://hooks.example.com/" + "a" * 2100}, "2048"),
        ({"url": "ftp://hooks.example.com/x"}, "http or https"),
        ({"url": "env:HOOK", "format": "markdown"}, "format"),
        ({"url": "env:HOOK", "events": []}, "non-empty"),
        ({"url": "env:HOOK", "events": ["nope"]}, "entries"),
        ({"url": "env:HOOK", "events": ["overview", "overview"]}, "duplicate"),
        ("https://hooks.example.com/x", "mapping"),
    ],
)
def test_webhook_config_rejects_invalid(tmp_path, webhook, message):
    with pytest.raises(ConfigError) as excinfo:
        _load(tmp_path, _raw(webhook))
    assert message in str(excinfo.value)


def test_webhook_literal_url_warns(tmp_path):
    cfg = _load(tmp_path, _raw({"url": "https://hooks.example.com/x"}))
    assert any("literal secret" in w for w in cfg.warnings)


# ------------------------------------------------------------------ store


def test_store_webhook_event_claim_finish_list(tmp_path):
    config, store, provider, daemon = setup(tmp_path)
    try:
        assert store.claim_status_webhook_event(alias="drycc", event_key="overview:abc", event_type="overview") is True
        assert store.claim_status_webhook_event(alias="drycc", event_key="overview:abc", event_type="overview") is False
        store.finish_status_webhook_event(
            "drycc", "overview:abc", delivered=False, http_status=500, error="HTTP 500"
        )
        events = store.list_status_webhook_events("drycc")
        assert len(events) == 1
        assert events[0]["status"] == "failed"
        assert events[0]["http_status"] == 500
        assert events[0]["error"] == "HTTP 500"
    finally:
        store.close()


# ------------------------------------------------------------------ delivery


def test_overview_webhook_once_and_track_open_close(tmp_path, sink):
    config, store, provider, daemon = setup(
        tmp_path,
        webhook=StatusWebhookConfig(url=SECRET_URL, format="slack", events=("overview", "track_open", "track_close")),
    )
    try:
        add_ticket(store, status="needs_human")
        run_pass(daemon, 1_000.0)
        requests = list(sink.requests)
        assert sorted(json.loads(r["content"])["text"][:40] for r in requests)
        # overview + track_open delivered
        assert len(requests) == 2
        assert all(r["method"] == "POST" and r["url"] == SECRET_URL for r in requests)
        assert all(r["follow_redirects"] is False for r in requests)
        assert all(r["timeout"] == 10.0 for r in requests)
        assert all(r["headers"]["Content-Type"] == "application/json" for r in requests)
        events = [json.loads(r["content"]) for r in requests]
        assert any("need a human" in e["text"] for e in events)
        assert any("needs human" in e["text"] for e in events)
        # idle pass: no further requests
        run_pass(daemon, 1_010.0)
        assert len(sink.requests) == 2
        # reset the ticket -> tracking closes and overview changes
        store.next_reset_generation(TARGET_KEY, "issue", "7")
        run_pass(daemon, 1_020.0)
        texts = [json.loads(r["content"])["text"] for r in sink.requests[2:]]
        assert any("closed (resolved)" in t for t in texts)
        statuses = [e["status"] for e in store.list_status_webhook_events("drycc")]
        assert statuses and set(statuses) == {"delivered"}
        assert all("SECRETTOKEN123" not in str(r["content"]) for r in sink.requests)
    finally:
        store.close()


def test_json_format_payload_fields(tmp_path, sink):
    config, store, provider, daemon = setup(
        tmp_path,
        webhook=StatusWebhookConfig(url=SECRET_URL, format="json", events=("overview", "track_open")),
    )
    try:
        ticket = add_ticket(store, status="needs_human")
        run_pass(daemon, 1_000.0)
        payloads = [json.loads(r["content"]) for r in sink.requests]
        overview = next(p for p in payloads if p["event"] == "overview")
        assert overview["source"] == "steward"
        assert overview["alias"] == "drycc"
        assert overview["overview_issue"] == 1
        assert overview["overview_url"] == "https://github.com/drycc/steward-status/issues/1"
        assert overview["status_repository"] == STATUS_KEY
        assert overview["repositories"] == 1
        assert overview["needs_human"] == 1
        assert overview["needs_human_repos"] == [TARGET_KEY]
        opened = next(p for p in payloads if p["event"] == "track_open")
        assert opened["event_key"].startswith("track:")
        assert opened["ticket"]["repo_key"] == TARGET_KEY
        assert opened["ticket"]["kind"] == "issue"
        assert opened["ticket"]["work_key"] == ticket.work_key
        assert opened["ticket"]["state"] == "open"
        assert opened["ticket"]["url"].startswith("https://github.com/drycc/steward-status/issues/")
        assert SECRET_URL not in json.dumps(payloads)
    finally:
        store.close()


def test_events_filter_and_human_close_sends_nothing(tmp_path, sink):
    config, store, provider, daemon = setup(
        tmp_path,
        webhook=StatusWebhookConfig(url=SECRET_URL, format="slack", events=("track_open",)),
    )
    try:
        ticket = add_ticket(store, status="needs_human")
        run_pass(daemon, 1_000.0)
        # only track_open is enabled: no overview event
        assert len(sink.requests) == 1
        assert "needs human" in json.loads(sink.requests[0]["content"])["text"]
        # human closes the tracking issue: no webhook event is emitted
        tracking = [i for i in provider.issues.values() if "steward:status-track" in (i.body or "")]
        assert len(tracking) == 1
        provider.close_issue(build_repo_ref(config.providers[0], STATUS_URL), tracking[0].number)
        run_pass(daemon, 1_010.0)
        assert len(sink.requests) == 1
        row = store.get_status_track_state(ticket.work_key, "drycc")
        assert row["state"] == "closed_by_human"
        assert all(not e["event_type"] == "track_close" for e in store.list_status_webhook_events("drycc"))
    finally:
        store.close()


def test_failure_is_recorded_once_without_retry(tmp_path, sink):
    config, store, provider, daemon = setup(
        tmp_path, webhook=StatusWebhookConfig(url=SECRET_URL, format="slack", events=("overview",))
    )
    try:
        add_ticket(store, status="needs_human")
        sink.add_response(500)
        run_pass(daemon, 1_000.0)
        assert len(sink.requests) == 1
        events = store.list_status_webhook_events("drycc")
        assert len(events) == 1
        assert events[0]["status"] == "failed"
        assert events[0]["http_status"] == 500
        assert events[0]["error"] == "HTTP 500"
        # another pass at the same state does not retry the failed event
        run_pass(daemon, 1_010.0)
        assert len(sink.requests) == 1
        events = store.list_status_webhook_events("drycc")
        assert len(events) == 1 and events[0]["status"] == "failed"
    finally:
        store.close()


def test_redirect_is_not_followed(tmp_path, sink):
    config, store, provider, daemon = setup(
        tmp_path, webhook=StatusWebhookConfig(url=SECRET_URL, format="slack", events=("overview",))
    )
    try:
        add_ticket(store, status="needs_human")
        sink.add_response(302)
        run_pass(daemon, 1_000.0)
        events = store.list_status_webhook_events("drycc")
        assert events[0]["status"] == "failed"
        assert "redirect not followed" in events[0]["error"]
        assert sink.requests[0]["follow_redirects"] is False
    finally:
        store.close()


def test_transport_error_records_only_class_name(tmp_path, sink, monkeypatch):
    config, store, provider, daemon = setup(
        tmp_path, webhook=StatusWebhookConfig(url=SECRET_URL, format="slack", events=("overview",))
    )
    try:
        add_ticket(store, status="needs_human")

        class BoomClient(FakeClient):
            def stream(self, method, url, content=None, headers=None):
                raise httpx.ConnectTimeout(f"timeout to {SECRET_URL}")

        monkeypatch.setattr(httpx, "Client", BoomClient)
        run_pass(daemon, 1_000.0)
        events = store.list_status_webhook_events("drycc")
        assert events[0]["status"] == "failed"
        assert events[0]["error"] == "ConnectTimeout"
        assert "SECRETTOKEN123" not in json.dumps(events)
    finally:
        store.close()


def test_webhook_url_is_treated_as_a_secret(tmp_path, sink):
    config, store, provider, daemon = setup(
        tmp_path, webhook=StatusWebhookConfig(url=SECRET_URL, format="slack", events=("overview",))
    )
    try:
        status_repo = config.repos[0]
        ref = build_repo_ref(config.providers[0], status_repo.url)
        bad = validate_write(
            ValidationContext(
                operation="status-webhook",
                provider=provider,
                repo=status_repo,
                ref=ref,
                store=store,
                config=config,
                outbound_texts={"body": f'{{"text":"leak {SECRET_URL}"}}'},
                status_alias="drycc",
                status_event="overview",
            )
        )
        assert not bad.ok
        assert any("secrets" in r for r in bad.reasons)
        # a payload that would include the URL fails closed before any HTTP request
        publisher = Publisher(
            config=config, provider=provider, repo=status_repo, ref=ref, store=store, podman_bin="podman"
        )
        assert store.claim_status_webhook_event(alias="drycc", event_key="overview:leak", event_type="overview")
        result = publisher.send_status_webhook(
            alias="drycc",
            event_key="overview:leak",
            event_type="overview",
            payload={"alias": "drycc", "event": "overview", "overview_url": SECRET_URL},
        )
        assert result["ok"] is False
        assert sink.requests == []
        events = store.list_status_webhook_events("drycc")
        assert events[0]["status"] == "failed"
        assert "SECRETTOKEN123" not in json.dumps(events)
    finally:
        store.close()


def test_validation_rejects_unknown_disabled_or_filtered_webhook(tmp_path):
    for webhook, event, expect in [
        (None, "overview", "no webhook configured"),
        (StatusWebhookConfig(url=SECRET_URL, events=("track_open",)), "overview", "not enabled"),
    ]:
        config, store, provider, daemon = setup(tmp_path / f"case-{expect.split()[0]}", webhook=webhook)
        try:
            status_repo = config.repos[0]
            ref = build_repo_ref(config.providers[0], status_repo.url)
            result = validate_write(
                ValidationContext(
                    operation="status-webhook",
                    provider=provider,
                    repo=status_repo,
                    ref=ref,
                    store=store,
                    config=config,
                    outbound_texts={"body": "{}"},
                    status_alias="drycc",
                    status_event=event,
                )
            )
            assert not result.ok
            assert any(expect in r for r in result.reasons)
        finally:
            store.close()


def test_cli_status_and_doctor_show_webhook_without_url(tmp_path, sink, capsys):
    from steward.cli import cmd_status, doctor_report
    from types import SimpleNamespace

    config, store, provider, daemon = setup(
        tmp_path, webhook=StatusWebhookConfig(url=SECRET_URL, format="json", events=("overview",))
    )
    try:
        add_ticket(store, status="needs_human")
        sink.add_response(500)
        run_pass(daemon, 1_000.0)
        messages = doctor_report(
            config,
            providers={"p": provider},
            store=store,
            runner=type("R", (), {"run": lambda *a, **k: None})(),
        )[1]
        joined = "\n".join(messages)
        assert "webhook configured (json; events: overview)" in joined
        assert "webhook event overview:" in joined
        assert "SECRETTOKEN123" not in joined
        store.close()

        config_path = tmp_path / "steward.yaml"
        config_path.write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "server": {"name": "steward", "state_dir": str(tmp_path / "state"), "poll_interval_seconds": 60, "log_level": "info"},
                    "storage": {"backend": "sqlite", "sqlite_path": str(tmp_path / "state/state.db")},
                    "providers": [{"name": "p", "type": "github", "url": "https://github.com", "token": "env:GH"}],
                    "agent": {"sandbox": "podman", "image": "img@sha256:" + "a" * 64},
                    "egress_proxy": {
                        "socket_path": str(tmp_path / "state/run/egress.sock"),
                        "model_upstream_url": "https://api.openai.com",
                        "model_upstream_token": "env:MK",
                    },
                    "repos": [
                        {"url": STATUS_URL, "provider": "p", "mode": "draft-pr"},
                        {"url": TARGET_URL, "provider": "p", "mode": "observe", "status_report": "drycc"},
                    ],
                    "status_reports": {
                        "drycc": {
                            "provider": "p",
                            "repo": STATUS_URL,
                            "webhook": {"url": "env:HOOK", "format": "json", "events": ["overview"]},
                        }
                    },
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        import os

        old_env = dict(os.environ)
        os.environ.update({"GH": "ghp_" + "a" * 30, "MK": "mk-token", "HOOK": SECRET_URL})
        try:
            code = cmd_status(SimpleNamespace(config=str(config_path), alias="drycc", json=False))
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        out = capsys.readouterr().out
        assert code == 0
        assert "webhook: json (events: overview)" in out
        assert "webhook delivery failed" in out
        assert "SECRETTOKEN123" not in out
    finally:
        try:
            store.close()
        except Exception:
            pass
