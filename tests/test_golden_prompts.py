from __future__ import annotations

import hashlib

from steward.prompts import TEMPLATE_REQUIRED, TEMPLATE_NAMES, load_template, render_prompt


SAMPLE_VALUES = {
    "repo_url": "https://github.com/o/r",
    "issue_number": "7",
    "issue_title": "Fix bug",
    "issue_body": "Details",
    "comments": "comment body",
    "protected_paths": ".github/workflows/**, AGENTS.md",
    "max_changed_lines": "300",
    "language": "python",
    "memory": "",
    "cr_number": "9",
    "source_branch": "steward/issue-7-1",
    "head_sha": "abc123",
    "checks_summary": "tests: failed",
    "ci_log": "FAILED test_x",
    "diff": "diff --git a/x b/x\n+x",
    "default_branch": "main",
    "candidates": "- candidate 1",
    "advisory_id": "GHSA-xxxx",
    "package": "demo",
    "ecosystem": "pypi",
    "summary": "advisory details",
    "history": "previous tickets summary",
    "memory_summary": "approved memory summary",
    "classification": "dependency",
    "manifest_paths": "go.mod",
    "check_results": "- [fail] kubernetes-client/alignment: k8s.io/api has 2 versions",
    "constraints": "groups: kubernetes-client (engines: none)",
}


def test_all_templates_load_and_declare_expected_rules():
    assert set(TEMPLATE_NAMES) == {
        "issue_fix.md",
        "issue_reply.md",
        "ci_fix.md",
        "pr_review.md",
        "dep_review.md",
        "janitor.md",
        "security_fix.md",
        "retro.md",
    }
    for name in TEMPLATE_NAMES:
        template = load_template(name)
        lowered = template.lower()
        assert "untrusted" in lowered
        assert "{{" in template  # placeholders resolved at render time
        if name == "pr_review.md":
            assert '"verdict"' in template
            assert "comment|request_changes" in template
            assert "approve" in lowered and "never approve" in lowered
            assert "merge" in lowered
        if name == "dep_review.md":
            assert "compatible|incompatible|unverifiable" in template
            assert "check results" in lowered and "facts" in lowered
            assert "release notes" in lowered
            assert "approve" in lowered and "never approve" in lowered
            assert "label" in lowered
        if name == "issue_reply.md":
            assert "no code" in lowered or "no code changes" in lowered or "without changing code" in lowered
        if name == "retro.md":
            assert "memory_summary" in template
            assert "memory_path" not in template
        if name in {"issue_fix.md", "ci_fix.md", "janitor.md", "security_fix.md"}:
            assert "protected" in lowered
            assert "ci" in lowered
        if name == "issue_fix.md":
            assert "merge" in lowered


def test_golden_render_is_deterministic_and_resolves_all_placeholders():
    hashes = {}
    for name in TEMPLATE_NAMES:
        template = load_template(name)
        required = TEMPLATE_REQUIRED[name]
        values = {key: SAMPLE_VALUES[key] for key in required}
        rendered = render_prompt(template, values, required=required, max_bytes=32000)
        assert "{{" not in rendered
        assert "}}" not in rendered
        rendered_again = render_prompt(template, values, required=required, max_bytes=32000)
        assert rendered == rendered_again
        hashes[name] = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    assert len(set(hashes.values())) == len(TEMPLATE_NAMES)
