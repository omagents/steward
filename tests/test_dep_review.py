"""Tests for steward.dep_review: classification, alignment, and constraint checks.

Spec: docs/specs/2026-12-28-dependency-review-design.md §4, §5.
"""
from __future__ import annotations

import json

from steward.config import DependencyGroupConfig
from steward.dep_review import (
    Classification,
    ClassificationResult,
    CheckResult,
    check_alignment,
    check_constraints,
    classify_change_request,
    parse_go_mod,
)

DSH_PKG = "@deepseek-ai/dsh"


def k8s_group() -> DependencyGroupConfig:
    return DependencyGroupConfig(
        name="kubernetes-client",
        packages=("k8s.io/api", "k8s.io/apimachinery", "k8s.io/client-go"),
        require_aligned=True,
    )


def dsh_group() -> DependencyGroupConfig:
    return DependencyGroupConfig(
        name="dsh-host",
        packages=(DSH_PKG,),
        require_aligned=True,
        engines=(("dsh", DSH_PKG),),
    )


def package_json(**blocks: dict) -> str:
    return json.dumps(blocks)


# ---------------------------------------------------------------------------
# Classification (spec §4)
# ---------------------------------------------------------------------------


def test_only_manifest_and_lockfile_changes_are_dependency() -> None:
    result = classify_change_request(["go.mod", "go.sum"])

    assert isinstance(result, ClassificationResult)
    assert result.classification is Classification.DEPENDENCY
    assert result.manifest_paths == ("go.mod",)


def test_lockfile_only_change_is_dependency() -> None:
    result = classify_change_request(["package-lock.json"])

    assert result.classification is Classification.DEPENDENCY
    assert result.manifest_paths == ()


def test_manifest_plus_source_change_is_mixed() -> None:
    result = classify_change_request(["go.mod", "src/a.go"])

    assert result.classification is Classification.MIXED
    assert result.manifest_paths == ("go.mod",)
    assert "src/a.go" in result.reason


def test_only_source_change_is_not_dependency() -> None:
    result = classify_change_request(["src/a.go"])

    assert result.classification is Classification.NOT_DEPENDENCY
    assert result.manifest_paths == ()


def test_workflow_file_is_never_a_manifest() -> None:
    for path in (".github/workflows/ci.yml", ".gitea/workflows/ci.yml"):
        result = classify_change_request([path])
        assert result.classification is Classification.NOT_DEPENDENCY, path
        assert result.manifest_paths == ()


def test_workflow_path_is_never_recognised_even_with_manifest_basename() -> None:
    result = classify_change_request([".github/workflows/package.json", ".gitea/workflows/yarn.lock"])

    assert result.classification is Classification.NOT_DEPENDENCY


def test_package_json_confined_to_dependency_blocks_is_dependency() -> None:
    result = classify_change_request(
        ["packages/dsh/package.json", "package-lock.json"],
        manifest_paths_diff={"packages/dsh/package.json": True},
    )

    assert result.classification is Classification.DEPENDENCY
    assert result.manifest_paths == ("packages/dsh/package.json",)


def test_package_json_with_non_dependency_hunk_is_mixed() -> None:
    result = classify_change_request(
        ["packages/dsh/package.json"],
        manifest_paths_diff={"packages/dsh/package.json": False},
    )

    assert result.classification is Classification.MIXED
    assert result.manifest_paths == ("packages/dsh/package.json",)
    assert "packages/dsh/package.json" in result.reason


def test_package_json_without_diff_mapping_is_mixed() -> None:
    result = classify_change_request(["packages/dsh/package.json"])

    assert result.classification is Classification.MIXED


def test_package_json_missing_from_diff_mapping_is_mixed() -> None:
    result = classify_change_request(
        ["packages/dsh/package.json"],
        manifest_paths_diff={"other/package.json": True},
    )

    assert result.classification is Classification.MIXED


def test_too_many_manifest_paths_is_unreviewable_but_still_lists_them() -> None:
    paths = [f"pkg{i}/go.mod" for i in range(21)]

    result = classify_change_request(paths, max_manifest_paths=20)

    assert result.classification is Classification.UNREVIEWABLE
    assert result.manifest_paths == tuple(sorted(paths))
    assert "21" in result.reason


def test_manifest_count_at_limit_is_not_unreviewable() -> None:
    paths = [f"pkg{i}/go.mod" for i in range(20)]

    result = classify_change_request(paths, max_manifest_paths=20)

    assert result.classification is Classification.DEPENDENCY


