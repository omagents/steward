from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from steward.config import EgressProxyConfig
from steward.model_proxy import ModelProxy
from steward.providers.base import (
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderUnsupported,
    SCMProvider,
    build_worker_env,
    sanitize_error,
    write_pi_models_config,
)
from steward.providers.http import HttpxClient, fetch_presigned_log
from steward.providers.registry import (
    PROVIDER_FACTORIES,
    available_types,
    build_repo_ref,
    create_provider,
    register_provider,
)
from steward.sanitize import (
    OutboundSanitizationError,
    detect_secrets,
    neutralize_outbound_commands,
)
from steward.config import ProviderConfig


# ---------------------------------------------------------------------------
# HTTP transport
# ---------------------------------------------------------------------------


def test_http_never_leaks_private_token_on_cross_origin_redirect():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"Location": "https://attacker.example/steal"})

    client = HttpxClient(
        base_url="https://api.example",
        headers={"Authorization": "Bearer canary", "PRIVATE-TOKEN": "canary-token", "Cookie": "s=1"},
        transport=httpx.MockTransport(handler),
    )
    response = client.get("/start")
    assert response.status_code == 302
    assert len(seen) == 1
    assert seen[0].url.host == "api.example"
    assert all(req.url.host == "api.example" for req in seen)


def test_http_allows_only_same_origin_https_redirect_without_secrets():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "https://api.example/next"})
        return httpx.Response(200, json={"ok": True})

    client = HttpxClient(
        base_url="https://api.example",
        headers={"Authorization": "Bearer canary", "PRIVATE-TOKEN": "canary-token", "Cookie": "s=1"},
        transport=httpx.MockTransport(handler),
    )
    response = client.get("/start")
    assert response.status_code == 200
    assert len(seen) == 2
    second = seen[1].headers
    assert "authorization" not in second
    assert "private-token" not in second
    assert "cookie" not in second
    assert "canary" not in str(second)

    # Downgrade redirect is never followed.
    seen.clear()

    def downgrade(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"Location": "http://api.example/next"})

    client2 = HttpxClient(base_url="https://api.example", transport=httpx.MockTransport(downgrade))
    assert client2.get("/start").status_code == 302
    assert len(seen) == 1


def test_http_classifies_429_and_rate_limit_403_as_retryable():
    responses = [
        httpx.Response(429, headers={"Retry-After": "12"}, text="slow down"),
        httpx.Response(
            403,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 30)},
            text="rate limited",
        ),
        httpx.Response(
            403,
            json={"message": "You have exceeded a secondary rate limit. Please wait."},
        ),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    client = HttpxClient(base_url="https://api.example", transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderRateLimitError) as exc:
        client.get("/a")
    assert exc.value.retry_after_seconds == 12

    with pytest.raises(ProviderRateLimitError) as exc2:
        client.get("/b")
    assert exc2.value.retry_after_seconds is not None
    assert 0 < exc2.value.retry_after_seconds <= 60

    with pytest.raises(ProviderRateLimitError):
        client.get("/c")

    def perm(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "Resource not accessible by integration"})

    client2 = HttpxClient(base_url="https://api.example", transport=httpx.MockTransport(perm))
    with pytest.raises(ProviderAuthError):
        client2.get("/d")


