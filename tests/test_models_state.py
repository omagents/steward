from __future__ import annotations

import pytest

from steward.models import (
    ChangeRequest,
    Check,
    CheckSet,
    DiffResult,
    EditProvenance,
    IssueEdit,
    LabelEvent,
    ProviderUser,
    aggregate_checks,
)
from steward.state import (
    PublishOutcome,
    TicketStatus,
    attempt_marker,
    changed_line_count,
    is_needs_human,
    make_work_key,
    parse_attempt,
    protected_paths_touched,
    transition,
    within_budget,
)


def ck(name, bucket, **kw):
    return Check(name=name, state=bucket, bucket=bucket, **kw)


def test_checkset_and_diffresult_preserve_flags():
    cs = CheckSet(checks=(), complete=False, overall_bucket="pending", fingerprint="fp")
    assert cs.complete is False
    dr = DiffResult(text="x", truncated=True)
    assert dr.truncated is True


def test_aggregate_checks_gating_and_buckets():
    checks = [
        ck("tests", "pass"),
        ck("deploy", "pending", waiting_for_approval=True),
    ]
    res = aggregate_checks(checks, complete=True, required_checks=["tests"], approval_gated_checks=["deploy"])
    assert res.overall_bucket == "pass"

    # gated check that actually failed remains blocking
    failed = [
        ck("tests", "pass"),
        ck("deploy", "fail", waiting_for_approval=False),
    ]
    assert aggregate_checks(failed, complete=True, approval_gated_checks=["deploy"]).overall_bucket == "fail"

    # non-blocking excluded
    nb = [ck("tests", "pass"), ck("lint", "fail")]
    assert aggregate_checks(nb, complete=True, non_blocking_checks=["lint"]).overall_bucket == "pass"

    # unconfigured waiting stays blocking
    assert aggregate_checks(checks, complete=True, required_checks=["tests"], non_blocking_checks=["lint"]).overall_bucket == "pending"

    # gated/non-blocking only -> unknown
    only_gated = [ck("deploy", "pending", waiting_for_approval=True)]
    assert aggregate_checks(only_gated, complete=True, approval_gated_checks=["deploy"]).overall_bucket == "unknown"

    # incomplete always pending first
    partial = [ck("tests", "fail")]
    assert aggregate_checks(partial, complete=False).overall_bucket == "pending"

    # skip/pass aggregation and all-skip
    assert aggregate_checks([ck("a", "pass"), ck("b", "skip")], complete=True).overall_bucket == "pass"
    assert aggregate_checks([ck("a", "skip"), ck("b", "skip")], complete=True).overall_bucket == "skip"
    assert aggregate_checks([], complete=True).overall_bucket == "unknown"


def test_aggregate_checks_fingerprint_includes_classification():
    checks = [ck("deploy", "pending", waiting_for_approval=True), ck("tests", "pass")]
    a = aggregate_checks(checks, complete=True, required_checks=["tests"])
    b = aggregate_checks(checks, complete=True, required_checks=["tests"], approval_gated_checks=["deploy"])
    assert a.fingerprint != b.fingerprint
    c = aggregate_checks(checks, complete=True, required_checks=["tests"], approval_gated_checks=["deploy"])
    assert b.fingerprint == c.fingerprint
    rerun = [ck("deploy", "pending", waiting_for_approval=True, external_id="run-2"), ck("tests", "pass")]
    d = aggregate_checks(rerun, complete=True, required_checks=["tests"], approval_gated_checks=["deploy"])
    assert d.fingerprint != b.fingerprint


def test_models_exist_and_fork_fails_closed():
    le = LabelEvent(event_id="1", label="steward:ready", actor="alice", created_at="2026-01-01T00:00:00Z")
    assert le.event_id == "1"
    edit = IssueEdit(field="body", editor="bob", edited_at="2026-01-01T00:00:00Z")
    prov = EditProvenance(supported=True, edits=(edit,), unexplained_update=False)
    assert prov.edits[0].field == "body"
    cr = ChangeRequest(
        number=1,
        title="t",
        body="b",
        state="open",
        draft=True,
        source_branch="s",
        target_branch="main",
        head_sha="abc",
        author="alice",
    )
    assert cr.merged is False
    assert cr.is_fork is True
    assert cr.author_association == ""
    assert cr.head_repo == ""
    assert ProviderUser(login="bot").login == "bot"


