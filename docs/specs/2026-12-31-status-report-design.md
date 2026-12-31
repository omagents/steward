# Steward Status Report — Design Spec

**Date:** 2026-12-31
**Revision:** 2 (revised after review; see Appendix B)
**Status:** Proposed — awaiting owner approval
**Depends on:** `docs/specs/2026-12-27-steward-design.md` (Revision 33), `docs/specs/2026-12-28-dependency-review-design.md` (Revision 1)

## 1. Purpose

Steward has no inbound interface and no UI. Its external effects are visible on the platform (labels, draft change requests, review comments), which works for one repository but not for many repositories across organizations: the operator cannot see at a glance which repositories have active work, which have something waiting for a human, or whether scanning is healthy.

This spec adds an **outbound status report**: Steward rewrites one overview issue per configured status repository when the reportable state changes, and opens one tracking issue per item that needs a human, closing it when the item no longer does. It adds no inbound port, no web UI, and no new credential class. It reuses the existing sanitized outbound write path and the fail-closed validator.

## 2. Non-goals

- No inbound interface of any kind (no HTTP server, no metrics port, no web UI).
- No chat or webhook delivery in Revision 2. The report is rendered as structured data first; a chat sink can be added later behind the egress proxy allowlist.
- No change to how work is selected, authorized, or published for target repositories.
- No writes to target repositories from this feature. The only writes go to status repositories.
- No change to retro scope.

## 3. Configuration

Follows the `dependency_bots` pattern of a top-level directory of named entries referenced by name, with one deliberate difference: a status repository is a specific repository instance, so each entry names the provider by **name** (`providers[].name`, as `repos[]` does), not by provider type as `dependency_bots` does.

```yaml
status_reports:
  drycc-status:
    provider: github                              # provider name, as in repos[]
    repo: https://github.com/drycc/steward-status
    issue_title: Steward status                   # default
    min_interval_seconds: 300                     # minimum time between overview rewrites

repos:
  - url: https://github.com/drycc/steward-status
    provider: github
    mode: draft-pr                                # authorizes writes; no required_checks or podman needed (see below)
  - url: https://github.com/drycc/builder
    provider: github
    mode: observe
    status_report: drycc-status                   # where this repository is reported
```

| Field | Type | Default | Meaning |
|---|---|---|---|
| `status_reports.<alias>.provider` | str | required | provider name from `providers` |
| `status_reports.<alias>.repo` | str | required | URL of the status repository |
| `status_reports.<alias>.issue_title` | str | `Steward status` | exact title of the overview issue; non-empty, single line, at most 200 characters, no Steward marker |
| `status_reports.<alias>.min_interval_seconds` | int | `300` | positive; minimum interval between overview rewrites |
| `repos[].status_report` | str | absent | alias into `status_reports`; absent means the repository is not reported |

A repository is identified by its normalized `repo_key` (`provider:host/path`, as `RepoConfig.key` computes it), never by raw URL comparison.

Validation rules (fail-closed, at load time):

- Alias names match `[a-z0-9][a-z0-9-]*`.
- Every alias names a provider that exists in `providers`, and its `(repo, provider)` matches exactly one entry in `repos` by `repo_key`; that entry must be in `draft-pr` mode. A status repository in `observe` mode cannot receive reports.
- A status repository **never runs workers**, so it is exempt from the `draft-pr` requirements that exist for worker safety (`required_checks`, `agent.sandbox: podman`). It must not carry maintenance settings: `review: true`, `janitor: true`, a non-empty `security.ecosystem`, or `dependency_review.enabled: true` on a status repository is rejected.
- A status repository must not reference an alias (`status_report` on a status repository is rejected), which rules out self- and cyclic reporting.
- A repository referencing an alias must have the same `provider` name as the alias. Cross-provider reporting would move issue titles and links from one platform to another; it is rejected rather than silently allowed.
- An alias referenced by no repository is rejected as dead configuration.
- When `retro.enabled` is true, `retro.target_repo` must not be a status repository.
- Unknown fields are rejected. `status_reports: {}` or an absent block disables the feature.

Validation warning (not an error): when `status_reports` is configured, repositories that reference no alias and are not status repositories are listed in a load warning. Not being reported is a valid state; the same list appears in `steward status` so a missing reference is visible in two places.

## 4. Status repositories

A repository whose `repo_key` is the `repo` of any alias is a **status repository**. Status repositories are:

- skipped by every scanner (`issue`, `reply`, `ci-fix`, `ready`, `review`, `dep-review`, `janitor`, `security`, `retro`) and by the other daemon loops over `config.repos` (`_discover_security_and_janitor`, `_finalize_exhausted`). An issue in a status repository labelled `steward:ready` must not start an implementation ticket.
- never probed for platform CI by `steward doctor`; the doctor lists them as status repositories with the state of their overview issue instead.
- writable only by the `status-report` and `status-track` operations. `validate_write` rejects every other operation (`issue`, `reply`, `label`, `ci-fix`, `ready`, `review`, `dep-review`, `retro`, `terminal`) whose target repository is a status repository, so a pre-existing ticket cannot write there.

The role is derived from the alias list; there is no separate flag to forget.

## 5. Data model

The report is rendered from the ticket store and two new state tables. It never includes free text written by the daemon and never includes secrets.

### 5.1 Store additions (Migration 3, SQLite and PostgreSQL)

| Table | Columns | Written by |
|---|---|---|
| `repo_scan_state` | `repo_key` PK, `last_scan_at`, `last_ok_at`, `last_error` | the writer-locked daemon once per **full** `run_once` cycle, after scanning and ticket execution, from that cycle's per-repository scan errors and ticket outcomes |
| `status_report_state` | `alias` PK, `status_repo_key`, `overview_issue_number` (nullable), `last_written_fingerprint` (nullable), `last_written_at` (nullable), `write_sequence` (default 0) | the `status-report` publication path |
| `status_track_state` | `ticket_work_key` PK, `alias`, `status_repo_key`, `token`, `issue_number` (nullable), `state` (`open` / `closed`), `opened_at`, `closed_at` | the `status-track` publication path |
| `tickets` (new column) | `needs_human_reason` (nullable, at most 300 characters) | every transition into `needs_human` and every non-retryable `failed`, sanitized with all configured secrets |

`repo_scan_state` is **never** written by `steward scan` (which runs without the writer lock) or by partial cycles (`run_once(kinds=...)`), because a partial scan would overwrite the health of scanners that did not run. `last_error` texts are sanitized with `sanitize_provider_error` plus every configured secret (`_all_secrets`), not provider tokens alone.

### 5.2 Fingerprint and report body

Change detection uses a **fingerprint**: the SHA-256 of a canonical JSON document of reportable state — per repository, the sorted list of `(kind, work_key, status, generation_is_current)` for its tickets, and whether a scan error is present (never the error text). It excludes timestamps, so an idle instance produces the same fingerprint on every cycle.

The issue body is rendered separately and may include times (last scan, last successful scan). Sections, each excluding `status-report` and `status-track` tickets:

| Section | Content |
|---|---|
| Health | per repository: mode, last scan time, last successful scan time, last error (sanitized) |
| Active work | tickets in `queued`, `running`, `waiting_ci`, `retry_wait`, `interrupted`, with kind, age, and a link when a provider number exists |
| Needs human | tickets whose status is `needs_human` or non-retryable `failed` **and** whose reset generation is current, with kind, number or work key, `needs_human_reason`, and a link when one exists |
| Recent outcomes | tickets that reached `done`, `failed`, or `superseded` in the last 24 hours |
| Uncovered | repositories of the alias's provider that reference no alias, excluding status repositories |

Untrusted text (provider titles, reasons, error texts) is processed before assembly: Markdown and HTML control characters are escaped, titles are truncated to 120 characters and reasons to 300, and generic secret patterns (tokens, access keys, password assignments) are replaced with `[redacted]` so that one untrusted title cannot make the whole overview unsanitizable. The assembled body then passes the existing outbound sanitizer: fixed-point Steward marker stripping and assertion, quick-action neutralization, and fail-closed `detect_secrets` against the configured runtime secrets.

The body ends with `<!-- steward:status-report alias=<alias> seq=<n> fp=<fingerprint16> -->`.

## 6. Execution flow

Status reporting runs at the end of a full `run_once` cycle, after ticket execution and the exhausted-ticket pass, and never in partial cycles. `status-report` and `status-track` tickets short-circuit before workspace and model-proxy setup.

### 6.1 Overview issue