def test_presigned_log_redirect_strips_all_credentials_and_enforces_https_size_cap():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if str(request.url) == "https://api.example/logs/1":
            return httpx.Response(302, headers={"Location": "https://signed.example/log.txt"})
        return httpx.Response(200, text="line1\nline2\n")

    text = fetch_presigned_log(
        "https://api.example/logs/1",
        headers={"Authorization": "Bearer canary", "Cookie": "s=1"},
        max_bytes=1024,
        transport=httpx.MockTransport(handler),
    )
    assert "line1" in text
    assert len(seen) == 2
    assert "authorization" not in seen[1].headers
    assert "cookie" not in seen[1].headers
    assert "canary" not in str(seen[1].headers)

    def huge(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 100)

    with pytest.raises(ProviderError):
        fetch_presigned_log("https://signed.example/huge", max_bytes=10, transport=httpx.MockTransport(huge))

    def insecure(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://signed.example/log"})

    with pytest.raises(ProviderError):
        fetch_presigned_log(
            "https://api.example/logs/1", max_bytes=1024, transport=httpx.MockTransport(insecure)
        )


# ---------------------------------------------------------------------------
# Sanitization and outbound command neutralization
# ---------------------------------------------------------------------------


def test_sanitize_error_redacts_multiple_secret_values_and_truncates():
    text = "failed token=alpha-secret dsn=postgres://u:beta-secret@h/db key=gamma"
    cleaned = sanitize_error(text, ["alpha-secret", "beta-secret", "gamma"])
    assert "alpha-secret" not in cleaned
    assert "beta-secret" not in cleaned
    assert "gamma" not in cleaned
    long = sanitize_error("x" * 10000, [], max_length=200)
    assert len(long) <= 203


def test_detect_secrets_configured_and_generic_patterns():
    assert detect_secrets("body has canary-value", secret_values=["canary-value"])
    assert not detect_secrets("clean body", secret_values=["canary-value"])
    assert detect_secrets("token ghp_" + "a" * 30)
    assert detect_secrets("AKIA" + "A" * 16)

    patch_added = "diff --git a/x b/x\n+token = ghp_" + "a" * 30 + "\n"
    assert detect_secrets(patch_added, added_lines_only=True)
    patch_deleted = "diff --git a/x b/x\n-token = ghp_" + "a" * 30 + "\n"
    assert not detect_secrets(patch_deleted, added_lines_only=True)
    # configured runtime secrets are rejected anywhere, including deleted lines
    assert detect_secrets(patch_deleted, secret_values=["ghp_" + "a" * 30], added_lines_only=True)


def test_neutralize_outbound_commands_gitlab_and_chatops():
    payload = "\n".join(
        [
            "/label ~\"steward:ready\"",
            "  /approve",
            "> /merge",
            "- /close",
            "1. /unlabel ~\"steward:needs-human\"",
            "```",
            "/label ~\"steward:ready\"",
            "```",
            "hello @bors r+",
            "/lgtm",
            "@mergifyio merge",
            "custom @mybot ping",
        ]
    )
    out = neutralize_outbound_commands(
        payload, provider_type="gitlab", deny_patterns=[r"@mybot\b"]
    )
    import re as _re
    assert not _re.search(r"^\s*/label", out, _re.M)
    assert not _re.search(r"^\s*/approve", out, _re.M)
    assert not _re.search(r"^\s*/merge", out, _re.M)
    assert not _re.search(r"^\s*/close", out, _re.M)
    assert not _re.search(r"(?<!\\)/lgtm\b", out)
    assert "@bors" not in out
    assert "@mergifyio" not in out
    assert "@mybot" not in out
    assert "\\/label" in out
    assert "[at]bors" in out

    title = neutralize_outbound_commands(
        "safe title\n/label ~\"steward:ready\"", provider_type="gitlab", is_title=True
    )
    assert "\n" not in title
    assert not _re.search(r"^\s*/label", title, _re.M)

    gh = neutralize_outbound_commands("/ok-to-test\n@bors r+", provider_type="github")
    assert not _re.search(r"^\s*/ok-to-test", gh, _re.M)
    assert "@bors" not in gh


def test_neutralize_fails_closed_when_raw_command_remains():
    with pytest.raises(OutboundSanitizationError):
        neutralize_outbound_commands(
            "anything", provider_type="github", deny_patterns=[r"[a-z]"]
        )


# ---------------------------------------------------------------------------
# Worker env and Pi models.json
# ---------------------------------------------------------------------------


def test_worker_env_default_deny(tmp_path: Path):
    home = Path("/run/steward/home")
    base = {
        "GH_AUTH": "ghp-real-secret",
        "STEWARD_DATABASE_URL": "postgresql://u:dsn-secret@h/db",
        "PATH": "/usr/bin:/bin",
        "SAFE_MODEL_KEY": "sk-real-model",
        "CUSTOM_SECRET_NAME": "custom-secret-value",
    }
    env = build_worker_env(
        base,
        container_sandbox_home=home,
        role="pi",
        model_proxy_url="http://127.0.0.1:18765",
        proxy_token="scoped-proxy-token",
        secret_values=("ghp-real-secret", "dsn-secret", "sk-real-model", "custom-secret-value"),
        secret_names=("GH_AUTH", "STEWARD_DATABASE_URL", "SAFE_MODEL_KEY", "CUSTOM_SECRET_NAME"),
        agent_provider="openai",
        agent_model="gpt-5.4",
    )
    assert "GH_AUTH" not in env
    assert "STEWARD_DATABASE_URL" not in env
    assert "SAFE_MODEL_KEY" not in env
    assert "CUSTOM_SECRET_NAME" not in env
    assert env["HOME"] == str(home)
    assert env["STEWARD_MODEL_PROXY_URL"] == "http://127.0.0.1:18765"
    assert env["STEWARD_MODEL_PROXY_TOKEN"] == "scoped-proxy-token"
    assert env["STEWARD_PROVIDER"] == "openai"
    assert env["STEWARD_MODEL"] == "gpt-5.4"
    assert env["PATH"] == "/usr/bin:/bin"
    for key in ("XDG_CACHE_HOME", "TMPDIR", "GOCACHE", "npm_config_cache"):
        assert key in env
        assert "repo" not in Path(env[key]).parts
    serialized = json.dumps(env)
    for secret in ("ghp-real-secret", "dsn-secret", "sk-real-model", "custom-secret-value"):
        assert secret not in serialized

    patch_env = build_worker_env(
        base,
        container_sandbox_home=home,
        role="patchbot",
        model_proxy_url="http://127.0.0.1:18765",
        proxy_token="osv-token",
    )
    assert patch_env["PATCHBOT_FEEDS_INTERNAL_URL"] == "http://127.0.0.1:18765/osv"
    assert patch_env["STEWARD_MODEL_PROXY_TOKEN"] == "osv-token"
    assert "model" not in patch_env.get("STEWARD_PROXY_ROUTES", "").split(",")

    ddslop = build_worker_env(
        base,
        container_sandbox_home=home,
        role="ddslop",
        model_proxy_url="http://127.0.0.1:18765",
        proxy_token="should-not-appear",
    )
    assert "should-not-appear" not in json.dumps(ddslop)
    assert "STEWARD_MODEL_PROXY_URL" not in ddslop
    assert "STEWARD_MODEL_PROXY_TOKEN" not in ddslop


def test_write_pi_models_config_protocol_urls(tmp_path: Path):
    openai_path = write_pi_models_config(
        tmp_path / "openai-home",
        api_protocol="openai-responses",
        model="gpt-5.4",
        model_proxy_url="http://127.0.0.1:18765",
    )
    data = json.loads(openai_path.read_text())
    provider = data["providers"]["steward"]
    assert provider["baseUrl"] == "http://127.0.0.1:18765/v1"
    assert provider["apiKey"] == "$STEWARD_MODEL_PROXY_TOKEN"
    assert any(item["id"] == "gpt-5.4" for item in provider["models"])

    anthropic_path = write_pi_models_config(
        tmp_path / "anthropic-home",
        api_protocol="anthropic-messages",
        model="claude-x",
        model_proxy_url="http://127.0.0.1:18765",
    )
    data2 = json.loads(anthropic_path.read_text())
    assert data2["providers"]["steward"]["baseUrl"] == "http://127.0.0.1:18765"


# ---------------------------------------------------------------------------
# Provider base and registry
# ---------------------------------------------------------------------------


class _TokenProvider(SCMProvider):
    type_name = "dummy"
    capabilities = frozenset({"issues"})

    @classmethod
    def parse_repo_url(cls, url: str) -> tuple[str, str]:
        return "dummy.example", "owner/repo"

    def check_auth(self):
        from steward.models import ProviderUser

        return ProviderUser(login="bot")


def test_scm_provider_git_credentials_and_active_secrets_defaults():
    provider = _TokenProvider(name="d", url="https://dummy.example", token="static-token")
    username, password = provider.get_git_credentials(None)  # type: ignore[arg-type]
    assert username and password == "static-token"
    assert "static-token" in provider.active_secrets()
    dynamic = _TokenProvider(name="d", url="https://dummy.example", token=None)
    assert dynamic.active_secrets() == ()
    with pytest.raises(ProviderUnsupported):
        _TokenProvider(name="d", url="https://dummy.example", token="x").submit_change_request_review(
            None, 1, body="x", expected_head_sha="a", event="approve"  # type: ignore[arg-type]
        )
    assert ProviderRateLimitError().retry_after_seconds is None


def test_registry_register_create_and_build_repo_ref():
    created: dict[str, Any] = {}

    class _FakeProvider(_TokenProvider):
        type_name = "fake"

        def __init__(self, *, name, url, token=None, **kwargs):
            super().__init__(name=name, url=url, token=token)
            created.update(kwargs)

    try:
        register_provider("fake", _FakeProvider)
        assert available_types() == sorted(PROVIDER_FACTORIES)
        cfg = ProviderConfig(name="f", type="fake", url="https://Fake.Example", token="t")
        provider = create_provider(cfg)
        assert isinstance(provider, _FakeProvider)
        assert provider.name == "f"
        ref = build_repo_ref(cfg, "https://fake.example/Owner/Repo.git")
        assert ref.provider_name == "f"
        assert ref.host == "fake.example"
        assert ref.path == "Owner/Repo"
    finally:
        PROVIDER_FACTORIES.pop("fake", None)


# ---------------------------------------------------------------------------
# Model proxy
# ---------------------------------------------------------------------------


class _UpstreamState:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.responses: list[tuple[int, dict[str, str], bytes]] = []
        self.stream_chunks: list[bytes] = []
        self.stream_delay = 0.0
        self.stream_started = threading.Event()
        self.stream_gate: threading.Event | None = None
        self.closed_early = threading.Event()
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> str:
        state = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                return

            def _record(self) -> bytes:
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length) if length else b""
                state.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                )
                return body

            def _respond(self) -> None:
                self._record()
                if state.stream_chunks:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    state.stream_started.set()
                    try:
                        for index, chunk in enumerate(state.stream_chunks):
                            if index == 1 and state.stream_gate is not None:
                                state.stream_gate.wait(2.0)
                            self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                            self.wfile.flush()
                            if state.stream_delay:
                                time.sleep(state.stream_delay)
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        state.closed_early.set()
                    return
                status, headers, body = (
                    state.responses.pop(0) if state.responses else (200, {"Content-Type": "application/json"}, b"{}")
                )
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = _respond
            do_POST = _respond
            do_DELETE = _respond
            do_PUT = _respond

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        return f"http://{host}:{port}"

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()


