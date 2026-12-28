# Steward Dependency-Update Compatibility Review — Design Spec

**Date:** 2026-12-28
**Revision:** 1 (revised after final review; see Appendix A)
**Status:** Proposed — awaiting owner approval
**Depends on:** `docs/specs/2026-12-27-steward-design.md` (Revision 31)

## 1. Purpose

Give Steward a bounded way to answer, for a dependency upgrade change request: **"Is this upgrade compatible with this repository, and if not, what must change?"**

The design deliberately does **not** build a release watcher, a registry proxy, or a lockfile generator. Discovery and lockfile generation stay with provider-native tooling (Dependabot, Renovate) or with a human. Steward adds the layer those tools lack: an evidence-based compatibility verdict on the resulting change request.

### 1.1 Motivating cases

| Case | Upstream change | Risk that a version bump alone cannot see |
|---|---|---|
| `drycc/builder` | `k8s.io/api` release | `k8s.io/api`, `apimachinery`, `client-go` must move as an aligned set; removed APIs surface only at compile time |
| `omagents/omagents` `packages/dsh` | `@deepseek-ai/dsh-*` release | 35 pinned packages share one host line; `engines.dsh` and the `zod` pin move with it |

Discovery status at the time of writing: `omagents/omagents` has an in-repo `.github/dependabot.yml` that groups `@deepseek-ai/*`; `drycc/builder` has **no** in-repo Dependabot configuration and no `.github/workflows/`, so dependency change requests for it must come from an external tool or a human before this feature has anything to review. This spec does not add discovery for it.

### 1.2 Non-goals

- No release/tag/registry polling. No new discovery scanner.
- No registry, checksum, or module-proxy egress. The worker stays `--network=none` with the existing model/OSV proxy only.
- No lockfile authoring by a worker. Lockfiles arrive inside the change request.
- No approval or merge. The verdict is a review, never an approval.
- No labelling of third-party change requests. The only provider write is one review comment.
- No change to retro scope. Retro still may only touch `prompts/**` and `docs/**`.
- No semantic-version reasoning as evidence. A verdict cites deterministic check results or concrete findings in the diff — not release notes.

## 2. Position against existing Steward mechanisms

| Concern | Owner | Change in this spec |
|---|---|---|
| Notice that a new version exists | Dependabot / Renovate / human | none |
| Produce manifest + lockfile change | Dependabot / Renovate / human | none |
| Authorize the dependency change request | **new** `dependency_review.authors`, resolved per provider type | additive; does not use `allowed_authors` |
| Classify the change request as a dependency update | **new** deterministic classifier | additive |
| Produce compatibility verdict | **new** `dep-review` ticket kind | additive |
| Read the post-change manifest at the PR head | **new** `SCMProvider.get_file_at_ref` | one read-only method per adapter |
| Repair a failing `steward/` branch | existing `ci-fix` | none; trigger unchanged |
| Platform CI as final gate | unchanged | none |

This keeps the feature inside invariants 1, 2, 3, 5, 6, 7, 8, and 12 of the parent design.

## 3. Configuration

```yaml
dependency_bots:                                # top-level; declared once, referenced by name
  upgrade-bots:
    github: [dependabot[bot], renovate[bot]]
    gitea: [renovate]
    gitlab: [renovate-bot]

repos:
  - url: https://github.com/drycc/builder
    provider: github
    mode: draft-pr
    required_checks: [test]
    review: true
    dependency_review:
      enabled: true
      authors: upgrade-bots                      # reference to a dependency_bots alias
      groups:
        - name: kubernetes-client
          packages: ["k8s.io/api", "k8s.io/apimachinery", "k8s.io/client-go"]
          require_aligned: true

  - url: https://github.com/omagents/omagents
    provider: github
    mode: draft-pr
    required_checks: [test]
    review: true
    dependency_review:
      enabled: true
      authors: upgrade-bots
      post_comment: false                       # Phase 1 default: verdict stored locally only
      max_manifest_paths: 60                    # monorepo: one manifest per package
      groups:
        - name: dsh-host
          packages: ["@deepseek-ai/dsh", "@deepseek-ai/dsh-agent", "@deepseek-ai/dsh-session", "..."]
          require_aligned: true
          engines: { dsh: "@deepseek-ai/dsh" }
```

