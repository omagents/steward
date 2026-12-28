"""Dependency-review classifier and deterministic checks.

Implements the classification rules (§4), alignment checks (§5.2), and
constraint checks (§5.3) of ``docs/specs/2026-12-28-dependency-review-design.md``.

Everything here is deterministic daemon code operating on untrusted text
read at the change-request head. Manifest text is parsed defensively and is
never executed.
"""
from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import PurePosixPath
from typing import Mapping, NamedTuple, Sequence

import nodesemver

from steward.config import DependencyGroupConfig

# §4.1 recognised files, matched by basename at any directory depth.
MANIFEST_BASENAMES: frozenset[str] = frozenset(
    {
        "go.mod",
        "package.json",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "Pipfile",
        "Cargo.toml",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
    }
)
MANIFEST_PATTERNS: tuple[str, ...] = ("requirements*.txt",)
LOCKFILE_BASENAMES: frozenset[str] = frozenset(
    {
        "go.sum",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "poetry.lock",
        "uv.lock",
        "Pipfile.lock",
        "Cargo.lock",
        "gradle.lockfile",
    }
)
# GitHub Actions and Gitea Actions workflow files are never dependency files.
WORKFLOW_PREFIXES: tuple[str, ...] = (".github/workflows/", ".gitea/workflows/")

# Upper bound on how many paths a classification reason names explicitly.
_REASON_PATH_LIMIT = 10


# ---------------------------------------------------------------------------
# Classification (spec §4)
# ---------------------------------------------------------------------------


class Classification(str, Enum):
    DEPENDENCY = "dependency"
    MIXED = "mixed"
    NOT_DEPENDENCY = "not-dependency"
    UNREVIEWABLE = "unreviewable"


@dataclass(frozen=True)
class ClassificationResult:
    classification: Classification
    manifest_paths: tuple[str, ...]
    reason: str = ""


def _basename(path: str) -> str:
    return PurePosixPath(path).name


def _is_workflow_path(path: str) -> bool:
    return path.startswith(WORKFLOW_PREFIXES)


def is_manifest_path(path: str) -> bool:
    """True when ``path`` is a recognised manifest (never a lockfile)."""
    if _is_workflow_path(path):
        return False
    base = _basename(path)
    if base in MANIFEST_BASENAMES:
        return True
    return any(fnmatch.fnmatchcase(base, pattern) for pattern in MANIFEST_PATTERNS)


def is_lockfile_path(path: str) -> bool:
    """True when ``path`` is a recognised lockfile."""
    return not _is_workflow_path(path) and _basename(path) in LOCKFILE_BASENAMES


def _describe_paths(paths: Sequence[str]) -> str:
    shown = ", ".join(paths[:_REASON_PATH_LIMIT])
    hidden = len(paths) - _REASON_PATH_LIMIT
    if hidden > 0:
        shown += f", ... and {hidden} more"
    return shown


def _package_json_confined(path: str, manifest_paths_diff: Mapping[str, bool] | None) -> bool:
    if manifest_paths_diff is None:
        return False
    return manifest_paths_diff.get(path) is True


def classify_change_request(
    changed_paths: Sequence[str],
    *,
    manifest_paths_diff: Mapping[str, bool] | None = None,
    max_manifest_paths: int = 20,
) -> ClassificationResult:
    """Classify a change request from its changed paths (spec §4).

    ``manifest_paths_diff`` maps a changed ``package.json`` path to ``True``
    when its diff stays inside the dependency blocks; a missing entry, or a
    missing mapping, counts as not confined.
    """
    paths = list(dict.fromkeys(changed_paths))
    manifests = sorted(path for path in paths if is_manifest_path(path))
    lockfiles = [path for path in paths if is_lockfile_path(path)]
    other = [path for path in paths if not is_manifest_path(path) and not is_lockfile_path(path)]

    if len(manifests) > max_manifest_paths:
        return ClassificationResult(
            Classification.UNREVIEWABLE,
            tuple(manifests),
            f"{len(manifests)} changed manifest paths exceed max_manifest_paths={max_manifest_paths}",
        )

    if not manifests and not lockfiles:
        return ClassificationResult(
            Classification.NOT_DEPENDENCY,
            (),
            "no manifest or lockfile among the changed paths",
        )

    unconfined = [
        path
        for path in manifests
        if _basename(path) == "package.json" and not _package_json_confined(path, manifest_paths_diff)
    ]
    if other or unconfined:
        reasons: list[str] = []
        if other:
            reasons.append(f"non-dependency paths changed: {_describe_paths(other)}")
        if unconfined:
            reasons.append(
                f"package.json changes not confined to dependency blocks: {_describe_paths(unconfined)}"
            )
        return ClassificationResult(Classification.MIXED, tuple(manifests), "; ".join(reasons))

    return ClassificationResult(
        Classification.DEPENDENCY,
        tuple(manifests),
        "every changed path is a manifest or lockfile",
    )