def test_work_key_formats_and_reset_suffix():
    repo = "github:github.com/o/r"
    assert make_work_key("issue", repo, 7) == f"issue:{repo}:7"
    assert make_work_key("reply", repo, 7, request_id="evt1") == f"reply:{repo}:7:evt1"
    assert make_work_key("reply", repo, 7) == f"reply:{repo}:7"
    assert make_work_key("ci-fix", repo, 7, attempt=2) == f"ci-fix:{repo}:7:2"
    assert make_work_key("ci-fix", repo, 7, attempt=2, reset_generation=1) == f"ci-fix:{repo}:7:2:r1"
    assert make_work_key("ready", repo, 7, head_sha="abc", check_fingerprint="fp") == f"ready:{repo}:7:abc:fp"
    assert make_work_key("review", repo, 7, head_sha="abc") == f"review:{repo}:7:abc"
    assert make_work_key("retro", repo, period="123") == f"retro:{repo}:123"
    assert make_work_key("security", repo, target="go:pkg:ADV") == f"security:{repo}:go:pkg:ADV"
    assert make_work_key("janitor", repo, target="candfp", reset_generation=2) == f"janitor:{repo}:candfp:r2"


def test_transition_table():
    assert transition("review", PublishOutcome.done) == TicketStatus.done
    assert transition("reply", PublishOutcome.done) == TicketStatus.done
    assert transition("ready", PublishOutcome.done) == TicketStatus.done
    assert transition("issue", PublishOutcome.published) == TicketStatus.waiting_ci
    assert transition("ci-fix", PublishOutcome.published) == TicketStatus.waiting_ci
    assert transition("retro", PublishOutcome.published) == TicketStatus.waiting_ci
    assert transition("issue", PublishOutcome.needs_human) == TicketStatus.needs_human
    assert transition("issue", PublishOutcome.retry_wait) == TicketStatus.retry_wait
    assert transition("issue", PublishOutcome.interrupted) == TicketStatus.interrupted
    assert transition("issue", PublishOutcome.superseded) == TicketStatus.superseded
    assert transition("issue", PublishOutcome.skipped) == TicketStatus.superseded
    assert transition("issue", PublishOutcome.observe) == TicketStatus.superseded
    assert transition("issue", PublishOutcome.done) == TicketStatus.done
    assert transition("unknown-kind", PublishOutcome.published) is None
    assert transition("review", PublishOutcome.published) is None
    assert TicketStatus.superseded.value == "superseded"


def test_attempt_markers_and_bot_authorship():
    marker = attempt_marker(reset_generation=2, attempt=3)
    assert marker == "<!-- steward:ci-fix gen=2 attempt=3 -->"
    body = f"fixed things\n{marker}"
    assert parse_attempt(body, author="steward[bot]", bot_login="steward[bot]", reset_generation=2) == 3
    # wrong generation ignored
    assert parse_attempt(body, author="steward[bot]", bot_login="steward[bot]", reset_generation=1) is None
    # spoofed author ignored
    assert parse_attempt(body, author="attacker", bot_login="steward[bot]", reset_generation=2) is None
    # unauthenticated author ignored
    assert parse_attempt(body, author=None, bot_login="steward[bot]", reset_generation=2) is None
    assert is_needs_human("<!-- steward:needs-human -->", author="steward[bot]", bot_login="steward[bot]") is True
    assert is_needs_human("<!-- steward:needs-human -->", author="attacker", bot_login="steward[bot]") is False


def test_budget_and_changed_line_count():
    patch = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@\n-old\n+new\n+more\n context\n"
    assert changed_line_count(patch) == 3
    assert within_budget(3, 3) is True
    assert within_budget(4, 3) is False
    assert within_budget(patch, 3) is True
    assert within_budget(patch, 2) is False


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/x.yml",
        ".GITHUB/workflows/x.yml",
        ".github/workflows/pwné.yml",
        ".github/actions/foo/action.yml",
        ".github/dependabot.yaml",
        ".gitlab/ci.yml",
        "AGENTS.md",
        "agents.md",
        "docs/CODEOWNERS",
        "evals/test.py",
    ],
)
def test_default_protected_paths(path):
    assert protected_paths_touched([path])


def test_normal_tests_not_globally_protected():
    assert protected_paths_touched(["tests/test_app.py", "src/app.py"]) == []


def test_dep_review_work_key_matches_review_shape():
    assert make_work_key("dep-review", "github:github.com/o/r", 7, head_sha="abc") == "dep-review:github:github.com/o/r:7:abc"
    assert make_work_key("dep-review", "github:github.com/o/r", 7, head_sha="abc", reset_generation=2) == (
        "dep-review:github:github.com/o/r:7:abc:r2"
    )
    with pytest.raises(ValueError):
        make_work_key("dep-review", "github:github.com/o/r", 7)


def test_dep_review_transitions_are_terminal_not_waiting():
    assert transition("dep-review", PublishOutcome.done) is TicketStatus.done
    assert transition("dep-review", PublishOutcome.needs_human) is TicketStatus.needs_human
    assert transition("dep-review", PublishOutcome.superseded) is TicketStatus.superseded
    assert transition("dep-review", PublishOutcome.published) is None