1. Compute the fingerprint. If it equals `status_report_state.last_written_fingerprint`, nothing happens: no ticket is created.
2. If `last_written_at` is within `min_interval_seconds`, nothing happens in this cycle; the write is **deferred, not failed**, and no ticket exists.
3. Otherwise a ticket is claimed with the work key `status-report:<status_repo_key>:<alias>:s<seq>` where `seq` is `write_sequence + 1`; the claim and the increment of `write_sequence` happen in the same transaction. The sequence is monotonic, so a state cycle A → B → A never reuses a done work key.
4. Publication (`Publisher.finalize_status_report`):
   - `overview_issue_number` is taken from `status_report_state`. If null, the status repository's open issues are listed and exactly one **bot-authored, non-pull-request** issue carrying the alias marker is required: one → its number is stored; none → `create_issue(title, body)` and the number is stored in the same transaction that records the checkpoint; more than one → `needs_human` (ambiguous, fail closed).
   - With a number, `get_issue` confirms the issue is open, authored by the bot login, not a pull request, and carries the alias marker; otherwise `needs_human`. Then `update_issue_body(number, body)`.
   - Completion sets `last_written_fingerprint` and `last_written_at` in the same transaction as the ticket's `done`.
5. Crash recovery: an `interrupted` `status-report` ticket inspects the overview issue's marker. If its `seq` is at least the ticket's, the write completed and the ticket ends `done` with the state row updated; otherwise the ticket is retried with the same sequence. Rate limits and transient provider errors follow the existing classifier (`interrupted` / `retry_wait`), never `needs_human`.

Two pollers are not supported in the MVP (single writer). Should a second writer exist, its claim fails on the unique work key and its `create_issue` path cannot run because the first writer stored `overview_issue_number` before creating.

### 6.2 Tracking issues

A ticket **needs human now** when its status is `needs_human` or non-retryable `failed`, and its reset generation is current: for CR-bound tickets `cr_reset_generation == current_reset_generation(repo_key, "cr", str(cr_number))`, otherwise `reset_generation == current_reset_generation(repo_key, kind, target_id)`. This is the same predicate the scanners use to decide whether a terminal ticket still suppresses work; a ticket that was reset is no longer current and therefore no longer needs human, even though its old row keeps `needs_human` for audit.

- **Open**: for every ticket of a reported repository that needs human now and has no `status_track_state` row in state `open`, claim `status-track:<status_repo_key>:<token>:open` where `token` is the first 16 hex characters of the SHA-256 of the ticket's work key (work keys never appear in markers). Create the issue titled `[needs human] <repo_key> <kind> <number or work key>: <reason>` with body `summary, link if any, <!-- steward:status-track ticket=<token> -->`, and record `issue_number`, `state=open` in the same transaction as the ticket's `done`.
- **Close**: for every `status_track_state` row in state `open` whose ticket no longer needs human now, or whose repository no longer references the alias while the status repository is still configured, claim `status-track:<status_repo_key>:<token>:close` and call `close_issue`; closing an already-closed issue is a success. The row becomes `closed`.
- **Human decision**: if `get_issue` shows a tracking issue was closed by a person while the ticket still needs human now, the row is marked `closed` and the issue is **not** reopened; the overview still lists the item.
- **Orphans**: if the alias or the status repository is removed from configuration, open tracking issues cannot be written to any more; `steward status` lists them for manual cleanup.
- **Recovery**: an `interrupted` open consults `status_track_state` and `get_issue` before creating, so a crash between `create_issue` and the local transaction cannot create a duplicate; an `interrupted` close is simply retried.
- **Reset**: `steward ticket reset` on a `status-report` or `status-track` ticket behaves as for other kinds; discovery re-evaluates on the next full cycle.

Creating an issue notifies the status repository's watchers; editing the overview body does not. That is why both mechanisms exist.

### 6.3 Validation