`dependency_review` is optional and defaults to disabled. When enabled it requires `review: true`; a repo with `dependency_review.enabled: true` and `review: false` fails config validation.

### 3.0 Shared bot directory (`dependency_bots`)

With many repositories, repeating the author list per repo is an operational burden and a silent-drift risk: a repo whose `authors` entry is missing would fall back to no review with no error. To prevent that, author lists are declared once at the top level and referenced by name.

Bot login names are platform-specific (GitHub uses `dependabot[bot]`; the Renovate account name on Gitea or GitLab depends on the deployment), so an entry is keyed by **provider type**, not by provider name:

| Field | Type | Required | Meaning |
|---|---|---|---|
| `<alias>` | mapping | yes | name referenced from `dependency_review.authors`; must match `[a-z0-9][a-z0-9-]*` |
| `<alias>.github` | list[str] | at least one provider key per alias | author logins accepted when the repo's provider `type` is `github` |
| `<alias>.gitea` | list[str] | | same for `gitea` |
| `<alias>.gitlab` | list[str] | | same for `gitlab` |

Resolution rules:

- When classifying a change request, the repository's provider **type** selects the list.
- A repo whose provider type has no list under the referenced alias fails config validation at load time; it does not fall back to no review.
- An alias referenced by no repository is rejected as dead configuration.
- `dependency_review.authors` accepts either an alias name or an inline non-empty list. An inline list is for single-repo deployments; it is validated the same way (non-empty, string entries).

### 3.1 Fields

| Field | Type | Default | Meaning |
|---|---|---|---|
| `enabled` | bool | `false` | opt-in |
| `authors` | str or list[str] | required when `enabled` | alias into `dependency_bots`, or an inline non-empty list |
| `post_comment` | bool | `false` | when `false`, the verdict is stored on the ticket only; when `true`, it is posted as a review comment |
| `groups` | list | `[]` | alignment and constraint rules; see §5.2 and §5.3 |
| `max_manifest_paths` | int | `20` | refuse classification above this many changed manifest paths |
| `max_manifest_bytes` | int | `1048576` | per-file byte cap when reading a manifest at the PR head |

`groups[]` fields:

| Field | Type | Required | Meaning |
|---|---|---|---|
| `name` | str | yes | unique within the repo |
| `packages` | list[str] | yes | exact package identifiers; no globs |
| `require_aligned` | bool | yes, must be `true` | every package must resolve to one version; `false` is rejected because such a group has no meaning |
| `engines` | mapping[str, str] | no | engine key → package name; the engine constraint on that key is checked against the package's resolved version |

`groups[].packages` uses exact identifiers. Globs over package names would make "aligned" ambiguous and the check must be decidable.

### 3.2 Validation rules

- Unknown fields are rejected, as elsewhere in the config loader.
- `dependency_bots` entries follow §3.0, including rejection of unreferenced aliases and of aliases with no list for a referencing repo's provider type.
- `groups[].name` is unique within a repo.
- A package may appear in at most one group.
- `groups[].engines` keys must be strings; values must name a package in the same group's `packages`.
- `max_manifest_paths` and `max_manifest_bytes` are positive integers.

## 4. Classification

Classification runs only for change requests that pass dependency selection (§6): author in the resolved bot list, not a fork, open and not merged. The classifier is deterministic daemon code operating on the changed-path list and the diff.

A change request is a **dependency update** when **every changed path** has a basename that is a recognized manifest or lockfile name at any directory depth.

### 4.1 Recognized files

| Ecosystem | Manifests | Lockfiles |
|---|---|---|
| Go | `go.mod` | `go.sum` |
| npm | `package.json` | `package-lock.json`, `npm-shrinkwrap.json`, `yarn.lock`, `pnpm-lock.yaml` |
| Python | `pyproject.toml`, `requirements*.txt`, `setup.py`, `setup.cfg`, `Pipfile` | `poetry.lock`, `uv.lock`, `Pipfile.lock` |
| Rust | `Cargo.toml` | `Cargo.lock` |
| Java | `pom.xml`, `build.gradle`, `build.gradle.kts` | `gradle.lockfile` |

