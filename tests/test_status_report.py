"""Phase 0 of the status report spec: configuration, detection, currency, migration, renderer."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from steward.config import ConfigError, load_config
from steward.models import ChangeRequest, Issue
from steward.scan import ScanResult, scan
from steward.store import SqliteStore, Ticket
from steward.state import make_work_key


def _raw() -> dict:
    return {
        "version": 1,
        "server": {"name": "steward", "state_dir": "/tmp/st", "poll_interval_seconds": 60, "log_level": "info"},
        "storage": {"backend": "sqlite", "sqlite_path": "/tmp/st/state.db"},
        "providers": [
            {"name": "github", "type": "github", "url": "https://github.com", "auth_type": "token", "token": "env:GH"},
            {"name": "gitea", "type": "gitea", "url": "https://gitea.example.com", "token": "env:GT"},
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


def _load(tmp_path: Path, data: dict | None = None):
    env = {"GH": "ghp_" + "a" * 30, "GT": "gt-token", "MK": "mk-token"}
    path = tmp_path / "steward.yaml"
    path.write_text(yaml.safe_dump(data or _raw(), sort_keys=False), encoding="utf-8")
    return load_config(path, env=env)


def test_status_report_config_parses_and_marks_status_repo(tmp_path):
    cfg = _load(tmp_path)
    assert len(cfg.status_reports) == 1
    sr = cfg.status_reports[0]
    assert (sr.alias, sr.provider, sr.repo, sr.issue_title, sr.min_interval_seconds) == (
        "drycc", "github", "https://github.com/drycc/steward-status", "Steward status", 300,
    )
    status_repo = cfg.repos[0]
    target = cfg.repos[1]
    assert status_repo.is_status_repo is True
    assert target.is_status_repo is False
    assert target.status_report == "drycc"


def test_status_repo_is_exempt_from_draft_pr_checks_and_maintenance_settings_rejected(tmp_path):
    # The default _raw() status repo is draft-pr with no required_checks: accepted above.
    data = _raw()
    data["repos"][0]["review"] = True
    with pytest.raises(ConfigError, match="status"):
        _load(tmp_path, data)
    data = _raw()
    data["repos"][0]["janitor"] = True
    with pytest.raises(ConfigError, match="status"):
        _load(tmp_path, data)


def test_status_report_validation_rules(tmp_path):
    # unreferenced alias
    data = _raw()
    data["repos"][1].pop("status_report")
    with pytest.raises(ConfigError, match="unreferenced"):
        _load(tmp_path, data)
    # alias repo not in repos
    data = _raw()
    data["status_reports"]["drycc"]["repo"] = "https://github.com/drycc/nope"
    with pytest.raises(ConfigError, match="status"):
        _load(tmp_path, data)
    # status repo in observe mode
    data = _raw()
    data["repos"][0]["mode"] = "observe"
    with pytest.raises(ConfigError, match="draft-pr"):
        _load(tmp_path, data)
    # provider mismatch: target is gitea, alias is github
    data = _raw()
    data["repos"][1] = {"url": "https://gitea.example.com/o/r", "provider": "gitea", "mode": "observe", "status_report": "drycc"}
    with pytest.raises(ConfigError, match="provider"):
        _load(tmp_path, data)
    # status repo referencing an alias
    data = _raw()
    data["repos"][0]["status_report"] = "drycc"
    with pytest.raises(ConfigError, match="status"):
        _load(tmp_path, data)


def test_same_physical_repository_cannot_be_sink_and_target_under_two_provider_names(tmp_path):
    data = _raw()
    data["providers"].append({"name": "github2", "type": "github", "url": "https://github.com", "auth_type": "token", "token": "env:GH"})
    data["repos"].append({"url": "https://github.com/drycc/steward-status", "provider": "github2", "mode": "observe"})
    with pytest.raises(ConfigError, match="same"):
        _load(tmp_path, data)


def test_uncovered_repositories_warn(tmp_path):
    data = _raw()
    data["repos"].append({"url": "https://github.com/drycc/other", "provider": "github", "mode": "observe"})
    cfg = _load(tmp_path, data)
    assert any("drycc/other" in w for w in cfg.warnings)


def test_scanners_skip_status_repository(tmp_path):
    cfg = _load(tmp_path)
    calls = []

    class P:
        name = "github"

        def list_open_issues(self, ref, *, label=None):
            calls.append(ref.path)
            return [Issue(1, "x", "y", labels=("steward:ready",), author="alice")]

        def list_open_change_requests(self, ref):
            calls.append("cr:" + ref.path)
            return []

        def check_auth(self):
            raise AssertionError("not needed")

    store = SqliteStore(str(tmp_path / "state.db"))
    store.migrate()
    try:
        result = scan(cfg, {"github": P()}, store, refs=None)
        assert all("steward-status" not in c for c in calls), calls
        assert result.errors_by_repo == {} or all("steward-status" not in k for k in result.errors_by_repo)
    finally:
        store.close()


# --- ticket_is_current -------------------------------------------------------------

def _store(tmp_path):
    s = SqliteStore(str(tmp_path / "state.db"))
    s.migrate()
    return s


def test_ticket_is_current_follows_generation_semantics(tmp_path):
    from steward.status_report import ticket_is_current

    store = _store(tmp_path)
    try:
        # CR-bound ci-fix at CR generation 1 is current; the kind watermark is not consulted.
        store.next_reset_generation("p:github.com/o/r", "cr", "7")  # -> 1
        store.claim(Ticket(work_key="cr-ticket", provider="p", repo_key="p:github.com/o/r", kind="ci-fix",
                           number=7, cr_number=7, status="needs_human", reset_generation=1, cr_reset_generation=1))
        t = store.get("cr-ticket")
        assert t is not None and ticket_is_current(store, t) is True
        store.next_reset_generation("p:github.com/o/r", "cr", "7")  # -> 2
        assert ticket_is_current(store, store.get("cr-ticket")) is False
    finally:
        store.close()


def test_ticket_is_current_parent_kind_uses_kind_watermark_for_reopen_closed_cr(tmp_path):
    from steward.status_report import ticket_is_current

    store = _store(tmp_path)
    try:
        store.claim(Ticket(work_key="p1", provider="p", repo_key="p:github.com/o/r", kind="issue", number=7,
                           cr_number=7, status="needs_human", reset_generation=0, cr_reset_generation=0))
        t = store.get("p1")
        assert ticket_is_current(store, t) is True
        store.next_reset_generation("p:github.com/o/r", "issue", "7")
        assert ticket_is_current(store, store.get("p1")) is False
    finally:
        store.close()


def test_tracking_only_ci_wait_currency_uses_cr_generation(tmp_path):
    from steward.status_report import ticket_is_current

    store = _store(tmp_path)
    try:
        store.claim(Ticket(work_key="ci-wait:x", provider="p", repo_key="p:github.com/o/r", kind="issue", number=7,
                           cr_number=7, status="needs_human", reset_generation=0, cr_reset_generation=0, tracking_only=True))
        assert ticket_is_current(store, store.get("ci-wait:x")) is True
    finally:
        store.close()


# --- migration 3 --------------------------------------------------------------------

def test_migration_3_tables_and_column(tmp_path):
    store = _store(tmp_path)
    try:
        with store._read() as conn:
            names = {r[0] for r in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            cols = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(tickets)").fetchall()}
        assert {"repo_scan_state", "status_report_state", "status_track_state"} <= names
        assert "needs_human_reason" in cols
        assert store.schema_status().applied_version == 4
        assert "status_webhook_events" in names
    finally:
        store.close()


def test_make_work_key_for_status_kinds():
    assert make_work_key("status-report", "p:github.com/s", target="drycc:s1") == "status-report:p:github.com/s:drycc:s1"
    assert make_work_key("status-track", "p:github.com/s", target="abc:open:s1") == "status-track:p:github.com/s:abc:open:s1"


# --- fingerprint, renderer, sanitizer order, status command -------------------------

def test_fingerprint_ignores_timestamps_and_tracks_errors():
    from steward.status_report import RepoHealth, ReportEntry, fingerprint

    repos_a = [RepoHealth("p:github.com/o/r", "observe", last_scan_at="2026-01-01T00:00:00Z", last_ok_at="2026-01-01T00:00:00Z")]
    repos_b = [RepoHealth("p:github.com/o/r", "observe", last_scan_at="2026-06-01T00:00:00Z", last_ok_at="2026-06-01T00:00:00Z")]
    entry = ReportEntry("p:github.com/o/r", "issue", "issue:1", "running")
    assert fingerprint("drycc", repos_a, [entry]) == fingerprint("drycc", repos_b, [entry])
    # an error changes the digest
    repos_c = [RepoHealth("p:github.com/o/r", "observe", last_error="boom")]
    assert fingerprint("drycc", repos_c, [entry]) != fingerprint("drycc", repos_a, [entry])
    # a changed error text changes the digest
    repos_d = [RepoHealth("p:github.com/o/r", "observe", last_error="other")]
    assert fingerprint("drycc", repos_c, [entry]) != fingerprint("drycc", repos_d, [entry])
    # status tickets never contribute
    status_entry = ReportEntry("p:github.com/o/r", "status-report", "status-report:x", "done")
    assert fingerprint("drycc", repos_a, [entry, status_entry]) == fingerprint("drycc", repos_a, [entry])


def test_render_overview_sections_budget_and_links():
    from steward.config import RepoConfig, StatusReportConfig
    from steward.status_report import RepoHealth, ReportEntry, render_overview

    cfg = StatusReportConfig(alias="drycc", provider="github", repo="https://github.com/drycc/steward-status")
    repo = RepoConfig(url="https://github.com/drycc/builder", provider="github", mode="observe", status_report="drycc")
    health = RepoHealth(repo.key, "observe", last_scan_at="t1", last_ok_at="t2", last_error="scan blew up")
    needy = ReportEntry(repo.key, "issue", "issue:7", "needs_human", current=True, number=7,
                        title="Fix *it*", reason="needs review", link="https://github.com/drycc/builder/issues/7")
    stale_needy = ReportEntry(repo.key, "issue", "issue:8", "needs_human", current=False, number=8, title="old")
    active = [ReportEntry(repo.key, "issue", f"issue:{100+i}", "running", number=100 + i) for i in range(60)]
    body = render_overview(cfg, provider_type="github", repos=[(repo, health)], entries=[needy, stale_needy, *active], marker=None)
    for heading in ("## Health", "## Active work", "## Needs human", "## Recent outcomes"):
        assert heading in body
    assert "Uncovered" not in body and "uncovered" not in body.lower()
    assert "… and 10 more" in body  # 60 active capped at 50
    assert "#7" in body and "needs review" in body
    assert "#8" not in body  # non-current needs_human is hidden
    assert "\\*it\\*" in body  # markdown escaped
    assert "scan blew up" in body
    assert len(body) <= 60000


def test_sanitize_untrusted_redacts_configured_secret_with_punctuation_and_long_values():
    from steward.status_report import sanitize_untrusted

    secret = 'p@ss"w,rd&x=1'  # punctuation that escaping would otherwise split
    out = sanitize_untrusted(f"title with {secret} inside", secrets=[secret], max_chars=120)
    assert "p@ss" not in out and "[REDACTED]" in out
    long_secret = "s" * 300
    out2 = sanitize_untrusted("x " + long_secret + " y", secrets=[long_secret], max_chars=50)
    assert "sss" not in out2
    ghp = "ghp_" + "A" * 30
    out3 = sanitize_untrusted("token " + ghp, secrets=[], max_chars=120)
    assert "ghp_" not in out3 and "[REDACTED]" in out3


def test_steward_status_command_prints_report_without_writing(tmp_path, capsys, monkeypatch):
    for name, value in {"GH": "ghp_" + "a" * 30, "GT": "gt-token", "MK": "mk-token"}.items():
        monkeypatch.setenv(name, value)
    from steward.cli import main
    from steward.store import Ticket

    data = _raw()
    data["storage"]["sqlite_path"] = str(tmp_path / "state.db")
    cfg_path = tmp_path / "steward.yaml"
    cfg_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    store = SqliteStore(str(tmp_path / "state.db"))
    store.migrate()
    try:
        store.claim(Ticket(work_key="issue:r:1", provider="github", repo_key="github:github.com/drycc/builder",
                           kind="issue", number=1, status="needs_human", needs_human_reason="needs a human"))
    finally:
        store.close()
    code = main(["status", "--config", str(cfg_path)])
    out = capsys.readouterr().out
    assert code == 0
    assert "## Needs human" in out and "needs a human" in out and "fingerprint:" in out
    assert "uncovered" not in out  # every non-status repository is covered, so nothing is listed


def test_steward_status_unknown_alias_and_unconfigured(tmp_path, capsys, monkeypatch):
    for name, value in {"GH": "ghp_" + "a" * 30, "GT": "gt-token", "MK": "mk-token"}.items():
        monkeypatch.setenv(name, value)
    from steward.cli import main

    data = _raw()
    data["storage"]["sqlite_path"] = str(tmp_path / "state.db")
    path = tmp_path / "steward.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    store = SqliteStore(str(tmp_path / "state.db"))
    store.migrate()
    store.close()
    assert main(["status", "--config", str(path), "--alias", "nope"]) == 2
    data2 = _raw()
    data2.pop("status_reports")
    target = data2["repos"][1]
    target.pop("status_report", None)
    data2["repos"] = [target]  # observe mode, no status_reports block
    data2["storage"]["sqlite_path"] = str(tmp_path / "state2.db")
    path2 = tmp_path / "steward2.yaml"
    path2.write_text(yaml.safe_dump(data2, sort_keys=False), encoding="utf-8")
    assert main(["status", "--config", str(path2)]) == 0
    assert "not configured" in capsys.readouterr().out