`validate_write` gains two operations. Both first require that the target repository is a status repository (an alias's `repo`, in `draft-pr` mode) and that the alias exists.

**`status-report`**: the ticket's sequence equals `status_report_state.write_sequence` (a claimed ticket) or is lower (a recovery retry); `min_interval_seconds` has elapsed or this is a recovery retry; the issue number, when known, is the stored `overview_issue_number`; the outbound title and body pass `detect_secrets`; the Publisher applies the expected-marker assertion.

**`status-track`**: the underlying ticket exists and belongs to a repository that references the alias (open), or the row's ticket no longer needs human now or its repository no longer references the alias (close); for open, no `open` row exists for the token; for close, the row is `open` with a known `issue_number`; when the issue is known, `get_issue` shows a bot-authored non-pull-request issue carrying the token marker.

`validate_write` runs `detect_secrets` on the outbound texts, as it does today; marker stripping and command neutralization are applied by `Publisher._sanitize_text`, and the title is passed through `prepare_outbound_text(..., is_title=True)`.

Both ticket kinds **never** set `notification_pending` and are skipped by `_retry_pending_notifications`, like `dep-review`: a failed status report must not label the overview or a tracking issue, which would trip the stop-label gate permanently.

## 6.4 Provider interface additions

Three methods on `SCMProvider`, implemented by all three adapters with contract tests:

```python
def create_issue(self, repo: RepoRef, *, title: str, body: str) -> Issue: ...
def update_issue_body(self, repo: RepoRef, number: int, body: str) -> None: ...
def close_issue(self, repo: RepoRef, number: int) -> None: ...
```

Adapter details the contract tests must cover:

| Provider | Create | Update body | Close | Guard |
|---|---|---|---|---|
| GitHub | `POST /repos/{o}/{r}/issues` | `PATCH /repos/{o}/{r}/issues/{n}` with `body` | `PATCH … body` with `state: closed`; a closed issue is a no-op success | `/issues/{n}` also returns pull requests: verify `pull_request` is absent before any mutation |
| Gitea | `POST /repos/{o}/{r}/issues` | `PATCH /repos/{o}/{r}/issues/{index}` with `body` | `PATCH … state: closed`; idempotent | same pull-request guard |
| GitLab | `POST /projects/:id/issues` with `description` | `PUT /projects/:id/issues/:iid` with `description` | `PUT … state_event: close`; idempotent | issues and merge requests are separate endpoints |

Errors keep the existing classification: `ProviderAuthError` for 401/403, `ProviderRateLimitError` for rate limiting, `ProviderError` with `status_code` for 404. Issue numbers are stored in `status_report_state` and `status_track_state`; `list_open_issues` is used only for initial discovery, never on every cycle, so pagination caps cannot cause duplicates.

## 7. Safety and invariants

| Parent invariant | How this design satisfies it |
|---|---|
| 1 untrusted worker, trusted publisher | reports are rendered daemon-side from the store; workers are not involved |
| 3 default-deny execution environment | no new egress route, environment value, or proxy token |
| 5 authorization at selection and publication | status repositories must be allowlisted `draft-pr` repositories; every write is validated against the alias that authorized it; markers count only when authored by the bot login |
| 6 fail-closed publication validator | both operations check repository, alias, mode, sequence, interval, marker ownership, and outbound text before writing |
| 7 draft only, human merge | no change requests are created or modified by this feature |
| 8 deterministic idempotency | monotonic per-alias sequence in the work key; fingerprint-based change detection; marker-bound recovery; issue numbers stored in state |
| 12 outbound content is sanitized | titles and bodies pass `prepare_outbound_text`; untrusted text is escaped, truncated, and generic-secret-redacted first; `detect_secrets` stays fail-closed on configured secrets |
| observe performs no provider writes | target repositories may be in `observe` mode because the write is attributed to the status repository, which must be `draft-pr` |
| single writer | `repo_scan_state` is written only by the writer-locked daemon; `steward scan` stays read-only |

Status repositories hold no secrets: report bodies contain repository URLs, ticket kinds and statuses, provider links, and sanitized titles and reasons.

## 8. Observability

- `steward status [--alias <name>] [--json] --config <path>` prints the report (one alias or all) without writing anything; it also lists uncovered repositories and orphaned tracking issues. Exit code 0 when the store is readable, 1 when migrations are pending or the store cannot be read.
- `steward ticket list` shows `status-report` and `status-track` rows.
- `steward doctor` lists each alias with the overview issue number and last write time; a missing overview issue before the first `steward run` is informational.

## 9. Rollout

| Phase | Behaviour | Exit criterion |
|---|---|---|
| 0 | configuration and validation, status-repository detection and exclusion in scanners and daemon loops, Migration 3, fingerprint and renderer, `steward status` (no writes) | unit tests; `steward status` output reviewed by the owner |
| 1 | overview issue create/update with `status-report` validation, sequence-based idempotency, interval deferral, marker-bound recovery | in CI, a disposable status repository receives exactly one rewrite per state change and none while idle |
| 2 | tracking issues with `status-track` validation, open/close predicates on reset generation, human-close handling | in CI, a `needs_human` ticket opens one tracking issue, a reset closes it, and a human-closed issue is not reopened |
| 3 | deferred: chat webhook as a second sink | a separate revision with its own egress allowlist decision |

## 10. Acceptance tests

1. An alias whose `(repo, provider)` matches no repository, whose provider is unknown, or whose status repository is in `observe` mode fails config validation.
2. A status repository with `review: true`, `janitor: true`, `security.ecosystem`, or `dependency_review.enabled` fails validation; with `status_report` set it fails validation.
3. `retro.target_repo` pointing at a status repository fails validation when retro is enabled.
4. A repository referencing an alias of a different provider fails validation; an unreferenced alias fails validation; uncovered repositories produce a warning that excludes status repositories.
5. A status repository is skipped by every scanner, by `_discover_security_and_janitor` and by `_finalize_exhausted`; an issue there labelled `steward:ready` creates no ticket; `doctor` does not probe its CI.
6. `validate_write` rejects `issue`, `review`, `ci-fix`, `ready`, `reply`, `label`, `retro` and `terminal` operations whose target is a status repository.
7. The fingerprint is identical across two idle cycles with different timestamps and no ticket is created; a state change produces a different fingerprint.
8. Two aliases on one status repository produce separate state rows and separate overview issues.
9. A state cycle A → B → A writes three times with sequences 1, 2, 3 and never reuses a work key.
10. A write attempted within `min_interval_seconds` is deferred with no ticket; after the interval it writes once.
11. No marker present: `create_issue` is called once and `overview_issue_number` is stored; a second cycle calls `update_issue_body` only.
12. A marker planted by a non-bot author is ignored; two bot-authored issues with the same marker fail closed with no write; a pull request carrying the marker is ignored.
13. Rendering escapes Markdown and HTML in a title, truncates it to 120 characters, replaces a generic secret pattern in a title with `[redacted]`, and the assembled body passes `detect_secrets` with canaries in the environment.
14. A crash between `create_issue` and the local transaction recovers to `done` on the next cycle without a second issue; an `interrupted` update whose remote marker already carries the ticket's sequence ends `done`.
15. A ticket entering `needs_human` opens exactly one tracking issue; a second cycle does not open another; a reset of that ticket closes it even though the old row keeps `needs_human`.
16. A human-closed tracking issue for a ticket that still needs human now is not reopened and the overview still lists the item.
17. A `needs_human` ticket for a repository without an alias opens nothing; removing the repository's alias reference closes its tracking issue while the status repository remains configured.
18. Neither `status-report` nor `status-track` ever sets `notification_pending`, and neither adds or removes labels.
19. `steward scan` never writes `repo_scan_state`; a partial `run_once(kinds=...)` does not update it; a full cycle does.
20. `steward status` prints the same sections as the issue body and performs no provider write.
21. The three adapters implement `create_issue`, `update_issue_body` and `close_issue`; contract tests cover a pull-request number refused on GitHub and Gitea, idempotent close, and `ProviderAuthError` / `ProviderRateLimitError` / `ProviderError(404)` classification.
22. Status tickets are excluded from every report section, so a completed report write does not change the fingerprint.

## 11. Open questions

1. **Pinning the overview issue**: only GitHub exposes a pin API. Revision 2 leaves pinning to the operator; a later revision may pin on GitHub only.
2. **Non-retryable `failed` tickets** are treated as needing human (they require an operator reset); Revision 2 includes them in the Needs human section and in tracking issues.
3. **Chat sink** (Feishu, DingTalk, Slack webhook): the report is structured data, so the sink is an adapter behind the egress proxy allowlist; the allowlist decision is its own revision.

## 12. Documentation and implementation impact

On approval, in one change set:

- `docs/specs/2026-12-27-steward-design.md`: Revision 34 — §4 configuration contract gains `status_reports` and `repos[].status_report`; §9 validator gains the two operations and the status-repository exclusion; §10 links this spec; §11 records Migration 3.
- `docs/plans/2026-12-27-steward-implementation.md`: one task for Phases 0–2.
- `config/steward.example.yaml`: a commented `status_reports` block with one repository reference.
- `src/steward/config.py`, `scan.py`, `orchestrator.py`, `store.py` (Migration 3), `state.py` (work-key kinds, transitions), `publish.py`, `validation.py`, `reconcile.py` (status kinds in recovery), `cli.py`, `providers/*.py`, `sanitize.py` (generic-pattern redaction helper): as described above.
- Five READMEs and five website topic pages: the configuration keys, the two issue mechanisms, and the statement that status repositories are the only write target of this feature.

## Appendix A — Decisions recorded

| Decision | Alternatives considered | Why |
|---|---|---|
| Named alias list with per-repository references, each alias naming the provider by name | org-keyed automatic resolution; global conventional name; URL-only alias resolved by lookup | consistent with `dependency_bots` (a named directory) while differing where the semantics differ: `dependency_bots` is keyed by provider **type** because bot login names are per platform, whereas a status repository is a specific repository instance and therefore names a provider **name** like `repos[]`; explicit per-repository opt-in; no URL-to-organization derivation, which is ambiguous on GitLab subgroups. Silent non-reporting is mitigated by the load warning, the Uncovered section, and `steward status` |
| Overview rewritten in place plus one tracking issue per needs-human item | overview only; tracking comments only | editing an issue body notifies nobody; opening an issue notifies watchers |
| Monotonic per-alias sequence in the work key plus a fingerprint for change detection | content-hash work key | a content hash either churns on wall-clock fields or deadlocks when a state cycle repeats a hash already recorded as `done`, because work keys are unique across statuses |
| "Needs human now" defined on current reset generation | `ticket.status` leaving `needs_human` | a reset never mutates the old ticket row; without the generation check, tracking issues would never close and the overview would list every historically reset ticket |
| Status repository must be a `draft-pr` entry in `repos`, exempt from worker-safety requirements | self-contained status entry; status repositories as a separate list | keeps the allowlist as the single security boundary and the validator as the single write gate, while acknowledging that a status repository never runs workers |
| `repo_scan_state` written only by writer-locked full cycles | written from `scan()` | `steward scan` runs without the writer lock and must stay read-only; partial cycles would misreport scanner health |

## Appendix B — Changes after review (Revision 1 → 2)

| § | Finding | Correction |
|---|---|---|
| 5.1, 6.1 | content-hash work key churned on timestamps, deadlocked on repeated states, collided across aliases, and was burned by interval gating | monotonic per-alias sequence; fingerprint for change detection; interval gating defers instead of failing; `status_report_state` table |
| 6.2, 7 | tracking issues closed on `status` leaving `needs_human`, which a reset never does; open and close shared one unique work key | "needs human now" on current reset generation; distinct `:open` and `:close` keys; `status_track_state` |
| 6.1, 6.2, 6.3 | marker discovery ignored issue authorship and pull requests | markers count only for bot-authored non-pull-request issues; ambiguity fails closed |
| 5.1 | scan health written from the lock-free `scan()` | written only by writer-locked full cycles |
| 6.1, 6.2, 7 | recovery, two-poller behaviour and `notification_pending` were unspecified or wrong | marker-bound recovery with sequence; single writer stated with a bounded failure mode; both kinds exempt from label notifications |
| 5.2, 6.3, 7 | titles bypassed the sanitizer; generic secret patterns in untrusted text could wedge an alias | titles sanitized as titles; untrusted text escaped, truncated and generic-secret-redacted before assembly; errors sanitized with all configured secrets |
| 3, 4 | status repositories escaped other daemon loops, `doctor` CI probes and non-status validator operations; `draft-pr` forced `required_checks` and podman | exclusions enumerated; validator rejects non-status operations; worker-safety requirements waived for status repositories; maintenance settings rejected |
| 3, 5.2 | self-referencing aliases, status repositories listed as uncovered, cross-provider leak in Uncovered, report churn from the report's own tickets | self-reference rejected; Uncovered scoped to the alias's provider and excludes status repositories; status tickets excluded from all sections |
| 3, 4, 7 | raw URL comparison instead of normalized `repo_key` | `repo_key` everywhere |
| 5.1, 6.2 | `summary`/`reason` did not exist on tickets; tickets without provider numbers broke the title template | `needs_human_reason` column; work key used when no number exists |
| 6.4 | adapter contracts lacked provider specifics and error subclasses | per-provider table, pull-request guard, idempotent close, exception classification |
| 9 | `steward status` and `doctor` contracts underspecified | flags, exit codes and informational cases defined |