Rules:

- `package.json` counts as a manifest only when the change is confined to the `dependencies`, `devDependencies`, `optionalDependencies`, `peerDependencies`, `engines`, or `overrides` blocks. A `package.json` diff touching `scripts`, `exports`, or `bin` is not a pure dependency update and yields `mixed`.
- GitHub Actions and Gitea Actions workflow files (`.github/workflows/**`, `.gitea/workflows/**`) are never manifests. A bot PR that updates only workflow files is `not-dependency`.
- A manifest whose diff is binary is `unreviewable`.

### 4.2 Outcomes

| Outcome | Meaning | Downstream |
|---|---|---|
| `dependency` | every changed path is a manifest or lockfile | `dep-review` |
| `mixed` | manifest/lockfile changed and other paths changed, or a `package.json` change left the dependency blocks | `dep-review`; the verdict covers the whole diff |
| `not-dependency` | no manifest or lockfile changed | no `dep-review`; the change request is subject to existing review rules only |
| `unreviewable` | changed manifest paths exceed `max_manifest_paths`, or a manifest diff is binary | `dep-review` ticket records verdict `unverifiable` and ends `done`; one notice comment when `post_comment` is `true`. It is deliberately not `needs_human`: a human has nothing to reset, and a terminal `needs_human` would block every later head of the same change request |

`mixed` is handled by `dep-review` so that a source change that accompanies an upgrade is judged together with the manifest change. It does not route to ordinary review, because the bot authors in `dependency_review.authors` are not in `allowed_authors` and ordinary review would not select them.

## 5. Verdict model

### 5.1 Evidence, not opinion

The worker receives the manifest and lockfile diffs, the source diff when the classification is `mixed`, the deterministic check results, and repository guidance. It does not receive release notes. Revision 1 provides no mechanism to include them; release notes are not evidence.

A verdict is one of:

| Verdict | Required evidence |
|---|---|
| `compatible` | every deterministic check passed and the diff review found no concrete objection |
| `incompatible` | at least one deterministic check failed, or the diff review found a concrete objection: a removed or renamed symbol still referenced, a changed signature at a call site, or a lockfile that disagrees with the manifest |
| `unverifiable` | the diff was truncated, a manifest could not be read at the head, or the change is too large to reason about |

A failed deterministic check forces `incompatible`; the worker cannot override it. The verdict is a review. It never maps to `approve`.

### 5.2 Alignment checks

A group with `require_aligned: true` is evaluated by daemon code:

1. For each changed manifest path, read the file content at the PR head via `get_file_at_ref` (bounded by `max_manifest_bytes`).
2. For each package in `groups[].packages`, collect the version declared in each changed manifest in which it appears. For Go, the `// indirect` annotation is ignored; only the version is compared.
3. The group passes when every package appears in at least one changed manifest and the union of collected versions contains exactly one value.
4. The group fails otherwise. The finding names each package with each version found, or states that a package is absent.

Reading the full file is required because a diff shows only changed lines: when one member of a group is bumped and the others are not, the unchanged members' versions do not appear in the diff at all.

### 5.3 Constraint checks

Constraint checks are deterministic, performed by daemon code before the worker runs, and passed to the worker as facts.

| Check | Rule |
|---|---|
| engine | for each `groups[].engines` entry `{key: package}`, the manifest's `engines[key]` range must be satisfied by `package`'s resolved version in the same manifest |
| peer | for each `peerDependencies[P]` in a changed manifest, if the same manifest declares `P` in `dependencies`, `devDependencies`, or `optionalDependencies`, the resolved version must satisfy the peer range |

npm ranges are evaluated with node-semver semantics including the prerelease-tag rule, and the implementation pins one semver library so that prerelease comparisons such as `>=0.4.0-rc.1 <0.4.1-0` are reproducible. Go modules declare exact versions, so only alignment applies. Python, Rust, and Java manifests receive alignment checks only in Revision 1; range semantics for those ecosystems are out of scope.