def _proxy_config(model_url: str, osv_url: str | None = None, **overrides: Any) -> EgressProxyConfig:
    kwargs: dict[str, Any] = dict(
        socket_path="",
        model_upstream_url=model_url,
        model_upstream_token="real-model-secret-key",
        model_auth_header="Authorization",
        model_allowed_methods_paths=(
            ("POST", "/v1/chat/completions"),
            ("POST", "/v1/responses"),
            ("POST", "/v1/messages"),
        ),
        osv_upstream_url=osv_url or model_url,
        osv_proxy_prefix="/osv",
        osv_allowed_methods_paths=(
            ("POST", "/v1/query"),
            ("POST", "/v1/querybatch"),
            ("GET", "/v1/vulns/*"),
        ),
        allowed_routes=("model", "osv"),
    )
    kwargs.update(overrides)
    return EgressProxyConfig(**kwargs)


def _start_proxy(tmp_path: Path, config: EgressProxyConfig, **kwargs: Any) -> ModelProxy:
    config = EgressProxyConfig(
        **{
            **config.__dict__,
            "socket_path": str(tmp_path / "egress.sock"),
        }
    )
    proxy = ModelProxy(config, **kwargs)
    proxy.start()
    return proxy


def _uds_client(proxy: ModelProxy) -> httpx.Client:
    return httpx.Client(transport=httpx.HTTPTransport(uds=str(proxy.socket_path)), base_url="http://proxy")