def test_requirements_files_at_any_depth_are_manifests() -> None:
    result = classify_change_request(["requirements-dev.txt", "requirements.txt"])

    assert result.classification is Classification.DEPENDENCY
    assert result.manifest_paths == ("requirements-dev.txt", "requirements.txt")


def test_lockfiles_are_excluded_from_manifest_paths_which_is_sorted() -> None:
    result = classify_change_request(
        ["z/go.sum", "b/go.mod", "a/package.json", "a/package-lock.json"],
        manifest_paths_diff={"a/package.json": True},
    )

    assert result.classification is Classification.DEPENDENCY
    assert result.manifest_paths == ("a/package.json", "b/go.mod")


def test_mixed_reason_names_at_most_ten_paths_of_each_kind() -> None:
    other = [f"src/file{i}.py" for i in range(12)]

    result = classify_change_request(["go.mod", *other])

    assert result.classification is Classification.MIXED
    assert "src/file9.py" in result.reason
    assert "src/file10.py" not in result.reason
    assert "... and 2 more" in result.reason


def test_duplicate_changed_paths_are_deduplicated() -> None:
    result = classify_change_request(["go.mod", "go.mod", "go.sum"])

    assert result.classification is Classification.DEPENDENCY
    assert result.manifest_paths == ("go.mod",)


# ---------------------------------------------------------------------------
# go.mod parsing (spec §5.2 step 2)
# ---------------------------------------------------------------------------

GO_MOD_TEXT = """module github.com/drycc/builder

go 1.22

toolchain go1.22.4

require (
\tgithub.com/pkg/errors v0.9.1
\tk8s.io/api v0.29.0
\tk8s.io/apimachinery v0.29.0 // indirect
)

require k8s.io/client-go v0.29.1 // indirect

require github.com/google/go-cmp v0.6.0

replace github.com/pkg/errors => github.com/pkg/errors v0.9.1

replace (
\tk8s.io/api => ../api
)

exclude github.com/bogus v1.0.0

retract v1.0.0
"""


def test_parse_go_mod_reads_single_line_and_block_require_forms() -> None:
    parsed = parse_go_mod(GO_MOD_TEXT)

    assert parsed == {
        "github.com/pkg/errors": "v0.9.1",
        "k8s.io/api": "v0.29.0",
        "k8s.io/apimachinery": "v0.29.0",
        "k8s.io/client-go": "v0.29.1",
        "github.com/google/go-cmp": "v0.6.0",
    }


def go_mod_text(
    *,
    api: str = "v0.29.0",
    apimachinery: str = "v0.29.0",
    clientgo: str = "v0.29.0",
) -> str:
    return (
        "module github.com/drycc/builder\n"
        "\n"
        "go 1.22\n"
        "\n"
        "require (\n"
        "\tgithub.com/pkg/errors v0.9.1\n"
        f"\tk8s.io/api {api}\n"
        f"\tk8s.io/apimachinery {apimachinery}\n"
        f"\tk8s.io/client-go {clientgo}\n"
        ")\n"
    )


# ---------------------------------------------------------------------------
# Alignment (spec §5.2)
# ---------------------------------------------------------------------------


def test_alignment_passes_when_every_group_package_resolves_to_one_version() -> None:
    results = check_alignment({"go.mod": go_mod_text()}, [k8s_group()])

    assert len(results) == 1
    result = results[0]
    assert (result.group, result.check, result.status) == ("kubernetes-client", "alignment", "pass")
    assert result.versions == {
        "k8s.io/api": ("v0.29.0",),
        "k8s.io/apimachinery": ("v0.29.0",),
        "k8s.io/client-go": ("v0.29.0",),
    }


def test_alignment_fails_when_one_group_package_is_bumped_alone() -> None:
    results = check_alignment({"go.mod": go_mod_text(api="v0.29.1")}, [k8s_group()])

    assert len(results) == 1
    result = results[0]
    assert (result.group, result.check, result.status) == ("kubernetes-client", "alignment", "fail")
    assert result.versions["k8s.io/api"] == ("v0.29.1",)
    assert result.versions["k8s.io/apimachinery"] == ("v0.29.0",)
    assert "k8s.io/api" in result.detail
    assert "v0.29.1" in result.detail
    assert "v0.29.0" in result.detail