# ---------------------------------------------------------------------------
# Manifest parsing (spec §5.2 step 2)
# ---------------------------------------------------------------------------

# Marker for "package not declared in this manifest"; distinct from ``None``,
# which means "declared without a parseable version".
_MISSING = object()
_NPM_DEPENDENCY_BLOCKS: tuple[str, ...] = ("dependencies", "devDependencies", "optionalDependencies")

# Generic line-based manifests (Cargo.toml, pyproject.toml, requirements*.txt,
# setup.cfg, Pipfile, ...): ``name op version`` anchored at the start of a line.
_GENERIC_NAME = r"[A-Za-z0-9._/@+-]"
_GENERIC_KEY_RE = re.compile(
    rf'^\s*["\']?(?P<name>{_GENERIC_NAME}+)["\']?(?:\[[^\]]*\])?'
    r"\s*(?P<op>===|==|!=|>=|<=|~=|[:=])\s*(?P<rest>.*)$"
)
_GENERIC_VERSION_RE = re.compile(r'^["\']?(?P<version>[A-Za-z0-9._+*^~-]+)')


@dataclass(frozen=True)
class CheckResult:
    group: str
    check: str
    status: str
    detail: str
    versions: dict[str, tuple[str, ...]]


def parse_go_mod(text: str) -> dict[str, str]:
    """Return ``module path -> version`` for every ``require`` entry.

    Both the single-line form (``require x v1``) and the block form
    (``require (`` ... ``)``) are read. ``// indirect`` annotations are
    ignored, and the ``module``, ``go``, ``replace``, ``exclude``, and
    ``retract`` directives never produce entries.
    """
    modules: dict[str, str] = {}
    in_block = False
    for raw_line in text.splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        if in_block:
            if line == ")":
                in_block = False
                continue
            fields = line.split()
            if len(fields) >= 2:
                modules[fields[0]] = fields[1]
            continue
        if line == "require":
            in_block = True
            continue
        if line.startswith("require "):
            fields = line.split()
            if fields[1] == "(":
                in_block = True
            elif len(fields) >= 3:
                modules[fields[1]] = fields[2]
    return modules


def _load_package_json(text: str) -> dict | None:
    """Return the parsed JSON object, or ``None`` when it cannot be read.

    Deeply nested input raises ``RecursionError`` in the stdlib decoder;
    both failures mean the manifest is unparseable, never a crash.
    """
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _npm_resolved_versions(data: Mapping[str, object]) -> dict[str, str | None]:
    """Merge the npm dependency blocks; later blocks override earlier ones.

    A declared version that is not a string maps to ``None``.
    """
    merged: dict[str, str | None] = {}
    for block in _NPM_DEPENDENCY_BLOCKS:
        entries = data.get(block)
        if not isinstance(entries, dict):
            continue
        for name, version in entries.items():
            merged[name] = version if isinstance(version, str) else None
    return merged


def _parse_package_json(text: str) -> dict[str, str | None] | None:
    """Return ``package -> version`` for a ``package.json``, or ``None``."""
    data = _load_package_json(text)
    if data is None:
        return None
    return _npm_resolved_versions(data)


def _parse_generic_manifest(text: str) -> dict[str, str | None]:
    """Return ``package -> version`` from line-based manifests.

    A package is present when a line starts with its name followed by an
    operator (``==``, ``>=``, ``=``, ``:``, ...). A present package whose
    version is not a plain token (for example a Cargo inline table) maps to
    ``None`` so the caller reports it as unverifiable.
    """
    declared: dict[str, str | None] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        key = _GENERIC_KEY_RE.match(line)
        if key is None:
            continue
        name = key.group("name")
        version_match = _GENERIC_VERSION_RE.match(key.group("rest"))
        version = version_match.group("version") if version_match else None
        if name in declared and version is not None and declared[name] is None:
            continue
        declared[name] = version
    return declared