An `engines` entry for which no changed manifest declares both the engine key and the package is reported `not_applicable`: the rule had nothing to check for this change request, and the result neither forces nor blocks a verdict. A `check` result is therefore one of `pass`, `fail`, `unverifiable`, `not_applicable`.

Peer checks cover only the repository's own manifests. Transitive peer dependencies declared inside a dependency's own manifest are not checked.

## 6. Execution flow

### 6.1 Selection and classification

A dedicated scanner `scan_dependency_reviews` runs beside the existing review scanner:

1. For each repo with `dependency_review.enabled: true` and `mode: draft-pr`, list open, unmerged change requests whose head is not already covered by a terminal `dep-review` ticket or a `steward:dep-review` marker.
2. Exclude forks and change requests whose author is not in the resolved bot list for the repo's provider type.
3. Classify per §4 using `get_change_request_files` and `get_change_request_diff`.
4. `dependency`, `mixed`, and `unreviewable` create a `dep-review` ticket. `not-dependency` creates no ticket; the change request remains subject to the existing review rules, which do not select bot authors unless they are also in `allowed_authors`.

In `observe` mode no ticket is created; the scan reports candidates only, as the other scanners do.

`allowed_authors` is not consulted for `dep-review`, and bot accounts must not be added to it. The bot list authorizes a read-only verdict and one comment; `allowed_authors` authorizes ordinary review of arbitrary diffs. Keeping them separate keeps a misconfigured bot entry from granting review authority, and keeps a human reviewer list free of machine accounts.

### 6.2 Work keys and state

| Situation | Work key |
|---|---|
| Any `dep-review` for one head | `dep-review:<repo_key>:<cr_number>:<head_sha>` |

The key is stable for retries. A new head produces a new key; the previous ticket ends `superseded`.

State transitions are the same as for `review`: `done` after the verdict is recorded (and posted, when `post_comment` is `true`), `needs_human` when publication fails permanently, `superseded` when the head moved before publication.

### 6.3 Publication

The verdict is published by a new `Publisher.finalize_dep_review`. It reuses the review publication core — fresh head re-read, sanitizer, fixed-point marker stripping and assertion, quick-action neutralization — under a validation operation `dep-review` with these checks: repo enabled, author in the resolved bot list, `is_fork == false`, open and unmerged, head equal to the ticket's head, and no existing marker for this head. It does not require a `steward/` branch or a published head, because bot change requests are never on `steward/` branches and are never published by Steward.

The comment ends with `<!-- steward:dep-review head=<sha> verdict=<verdict> -->`.

`dep-review` performs exactly one provider write: this comment. It never adds or removes labels, including `steward:needs-human`. A `dep-review` ticket never sets `notification_pending`, and the notification retry path skips it. `unverifiable` and `unreviewable` are recorded on the local ticket and, when `post_comment` is `true`, stated in the comment.

GitHub enforces the review `commit_id` server-side; a moved head is a `422` and the ticket ends `needs_human` without a stale post. Gitea and GitLab have no such enforcement, so `finalize_dep_review` re-reads the head before posting and ends `superseded` when it moved.

### 6.4 Repair

Revision 1 adds no repair trigger. The existing `ci-fix` path continues to repair `steward/` branches whose platform CI fails; its trigger is a failing check run, not a review verdict. An `incompatible` verdict on a `steward/` branch whose CI passes does not schedule a repair. Whether it should is left to a future revision once there is evidence that the case occurs.

This also means Revision 1 has no repair path for bot change requests, by design: Steward does not push to branches it did not publish.

### 6.5 Lockfiles

Lockfiles are read, never authored. Revision 1 extends the existing lockfile rejection in `validate_patch_for_publication` from `security` tickets only to also cover `ci-fix`, so that a `ci-fix` worker cannot push a fabricated `go.sum` or `package-lock.json`. The worker runs without network and cannot compute correct checksums; any lockfile it produces would be invented. `security.allow_lockfile_changes` keeps its existing meaning for security tickets.

## 7. Safety and invariants

