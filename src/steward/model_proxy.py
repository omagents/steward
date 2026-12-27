from __future__ import annotations

import io
import json
import re
import secrets
import socket
import socketserver
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import TracebackType
from typing import Any, Iterable
from urllib.parse import urlsplit

import httpx

from steward.config import EgressProxyConfig

MAX_REQUEST_BODY_BYTES = 4 * 1024 * 1024
PROTOCOL_PATHS = {
    "openai-completions": "/v1/chat/completions",
    "openai-responses": "/v1/responses",
    "anthropic-messages": "/v1/messages",
}
LOCAL_TOOL_NAMES = {"read", "write", "edit", "bash", "grep", "find", "ls"}
SERVER_TOOL_TYPES = {
    "web_search",
    "web_search_preview",
    "file_search",
    "code_interpreter",
    "computer",
    "computer_use_preview",
    "image_generation",
    "mcp",
    "mcp_server",
}
FORBIDDEN_BLOCK_TYPES = {
    "image",
    "image_url",
    "input_image",
    "input_file",
    "file",
    "audio",
    "input_audio",
    "document",
    "video",
} | SERVER_TOOL_TYPES
FORBIDDEN_TOP_LEVEL_KEYS = {
    "web_search_options",
    "plugins",
    "mcp_servers",
    "container",
    "file_search",
    "code_interpreter",
    "computer",
    "image_generation",
    "web_search",
    "attachments",
    "files",
}
_OSV_VULN_ID = re.compile(r"^[A-Za-z0-9._:-]+$")


class _BodyValidationError(ValueError):
    pass


@dataclass
class _TokenState:
    token: str
    routes: frozenset[str]
    expires_at: float
    max_requests: int
    max_tokens: int
    max_bytes: int
    used_requests: int = 0
    used_tokens: int = 0
    used_bytes: int = 0
    revoked: bool = False


class _SanitizedHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "steward-proxy"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def address_string(self) -> str:
        return "unix"

    def do_GET(self) -> None:
        self.server.proxy.handle(self)  # type: ignore[attr-defined]

    def do_POST(self) -> None:
        self.server.proxy.handle(self)  # type: ignore[attr-defined]

    def do_PUT(self) -> None:
        self.server.proxy.handle(self)  # type: ignore[attr-defined]

    def do_PATCH(self) -> None:
        self.server.proxy.handle(self)  # type: ignore[attr-defined]

    def do_DELETE(self) -> None:
        self.server.proxy.handle(self)  # type: ignore[attr-defined]

    def do_HEAD(self) -> None:
        self.server.proxy.handle(self)  # type: ignore[attr-defined]

    def do_OPTIONS(self) -> None:
        self.server.proxy.handle(self)  # type: ignore[attr-defined]


class _ProxyUnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: str, handler: type[BaseHTTPRequestHandler], proxy: "ModelProxy") -> None:
        self.proxy = proxy
        super().__init__(address, handler)


def _usage_tokens(payload: Any) -> int:
    if not isinstance(payload, dict):
        return 0
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return 0
    if isinstance(usage.get("total_tokens"), int):
        return max(0, usage["total_tokens"])
    total = 0
    for key in ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens"):
        value = usage.get(key)
        if isinstance(value, int):
            total += max(0, value)
    return total