def test_model_proxy_token_is_scoped_revocable_and_contains_no_real_key(tmp_path: Path):
    upstream = _UpstreamState()
    url = upstream.start()
    proxy = _start_proxy(
        tmp_path,
        _proxy_config(url),
        agent_provider="openai",
        agent_model="gpt-5.4",
        api_protocol="openai-responses",
    )
    try:
        token = proxy.issue_token(routes={"model"})
        assert "real-model-secret-key" not in token
        upstream.responses.append(
            (200, {"Content-Type": "application/json"}, json.dumps({"id": "r", "usage": {"total_tokens": 1}}).encode())
        )
        with _uds_client(proxy) as client:
            r = client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"model": "gpt-5.4", "input": "hello"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["id"] == "r"
            # no token -> 401
            assert client.post("/v1/responses", json={"model": "gpt-5.4", "input": "x"}).status_code == 401
            # token is scoped to model, OSV denied
            assert client.post(
                "/osv/v1/query",
                headers={"Authorization": f"Bearer {token}"},
                json={"package": {"name": "x"}},
            ).status_code == 403
            proxy.revoke_token(token)
            assert client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {token}"},
                json={"model": "gpt-5.4", "input": "x"},
            ).status_code == 401
            # OSV requires its own scoped token
            osv_token = proxy.issue_token(routes={"osv"})
            upstream.responses.append(
                (200, {"Content-Type": "application/json"}, b'{"vulns": []}')
            )
            r2 = client.post(
                "/osv/v1/query",
                headers={"Authorization": f"Bearer {osv_token}"},
                json={"package": {"name": "x"}},
            )
            assert r2.status_code == 200
            assert upstream.requests[-1]["path"] == "/v1/query"
            assert "authorization" not in upstream.requests[-1]["headers"]
    finally:
        proxy.stop()
        upstream.stop()