| Parent invariant | How this design satisfies it |
|---|---|
| 1 untrusted worker, trusted publisher | worker sees only diff, manifest text, and check facts; only the daemon posts |
| 2 no host Git in worker checkouts | unchanged; no Git is involved in classification or verdict |
| 3 default-deny execution environment | unchanged; no new egress, env, or proxy token |
| 5 authorization at selection and publication | bot list checked at scan and again in `finalize_dep_review`; forks excluded |
| 6 fail-closed publication validator | fresh head, author, fork, and marker checks before the comment |
| 7 draft only, human merge | verdict is a review; never `approve`; never a merge |
| 8 deterministic idempotency | stable work key per head; marker dedup; head moved → `superseded` |
| 12 outbound content is sanitized | comment passes the existing sanitizer, marker assertion, and quick-action neutralization |

Manifest text read at the PR head is untrusted input. It is parsed defensively, size-bounded, and never executed.

A bot login is a string supplied by the provider. On GitHub, `[bot]` suffixes are reserved for GitHub Apps; on Gitea and GitLab an administrator could register a matching name. The consequence of a spoofed bot author is one advisory comment on the spoofed change request and one model call, not a write to any branch or label. Operators should reserve bot account names on those platforms.

Renovate must be configured in same-repository mode. In fork mode its change requests have `is_fork == true` and are excluded like any other fork.

## 8. Observability

- The `dep-review` ticket payload records `classification`, `verdict`, `check_results`, `manifest_paths`, and `constraints`.
- `steward ticket list` shows `dep-review` rows with verdict and head.
- The marker makes recovery idempotent: after a crash between the provider write and the local `done` transition, `list_change_request_reviews` finds the marker and the reconciler closes the ticket.
- The three provider adapters extend their review marker recognition from `steward:review head=` to `steward:(review|dep-review) head=` and surface `kind` and `verdict` in the returned review records, so that the existing recovery path works for both kinds.

## 9. Rollout

| Phase | Behaviour | Exit criterion |
|---|---|---|
| 0 | classifier, `get_file_at_ref`, alignment and constraint checks, `dependency_bots` validation; unit-tested; `enabled` defaults to `false` | unit and contract tests green for all three adapters |
| 1 | `scan_dependency_reviews` and `finalize_dep_review` with `post_comment: false`: verdict computed and stored on the ticket, nothing posted | verdicts on recorded change-request fixtures match a hand-labelled set; no provider writes observed in a full local run |
| 2 | `post_comment: true` on `drycc/builder` and `omagents/omagents` | Phase 2 precondition: `steward doctor` confirms each target repo's `required_checks` are produced by platform CI. Owner reviews a sample of posted verdicts |
| 3 | deferred | a future revision decides whether an `incompatible` verdict on a passing `steward/` branch should schedule a repair |

Phase 3 is not implemented in Revision 1.

## 10. Acceptance tests

1. `go.mod` raising one of three `require_aligned` packages is classified `dependency`, the alignment check fails, and the verdict is `incompatible`.
2. `go.mod` raising all three together is `compatible` when no other check fails.
3. A `package.json` diff raising `@deepseek-ai/dsh` beyond `engines.dsh` fails the engine check and is `incompatible`.
4. A `package.json` diff raising `@deepseek-ai/*` together with `engines.dsh` and `zod` passes alignment and engine checks.
5. A diff touching `src/` and `go.mod` is `mixed` and produces a verdict covering both.
6. A diff touching only `src/` is `not-dependency` and creates no `dep-review` ticket.
7. A diff touching only `.github/workflows/ci.yml` is `not-dependency`.
8. A change request from an author not in the resolved bot list is never classified and never receives a `dep-review` comment.
9. A fork change request is never classified.
10. A lockfile-only change with no manifest change is classified `dependency`, short-circuits without a model call, and records `unverifiable`.
11. A `ci-fix` patch containing `go.sum` is rejected by `validate_patch_for_publication`.
12. `dependency_review.enabled: true` with `review: false` fails config validation.
13. A repo referencing an alias with no list for its provider type fails config validation; an unreferenced alias fails config validation.
14. `post_comment: false` produces no provider write in any path, including `unreviewable`.
15. No `dep-review` path adds or removes a label on the change request.
16. Posting twice for the same head produces one comment: the second attempt finds the marker and ends `done` without writing.
17. A moved head before publication: Gitea and GitLab end `superseded` without posting; GitHub ends `needs_human` on `422` without posting.
18. A manifest read that exceeds `max_manifest_bytes` is `unverifiable`.
19. `scan_dependency_reviews` in `observe` mode creates no ticket and makes no provider write.
20. A change request whose author is in `allowed_authors` but not in the bot list receives no `dep-review`.