def test_alignment_fails_when_a_group_package_is_absent_from_every_manifest() -> None:
    group = DependencyGroupConfig(
        name="kubernetes-client",
        packages=("k8s.io/api", "k8s.io/nonexistent"),
        require_aligned=True,
    )

    results = check_alignment({"go.mod": go_mod_text()}, [group])

    assert len(results) == 1
    result = results[0]
    assert result.status == "fail"
    assert result.versions["k8s.io/nonexistent"] == ()
    assert "k8s.io/nonexistent" in result.detail
    assert "absent" in result.detail


def test_alignment_across_two_go_mod_manifests_fails_on_different_versions() -> None:
    manifests = {
        "go.mod": go_mod_text(),
        "sub/go.mod": go_mod_text(api="v0.29.1"),
    }

    results = check_alignment(manifests, [k8s_group()])

    assert len(results) == 1
    result = results[0]
    assert result.status == "fail"
    assert result.versions["k8s.io/api"] == ("v0.29.0", "v0.29.1")


def test_alignment_across_two_identical_go_mod_manifests_passes() -> None:
    manifests = {"go.mod": go_mod_text(), "sub/go.mod": go_mod_text()}

    results = check_alignment(manifests, [k8s_group()])

    assert len(results) == 1
    assert results[0].status == "pass"


def test_alignment_emits_no_result_for_a_group_not_requiring_alignment() -> None:
    group = DependencyGroupConfig(
        name="loose",
        packages=("k8s.io/api",),
        require_aligned=False,
    )

    assert check_alignment({"go.mod": go_mod_text()}, [group]) == []


def test_alignment_reads_package_json_blocks_with_later_blocks_overriding() -> None:
    manifest = package_json(
        dependencies={"zod": "4.6.6"},
        devDependencies={"typescript": "5.6.3"},
        optionalDependencies={"zod": "4.6.7"},
    )
    groups = [
        DependencyGroupConfig(name="zod", packages=("zod",), require_aligned=True),
        DependencyGroupConfig(name="typescript", packages=("typescript",), require_aligned=True),
    ]

    results = check_alignment({"package.json": manifest}, groups)

    assert [(r.group, r.status) for r in results] == [("zod", "pass"), ("typescript", "pass")]
    assert results[0].versions == {"zod": ("4.6.7",)}
    assert results[1].versions == {"typescript": ("5.6.3",)}


# ---------------------------------------------------------------------------
# Alignment over generic manifests and unparsable input
# ---------------------------------------------------------------------------


def cargo_group() -> DependencyGroupConfig:
    return DependencyGroupConfig(name="serde", packages=("serde",), require_aligned=True)


def test_alignment_fails_when_cargo_versions_differ_across_manifests() -> None:
    manifests = {
        "Cargo.toml": '[dependencies]\nserde = "1.0.0"\n',
        "sub/Cargo.toml": '[dependencies]\nserde = "1.0.1"\n',
    }

    results = check_alignment(manifests, [cargo_group()])

    assert len(results) == 1
    assert results[0].status == "fail"
    assert results[0].versions == {"serde": ("1.0.0", "1.0.1")}


def test_alignment_passes_when_generic_manifests_agree() -> None:
    manifests = {
        "Cargo.toml": '[dependencies]\nserde = "1.0.0"\nserde_derive = "1.0.0"\n',
        "sub/Cargo.toml": '[dependencies]\nserde = "1.0.0"\n',
    }

    results = check_alignment(manifests, [cargo_group()])

    assert len(results) == 1
    assert results[0].status == "pass"
    assert results[0].versions == {"serde": ("1.0.0",)}


def test_alignment_reports_unverifiable_when_a_declared_version_cannot_be_parsed() -> None:
    manifests = {"Cargo.toml": '[dependencies]\nserde = { version = "1.0.0", features = ["derive"] }\n'}

    results = check_alignment(manifests, [cargo_group()])

    assert len(results) == 1
    assert results[0].status == "unverifiable"
    assert results[0].versions == {"serde": ()}
    assert "serde" in results[0].detail
    assert "Cargo.toml" in results[0].detail


def test_alignment_reports_unverifiable_when_a_manifest_cannot_be_parsed() -> None:
    manifests = {
        "go.mod": go_mod_text(),
        "package.json": "{ this is not json",
    }

    results = check_alignment(manifests, [k8s_group()])

    assert len(results) == 1
    assert results[0].status == "unverifiable"
    assert results[0].versions["k8s.io/api"] == ("v0.29.0",)
    assert "package.json" in results[0].detail