def _validate_content_blocks(blocks: Any, *, api_protocol: str) -> None:
    if isinstance(blocks, str):
        return
    if blocks is None:
        return
    if not isinstance(blocks, list):
        raise _BodyValidationError("content must be a string or list of blocks")
    for block in blocks:
        if isinstance(block, str):
            continue
        if not isinstance(block, dict):
            raise _BodyValidationError("content block must be an object")
        btype = block.get("type")
        if btype in FORBIDDEN_BLOCK_TYPES:
            raise _BodyValidationError(f"forbidden content block: {btype}")
        if btype in {"text", "input_text", "output_text", "summary_text"}:
            if not isinstance(block.get("text"), str):
                raise _BodyValidationError("text block requires string text")
            extra = set(block) - {"type", "text"}
            if extra:
                raise _BodyValidationError(f"text block has unsupported fields: {sorted(extra)}")
            continue
        if btype == "reasoning":
            extra = set(block) - {"type", "id", "summary", "encrypted_content", "status"}
            if extra:
                raise _BodyValidationError("reasoning block has unsupported fields")
            if "encrypted_content" in block and not isinstance(block["encrypted_content"], str):
                raise _BodyValidationError("encrypted_content must be a string")
            summary = block.get("summary")
            if summary is not None:
                if not isinstance(summary, list):
                    raise _BodyValidationError("reasoning summary must be a list")
                for item in summary:
                    if isinstance(item, str):
                        continue
                    if not isinstance(item, dict):
                        raise _BodyValidationError("reasoning summary item invalid")
                    if item.get("type") != "summary_text" or not isinstance(item.get("text"), str):
                        raise _BodyValidationError("reasoning summary item must be summary_text")
                    if set(item) - {"type", "text"}:
                        raise _BodyValidationError("reasoning summary item has unsupported fields")
            continue
        if btype in {"thinking", "redacted_thinking"}:
            if api_protocol != "anthropic-messages":
                raise _BodyValidationError(f"{btype} block only allowed for anthropic-messages")
            extra = set(block) - {"type", "thinking", "signature", "data"}
            if extra:
                raise _BodyValidationError("thinking block has unsupported fields")
            for key in ("thinking", "signature", "data"):
                if key in block and not isinstance(block[key], str):
                    raise _BodyValidationError(f"{key} must be a string")
            continue
        if btype in {"function_call", "function_call_output", "tool_use", "tool_result", "tool_call"}:
            if btype == "function_call":
                name = block.get("name")
                if not isinstance(name, str) or name not in LOCAL_TOOL_NAMES:
                    raise _BodyValidationError("function_call must reference an allowed local tool")
                if not isinstance(block.get("arguments", ""), str):
                    raise _BodyValidationError("function_call arguments must be a string")
                extra = set(block) - {"type", "name", "arguments", "call_id", "id", "status"}
                if extra:
                    raise _BodyValidationError("function_call has unsupported fields")
            elif btype == "function_call_output":
                extra = set(block) - {"type", "call_id", "id", "output", "status"}
                if extra:
                    raise _BodyValidationError("function_call_output has unsupported fields")
                output = block.get("output")
                if isinstance(output, (str, list)):
                    _validate_content_blocks(output, api_protocol=api_protocol)
                elif output is not None:
                    raise _BodyValidationError("function_call_output output invalid")
            elif btype == "tool_use":
                if api_protocol != "anthropic-messages":
                    raise _BodyValidationError("tool_use only allowed for anthropic-messages")
                name = block.get("name")
                if not isinstance(name, str) or name not in LOCAL_TOOL_NAMES:
                    raise _BodyValidationError("tool_use must reference an allowed local tool")
                extra = set(block) - {"type", "id", "name", "input"}
                if extra:
                    raise _BodyValidationError("tool_use has unsupported fields")
            elif btype == "tool_result":
                if api_protocol != "anthropic-messages":
                    raise _BodyValidationError("tool_result only allowed for anthropic-messages")
                extra = set(block) - {"type", "tool_use_id", "content", "is_error"}
                if extra:
                    raise _BodyValidationError("tool_result has unsupported fields")
                if "content" in block:
                    _validate_content_blocks(block["content"], api_protocol=api_protocol)
            elif btype == "tool_call":
                extra = set(block) - {"type", "id", "name", "arguments", "function"}
                if extra:
                    raise _BodyValidationError("tool_call has unsupported fields")
                name = block.get("name")
                if name is not None and (not isinstance(name, str) or name not in LOCAL_TOOL_NAMES):
                    raise _BodyValidationError("tool_call must reference an allowed local tool")
            continue
        if btype == "message":
            _validate_content_blocks(block.get("content"), api_protocol=api_protocol)
            continue
        if btype is None:
            if "role" in block or "content" in block:
                _validate_content_blocks(block.get("content"), api_protocol=api_protocol)
                continue
        raise _BodyValidationError(f"unsupported content block type: {btype!r}")