## 11. Open questions

1. **Resolved.** Whether `mixed` needs a dedicated prompt: Revision 1 reuses `prompts/dep_review.md` with the classification and manifest path list passed as context. Phase 1 data decides whether a separate prompt is warranted.
2. **Resolved.** Whether to include a suggested next version in an `incompatible` verdict: omitted in Revision 1. The verdict names the failing check or finding; proposing a version would require registry access this spec does not add.
3. **Resolved.** Whether the bot author list is per-repo or shared: shared top-level `dependency_bots`, keyed by provider type (§3.0).
4. **Open.** Whether a registry and checksum proxy should replace the lockfile-rejection rule in §6.5. Deferred to an independent spec revision with its own threat model.
5. **Open.** Whether an `incompatible` verdict on a passing `steward/` branch should schedule a repair (§6.4, Phase 3).

## 12. Documentation and implementation impact

On approval, in one change set:

- `docs/specs/2026-12-27-steward-design.md`: Revision 32 — §10 adds the `dep-review` work key and status transitions; §12 links this spec; §1 capability list gains dependency-update compatibility review.
- `docs/plans/2026-12-27-steward-implementation.md`: one task for Phase 0/1 (classifier, `get_file_at_ref` on three adapters, checks, config, scanner, publisher, prompt, tests) and one for Phase 2 (flip `post_comment` on two repos, record evidence).
- `config/steward.example.yaml`: `dependency_bots` block and the two `dependency_review` repo blocks from §3.
- `prompts/dep_review.md`: same untrusted-data preamble as `prompts/pr_review.md`; verdict schema; explicit instruction that check results are facts and release notes are not evidence.
- `src/steward/scan.py`, `publish.py`, `validation.py`, `orchestrator.py`, `state.py`, `config.py`, `providers/*.py`: as described above.
- Five READMEs and five website topic pages: new configuration block, new behaviour, and the statement that verdicts are advisory and never approve.

## Appendix A — Changes after final review

| § | Finding | Correction |
|---|---|---|
| 1.1 | Claimed both motivating repos already have discovery; `drycc/builder` has no Dependabot config | stated the actual status; discovery stays out of scope |
| 2, 4, 6.1 | Routing bot PRs through `scan_reviews` would require adding bots to `allowed_authors` | dedicated `scan_dependency_reviews`; bot list is the authorization; `allowed_authors` untouched |
| 3.0 | Field table and rules were missing | added |
| 3.1 | `groups[].paths` / `manifests` undefined and redundant | removed; alignment defined over changed manifests |
| 4 | Condition 3 wording was garbled | basename match at any depth; workflow files excluded; `package.json` block rule |
| 5.1 | Release-notes inclusion had no configuration | removed |
| 5.2 | Alignment could not be computed from a diff | added `SCMProvider.get_file_at_ref` and `max_manifest_bytes` |
| 5.3 | Worker/daemon contradiction; no engine-to-package rule; semver semantics unspecified | daemon-only; `groups[].engines` mapping; node-semver with pinned library |
| 6.2, 6.4 | Claimed verdict triggers repair; existing `ci-fix` is CI-failure-triggered | no new trigger; Phase 3 deferred |
| 6.3 | Marker not recognized by adapters; `finalize_review` trust rules do not fit | new `finalize_dep_review`; adapter marker regex extended |
| 6.5 | Claimed existing lockfile guard covers `ci-fix`; it covers `security` only | extend rejection to `ci-fix` |
| 7 | "Only a review comment" was false via `needs_human` labelling | dep-review never labels; notification retry skips it |
| 9 | Phase 1 dry mode had no switch | `post_comment` field, default `false` |
| 10 | Tests for the above | added 7, 12–20 |
| 11 | Items 1–2 resolved but not marked | marked |