def _parse_manifest(path: str, text: str) -> dict[str, str | None] | None:
    """Parse one manifest into ``package -> version``.

    Returns ``None`` when the manifest could not be parsed at all (invalid
    JSON); values of ``None`` mean the package is declared without a
    parseable version.
    """
    base = _basename(path)
    if base == "go.mod":
        return dict(parse_go_mod(text))
    if base == "package.json":
        return _parse_package_json(text)
    return _parse_generic_manifest(text)


def check_alignment(
    manifests: Mapping[str, str],
    groups: Sequence[DependencyGroupConfig],
) -> list[CheckResult]:
    """Evaluate every group with ``require_aligned`` (spec §5.2).

    ``manifests`` maps each changed manifest path to its full text at the
    change-request head. A group passes when every package appears in at
    least one manifest and the union of the versions collected for all of
    its packages contains exactly one value.
    """
    parsed = {path: _parse_manifest(path, text) for path, text in manifests.items()}
    results: list[CheckResult] = []
    for group in groups:
        if not group.require_aligned:
            continue
        results.append(_check_group_alignment(group, parsed))
    return results


def _check_group_alignment(
    group: DependencyGroupConfig,
    parsed: Mapping[str, dict[str, str | None] | None],
) -> CheckResult:
    versions: dict[str, set[str]] = {}
    unknown: dict[str, list[str]] = {}
    group_versions: set[str] = set()
    for package in group.packages:
        found: set[str] = set()
        for path, declared in parsed.items():
            if declared is None:
                unknown.setdefault(package, []).append(f"{path} could not be parsed")
                continue
            version = declared.get(package, _MISSING)
            if version is _MISSING:
                continue
            if version is None:
                unknown.setdefault(package, []).append(f"{path} declares {package} without a parseable version")
                continue
            found.add(version)
        versions[package] = found
        group_versions |= found

    # §5.2 step 3: every package must appear, and the union of all collected
    # versions must hold exactly one value. A definite misalignment or an
    # absent package outranks an unknown; unknown otherwise blocks a pass.
    declared_versions = {package: tuple(sorted(found)) for package, found in versions.items()}
    absent = [package for package, found in versions.items() if not found and package not in unknown]
    if absent or len(group_versions) > 1:
        status = "fail"
    elif unknown:
        status = "unverifiable"
    else:
        status = "pass"

    parts: list[str] = []
    for package in group.packages:
        found = declared_versions[package]
        if len(found) > 1:
            parts.append(f"{package}: {', '.join(found)}")
        elif not found and package in unknown:
            parts.append(f"{package}: version unknown ({'; '.join(unknown[package])})")
        elif not found:
            parts.append(f"{package}: absent from every changed manifest")
        elif package in unknown:
            parts.append(f"{package}: {found[0]} (version unknown in: {'; '.join(unknown[package])})")
        else:
            parts.append(f"{package}: {found[0]}")
    detail = "; ".join(parts)
    if status == "fail":
        detail = f"group {group.name} is not aligned: {detail}"
    elif status == "unverifiable":
        detail = f"group {group.name} could not be verified: {detail}"
    return CheckResult(group.name, "alignment", status, detail, declared_versions)


# ---------------------------------------------------------------------------
# Constraint checks (spec §5.3) — npm only
# ---------------------------------------------------------------------------


def _satisfies(version: object, range_: object) -> tuple[bool | None, str]:
    """Evaluate an npm version against a range with node-semver semantics.

    Returns ``(satisfied, "")`` for a definite answer, or ``(None, why)``
    when either side is not valid semver and no answer can be given.
    """
    if not isinstance(range_, str):
        return None, f"range {range_!r} is not a string"
    if not isinstance(version, str):
        return None, f"version {version!r} is not a string"
    if nodesemver.valid_range(range_, loose=False) is None:
        return None, f"range {range_!r} is not a valid semver range"
    try:
        return bool(nodesemver.satisfies(version, range_)), ""
    except ValueError:
        return None, f"version {version!r} is not a valid semver version"


def _declared_version_text(version: object) -> str:
    return version if isinstance(version, str) else json.dumps(version)


