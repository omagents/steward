from __future__ import annotations

from steward.providers.base import (
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderUnsupported,
    SCMProvider,
)
from steward.providers.http import HttpxClient, fetch_presigned_log
from steward.providers.registry import (
    PROVIDER_FACTORIES,
    available_types,
    build_repo_ref,
    create_provider,
    register_provider,
)
from steward.providers.github import GitHubProvider
from steward.providers.gitea import GiteaProvider
from steward.providers.gitlab import GitLabProvider

if "github" not in PROVIDER_FACTORIES:
    register_provider("github", GitHubProvider)
if "gitea" not in PROVIDER_FACTORIES:
    register_provider("gitea", GiteaProvider)
if "gitlab" not in PROVIDER_FACTORIES:
    register_provider("gitlab", GitLabProvider)

__all__ = [
    "GiteaProvider",
    "GitHubProvider",
    "GitLabProvider",
    "HttpxClient",
    "PROVIDER_FACTORIES",
    "ProviderAuthError",
    "ProviderError",
    "ProviderRateLimitError",
    "ProviderUnsupported",
    "SCMProvider",
    "available_types",
    "build_repo_ref",
    "create_provider",
    "fetch_presigned_log",
    "register_provider",
]