def _validate_tools(tools: Any, *, api_protocol: str) -> None:
    if tools is None:
        return
    if not isinstance(tools, list):
        raise _BodyValidationError("tools must be a list")
    for tool in tools:
        if not isinstance(tool, dict):
            raise _BodyValidationError("tool must be an object")
        tool_type = tool.get("type")
        if tool_type in SERVER_TOOL_TYPES or tool_type in FORBIDDEN_BLOCK_TYPES:
            raise _BodyValidationError(f"server-side tool is forbidden: {tool_type}")
        if api_protocol == "anthropic-messages":
            if tool_type not in {None, "custom", "function"}:
                raise _BodyValidationError(f"unsupported anthropic tool type: {tool_type}")
            name = tool.get("name")
            if not isinstance(name, str) or name not in LOCAL_TOOL_NAMES:
                raise _BodyValidationError("tool must reference an allowed local function")
            continue
        if tool_type != "function":
            raise _BodyValidationError("only local function tools are allowed")
        name = tool.get("name")
        if name is None and isinstance(tool.get("function"), dict):
            name = tool["function"].get("name")
        if not isinstance(name, str) or name not in LOCAL_TOOL_NAMES:
            raise _BodyValidationError("tool must reference an allowed local function")


def _validate_messages(messages: Any, *, api_protocol: str) -> None:
    if messages is None:
        return
    if not isinstance(messages, list):
        raise _BodyValidationError("messages must be a list")
    for message in messages:
        if not isinstance(message, dict):
            raise _BodyValidationError("message must be an object")
        if "url" in message or "image_url" in message:
            raise _BodyValidationError("remote message reference is forbidden")
        role = message.get("role")
        if role not in {"system", "user", "assistant", "tool", "developer"}:
            raise _BodyValidationError(f"unsupported message role: {role!r}")
        _validate_content_blocks(message.get("content"), api_protocol=api_protocol)
        tool_calls = message.get("tool_calls")
        if tool_calls is not None:
            if not isinstance(tool_calls, list):
                raise _BodyValidationError("tool_calls must be a list")
            for call in tool_calls:
                if not isinstance(call, dict):
                    raise _BodyValidationError("tool call must be an object")
                if call.get("type") not in {None, "function"}:
                    raise _BodyValidationError("only local function tool calls are allowed")
                fn = call.get("function")
                name = fn.get("name") if isinstance(fn, dict) else call.get("name")
                if not isinstance(name, str) or name not in LOCAL_TOOL_NAMES:
                    raise _BodyValidationError("tool call must reference an allowed local function")


def _validate_input_items(items: Any, *, api_protocol: str) -> None:
    if isinstance(items, str):
        return
    if items is None:
        return
    if not isinstance(items, list):
        raise _BodyValidationError("input must be a string or list")
    for item in items:
        if isinstance(item, str):
            continue
        if not isinstance(item, dict):
            raise _BodyValidationError("input item must be an object")
        itype = item.get("type")
        if itype in FORBIDDEN_BLOCK_TYPES:
            raise _BodyValidationError(f"forbidden input item type: {itype}")
        if itype in {"message", None}:
            if "role" in item:
                if item.get("role") not in {"system", "user", "assistant", "developer"}:
                    raise _BodyValidationError("unsupported input message role")
            _validate_content_blocks(item.get("content"), api_protocol=api_protocol)
            continue
        if itype == "reasoning":
            _validate_content_blocks([item], api_protocol=api_protocol)
            continue
        if itype in {"function_call", "function_call_output"}:
            _validate_content_blocks([item], api_protocol=api_protocol)
            continue
        raise _BodyValidationError(f"unsupported input item type: {itype!r}")


