from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from steward.config import (
    AgentConfig,
    ConfigError,
    EgressProxyConfig,
    ProviderConfig,
    RepoConfig,
    load_config,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "config" / "steward.example.yaml"

BASE_ENV = {
    "STEWARD_GITHUB_TOKEN": "ghp_example_github_token",
    "STEWARD_GITEA_TOKEN": "gitea_example_token",
    "STEWARD_GITLAB_TOKEN": "glpat-example_token",
    "STEWARD_MODEL_API_KEY": "sk-example-model-key",
    "STEWARD_GITHUB_APP_KEY_FILE": "",
}


def raw_config() -> dict:
    return {
        "version": 1,
        "server": {
            "name": "steward",
            "state_dir": "/tmp/steward-state",
            "poll_interval_seconds": 60,
            "log_level": "info",
        },
        "storage": {"backend": "sqlite", "sqlite_path": "/tmp/steward-state/state.db"},
        "providers": [
            {
                "name": "github",
                "type": "github",
                "url": "https://github.com",
                "auth_type": "token",
                "token": "env:STEWARD_GITHUB_TOKEN",
            },
            {
                "name": "gitea",
                "type": "gitea",
                "url": "https://gitea.example.com",
                "token": "env:STEWARD_GITEA_TOKEN",
                "wip_prefixes": ["WIP: ", "[WIP] "],
            },
            {
                "name": "gitlab",
                "type": "gitlab",
                "url": "https://gitlab.example.com",
                "token": "env:STEWARD_GITLAB_TOKEN",
            },
        ],
        "agent": {
            "runtime": "pi-rpc",
            "sandbox": "podman",
            "image": "registry.example.com/steward/worker@sha256:" + "a" * 64,
            "container_uid": 10001,
            "container_gid": 10001,
            "container_socket_path": "/run/steward/egress.sock",
            "provider": "openai",
            "api_protocol": "openai-responses",
            "model": "gpt-5.4",
            "model_proxy_url": "http://127.0.0.1:18765",
            "proxy_token_ttl_seconds": 3600,
            "max_patch_bytes": 2097152,
            "max_worker_output_bytes": 8388608,
            "timeout_seconds": 3600,
        },
        "egress_proxy": {
            "socket_path": "/tmp/steward-state/run/egress.sock",
            "model_upstream_url": "https://api.openai.com",
            "model_upstream_token": "env:STEWARD_MODEL_API_KEY",
            "model_auth_header": "Authorization",
            "max_requests_per_task": 100,
            "max_total_tokens_per_task": 500000,
            "max_response_bytes_per_task": 16777216,
            "model_allowed_methods_paths": [
                ["POST", "/v1/chat/completions"],
                ["POST", "/v1/responses"],
                ["POST", "/v1/messages"],
            ],
            "osv_upstream_url": "https://api.osv.dev",
            "osv_proxy_prefix": "/osv",
            "osv_allowed_methods_paths": [
                ["POST", "/v1/query"],
                ["POST", "/v1/querybatch"],
                ["GET", "/v1/vulns/*"],
            ],
            "allowed_routes": ["model", "osv"],
        },
        "retro": {"enabled": False, "target_repo": "", "interval_days": 7},
        "repos": [
            {
                "url": "https://github.com/openstor/openstor",
                "provider": "github",
                "language": "go",
                "mode": "draft-pr",
                "review": True,
                "required_checks": ["test"],
                "security": {
                    "ecosystem": "go",
                    "feeds": ["osv"],
                    "interval_hours": 168,
                    "allow_lockfile_changes": False,
                },
            }
        ],
    }


def write_cfg(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "steward.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def load_raw(tmp_path: Path, data: dict | None = None, env: dict | None = None):
    return load_config(write_cfg(tmp_path, data or raw_config()), env=dict(BASE_ENV, **(env or {})))


def test_example_config_loads_and_defaults():
    cfg = load_config(EXAMPLE, env=BASE_ENV)
    assert cfg.version == 1
    assert cfg.server.name == "steward"
    assert [p.type for p in cfg.providers] == ["github", "gitea", "gitlab"]
    assert cfg.providers[1].wip_prefixes == ("WIP: ", "[WIP] ")
    assert isinstance(cfg.agent, AgentConfig)
    assert isinstance(cfg.egress_proxy, EgressProxyConfig)
    assert cfg.agent.api_protocol in {"openai-completions", "openai-responses", "anthropic-messages"}
    assert cfg.agent.container_uid == 10001
    assert cfg.egress_proxy.max_requests_per_task > 0
    repo = cfg.repos[0]
    assert isinstance(repo, RepoConfig)
    assert repo.review is True
    assert repo.security.interval_hours == 168
    assert repo.key == "github:github.com/openstor/openstor"
    assert cfg.retro.enabled is False


def test_review_defaults_false(tmp_path):
    data = raw_config()
    del data["repos"][0]["review"]
    cfg = load_raw(tmp_path, data)
    assert cfg.repos[0].review is False


def test_draft_pr_with_process_sandbox_rejected(tmp_path):
    data = raw_config()
    data["agent"]["sandbox"] = "process"
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)


def test_observe_with_process_sandbox_allowed(tmp_path):
    data = raw_config()
    data["agent"]["sandbox"] = "process"
    data["repos"][0]["mode"] = "observe"
    data["repos"][0].pop("required_checks")
    cfg = load_raw(tmp_path, data)
    assert cfg.repos[0].mode == "observe"


def test_unknown_provider_lists_available_types(tmp_path):
    data = raw_config()
    data["providers"][0]["type"] = "bitbucket"
    with pytest.raises(ConfigError) as exc:
        load_raw(tmp_path, data)
    msg = str(exc.value)
    assert "gitea" in msg and "github" in msg and "gitlab" in msg
    assert "gitea, github, gitlab" in msg


def test_missing_env_and_file_secrets_fail(tmp_path):
    data = raw_config()
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data, env={"STEWARD_GITHUB_TOKEN": ""})
    data = raw_config()
    data["providers"][0]["token"] = "file:/nonexistent/secret-token"
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)