def test_alignment_definite_failure_outranks_an_unparsable_manifest() -> None:
    manifests = {
        "go.mod": go_mod_text(api="v0.29.1"),
        "package.json": "{ this is not json",
    }

    results = check_alignment(manifests, [k8s_group()])

    assert results[0].status == "fail"


def test_alignment_reads_requirements_style_version_pins() -> None:
    group = DependencyGroupConfig(name="py", packages=("k8s-client",), require_aligned=True)
    manifests = {
        "requirements.txt": "# runtime\nk8s-client==0.29.0\nother==1.0\n",
        "requirements-dev.txt": "k8s-client==0.29.0  # pinned\n",
    }

    results = check_alignment(manifests, [group])

    assert len(results) == 1
    assert results[0].status == "pass"
    assert results[0].versions == {"k8s-client": ("0.29.0",)}


# ---------------------------------------------------------------------------
# Constraint checks (spec §5.3) — npm only
# ---------------------------------------------------------------------------

DSH_ENGINE_RANGE = ">=0.4.0-rc.1 <0.4.1-0"


def dsh_manifest(version: str) -> str:
    return package_json(dependencies={DSH_PKG: version}, engines={"dsh": DSH_ENGINE_RANGE})


def engines_results(manifests: dict[str, str]) -> list[CheckResult]:
    return check_constraints(manifests, [dsh_group()])


def test_engines_passes_when_resolved_version_satisfies_the_range() -> None:
    results = engines_results({"packages/dsh/package.json": dsh_manifest("0.4.0-rc.2")})

    assert len(results) == 1
    result = results[0]
    assert (result.group, result.check, result.status) == ("dsh-host", "engines", "pass")
    assert result.versions == {DSH_PKG: ("0.4.0-rc.2",)}
    assert "packages/dsh/package.json" in result.detail


def test_engines_fails_when_resolved_version_is_outside_the_range() -> None:
    results = engines_results({"packages/dsh/package.json": dsh_manifest("0.4.1-0")})

    assert len(results) == 1
    result = results[0]
    assert (result.check, result.status) == ("engines", "fail")
    assert result.versions == {DSH_PKG: ("0.4.1-0",)}
    assert "0.4.1-0" in result.detail
    assert DSH_ENGINE_RANGE in result.detail


def test_engines_is_unverifiable_when_the_range_is_not_valid_semver() -> None:
    manifest = package_json(dependencies={DSH_PKG: "0.4.0-rc.2"}, engines={"dsh": "not a range"})

    results = engines_results({"packages/dsh/package.json": manifest})

    assert len(results) == 1
    assert (results[0].check, results[0].status) == ("engines", "unverifiable")
    assert "not a range" in results[0].detail


def test_engines_is_unverifiable_when_the_resolved_version_is_not_valid_semver() -> None:
    results = engines_results({"packages/dsh/package.json": dsh_manifest("workspace:*")})

    assert len(results) == 1
    assert (results[0].check, results[0].status) == ("engines", "unverifiable")
    assert "workspace:*" in results[0].detail


def test_engines_is_not_applicable_when_no_manifest_declares_both_key_and_package() -> None:
    # The engine rule has nothing to check for this change request; it neither
    # forces nor blocks a verdict (review finding #6c, spec §5.3).
    manifest = package_json(dependencies={"other": "1.0.0"}, engines={"dsh": DSH_ENGINE_RANGE})

    results = engines_results({"packages/dsh/package.json": manifest})

    assert len(results) == 1
    assert (results[0].check, results[0].status) == ("engines", "not_applicable")
    assert "engines.dsh" in results[0].detail
    assert DSH_PKG in results[0].detail


def test_engines_checks_every_manifest_that_declares_both() -> None:
    manifests = {
        "a/package.json": dsh_manifest("0.4.0-rc.2"),
        "b/package.json": dsh_manifest("0.4.1-0"),
    }

    results = engines_results(manifests)

    assert len(results) == 1
    assert (results[0].check, results[0].status) == ("engines", "fail")
    assert results[0].versions == {DSH_PKG: ("0.4.0-rc.2", "0.4.1-0")}
    assert "b/package.json" in results[0].detail


def test_an_unparsable_package_json_makes_engine_and_peer_checks_unverifiable() -> None:
    results = engines_results({"packages/dsh/package.json": "{ not json"})

    assert sorted((r.check, r.status) for r in results) == [
        ("engines", "unverifiable"),
        ("peer", "unverifiable"),
    ]
    for result in results:
        assert "packages/dsh/package.json" in result.detail