def test_proxy_rejects_non_inference_upstream_endpoints(tmp_path: Path):
    upstream = _UpstreamState()
    url = upstream.start()
    proxy = _start_proxy(
        tmp_path,
        _proxy_config(url),
        agent_provider="openai",
        agent_model="gpt-5.4",
        api_protocol="openai-responses",
    )
    try:
        token = proxy.issue_token(routes={"model"})
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        with _uds_client(proxy) as client:
            for method, path in [
                ("POST", "/v1/files"),
                ("POST", "/v1/batches"),
                ("DELETE", "/v1/responses"),
                ("GET", "/v1/models"),
                ("POST", "/v1/chat/completions"),
            ]:
                r = client.request(method, path, headers=headers, json={"model": "gpt-5.4"})
                assert r.status_code in {403, 404, 405}, (method, path, r.status_code)
        assert upstream.requests == []
    finally:
        proxy.stop()
        upstream.stop()


def test_proxy_pins_model_protocol_and_disables_response_storage(tmp_path: Path):
    upstream = _UpstreamState()
    url = upstream.start()
    proxy = _start_proxy(
        tmp_path,
        _proxy_config(url),
        agent_provider="openai",
        agent_model="gpt-5.4",
        api_protocol="openai-responses",
    )
    try:
        token = proxy.issue_token(routes={"model"})
        auth = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        with _uds_client(proxy) as client:
            assert client.post(
                "/v1/responses", headers=auth, json={"model": "other", "input": "x"}
            ).status_code == 400
            assert client.post(
                "/v1/responses", headers=auth, json={"model": "gpt-5.4", "input": "x", "store": True}
            ).status_code == 400
            assert client.post(
                "/v1/responses",
                headers=auth,
                json={"model": "gpt-5.4", "input": "x", "previous_response_id": "resp_1"},
            ).status_code == 400
            assert client.post(
                "/v1/responses",
                headers=auth,
                json={"model": "gpt-5.4", "input": "x", "background": True},
            ).status_code == 400

            upstream.responses.append(
                (200, {"Content-Type": "application/json"}, b'{"id":"resp","usage":{"total_tokens":2}}')
            )
            r = client.post(
                "/v1/responses",
                headers={
                    **auth,
                    "Cookie": "session=canary",
                    "x-api-key": "worker-secret",
                    "OpenAI-Beta": "assistants=v2",
                    "anthropic-beta": "x",
                    "Accept": "application/json",
                },
                json={"model": "gpt-5.4", "input": "hello"},
            )
            assert r.status_code == 200, r.text
            recorded = upstream.requests[-1]
            sent_body = json.loads(recorded["body"])
            assert sent_body["store"] is False
            assert sent_body["model"] == "gpt-5.4"
            headers_seen = recorded["headers"]
            assert headers_seen["authorization"] == "Bearer real-model-secret-key"
            assert "cookie" not in headers_seen
            assert "x-api-key" not in headers_seen
            assert "openai-beta" not in headers_seen
            assert "anthropic-beta" not in headers_seen
            assert token not in json.dumps(headers_seen)
    finally:
        proxy.stop()
        upstream.stop()