def _validate_model_body(body: Any, *, api_protocol: str, agent_model: str) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise _BodyValidationError("request body must be a JSON object")
    if body.get("model") != agent_model:
        raise _BodyValidationError("body.model does not match configured agent.model")
    for key in FORBIDDEN_TOP_LEVEL_KEYS:
        if key in body:
            raise _BodyValidationError(f"top-level field {key!r} is forbidden")
    if api_protocol in {"openai-completions", "openai-responses"}:
        if body.get("store") is True:
            raise _BodyValidationError("store=true is forbidden")
        body["store"] = False
    if api_protocol == "openai-responses":
        if "previous_response_id" in body:
            raise _BodyValidationError("previous_response_id is forbidden")
        if "background" in body:
            raise _BodyValidationError("background is forbidden")
        if "input" not in body:
            raise _BodyValidationError("input is required")
        _validate_input_items(body.get("input"), api_protocol=api_protocol)
        _validate_tools(body.get("tools"), api_protocol=api_protocol)
    elif api_protocol == "openai-completions":
        if "messages" not in body:
            raise _BodyValidationError("messages are required")
        _validate_messages(body.get("messages"), api_protocol=api_protocol)
        _validate_tools(body.get("tools"), api_protocol=api_protocol)
    else:
        if "messages" not in body:
            raise _BodyValidationError("messages are required")
        system = body.get("system")
        if system is not None:
            _validate_content_blocks(system, api_protocol=api_protocol)
        _validate_messages(body.get("messages"), api_protocol=api_protocol)
        _validate_tools(body.get("tools"), api_protocol=api_protocol)
    return body