def test_non_loopback_http_urls_rejected(tmp_path):
    data = raw_config()
    data["providers"][0]["url"] = "http://github.com"
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)

    data = raw_config()
    data["providers"][0]["url"] = "http://127.0.0.1:8080"
    data["repos"][0]["url"] = "http://127.0.0.1:8080/openstor/openstor"
    assert load_raw(tmp_path, data) is not None

    data = raw_config()
    data["egress_proxy"]["model_upstream_url"] = "http://api.openai.com"
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)

    data = raw_config()
    data["egress_proxy"]["osv_upstream_url"] = "http://api.osv.dev"
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)

    data = raw_config()
    data["egress_proxy"]["model_upstream_url"] = "http://127.0.0.1:9999"
    assert load_raw(tmp_path, data) is not None


def test_provider_host_repo_mismatch_rejected(tmp_path):
    data = raw_config()
    data["repos"][0]["url"] = "https://gitlab.com/openstor/openstor"
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)


def test_checks_and_max_parallel_tasks_not_accepted(tmp_path):
    data = raw_config()
    data["repos"][0]["checks"] = ["test"]
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)

    data = raw_config()
    data["agent"]["max_parallel_tasks"] = 2
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)

    data = raw_config()
    data["max_parallel_tasks"] = 2
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)


def test_egress_proxy_fields_budgets_and_api_protocol(tmp_path):
    data = raw_config()
    del data["egress_proxy"]["max_response_bytes_per_task"]
    cfg = load_raw(tmp_path, data)
    assert cfg.egress_proxy.max_response_bytes_per_task == 16777216
    assert cfg.egress_proxy.allowed_routes == ("model", "osv")
    for field in ("max_requests_per_task", "max_total_tokens_per_task", "max_response_bytes_per_task"):
        bad = raw_config()
        bad["egress_proxy"][field] = 0
        with pytest.raises(ConfigError):
            load_raw(tmp_path, bad)

    bad = raw_config()
    bad["agent"]["api_protocol"] = "grpc"
    with pytest.raises(ConfigError):
        load_raw(tmp_path, bad)

    bad = raw_config()
    bad["egress_proxy"]["model_upstream_url"] = "https://api.openai.com/v1"
    with pytest.raises(ConfigError):
        load_raw(tmp_path, bad)


def test_wip_prefixes_belong_to_provider_not_repo(tmp_path):
    data = raw_config()
    data["repos"][0]["wip_prefixes"] = ["WIP: "]
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)

    data = raw_config()
    data["providers"][1]["wip_prefixes"] = []
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)


