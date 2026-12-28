from __future__ import annotations

import email.utils
import json
import time
from datetime import datetime, timezone
from typing import Any, Mapping

import httpx

from urllib.parse import urljoin, urlparse

import httpx

from steward.providers.base import (
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderUnsupported,
)
from steward.sanitize import sanitize_error


class ResponseTooLarge(ProviderUnsupported):
    """A streamed response body exceeded the caller's byte cap."""

_SENSITIVE_HEADERS = {
    "authorization",
    "private-token",
    "job-token",
    "cookie",
    "set-cookie",
    "proxy-authorization",
    "x-api-key",
    "x-auth-token",
}


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if parsed.port is not None:
        port = parsed.port
    else:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def _strip_sensitive(headers: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in headers.items() if key.lower() not in _SENSITIVE_HEADERS}


def _parse_retry_after(response: httpx.Response) -> float | None:
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            return max(0.0, min(3600.0, float(retry_after)))
        except ValueError:
            try:
                dt = email.utils.parsedate_to_datetime(retry_after)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                delta = (dt - datetime.now(timezone.utc)).total_seconds()
                return max(0.0, min(3600.0, delta))
            except (TypeError, ValueError):
                pass
    for header_name in ("X-RateLimit-Reset", "RateLimit-Reset"):
        reset = response.headers.get(header_name)
        if reset:
            try:
                delta = float(reset) - time.time()
                if delta > 0:
                    return max(0.0, min(3600.0, delta))
            except ValueError:
                pass
    return None


def _is_rate_limit_response(response: httpx.Response) -> bool:
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    if "Retry-After" in response.headers:
        return True
    if response.headers.get("X-RateLimit-Remaining") == "0":
        return True
    if response.headers.get("RateLimit-Remaining") == "0":
        return True
    text = ""
    try:
        text = response.text
    except Exception:
        pass
    lowered = text.lower()
    return any(
        marker in lowered
        for marker in (
            "secondary rate limit",
            "abuse detection",
            "rate limit exceeded",
            "too many requests",
        )
    )