class _Evaluation(NamedTuple):
    path: str
    version: str
    range: str
    satisfied: bool | None
    why: str


def _check_engines(
    group: DependencyGroupConfig,
    key: str,
    package: str,
    package_jsons: Sequence[tuple[str, dict | None]],
) -> CheckResult:
    evaluations: list[_Evaluation] = []
    unparsable: list[str] = []
    versions: set[str] = set()
    for path, data in package_jsons:
        if data is None:
            unparsable.append(f"{path} could not be parsed")
            continue
        engines = data.get("engines")
        resolved = _npm_resolved_versions(data)
        if not isinstance(engines, dict) or key not in engines or package not in resolved:
            continue
        version = _declared_version_text(resolved[package])
        versions.add(version)
        satisfied, why = _satisfies(resolved[package], engines[key])
        evaluations.append(_Evaluation(path, version, _declared_version_text(engines[key]), satisfied, why))

    parts: list[str] = []
    if evaluations:
        for evaluation in evaluations:
            if evaluation.satisfied is None:
                parts.append(f"{evaluation.path}: {evaluation.why}")
            elif evaluation.satisfied:
                parts.append(
                    f"{evaluation.path}: {package} {evaluation.version} "
                    f"satisfies engines.{key} {evaluation.range!r}"
                )
            else:
                parts.append(
                    f"{evaluation.path}: {package} {evaluation.version} "
                    f"does not satisfy engines.{key} {evaluation.range!r}"
                )
    else:
        parts.append(f"no changed package.json declares both engines.{key} and {package}")
    parts.extend(unparsable)

    if any(evaluation.satisfied is False for evaluation in evaluations):
        status = "fail"
    elif not evaluations and not unparsable:
        # No changed manifest declares both the engine key and the package: the
        # rule has nothing to check for this change request. Neither forces
        # nor blocks a verdict (spec §5.3).
        status = "not_applicable"
    elif unparsable or any(evaluation.satisfied is None for evaluation in evaluations):
        status = "unverifiable"
    else:
        status = "pass"
    return CheckResult(group.name, "engines", status, "; ".join(parts), {package: tuple(sorted(versions))})


def _check_peers(
    path: str,
    data: dict | None,
    groups: Sequence[DependencyGroupConfig],
) -> list[CheckResult]:
    if data is None:
        return [
            CheckResult(
                "",
                "peer",
                "unverifiable",
                f"{path} could not be parsed as package.json; peer dependencies were not checked",
                {},
            )
        ]
    peer_dependencies = data.get("peerDependencies")
    if not isinstance(peer_dependencies, dict):
        return []
    resolved = _npm_resolved_versions(data)
    results: list[CheckResult] = []
    for name, peer_range in peer_dependencies.items():
        if name not in resolved:
            continue
        version = resolved[name]
        version_text = _declared_version_text(version)
        satisfied, why = _satisfies(version, peer_range)
        group_name = next((group.name for group in groups if name in group.packages), "")
        if satisfied is None:
            status, detail = "unverifiable", why
        elif satisfied:
            status, detail = "pass", f"{name} {version_text} satisfies peer range {peer_range!r}"
        else:
            status, detail = "fail", f"{name} {version_text} does not satisfy peer range {peer_range!r}"
        results.append(CheckResult(group_name, "peer", status, detail, {name: (version_text,)}))
    return results


def check_constraints(
    manifests: Mapping[str, str],
    groups: Sequence[DependencyGroupConfig],
) -> list[CheckResult]:
    """Evaluate engine and peer constraints for changed npm manifests.

    ``engines`` entries are checked per group across every changed
    ``package.json`` that declares both the engine key and the package.
    Peer ranges are checked per manifest, only when the same manifest also
    declares the peer in its dependency blocks. Other ecosystems receive
    no constraint checks: when no ``package.json`` changed, nothing is
    evaluated and nothing is reported.
    """
    package_jsons = [
        (path, _load_package_json(text))
        for path, text in sorted(manifests.items())
        if _basename(path) == "package.json"
    ]
    if not package_jsons:
        return []
    results: list[CheckResult] = []
    for group in groups:
        for key, package in group.engines:
            results.append(_check_engines(group, key, package, package_jsons))
    for path, data in package_jsons:
        results.extend(_check_peers(path, data, groups))
    return results