def test_github_app_validates_fields_and_redacts_private_key(tmp_path):
    data = raw_config()
    data["providers"][0] = {
        "name": "github",
        "type": "github",
        "url": "https://github.com",
        "auth_type": "github_app",
        "app_id": 123,
        "installation_id": 456,
        "private_key": "literal-super-secret-private-key",
    }
    cfg = load_raw(tmp_path, data)
    provider = cfg.providers[0]
    assert provider.auth_type == "github_app"
    assert "literal-super-secret-private-key" not in repr(provider)

    bad = raw_config()
    bad["providers"][0] = {
        "name": "github",
        "type": "github",
        "url": "https://github.com",
        "auth_type": "github_app",
        "app_id": 123,
    }
    with pytest.raises(ConfigError):
        load_raw(tmp_path, bad)


def test_draft_pr_required_checks_contract(tmp_path):
    data = raw_config()
    data["repos"][0]["required_checks"] = []
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)

    data = raw_config()
    data["repos"][0]["required_checks"] = []
    data["repos"][0]["allow_empty_required_checks"] = True
    cfg = load_raw(tmp_path, data)
    assert cfg.repos[0].allow_empty_required_checks
    assert any("required_checks" in w for w in cfg.warnings)


def test_check_overlap_rejected(tmp_path):
    for field in ("approval_gated_checks", "non_blocking_checks"):
        data = raw_config()
        data["repos"][0][field] = ["test"]
        with pytest.raises(ConfigError):
            load_raw(tmp_path, data)
        data = raw_config()
        data["repos"][0][field] = ["te*"]
        with pytest.raises(ConfigError):
            load_raw(tmp_path, data)


def test_retro_target_validation(tmp_path):
    data = raw_config()
    data["retro"]["enabled"] = True
    data["retro"]["target_repo"] = "github:github.com/missing/missing"
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)

    data = raw_config()
    data["retro"]["enabled"] = True
    data["retro"]["target_repo"] = "github:github.com/openstor/openstor"
    assert load_raw(tmp_path, data) is not None

    data = raw_config()
    data["repos"][0]["allow_empty_required_checks"] = True
    data["retro"]["enabled"] = True
    data["retro"]["target_repo"] = "github:github.com/openstor/openstor"
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)

    data = raw_config()
    data["repos"][0]["mode"] = "observe"
    data["repos"][0].pop("required_checks")
    data["agent"]["sandbox"] = "process"
    data["retro"]["enabled"] = True
    data["retro"]["target_repo"] = "github:github.com/openstor/openstor"
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)

    data = raw_config()
    data["repos"][0]["mode"] = "observe"
    data["repos"][0]["required_checks"] = ["test"]
    data["agent"]["sandbox"] = "process"
    data["retro"]["enabled"] = True
    data["retro"]["target_repo"] = "github:github.com/openstor/openstor"
    assert load_raw(tmp_path, data) is not None


def test_bind_host_is_not_supported(tmp_path):
    data = raw_config()
    data["egress_proxy"]["bind_host"] = "0.0.0.0"
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)

    data = raw_config()
    data["egress_proxy"]["bind_host"] = "0.0.0.0"
    data["repos"][0]["mode"] = "observe"
    data["repos"][0].pop("required_checks")
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)


def test_storage_secret_repr_redacted(tmp_path):
    data = raw_config()
    data["storage"] = {
        "backend": "postgres",
        "postgres_dsn": "postgresql://steward:canary-dsn-secret@db/steward",
    }
    cfg = load_raw(tmp_path, data)
    assert "canary-dsn-secret" not in repr(cfg.storage)


def test_provider_token_repr_redacted(tmp_path):
    data = raw_config()
    data["providers"][0]["token"] = "literal-super-secret-token"
    cfg = load_raw(tmp_path, data)
    assert "literal-super-secret-token" not in repr(cfg.providers[0])


def test_duplicate_provider_names_and_repo_provider_reference(tmp_path):
    data = raw_config()
    data["providers"].append(copy.deepcopy(data["providers"][0]))
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)

    data = raw_config()
    data["repos"][0]["provider"] = "missing"
    with pytest.raises(ConfigError):
        load_raw(tmp_path, data)