class HttpxClient:
    """Small httpx wrapper with credential-safe redirects and rate-limit classification."""

    def __init__(
        self,
        *,
        base_url: str = "",
        headers: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
        max_redirects: int = 3,
        secrets: Any = (),
    ) -> None:
        self.headers: dict[str, str] = dict(headers or {})
        self.max_redirects = max_redirects
        self.secrets = secrets
        self._client = httpx.Client(
            base_url=base_url,
            headers={},
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
        )

    def __enter__(self) -> "HttpxClient":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _all_secrets(self) -> list[str]:
        values = list(self.secrets() if callable(self.secrets) else self.secrets or ())
        return [str(value) for value in values if value]

    def _merged_headers(self, request_headers: Mapping[str, str] | None) -> dict[str, str]:
        merged = dict(self.headers)
        for key, value in (request_headers or {}).items():
            for existing in list(merged):
                if existing.lower() == key.lower():
                    del merged[existing]
            if value is None:
                continue
            merged[key] = value
        return merged

    def _classify(self, response: httpx.Response) -> None:
        status = response.status_code
        if status < 400:
            return
        body_text = ""
        try:
            body_text = response.text
        except Exception:
            body_text = ""
        message = sanitize_error(
            f"HTTP {status} from {response.request.method} {response.request.url}: {body_text[:500]}",
            self._all_secrets(),
        )
        if _is_rate_limit_response(response):
            raise ProviderRateLimitError(message, retry_after_seconds=_parse_retry_after(response))
        if status in {401, 403}:
            error = ProviderAuthError(message)
            error.status_code = status  # type: ignore[attr-defined]
            raise error
        error = ProviderError(message)
        error.status_code = status  # type: ignore[attr-defined]
        raise error

    def raise_for_status(self, response: httpx.Response) -> None:
        self._classify(response)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        raise_for_status: bool = True,
        follow_same_origin_redirects: bool = True,
        **kwargs: Any,
    ) -> httpx.Response:
        current_method = method
        current_url = url
        current_headers = self._merged_headers(headers)
        current_kwargs = dict(kwargs)
        hops = 0
        while True:
            response = self._client.request(
                current_method,
                current_url,
                headers=current_headers,
                follow_redirects=False,
                **current_kwargs,
            )
            if (
                follow_same_origin_redirects
                and response.status_code in {301, 302, 303, 307, 308}
                and response.headers.get("Location")
                and hops < self.max_redirects
            ):
                target = urljoin(str(response.url), response.headers["Location"])
                target_parsed = urlparse(target)
                same = _origin(str(response.url)) == _origin(target)
                if same and target_parsed.scheme.lower() == "https":
                    response.close()
                    hops += 1
                    current_url = target
                    current_headers = _strip_sensitive(current_headers)
                    if response.status_code in {301, 302, 303} and current_method.upper() not in {"GET", "HEAD"}:
                        current_method = "GET"
                        current_kwargs.pop("content", None)
                        current_kwargs.pop("data", None)
                        current_kwargs.pop("json", None)
                    continue
            if raise_for_status:
                self._classify(response)
            return response

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", url, **kwargs)

    def stream_capped(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        max_bytes: int,
        raise_for_status: bool = True,
        **kwargs: Any,
    ) -> httpx.Response:
        """Stream a body under a hard byte cap and return a buffered Response.

        The body is never materialised beyond ``max_bytes``: a declared
        Content-Length above the cap aborts before any body byte is read, and
        an accumulated body above the cap aborts mid-stream. Both raise
        ResponseTooLarge (a ProviderUnsupported) so adapters fail closed.
        Non-200 responses are returned with an empty body; only their status
        and headers are meaningful.
        """
        if max_bytes < 0:
            raise ValueError("max_bytes must be non-negative")
        with self._client.stream(method, url, headers=self._merged_headers(headers), **kwargs) as response:
            status = response.status_code
            if status != 200:
                buffered = httpx.Response(
                    status, headers=response.headers, content=b"", request=response.request
                )
                if raise_for_status:
                    self._classify(buffered)
                return buffered
            declared = response.headers.get("Content-Length")
            if declared is not None and declared.isdigit() and int(declared) > max_bytes:
                raise ResponseTooLarge(
                    f"response body exceeds max_bytes (declared {declared} > {max_bytes})"
                )
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise ResponseTooLarge(f"response body exceeds max_bytes (>{max_bytes})")
                chunks.append(chunk)
            return httpx.Response(
                200, headers=response.headers, content=b"".join(chunks), request=response.request
            )

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("PUT", url, **kwargs)

    def patch(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("PATCH", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("DELETE", url, **kwargs)


def fetch_presigned_log(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    max_bytes: int = 2_000_000,
    timeout: float = 30.0,
    max_redirects: int = 1,
    transport: httpx.BaseTransport | None = None,
) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ProviderError("pre-signed log URL must use HTTPS")
    current_url = url
    current_headers = dict(headers or {})
    with httpx.Client(
        follow_redirects=False,
        timeout=timeout,
        transport=transport,
    ) as client:
        for attempt in range(max_redirects + 1):
            with client.stream("GET", current_url, headers=current_headers) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    if attempt >= max_redirects:
                        raise ProviderError("too many redirects fetching pre-signed log")
                    location = response.headers.get("Location")
                    if not location:
                        raise ProviderError("redirect without Location fetching pre-signed log")
                    target = urljoin(current_url, location)
                    if urlparse(target).scheme != "https":
                        raise ProviderError("pre-signed log redirect must use HTTPS")
                    current_url = target
                    current_headers = {}
                    continue
                if response.status_code >= 400:
                    raise ProviderError(f"pre-signed log fetch failed with HTTP {response.status_code}")
                total = 0
                chunks: list[bytes] = []
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise ProviderError("pre-signed log exceeds size cap")
                    chunks.append(chunk)
                return b"".join(chunks).decode("utf-8", errors="replace")
    raise ProviderError("pre-signed log fetch failed")