def test_constraints_are_not_evaluated_for_non_npm_manifests() -> None:
    results = check_constraints(
        {"pyproject.toml": '[project]\ndependencies = ["node-semver>=0.9,<1"]\n'},
        [DependencyGroupConfig(name="py", packages=("node-semver",), engines=(("python", "node-semver"),))],
    )

    assert results == []


def zod_manifest(version: str, *, peer: str = "^4.6.0", block: str = "dependencies") -> str:
    return package_json(peerDependencies={"zod": peer}, **{block: {"zod": version}})


def test_peer_passes_when_the_same_manifest_resolves_the_peer_range() -> None:
    results = check_constraints({"package.json": zod_manifest("4.6.6")}, [])

    assert len(results) == 1
    result = results[0]
    assert (result.group, result.check, result.status) == ("", "peer", "pass")
    assert result.versions == {"zod": ("4.6.6",)}


def test_peer_fails_when_the_same_manifest_resolves_outside_the_peer_range() -> None:
    results = check_constraints({"package.json": zod_manifest("5.0.0")}, [])

    assert len(results) == 1
    result = results[0]
    assert (result.check, result.status) == ("peer", "fail")
    assert result.versions == {"zod": ("5.0.0",)}
    assert "^4.6.0" in result.detail


def test_peer_is_unverifiable_when_the_peer_range_is_not_valid_semver() -> None:
    results = check_constraints({"package.json": zod_manifest("4.6.6", peer="not a range")}, [])

    assert len(results) == 1
    assert (results[0].check, results[0].status) == ("peer", "unverifiable")
    assert "not a range" in results[0].detail


def test_peer_is_unverifiable_when_the_resolved_version_is_not_valid_semver() -> None:
    results = check_constraints({"package.json": zod_manifest("latest")}, [])

    assert len(results) == 1
    assert (results[0].check, results[0].status) == ("peer", "unverifiable")
    assert "latest" in results[0].detail


def test_peer_without_a_same_manifest_resolution_emits_no_result() -> None:
    manifest = package_json(peerDependencies={"zod": "^4.6.0"}, dependencies={"other": "1.0.0"})

    assert check_constraints({"package.json": manifest}, []) == []


def test_peer_is_checked_when_resolved_in_dev_dependencies() -> None:
    results = check_constraints({"package.json": zod_manifest("4.6.6", block="devDependencies")}, [])

    assert len(results) == 1
    assert (results[0].check, results[0].status) == ("peer", "pass")


def test_peer_result_is_attributed_to_the_group_declaring_the_package() -> None:
    group = DependencyGroupConfig(name="zod", packages=("zod",), require_aligned=True)
    manifest = package_json(
        peerDependencies={"zod": "^4.6.0", "left-pad": "^1.0.0"},
        dependencies={"zod": "4.6.6", "left-pad": "1.3.0"},
    )

    results = check_constraints({"package.json": manifest}, [group])

    assert sorted((r.group, r.versions["zod" if "zod" in r.versions else "left-pad"]) for r in results) == [
        ("", ("1.3.0",)),
        ("zod", ("4.6.6",)),
    ]


def test_peer_is_unverifiable_when_a_manifest_cannot_be_parsed() -> None:
    results = check_constraints({"package.json": "{ not json"}, [])

    assert len(results) == 1
    assert (results[0].group, results[0].check, results[0].status) == ("", "peer", "unverifiable")
    assert "package.json" in results[0].detail


# ---------------------------------------------------------------------------
# Hostile manifest text must never raise
# ---------------------------------------------------------------------------

RECURSION_BOMB_JSON = '{"a":' * 100000 + "1" + "}" * 100000


def test_alignment_treats_a_recursion_bomb_package_json_as_unparsable() -> None:
    results = check_alignment({"go.mod": go_mod_text(), "package.json": RECURSION_BOMB_JSON}, [k8s_group()])

    assert len(results) == 1
    assert results[0].status == "unverifiable"
    assert "package.json" in results[0].detail


def test_constraints_treat_a_recursion_bomb_package_json_as_unparsable() -> None:
    results = engines_results({"packages/dsh/package.json": RECURSION_BOMB_JSON})

    assert sorted((r.check, r.status) for r in results) == [
        ("engines", "unverifiable"),
        ("peer", "unverifiable"),
    ]