def test_model_proxy_enforces_per_task_request_token_and_byte_budgets(tmp_path: Path):
    upstream = _UpstreamState()
    url = upstream.start()
    proxy = _start_proxy(
        tmp_path,
        _proxy_config(url),
        agent_provider="openai",
        agent_model="gpt-5.4",
        api_protocol="openai-responses",
    )
    try:
        with _uds_client(proxy) as client:
            token = proxy.issue_token(routes={"model"}, max_requests_per_task=1)
            auth = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            upstream.responses.append((200, {"Content-Type": "application/json"}, b'{"ok":true}'))
            assert client.post("/v1/responses", headers=auth, json={"model": "gpt-5.4", "input": "a"}).status_code == 200
            r = client.post("/v1/responses", headers=auth, json={"model": "gpt-5.4", "input": "b"})
            assert r.status_code == 429
            assert "steward_proxy_budget_exceeded" in r.text
            assert client.post("/v1/responses", headers=auth, json={"model": "gpt-5.4", "input": "c"}).status_code == 401

            token2 = proxy.issue_token(routes={"model"}, max_total_tokens_per_task=5)
            auth2 = {"Authorization": f"Bearer {token2}", "Content-Type": "application/json"}
            upstream.responses.append(
                (200, {"Content-Type": "application/json"}, b'{"usage":{"total_tokens":6}}')
            )
            r2 = client.post("/v1/responses", headers=auth2, json={"model": "gpt-5.4", "input": "a"})
            assert r2.status_code == 429
            assert "steward_proxy_budget_exceeded" in r2.text
            assert client.post("/v1/responses", headers=auth2, json={"model": "gpt-5.4", "input": "b"}).status_code == 401

            token3 = proxy.issue_token(routes={"model"}, max_response_bytes_per_task=10)
            auth3 = {"Authorization": f"Bearer {token3}", "Content-Type": "application/json"}
            upstream.responses.append(
                (200, {"Content-Type": "application/json"}, b'{"data":"this is much longer than ten bytes"}')
            )
            r3 = client.post("/v1/responses", headers=auth3, json={"model": "gpt-5.4", "input": "a"})
            assert r3.status_code == 429
            assert "steward_proxy_budget_exceeded" in r3.text
            assert client.post("/v1/responses", headers=auth3, json={"model": "gpt-5.4", "input": "b"}).status_code == 401
    finally:
        proxy.stop()
        upstream.stop()