class ModelProxy:
    """Daemon-side Unix-socket egress proxy for model inference and OSV lookups."""

    def __init__(
        self,
        config: EgressProxyConfig,
        *,
        agent_provider: str = "openai",
        agent_model: str = "gpt-5.4",
        api_protocol: str = "openai-responses",
        token_ttl_seconds: int = 3600,
        upstream_timeout: float = 30.0,
        upstream_transport: httpx.BaseTransport | None = None,
    ) -> None:
        if api_protocol not in PROTOCOL_PATHS:
            raise ValueError(f"unsupported api_protocol: {api_protocol}")
        self.config = config
        self.agent_provider = agent_provider
        self.agent_model = agent_model
        self.api_protocol = api_protocol
        self.token_ttl_seconds = token_ttl_seconds
        self.socket_path = Path(config.socket_path)
        self._lock = threading.RLock()
        self._tokens: dict[str, _TokenState] = {}
        self._token_history: list[str] = []
        self._server: _ProxyUnixServer | None = None
        self._thread: threading.Thread | None = None
        self._upstream = httpx.Client(
            timeout=httpx.Timeout(upstream_timeout, connect=min(10.0, upstream_timeout)),
            follow_redirects=False,
            transport=upstream_transport,
            headers={},
        )

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._server is not None:
            return
        self.socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        if self.socket_path.exists() or self.socket_path.is_symlink():
            self.socket_path.unlink()
        server = _ProxyUnixServer(str(self.socket_path), _SanitizedHandler, self)
        try:
            server.server_address = str(self.socket_path)  # type: ignore[assignment]
        except Exception:
            pass
        try:
            import os

            os.chmod(self.socket_path, 0o660)
        except OSError:
            pass
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            for state in self._tokens.values():
                state.revoked = True
        server = self._server
        self._server = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        try:
            if self.socket_path.exists() or self.socket_path.is_symlink():
                self.socket_path.unlink()
        except OSError:
            pass
        try:
            self._upstream.close()
        except Exception:
            pass

    def __enter__(self) -> "ModelProxy":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # --------------------------------------------------------------------- tokens
    def issue_token(
        self,
        *,
        routes: Iterable[str],
        ttl_seconds: int | None = None,
        max_requests_per_task: int | None = None,
        max_total_tokens_per_task: int | None = None,
        max_response_bytes_per_task: int | None = None,
    ) -> str:
        route_set = frozenset(routes)
        if not route_set or not route_set <= {"model", "osv"}:
            raise ValueError("token routes must be a subset of model, osv")
        token = "stp_" + secrets.token_urlsafe(32)
        state = _TokenState(
            token=token,
            routes=route_set,
            expires_at=time.time() + float(ttl_seconds if ttl_seconds is not None else self.token_ttl_seconds),
            max_requests=max_requests_per_task if max_requests_per_task is not None else self.config.max_requests_per_task,
            max_tokens=(
                max_total_tokens_per_task
                if max_total_tokens_per_task is not None
                else self.config.max_total_tokens_per_task
            ),
            max_bytes=(
                max_response_bytes_per_task
                if max_response_bytes_per_task is not None
                else self.config.max_response_bytes_per_task
            ),
        )
        with self._lock:
            self._tokens[token] = state
            self._token_history.append(token)
        return token

    def revoke_token(self, token: str) -> None:
        with self._lock:
            state = self._tokens.get(token)
            if state is not None:
                state.revoked = True

    def active_secrets(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._token_history)

    def _lookup_token(self, handler: BaseHTTPRequestHandler) -> tuple[_TokenState | None, str | None]:
        auth = handler.headers.get("Authorization")
        token: str | None = None
        if auth:
            parts = auth.split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                token = parts[1].strip()
            else:
                token = auth.strip()
        if token is None:
            token = handler.headers.get("x-api-key")
        if not token:
            return None, "missing proxy token"
        with self._lock:
            state = self._tokens.get(token)
            if state is None:
                return None, "unknown proxy token"
            if state.revoked:
                return None, "revoked proxy token"
            if time.time() >= state.expires_at:
                state.revoked = True
                return None, "expired proxy token"
            return state, None

    # ------------------------------------------------------------------- responses
    @staticmethod
    def _send_json(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        if handler.close_connection:
            handler.send_header("Connection", "close")
        handler.end_headers()
        try:
            handler.wfile.write(body)
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            handler.close_connection = True

    def _send_error(
        self,
        handler: BaseHTTPRequestHandler,
        status: int,
        code: str,
        *,
        revoke: _TokenState | None = None,
    ) -> None:
        if revoke is not None:
            with self._lock:
                revoke.revoked = True
        handler.close_connection = True
        self._send_json(handler, status, {"error": {"type": code, "message": code}})

    @staticmethod
    def _read_body(handler: BaseHTTPRequestHandler) -> bytes | None:
        if handler.headers.get("Transfer-Encoding"):
            return None
        raw_length = handler.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            length = int(raw_length)
        except ValueError:
            return None
        if length < 0 or length > MAX_REQUEST_BODY_BYTES:
            return None
        return handler.rfile.read(length) if length else b""

    def _check_request_budget(self, handler: BaseHTTPRequestHandler, state: _TokenState) -> bool:
        with self._lock:
            state.used_requests += 1
            if state.used_requests > state.max_requests:
                state.revoked = True
                self._send_error(handler, 429, "steward_proxy_budget_exceeded", revoke=state)
                return False
        return True

    @staticmethod
    def _extract_usage_delta(state: _TokenState, new_total: int, lock: threading.RLock) -> int:
        # Track per-request maximum usage via caller; state.used_tokens is updated by caller.
        return new_total

    # -------------------------------------------------------------------- dispatch
    def handle(self, handler: BaseHTTPRequestHandler) -> None:
        method = handler.command.upper()
        split = urlsplit(handler.path)
        if split.scheme or split.netloc:
            self._send_error(handler, 400, "steward_proxy_invalid_path")
            return
        path = split.path
        query = split.query
        state, error = self._lookup_token(handler)
        if state is None:
            self._send_error(handler, 401, "steward_proxy_unauthorized")
            return

        osv_prefix = self.config.osv_proxy_prefix.rstrip("/") or "/osv"
        is_osv = path == osv_prefix or path.startswith(osv_prefix + "/")
        route = "osv" if is_osv else "model"
        if route not in state.routes:
            self._send_error(handler, 403, "steward_proxy_route_denied")
            return
        if route not in self.config.allowed_routes:
            self._send_error(handler, 403, "steward_proxy_route_denied")
            return
        if not self._check_request_budget(handler, state):
            return
        if route == "model":
            self._handle_model(handler, state, method, path, query)
        else:
            self._handle_osv(handler, state, method, path, query, osv_prefix)

    # ----------------------------------------------------------------------- model
    def _handle_model(
        self,
        handler: BaseHTTPRequestHandler,
        state: _TokenState,
        method: str,
        path: str,
        query: str,
    ) -> None:
        expected = PROTOCOL_PATHS[self.api_protocol]
        allowed = {(m.upper(), p) for m, p in self.config.model_allowed_methods_paths}
        if (
            method != "POST"
            or query
            or path != expected
            or ("POST", expected) not in allowed
        ):
            self._send_error(handler, 403, "steward_proxy_route_denied")
            return
        raw_body = self._read_body(handler)
        if raw_body is None:
            self._send_error(handler, 400, "steward_proxy_invalid_body")
            return
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error(handler, 400, "steward_proxy_invalid_json")
            return
        try:
            validated = _validate_model_body(
                parsed, api_protocol=self.api_protocol, agent_model=self.agent_model
            )
        except _BodyValidationError as exc:
            self._send_error(handler, 400, f"steward_proxy_rejected: {exc}")
            return
        serialized = json.dumps(validated, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        upstream_headers: dict[str, str] = {"Content-Type": "application/json"}
        accept = handler.headers.get("Accept")
        if accept:
            upstream_headers["Accept"] = accept
        if self.api_protocol == "anthropic-messages":
            version = handler.headers.get("anthropic-version")
            if version:
                upstream_headers["anthropic-version"] = version
        if self.config.model_auth_header.lower() == "authorization":
            upstream_headers["Authorization"] = f"Bearer {self.config.model_upstream_token}"
        else:
            upstream_headers[self.config.model_auth_header] = self.config.model_upstream_token
        url = self.config.model_upstream_url.rstrip("/") + expected
        stream = validated.get("stream") is True
        self._forward(
            handler,
            state,
            method="POST",
            url=url,
            headers=upstream_headers,
            content=serialized,
            stream=stream,
            parse_usage=True,
        )

    # ------------------------------------------------------------------------- OSV
    def _canonicalize_osv_path(self, path: str, prefix: str, query: str) -> str | None:
        if query:
            return None
        if not path.startswith(prefix + "/"):
            return None
        remainder = path[len(prefix) :]
        if "%" in remainder or "\\" in remainder:
            return None
        segments = remainder.split("/")
        if segments and segments[0] == "":
            segments = segments[1:]
        if not segments:
            return None
        for segment in segments:
            if segment in {"", ".", ".."} or ".." in segment:
                return None
        return "/" + "/".join(segments)

    def _osv_route_allowed(self, method: str, canonical: str) -> tuple[bool, bool]:
        """Return (allowed, is_json_post)."""
        for configured_method, configured_path in self.config.osv_allowed_methods_paths:
            if configured_method.upper() != method:
                continue
            if configured_path.endswith("/*"):
                base = configured_path[:-1]
                if canonical.startswith(base):
                    identifier = canonical[len(base) :]
                    if (
                        identifier
                        and "/" not in identifier
                        and ".." not in identifier
                        and _OSV_VULN_ID.match(identifier)
                    ):
                        return True, False
            elif canonical == configured_path:
                return True, method == "POST"
        return False, False

    def _handle_osv(
        self,
        handler: BaseHTTPRequestHandler,
        state: _TokenState,
        method: str,
        path: str,
        query: str,
        prefix: str,
    ) -> None:
        canonical = self._canonicalize_osv_path(path, prefix, query)
        if canonical is None:
            self._send_error(handler, 400, "steward_proxy_invalid_path")
            return
        allowed, is_json_post = self._osv_route_allowed(method, canonical)
        if not allowed:
            self._send_error(handler, 403, "steward_proxy_route_denied")
            return
        raw_body = self._read_body(handler)
        if raw_body is None:
            self._send_error(handler, 400, "steward_proxy_invalid_body")
            return
        upstream_headers: dict[str, str] = {}
        accept = handler.headers.get("Accept")
        if accept:
            upstream_headers["Accept"] = accept
        content: bytes | None = None
        if is_json_post:
            if not raw_body:
                self._send_error(handler, 400, "steward_proxy_invalid_json")
                return
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_error(handler, 400, "steward_proxy_invalid_json")
                return
            if not isinstance(parsed, (dict, list)):
                self._send_error(handler, 400, "steward_proxy_invalid_json")
                return
            content = json.dumps(parsed, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            upstream_headers["Content-Type"] = "application/json"
        else:
            if raw_body:
                self._send_error(handler, 400, "steward_proxy_invalid_body")
                return
        url = self.config.osv_upstream_url.rstrip("/") + canonical
        self._forward(
            handler,
            state,
            method=method,
            url=url,
            headers=upstream_headers,
            content=content,
            stream=False,
            parse_usage=False,
        )

    # --------------------------------------------------------------------- forward
    def _forward(
        self,
        handler: BaseHTTPRequestHandler,
        state: _TokenState,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        content: bytes | None,
        stream: bool,
        parse_usage: bool,
    ) -> None:
        try:
            request = self._upstream.build_request(method, url, headers=headers, content=content)
            response = self._upstream.send(request, stream=True)
        except httpx.HTTPError as exc:
            self._send_error(handler, 502, "steward_proxy_upstream_error")
            return
        try:
            if stream and response.status_code < 400:
                self._relay_stream(handler, state, response, parse_usage=parse_usage)
                return
            if not self._relay_buffered(handler, state, response, parse_usage=parse_usage):
                return
        finally:
            try:
                response.close()
            except Exception:
                pass

    def _relay_buffered(
        self,
        handler: BaseHTTPRequestHandler,
        state: _TokenState,
        response: httpx.Response,
        *,
        parse_usage: bool,
    ) -> bool:
        with self._lock:
            remaining = state.max_bytes - state.used_bytes
        if remaining < 0:
            self._send_error(handler, 429, "steward_proxy_budget_exceeded", revoke=state)
            return False
        content_length = response.headers.get("Content-Length")
        if content_length is not None:
            try:
                if int(content_length) > remaining:
                    self._send_error(handler, 429, "steward_proxy_budget_exceeded", revoke=state)
                    return False
            except ValueError:
                pass
        chunks: list[bytes] = []
        total = 0
        try:
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > remaining:
                    self._send_error(handler, 429, "steward_proxy_budget_exceeded", revoke=state)
                    return False
                chunks.append(chunk)
        except httpx.HTTPError:
            self._send_error(handler, 502, "steward_proxy_upstream_error")
            return False
        body = b"".join(chunks)
        tokens = 0
        if parse_usage:
            try:
                tokens = _usage_tokens(json.loads(body.decode("utf-8")))
            except (UnicodeDecodeError, json.JSONDecodeError):
                tokens = 0
        with self._lock:
            state.used_bytes += total
            state.used_tokens += tokens
            if state.used_bytes > state.max_bytes or state.used_tokens > state.max_tokens:
                state.revoked = True
                self._send_error(handler, 429, "steward_proxy_budget_exceeded", revoke=state)
                return False
        status = response.status_code
        content_type = response.headers.get("content-type", "application/json")
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        try:
            handler.wfile.write(body)
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            handler.close_connection = True
        return True

    def _relay_stream(
        self,
        handler: BaseHTTPRequestHandler,
        state: _TokenState,
        response: httpx.Response,
        *,
        parse_usage: bool,
    ) -> None:
        with self._lock:
            remaining = state.max_bytes - state.used_bytes
        handler.send_response(response.status_code)
        handler.send_header("Content-Type", response.headers.get("content-type", "text/event-stream"))
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()

        line_buffer = b""
        request_tokens = 0
        aborted = False
        try:
            for chunk in response.iter_raw():
                with self._lock:
                    state.used_bytes += len(chunk)
                    remaining -= len(chunk)
                    over = state.used_bytes > state.max_bytes
                    if over:
                        state.revoked = True
                if over:
                    aborted = True
                    break
                try:
                    handler.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    handler.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    handler.close_connection = True
                    aborted = True
                    break
                if parse_usage:
                    line_buffer += chunk
                    while b"\n" in line_buffer:
                        line, line_buffer = line_buffer.split(b"\n", 1)
                        text = line.strip()
                        if not text.startswith(b"data:"):
                            continue
                        data = text[5:].strip()
                        if not data or data == b"[DONE]":
                            continue
                        try:
                            payload = json.loads(data.decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            continue
                        value = _usage_tokens(payload)
                        if value > request_tokens:
                            delta = value - request_tokens
                            request_tokens = value
                            with self._lock:
                                state.used_tokens += delta
                                if state.used_tokens > state.max_tokens:
                                    state.revoked = True
                                    aborted = True
                                    break
                    if aborted:
                        break
            if not aborted:
                handler.wfile.write(b"0\r\n\r\n")
                handler.wfile.flush()
            else:
                handler.close_connection = True
        except (BrokenPipeError, ConnectionResetError, OSError):
            handler.close_connection = True
        except httpx.HTTPError:
            handler.close_connection = True
