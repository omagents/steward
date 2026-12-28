from __future__ import annotations

import inspect
from typing import Any, Callable
from urllib.parse import urlparse

from steward.config import ProviderConfig
from steward.models import RepoRef
from steward.providers.base import ProviderError, SCMProvider

PROVIDER_FACTORIES: dict[str, Callable[..., SCMProvider]] = {}


def register_provider(type_name: str, factory: Callable[..., SCMProvider]) -> None:
    if not type_name or not isinstance(type_name, str):
        raise ValueError("provider type_name must be a non-empty string")
    PROVIDER_FACTORIES[type_name.lower()] = factory


def available_types() -> list[str]:
    return sorted(PROVIDER_FACTORIES)


def create_provider(
    provider_config: ProviderConfig,
    *,
    client: Any = None,
    **extra: Any,
) -> SCMProvider:
    factory = PROVIDER_FACTORIES.get(provider_config.type)
    if factory is None:
        available = ", ".join(available_types())
        raise ProviderError(f"unknown provider type {provider_config.type!r}; available types: {available}")
    all_kwargs: dict[str, Any] = {
        "name": provider_config.name,
        "url": provider_config.url,
        "token": provider_config.token,
        "auth_type": provider_config.auth_type,
        "api_url": provider_config.api_url,
        "client": client,
        "app_id": provider_config.app_id,
        "installation_id": provider_config.installation_id,
        "private_key": provider_config.private_key,
        "wip_prefixes": provider_config.wip_prefixes,
        "provider_config": provider_config,
        **extra,
    }
    try:
        signature = inspect.signature(factory)
        parameters = signature.parameters
    except (TypeError, ValueError):
        parameters = {}
    accepts_var_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values())
    if accepts_var_kwargs:
        kwargs = all_kwargs
    else:
        kwargs = {key: value for key, value in all_kwargs.items() if key in parameters}
    return factory(**kwargs)


def build_repo_ref(
    provider: ProviderConfig | SCMProvider,
    repo_url: str,
    *,
    api_repo_id: str | int | None = None,
) -> RepoRef:
    if isinstance(provider, ProviderConfig):
        provider_name = provider.name
        provider_type = provider.type
    elif isinstance(provider, SCMProvider):
        provider_name = provider.name
        provider_type = provider.type_name
    else:
        raise ProviderError("build_repo_ref requires a ProviderConfig or SCMProvider")
    if not isinstance(repo_url, str) or not repo_url:
        raise ProviderError("repository URL must be a non-empty string")
    parsed = urlparse(repo_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ProviderError(f"malformed repository URL: {repo_url!r}")
    path = parsed.path.strip("/")
    if not path:
        raise ProviderError(f"malformed repository URL (missing path): {repo_url!r}")
    if path.endswith(".git"):
        path = path[:-4]
    host = parsed.hostname.lower()
    netloc = host
    if parsed.port and parsed.port not in {80, 443}:
        netloc = f"{host}:{parsed.port}"
    web_url = f"{parsed.scheme}://{netloc}/{path}"
    return RepoRef(
        provider_name=provider_name,
        provider_type=provider_type,
        host=host,
        path=path,
        web_url=web_url,
        api_repo_id=api_repo_id,
    )