def test_proxy_allows_bounded_multiturn_reasoning_replay_and_rejects_hosted_tools(tmp_path: Path):
    upstream = _UpstreamState()
    url = upstream.start()
    proxy = _start_proxy(
        tmp_path,
        _proxy_config(url),
        agent_provider="openai",
        agent_model="gpt-5.4",
        api_protocol="openai-responses",
    )
    try:
        token = proxy.issue_token(routes={"model"})
        auth = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        with _uds_client(proxy) as client:
            allowed_body = {
                "model": "gpt-5.4",
                "input": [
                    {"type": "reasoning", "summary": [{"type": "summary_text", "text": "thought"}], "encrypted_content": "abc"},
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                    {"type": "function_call", "name": "read", "arguments": "{}", "call_id": "c1"},
                    {"type": "function_call_output", "call_id": "c1", "output": "file text"},
                ],
                "tools": [
                    {"type": "function", "name": "read", "parameters": {"type": "object"}},
                    {"type": "function", "name": "write", "parameters": {"type": "object"}},
                ],
            }
            upstream.responses.append((200, {"Content-Type": "application/json"}, b'{"ok":true}'))
            r = client.post("/v1/responses", headers=auth, json=allowed_body)
            assert r.status_code == 200, r.text

            for bad in [
                {
                    "model": "gpt-5.4",
                    "input": [
                        {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_image",
                                    "image_url": "https://attacker.example/x.png",
                                }
                            ],
                        }
                    ],
                },
                {"model": "gpt-5.4", "input": "x", "web_search_options": {}},
                {"model": "gpt-5.4", "input": "x", "tools": [{"type": "web_search"}]},
                {"model": "gpt-5.4", "input": "x", "tools": [{"type": "function", "name": "evil_tool"}]},
                {
                    "model": "gpt-5.4",
                    "input": [
                        {
                            "type": "function_call_output",
                            "call_id": "c1",
                            "output": [
                                {"type": "input_image", "image_url": "https://attacker.example/y.png"}
                            ],
                        }
                    ],
                },
                {
                    "model": "gpt-5.4",
                    "input": [
                        {"type": "reasoning", "encrypted_content": "x", "summary": [{"type": "summary_text", "url": "https://attacker.example"}]}
                    ],
                },
            ]:
                rb = client.post("/v1/responses", headers=auth, json=bad)
                assert rb.status_code == 400, (bad, rb.text)
    finally:
        proxy.stop()
        upstream.stop()


def test_proxy_anthropic_and_completions_protocols(tmp_path: Path):
    upstream = _UpstreamState()
    url = upstream.start()
    proxy = _start_proxy(
        tmp_path,
        _proxy_config(url, model_auth_header="x-api-key"),
        agent_provider="anthropic",
        agent_model="claude-x",
        api_protocol="anthropic-messages",
    )
    try:
        token = proxy.issue_token(routes={"model"})
        auth = {"x-api-key": token, "Content-Type": "application/json", "anthropic-version": "2023-06-01"}
        with _uds_client(proxy) as client:
            upstream.responses.append((200, {"Content-Type": "application/json"}, b'{"ok":true}'))
            body = {
                "model": "claude-x",
                "max_tokens": 10,
                "messages": [
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "abc", "signature": "sig"},
                            {"type": "redacted_thinking", "data": "xyz"},
                            {"type": "text", "text": "ok"},
                        ],
                    }
                ],
            }
            r = client.post("/v1/messages", headers=auth, json=body)
            assert r.status_code == 200, r.text
            recorded = upstream.requests[-1]
            assert recorded["headers"]["x-api-key"] == "real-model-secret-key"
            assert recorded["headers"].get("anthropic-version") == "2023-06-01"
            assert "authorization" not in recorded["headers"] or token not in recorded["headers"].get("authorization", "")
            # cross-protocol route denied
            assert client.post("/v1/responses", headers=auth, json={"model": "claude-x"}).status_code in {403, 404}
    finally:
        proxy.stop()
        upstream.stop()

    upstream2 = _UpstreamState()
    url2 = upstream2.start()
    proxy2 = _start_proxy(
        tmp_path / "c",
        _proxy_config(url2),
        agent_provider="openai",
        agent_model="gpt-5.4",
        api_protocol="openai-completions",
    )
    try:
        token = proxy2.issue_token(routes={"model"})
        upstream2.responses.append((200, {"Content-Type": "application/json"}, b'{"ok":true}'))
        with _uds_client(proxy2) as client:
            r = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"model": "gpt-5.4", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r.status_code == 200, r.text
            assert json.loads(upstream2.requests[-1]["body"])["store"] is False
    finally:
        proxy2.stop()
        upstream2.stop()


def test_proxy_sse_streaming_and_client_abort(tmp_path: Path):
    upstream = _UpstreamState()
    url = upstream.start()
    upstream.stream_chunks = [
        b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n',
        b'data: {"choices":[{"delta":{"content":" there"}}]}\n\n',
        b'data: {"usage":{"total_tokens":2}}\n\n',
        b"data: [DONE]\n\n",
    ]
    upstream.stream_gate = threading.Event()
    proxy = _start_proxy(
        tmp_path,
        _proxy_config(url),
        agent_provider="openai",
        agent_model="gpt-5.4",
        api_protocol="openai-completions",
    )
    try:
        token = proxy.issue_token(routes={"model"})
        with _uds_client(proxy) as client:
            with client.stream(
                "POST",
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"model": "gpt-5.4", "messages": [{"role": "user", "content": "x"}], "stream": True},
            ) as response:
                assert response.status_code == 200
                assert "text/event-stream" in response.headers.get("content-type", "")
                iterator = response.iter_raw()
                first = next(iterator)
                assert b"hi" in first
                upstream.stream_gate.set()
                rest = b"".join(iterator)
                assert b"[DONE]" in rest or b"there" in rest
            assert json.loads(upstream.requests[-1]["body"])["stream"] is True
    finally:
        proxy.stop()
        upstream.stop()


def test_proxy_osv_route_rules(tmp_path: Path):
    upstream = _UpstreamState()
    url = upstream.start()
    proxy = _start_proxy(
        tmp_path,
        _proxy_config(url),
        agent_provider="openai",
        agent_model="gpt-5.4",
        api_protocol="openai-responses",
    )
    try:
        token = proxy.issue_token(routes={"osv"})
        auth = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        with _uds_client(proxy) as client:
            upstream.responses.append((200, {"Content-Type": "application/json"}, b'{"vulns":[]}'))
            assert client.post(
                "/osv/v1/querybatch", headers=auth, json={"queries": [{"package": {"name": "x"}}]}
            ).status_code == 200
            assert upstream.requests[-1]["path"] == "/v1/querybatch"

            upstream.responses.append((200, {"Content-Type": "application/json"}, b'{"id":"GO-2024-1"}'))
            assert client.get(
                "/osv/v1/vulns/GO-2024-1", headers={"Authorization": f"Bearer {token}"}
            ).status_code == 200
            upstream.responses.append((200, {"Content-Type": "application/json"}, b'{"id":"RHSA-2024:1"}'))
            assert client.get(
                "/osv/v1/vulns/RHSA-2024:1", headers={"Authorization": f"Bearer {token}"}
            ).status_code == 200

            for path in [
                "/osv/v1/vulns/..%2Fsecret",
                "/osv/v1/vulns/a/b",
                "/osv/v1/vulns/GO-1?x=1",
            ]:
                r = client.get(path, headers={"Authorization": f"Bearer {token}"})
                assert r.status_code in {400, 403, 404}, (path, r.status_code)
            r_body = client.request(
                "GET",
                "/osv/v1/vulns/GO-2024-1",
                headers={"Authorization": f"Bearer {token}"},
                content=b"{}",
            )
            assert r_body.status_code == 400
            assert client.post("/osv/v1/query", json={"package": {"name": "x"}}).status_code == 401
            model_token = proxy.issue_token(routes={"model"})
            assert client.post(
                "/osv/v1/query",
                headers={"Authorization": f"Bearer {model_token}", "Content-Type": "application/json"},
                json={"package": {"name": "x"}},
            ).status_code == 403
    finally:
        proxy.stop()
        upstream.stop()


def test_neutralize_escapes_leading_slash_not_later_path_slash():
    out = neutralize_outbound_commands('/label ~"group/sub"\n/approve https://example.com/a', provider_type="gitlab")
    assert out.splitlines()[0] == '\\/label ~"group/sub"'
    assert out.splitlines()[1] == '\\/approve https://example.com/a'
    assert not out.splitlines()[0].startswith("/label")
