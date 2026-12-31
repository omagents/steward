# Steward Status Report — Design Spec

**Date:** 2026-12-31
**Revision:** 8 (Phase 3 webhook sink added; see Appendix I and B–G)
**Status:** Approved — Phases 0–3 implemented (2026-12-31); see Appendices H and I for implementation notes
**Depends on:** `docs/specs/2026-12-27-steward-design.md` (Revision 33), `docs/specs/2026-12-28-dependency-review-design.md` (Revision 1)

## 1. Purpose

Steward has no inbound interface and no UI. Its external effects are visible on the platform (labels, draft change requests, review comments), which works for one repository but not for many repositories across organizations: the operator cannot see at a glance which repositories have active work, which have something waiting for a human, or whether scanning is healthy.

This spec adds an **outbound status report**: Steward rewrites one overview issue per configured status repository when the reportable state changes, and opens one tracking issue per item that needs a human, closing it when the item no longer does. It adds no inbound port, no web UI, and no new credential class. It reuses the existing sanitized outbound write path and the fail-closed validator.

## 2. Non-goals

- No inbound interface of any kind (no HTTP server, no metrics port, no web UI).
- Chat webhook delivery is optional, outbound-only and disabled by default; it is defined in §6.8 with its own egress decision and adds no inbound interface and no new worker capability.
- No change to how work is selected, authorized, or published for target repositories.
- No writes to target repositories from this feature. The only writes go to status repositories.
- No change to retro scope.

## 3. Configuration

A top-level directory of named entries referenced from repositories by name. A status repository is a specific repository instance, so each entry names the provider by **name** (`providers[].name`, as `repos[]` does), not by provider type as `dependency_bots` does.

```yaml
status_reports:
  drycc-status:
    provider: github                              # provider name, as in repos[]
    repo: https://github.com/drycc/steward-status
    issue_title: Steward status                   # default
    min_interval_seconds: 300                     # minimum time between overview rewrites
    webhook:                                      # optional chat sink (spec §6.8); absent = disabled
      url: env:STEWARD_STATUS_WEBHOOK_URL         # secret reference; https (loopback http allowed)
      format: slack                               # slack (default) | json
      events: [overview, track_open, track_close] # default: all three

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
| `status_reports.<alias>.issue_title` | str | `Steward status` | non-empty, single line, at most 200 characters, no Steward marker |
| `status_reports.<alias>.min_interval_seconds` | int | `300` | positive; minimum interval between overview rewrites and between human-close checks |
| `status_reports.<alias>.webhook.url` | secret ref | required with `webhook` | absolute URL, https for non-loopback (loopback http allowed), no userinfo/fragment, at most 2048 characters; resolved through `env:`/`file:` (literal allowed with the standard literal-secret warning); treated as a secret |
| `status_reports.<alias>.webhook.format` | str | `slack` | `slack` (Slack-compatible `{"text": ...}`) or `json` (structured event object) |
| `status_reports.<alias>.webhook.events` | list | all three | non-empty subset of `overview`, `track_open`, `track_close` |
| `repos[].status_report` | str | absent | alias into `status_reports`; absent means the repository is not reported |

Repositories are identified by the normalized `repo_key` (`provider:host/path`, as `RepoConfig.key` computes it), never by raw URL.

Validation rules (fail-closed, at load time):

- Alias names match `[a-z0-9][a-z0-9-]*`.
- Every alias names a provider that exists in `providers`, and its `(repo, provider)` matches exactly one entry in `repos` by `repo_key`; that entry must be in `draft-pr` mode.
- A status repository never runs workers, so it is exempt from the worker-safety requirements of `draft-pr` (`required_checks`, `agent.sandbox: podman`). It must not carry maintenance settings: `review: true`, `janitor: true`, a non-empty `security.ecosystem`, or `dependency_review.enabled: true` on a status repository is rejected.
- A status repository must not reference an alias, which rules out self- and cyclic reporting.
- A repository's physical identity is its provider type plus host and path, case-folded, without the provider name. The same physical repository may not be listed under two provider names when any of those entries is a status repository: otherwise one entry could be the report sink while another is scanned as a target. Several aliases may share one status repository.
- **Audience policy**: the overview and tracking issues copy repository names, issue titles and reasons into the status repository, so the status repository's readership must be at least as restricted as that of every repository reported into it. This is an operator responsibility, stated in the README; Steward additionally excludes non-opted-in repositories from the remote body (§5.3) and never writes a status report into a repository whose provider differs from the targets'.
- A repository referencing an alias must have the same `provider` name as the alias. Cross-provider reporting would move issue titles and links from one platform to another.
- An alias referenced by no repository is rejected as dead configuration.
- When `retro.enabled` is true, `retro.target_repo` must not be a status repository.
- Unknown fields are rejected. `status_reports: {}` or an absent block disables the feature.
- A `webhook` block must reject unknown fields, an unknown `format`, an empty or unknown `events` entry, and an invalid URL (wrong scheme, non-loopback http, embedded credentials, fragment, over 2048 characters). The webhook URL is a secret and is redacted from every outbound text, error and log line; a secret value is never stored in the database.
- `RepoConfig` gains a derived, non-YAML field `is_status_repo: bool` set by `load_config`, so every check below works without the full `Config` object.

Validation warning (not an error): repositories that reference no alias and are not status repositories are listed in a load warning. `steward status` shows the same list.

Alias retargeting: `status_report_state` (§5.1) remembers the `status_repo_key` it was created for. When an alias's status repository changes, the start of the next status pass resets the state row (`overview_issue_number` and `last_written_fingerprint` cleared, `write_sequence` kept), sets `status_report_state.status_repo_key` to the new repository, supersedes every `status-report` and `status-track` ticket of that alias bound to the old repository regardless of status (matched by `payload.alias` and `payload.status_repo_key`; a `needs_human` blocker therefore does not survive a retarget), records the issue numbers of superseded and closed tracking rows in `status_report_state.retired_issues` for `steward status` to list for manual cleanup, and marks that alias's `status_track_state` rows that reference the old repository as `closed` with `close_reason = alias retargeted` — never touching another alias that still shares the old repository — all in one `write_tx()`, so no stale issue number is ever used against a different repository and tracking issues are re-opened against the new repository when their tickets still need human now.

## 4. Status repositories

A repository whose `repo_key` is the `repo` of any alias is a **status repository**. Status repositories are:

- skipped by every scanner (`issue`, `reply`, `ci-fix`, `ready`, `review`, `dep-review`, `janitor`, `security`, `retro`) and by the other daemon loops over `config.repos` (`_discover_security_and_janitor`, `_finalize_exhausted`). An issue in a status repository labelled `steward:ready` must not start an implementation ticket.
- excluded from the `all_observe_process` calculation in `steward doctor` and `_ensure_proxy`, so an observe-only target fleet with one `draft-pr` status repository still runs the observe-only code path.
- never probed for platform CI by `steward doctor`; the doctor lists them with their overview state instead, and skips that query while migrations are pending.
- writable only by the `status-report` and `status-track` operations. `validate_write` rejects every other operation (`issue`, `reply`, `label`, `ci-fix`, `ready`, `review`, `dep-review`, `retro`, `terminal`) whose target repository has `is_status_repo`, so a pre-existing ticket cannot write there. Every legacy execution and recovery path — `_execute_item`, `_reconcile_interrupted` (including its direct `create_change_request` call), `_resume_recovery_finalize`, `run_due_retry_wait`, `reconcile_waiting_ci` — exits before any provider write, clone, worker dispatch or label mutation when the ticket's repository has `is_status_repo`, and recovery writes that bypass `validate_write` today must be brought behind it or guarded by the same flag (§6.7).

## 5. Data model

The report is rendered from the ticket store and three new state tables. It never includes free text written by the daemon and never includes secrets.

### 5.1 Store additions (Migration 3, SQLite and PostgreSQL)

| Table | Columns | Purpose |
|---|---|---|
| `repo_scan_state` | `repo_key` PK, `last_scan_at`, `last_ok_at`, `last_error` | per-repository scan health |
| `status_report_state` | `alias` PK, `status_repo_key`, `overview_issue_number` (nullable), `last_written_fingerprint` (nullable), `last_written_at` (nullable), `last_human_close_check_at` (nullable), `write_sequence` (default 0), `retired_issues` (JSON list, default empty) | per-alias overview state; rows are upserted on first use |
| `status_track_state` | (`ticket_work_key`, `alias`) PK, `status_repo_key`, `token`, `sequence` (default 0), `issue_number` (nullable), `state` (nullable: `open` / `closed` / `closed_by_human`; null means no completed write yet), `close_reason` (nullable), `opened_at` (nullable), `closed_at` (nullable) | per-ticket tracking issue state |
| `tickets` (new column) | `needs_human_reason` (nullable, at most 300 characters) | set on every transition into `needs_human` and every non-retryable `failed`, including transitions made by `reconcile.py` and `retro.py`; sanitized with all configured secrets; rendered as the kind when null |

`ScanResult` gains `errors_by_repo: dict[repo_key, list[str]]` alongside its flat `errors`, so scan health can be attributed per repository.

Migration 4 adds the webhook delivery table:

| Table | Columns | Purpose |
|---|---|---|
| `status_webhook_events` | (`alias`, `event_key`) PK, `event_type`, `status` (`claimed` / `delivered` / `failed`), `http_status` (nullable), `error` (nullable, sanitized), `created_at`, `updated_at` | at-most-once webhook delivery per event (§6.8) |

Three atomic store methods replace generic claim/update for this feature, because `Store.claim` and `Store.update` each open their own transaction:

- `claim_status_report(alias, status_repo_key, fingerprint)`: inside one `write_tx()` on a single connection, upserts the `status_report_state` row, locks it (`SELECT … FOR UPDATE` on PostgreSQL), refuses when the alias has a **blocking** `status-report` ticket — one in `queued`, `running`, `retry_wait`, `interrupted`, or in `needs_human` or non-retryable `failed` at its own current reset generation — computes `seq = write_sequence + 1` itself, inserts the ticket with the work key `status-report:<status_repo_key>:<alias>:s<seq>`, the fingerprint, alias and `status_repo_key` in `payload`, and the **rendered body snapshot** the fingerprint was computed from (bounded by §5.3), sets a lease like every other ticket so that `recover_expired` moves a crashed `queued`/`running` ticket to `interrupted`, and increments `write_sequence`. A retry republishes the snapshot, never a fresh render, so the recorded fingerprint always describes the body that was published. `done` and `superseded` tickets never block. Status work keys carry no reset-generation suffix: a new claim always has a fresh key at generation 0, and `steward ticket reset` makes an old `needs_human` ticket non-current through the watermark keyed by that ticket's own work key, exactly the store's existing mechanism.
- `claim_status_track(ticket_work_key, alias, status_repo_key, token, operation)`: inside one `write_tx()`, refuses when the `(ticket_work_key, alias)` target has a blocking `status-track` ticket (same set as above), otherwise upserts the row's `sequence`, computes `seq = sequence + 1`, inserts the ticket with the work key `status-track:<status_repo_key>:<alias>:<token>:<operation>:s<seq>` and `payload` carrying `alias`, `token`, `status_repo_key` and `issue_number = null`, and increments `sequence`. It inserts the row with `state = null` when none exists (null means no completed write yet and is treated by every query as neither open nor closed) and never changes an existing `state` or `issue_number`: completed-write fields are written only by `complete_status_ticket`. It sets a lease as above. Fresh keys after a reset, a deleted issue, a repository moving between aliases, or a retarget never collide with a terminal row.
- `complete_status_ticket(work_key, *, state_updates)`: inside one transaction, applies the state-table update and marks the ticket `done`. For a completed tracking open it writes the row with `status_repo_key`, `issue_number`, `state = open`, `opened_at` and `closed_at = null`, overwriting any earlier closed row for the same `(ticket_work_key, alias)`; for a completed close it sets `state`, `close_reason` and `closed_at`.

`repo_scan_state` is written only by the writer-locked daemon's status pass (§6.5) from `ScanResult.errors_by_repo`, never by `steward scan` (lock-free, read-only) and never by partial cycles. Claims made by the status pass carry a lease, so a crash between claim and execution ends in `interrupted` through `recover_expired` and is recovered by the next pass; `retry_wait` honours `next_retry_at`. Ticketless state writes (`repo_scan_state`, `last_human_close_check_at`, `closed_by_human` and 404 marking, alias-retarget resets spanning `status_report_state`, `status_track_state` and `tickets`) go through dedicated store methods that open their own `write_tx()`; `Store.update` only touches `tickets` and is never used for state tables. The claim and the `done` completion of a status ticket are each paired with their state change in one transaction. Error texts are sanitized with every configured secret collected from **all** instantiated providers (`active_secrets()` on each, which covers GitHub App installation tokens minted on a sibling provider), not provider tokens alone.

### 5.2 Fingerprint and report body

Change detection uses a **fingerprint**: the SHA-256 of a canonical JSON document containing, for the alias: the sorted covered repositories as `(repo_key, mode, scan_error_digest)` where the digest is 16 hex characters of the sanitized error text (empty when none), so a changed error is a changed report — including repositories with no tickets; the sorted uncovered repository keys of the alias's provider; and per repository the sorted tickets as `(kind, work_key, status, retryable, generation_is_current)`, excluding `status-report` and `status-track`. It contains no timestamps, so an idle instance produces the same fingerprint on every cycle.

The issue body is rendered separately and includes times. Sections (each excluding status tickets):

| Section | Content |
|---|---|
| Health | per repository: mode, last scan time, last successful scan time, last error (sanitized) |
| Active work | tickets in `queued`, `running`, `waiting_ci`, `retry_wait`, `interrupted`, with kind, age, and a link when a provider number exists |
| Needs human | tickets that need human now (§6.2), with kind, number or work key, reason, and a link when one exists |
| Recent outcomes | tickets that reached `done`, `failed`, or `superseded` in the 24 hours before this update |
| Uncovered | repositories of the alias's provider that reference no alias, excluding status repositories |

**Links** in the report are built from the configured repository URL and typed issue or change-request numbers, never from adapter-supplied `web_url` values, which are untrusted.

**Untrusted text pipeline** (provider titles from `payload`, reasons, error texts), applied to each fragment before it enters the template, in this order: (0) replace every occurrence of a configured runtime secret — the all-provider set of §5.1 — with `[REDACTED]`, before any transformation can split or escape it, because `detect_secrets` matches exact substrings; (1) replace every match of the exact `_GENERIC_PATTERNS` tuple from `sanitize.py` with `[REDACTED]`; (2) HTML-escape `& < > "` and escape Markdown control characters; (3) truncate (titles 120, reasons 300 characters); (4) run `neutralize_outbound_commands` on the fragment and redact `_GENERIC_PATTERNS` again, because neutralization can lengthen a string past a pattern's minimum length. The assembled body then passes the existing outbound sanitizer: fixed-point Steward marker stripping and assertion, quick-action neutralization, and fail-closed `detect_secrets` against the configured runtime secrets — with the all-provider secret set passed explicitly to both the Publisher and the validator, which otherwise only know the current adapter's credentials. Tracking-issue titles are capped at 200 characters after this pipeline; the full reason goes in the body.

The body ends with `<!-- steward:status-report alias=<alias> seq=<n> -->`. The full fingerprint travels in the ticket `payload`, never in the marker.

### 5.3 Body budget and visibility

The overview body has deterministic limits so one busy alias cannot exceed a provider's issue-body limit and leave every other alias stale:

| Section | Cap | Overflow |
|---|---|---|
| Health | all covered repositories | none |
| Active work | 50 tickets per repository | `… and N more` |
| Needs human | 100 tickets per repository, oldest first | `… and N more` |
| Recent outcomes | 50 tickets per repository | `… and N more` |
| Whole body | 60,000 characters after sanitization | sections are trimmed in the order Recent outcomes, Active work, Needs human, until the body fits; Health is never trimmed |

The Uncovered section is **not** written into the issue body, because it names repositories that did not opt into reporting; `steward status` shows it. Each alias renders and publishes independently; a failure on one alias never stops another.

## 6. Execution flow

Status reporting is a self-contained **status pass** that runs at the end of a full `run_once` cycle, after ticket execution and `_discover_security_and_janitor`, and never in partial cycles. Status tickets are created, executed, recovered and completed inside this pass; they are never handed to the generic `items_to_run` loop, `run_due_retry_wait`, `_resume_recovery_finalize`, `_schedule_recovery_retry` or `_schedule_retry_wait_ticket`, and they never set `notification_pending`.

### 6.1 Overview issue

1. Compute the fingerprint. If it equals `last_written_fingerprint`, stop: no ticket.
2. If `last_written_at` is within `min_interval_seconds`, stop: the write is deferred, not failed.
3. `claim_status_report` computes the next sequence and refuses the claim when the alias has a blocking ticket (§5.1). A ticket that ended `needs_human` therefore blocks further overview writes until an operator resets it; `steward ticket reset` keys the watermark by that ticket's work key, which makes the old ticket non-current and lets a new sequence claim. `cmd_ticket_reset`'s active-sibling guard must compare the logical target for tickets without a number — the alias for `status-report`, the pair `(alias, token)` for `status-track` — instead of `number`, which is `None` for every status ticket and would otherwise let a ticket on one alias block resetting another's.
4. Publish (`Publisher.finalize_status_report`):
   - `overview_issue_number` is taken from `status_report_state`. If null, the status repository's open issues are listed and exactly one **bot-authored, non-pull-request** issue carrying the alias marker is required: one → store its number; none → `create_issue`; more than one → `needs_human`. The number is written to state by `complete_status_ticket` when the ticket completes, or by the recovery step below.
   - With a number, `get_issue` must return an open, bot-authored, non-pull-request issue carrying the alias marker; otherwise `needs_human`. Then `update_issue_body`.
   - Completion sets `last_written_fingerprint` and `last_written_at`.
5. Recovery: an `interrupted` or `retry_wait` `status-report` ticket is retried inside the pass with its original sequence, never a new one. Before writing, the pass inspects the overview issue's marker (discovering it by `list_open_issues` when `overview_issue_number` is null); if the remote marker carries exactly the ticket's sequence and fingerprint digest, the write already happened and the ticket completes with the fingerprint from its `payload`; if the remote sequence is lower, the snapshot from `payload` is republished with the same sequence; if the remote sequence is higher or the digest differs, another writer or a manual edit intervened and the ticket ends `needs_human`. A freshly discovered issue number passes validation by being written to `status_report_state` in the same transaction that records the discovery checkpoint, before any update is validated against it.

Single-writer exclusion is enforced by `WriterLock` / `pg_try_advisory_lock`, not by this spec; a second daemon cannot run. The at-most-one rule in step 3 is what keeps a single writer from racing itself across retries.

### 6.2 Tracking issues

A ticket **needs human now** when its kind is not `status-report` or `status-track`, its status is `needs_human` or non-retryable `failed`, and it is current under the store's own generation semantics, which differ by ticket shape: a CR-bound ticket (`cr_number` set) is current when `cr_reset_generation == current_reset_generation(repo_key, "cr", str(cr_number))` — its kind-level `reset_generation` is a copy of the CR generation and is not compared — except that a parent-kind ticket (`issue`, `janitor`, `security`) that is not `tracking_only` must also satisfy `reset_generation == current_reset_generation(repo_key, kind, str(number))`, because `--reopen-closed-cr` advances that watermark; a non-CR ticket is current when `reset_generation == current_reset_generation(repo_key, kind, str(ticket.number or ticket.work_key))`. This is exposed as a store helper `ticket_is_current(ticket)` so the status pass never re-derives the rule. A ticket that was reset is no longer current and therefore no longer needs human, although its old row keeps `needs_human` for audit. `tracking_only` `ci-wait` tickets are listed in the overview's Needs human section (marked as CI wait) because they halt their change request, but never receive tracking issues: they are derived state, and the change request is what the operator acts on. The status pass only reads watermarks; it never advances them, and `--reopen-closed-cr` behaves as it does today for the parent ticket and its children.

- **Open**: for every ticket that needs human now and has no `status_track_state` row in state `open` or `closed_by_human` for its alias, claim through `claim_status_track` with the key `status-track:<status_repo_key>:<alias>:<token>:open:s<seq>` (`token` = first 16 hex characters of the SHA-256 of the ticket's work key; `seq` is the target's monotonic sequence). `create_issue` with the title and body of §6.3; `complete_status_ticket` records `issue_number` and `state=open`.
- **Close**: for every row in state `open` whose ticket no longer needs human now, or whose repository no longer references the alias while the status repository is still configured, claim through `claim_status_track` with the key `status-track:<status_repo_key>:<alias>:<token>:close:s<seq>` and call `close_issue`; closing an already-closed issue is a success; the row becomes `closed` with `close_reason = resolved` or `reference removed`.
- **Human decision**: at most once per `min_interval_seconds` per alias (tracked by `last_human_close_check_at`), the pass calls `get_issue` on each row in state `open`. An issue that is closed, bot-authored, not a pull request and carries the token marker, while its ticket still needs human now, marks the row `closed_by_human` with `closed_at` set. Neither discovery nor validation may reopen it; the overview still lists the item. A 404 (deleted issue) marks the row `closed` with `close_reason = deleted`, which `steward status` shows; transient provider errors leave the row unchanged for the next check. (Steward never closes an issue itself without having claimed a close ticket, so a closed issue with an `open` row is a human decision.)
- **Orphans**: if the alias or the status repository is removed from configuration, open tracking issues cannot be written to; `steward status` lists them for manual cleanup.
- **Recovery**: an `interrupted` or `retry_wait` open whose ticket `payload.issue_number` is null lists the status repository's open issues for bot-authored, non-pull-request issues carrying `<!-- steward:status-track ticket=<token> alias=<alias> seq=<seq> -->` with this ticket's exact alias and open sequence (an issue created for another alias or an earlier open of the same item is never adopted): one → adopt its number and complete; more than one → `needs_human`; none → repeat `create_issue` with the same work key. The listing covers open **and** closed issues (`state=all`), because an issue a human closed right after creation must not be created twice; an incomplete listing or an inaccessible repository is not proof of absence and ends `needs_human`. An interrupted close is simply retried.
- **Reset**: `steward ticket reset` on a `status-track` ticket keys the watermark by that ticket's work key; the old ticket becomes non-current and `claim_status_track` issues a fresh key at the next sequence. The same fresh-key rule covers a 404-deleted issue (row `closed` with `close_reason = deleted`, so a later open is a new issue) and a repository moving between aliases.

Creating an issue notifies the status repository's watchers; editing the overview body does not. That is why both mechanisms exist.

### 6.3 Issue titles and bodies

- Overview: title `issue_title`; body per §5.2.
- Tracking: title `[needs human] <repo_key> <kind> <number or work key>: <reason>`, passed through the untrusted-text pipeline and capped at 200 characters; body = reason (full, sanitized), link when one exists, and `<!-- steward:status-track ticket=<token> alias=<alias> seq=<seq> -->`.

### 6.4 Validation

`validate_write` gains two operations. Both require that the target repository has `is_status_repo` and is in `draft-pr` mode, and that the alias exists.

**`status-report`**: the ticket's `payload.status_repo_key` equals the alias's configured status repository and the ticket's sequence equals `status_report_state.write_sequence` — a repository mismatch or a lower sequence produces a reason containing `stale` so the Publisher maps it to `superseded`, never written; `min_interval_seconds` has elapsed or the ticket is a recovery retry; the issue number, when known, equals `overview_issue_number`; the outbound title and body pass `detect_secrets`; the Publisher applies the expected-marker assertion.

**`status-track`**: the ticket's `payload.status_repo_key` equals the alias's configured status repository (a mismatch is a reason containing `stale`, mapped to `superseded`); for open, the underlying ticket exists, belongs to a repository that references the alias, needs human now, and has no row in state `open` or `closed_by_human`; the issue number is read from the ticket `payload` (null before creation, so no remote check runs on a first open); for close, the row is `open` with the same alias and open sequence, the ticket no longer needs human now or its repository no longer references the alias, and the issue number comes from the row; in either case, when an issue number is known, `get_issue` shows a bot-authored, non-pull-request issue carrying the token marker. Bot-login comparisons are case-folded, as the adapters do.

`validate_write` runs `detect_secrets` on outbound texts, as today; marker stripping and command neutralization are applied by `Publisher._sanitize_text`, and titles pass through `prepare_outbound_text(..., is_title=True)`.

### 6.5 Status pass and recovery

The pass runs in this order at the end of a full `run_once`: reset retargeted aliases (§3) and supersede their in-flight tickets that still target the old repository; recover `interrupted` / `retry_wait` status tickets (§6.1 step 5, §6.2 recovery); write `repo_scan_state` from `ScanResult.errors_by_repo`; run the overview step; run tracking open, close and human-close checks. Each ticket completes through `complete_status_ticket` immediately after its own provider write, never in a batch at the end. `_reconcile_interrupted` and `_retry_pending_notifications` skip `status-report` and `status-track` tickets (and repositories with `is_status_repo` for label operations), so an interrupted status ticket is recovered only by this pass and never acquires a label notification.

### 6.6 Provider interface additions

`Issue` gains `is_pull_request: bool = False`. `list_open_issues` keeps its existing contract of returning only issues (GitHub and Gitea continue to filter pull requests out, so the issue and reply scanners are unaffected) and gains an optional `state` parameter (`open`, the default, or `all`) used only by status recovery. `get_issue` populates `is_pull_request` from the `pull_request` field on GitHub and Gitea, because it can be handed a pull-request number (GitLab's issues endpoint never returns merge requests). `get_issue` for a pull request on GitHub or Gitea returns an `Issue` with `is_pull_request=True` rather than raising, so every caller fails closed on the field.

```python
def create_issue(self, repo: RepoRef, *, title: str, body: str) -> Issue: ...
def update_issue_body(self, repo: RepoRef, number: int, body: str) -> None: ...
def close_issue(self, repo: RepoRef, number: int) -> None: ...
```

| Provider | Create | Update body | Close | Notes |
|---|---|---|---|---|
| GitHub | `POST /repos/{o}/{r}/issues` | `PATCH /repos/{o}/{r}/issues/{n}` with `body` | `PATCH … { "state": "closed" }`; already closed is a no-op success | `/issues/{n}` returns pull requests too: adapters set `is_pull_request` from the payload |
| Gitea | `POST /repos/{o}/{r}/issues` | `PATCH /repos/{o}/{r}/issues/{index}` with `body` | `PATCH … { "state": "closed" }`; idempotent | same pull-request marking |
| GitLab | `POST /projects/:id/issues` with `description` | `PUT /projects/:id/issues/:iid` with `description` | `PUT … state_event=close`; idempotent | issues and merge requests are separate endpoints |

Errors keep the existing classification: `ProviderAuthError` for 401/403, `ProviderRateLimitError` for rate limiting, `ProviderError` with `status_code` for 404. Issue numbers are stored in state; `list_open_issues` is used only for discovery and recovery, never on every cycle.

### 6.7 Role changes and legacy paths

A repository can become a status repository while tickets of other kinds still reference it. The status pass never touches those tickets; instead every legacy path named in §4 exits early for `is_status_repo`, and `steward doctor` reports such tickets as `orphaned on status repository` for the operator to reset or let expire. Recovery writes that currently bypass `validate_write` (the direct `create_change_request` in `_reconcile_interrupted`) are brought behind the validator so that the status-repository exclusion covers them too.

### 6.8 Webhook sink (chat notifications)

An alias may declare one optional `webhook` (§3). Delivery is daemon-side, outbound-only and disabled unless configured; workers gain no network route, proxy token, environment value or secret from it.

**Events.** Event keys are stable functions of state, so a retried pass cannot create a second event:

- `overview` (`overview:<fingerprint[:16]>`): the current overview fingerprint has been written (or equals `last_written_fingerprint`) and `overview_issue_number` is known. Enabling a webhook later therefore sends one message for the current state on the next pass and none while state is idle.
- `track_open` (`track:<token>:open:s<seq>`): a tracking-open ticket completed with `state = open`.
- `track_close` (`track:<token>:close:s<seq>`): a tracking-close ticket completed with `state = closed` (resolved, reference removed or deleted). A human-closed issue (`closed_by_human`) is a human action and sends no webhook event.

**Payloads.** Payloads carry only operator-trusted identifiers and counts: alias, event, event key, status repository key, overview issue number and URL (derived from the configured status repository URL), repository and needs-human counts, the sorted repo keys that need a human, and for tracking events the ticket's repo key, kind, work key, tracking issue number/URL and state/close reason. They contain no repository titles, ticket reasons or other untrusted text and no secrets.

- `format: json` posts one JSON object: `{"source": "steward", "alias", "event", "event_key", "status_repository", "overview_issue", "overview_url", "repositories", "needs_human", "needs_human_repos", "ticket"}` (`ticket` only for tracking events, with `repo_key`, `kind`, `work_key`, `issue_number`, `url`, `state`, `close_reason`).
- `format: slack` (default) posts `{"text": "..."}` with one neutralized line per event, for example `[Steward] <alias>: <n> item(s) need a human across <m> repositor(y/ies) (<repo keys>) — <overview_url>`; Slack mrkdwn metacharacters `<`, `>`, `&` are entity-escaped and `@channel`/`@here`/`@everyone` mentions are neutralized.

**Egress allowlist decision (Phase 3).** The only allowed destination is the exact URL configured in `status_reports.<alias>.webhook.url`; the URL comes from operator configuration and is never derived from repository content. Non-loopback hosts require https, userinfo and fragments are rejected, and redirects are never followed (`follow_redirects=False`; a 3xx response is a delivery failure), so a webhook response cannot redirect daemon egress to another host. Each delivery is one POST with a 10 second timeout; the response body is read with a 16 KiB cap and discarded (never logged or stored). Only the HTTP status code and a sanitized error class are recorded. No retry loop exists.

**Sanitization.** The assembled payload passes `prepare_outbound_text` (Steward marker stripping, command neutralization, `detect_secrets` against every active secret including the webhook URL itself) and JSON encoding; if the webhook URL or any other configured secret appears in the payload, or a Steward marker remains, the delivery fails closed and is recorded as `failed` without any HTTP request.

**At-most-once delivery.** Before the POST, one `write_tx()` inserts the `(alias, event_key)` row with `status = claimed` via `ON CONFLICT DO NOTHING`; a row that already exists is never sent again. After the single attempt the row is updated to `delivered` or `failed` with the HTTP status and sanitized error. A crash between claim and POST loses that notification (the overview and tracking issues remain the durable source of truth) and never duplicates one; there is no automatic retry. Delivery failures never change the status-pass outcome, never create tickets and never block overview or tracking writes.

## 7. Safety and invariants

| Parent invariant | How this design satisfies it |
|---|---|
| 1 untrusted worker, trusted publisher | reports are rendered daemon-side from the store; workers are not involved |
| 3 default-deny execution environment | no new worker egress route, environment value, or proxy token; the optional webhook is daemon-side, exact configured URL only, no redirects, and https for non-loopback hosts (§6.8) |
| 5 authorization at selection and publication | status repositories must be allowlisted `draft-pr` repositories; every write is validated against the alias that authorized it; markers count only for bot-authored non-pull-request issues |
| 6 fail-closed publication validator | both operations check repository, alias, mode, sequence, interval, marker ownership, and outbound text before writing |
| 7 draft only, human merge | no change requests are created or modified |
| 8 deterministic idempotency | monotonic per-alias and per-target sequences; at most one blocking ticket per alias and per tracking target; fingerprint-based change detection; marker- and state-bound recovery; issue numbers stored in state |
| needs_human never auto-reruns without reset | the at-most-one rule stops new sequences while a `status-report` ticket is `needs_human`; recovery only retries the ticket's own sequence |
| 12 outbound content is sanitized | configured secrets are redacted from raw fragments before any transformation; untrusted text is then generic-redacted, escaped, truncated and neutralized; titles, bodies and webhook JSON pass `prepare_outbound_text`; `detect_secrets` with the all-provider and webhook-URL secret set stays fail-closed on the assembled payload |
| observe performs no provider writes | target repositories may be in `observe` mode because the write is attributed to the status repository, which must be `draft-pr` |
| single writer | `repo_scan_state` and all status state are written only by the writer-locked daemon |

Status repositories hold no secrets: bodies contain repository URLs, ticket kinds and statuses, provider links, and sanitized titles and reasons.

## 8. Observability

- `steward status [--alias <name>] [--json] --config <path>` prints the report without writing anything, plus uncovered repositories and orphaned tracking issues. Unknown alias → exit 2 with a message; unconfigured `status_reports` → exit 0 with a note; pending migrations or unreadable store → exit 1. `--json` emits the fingerprint document with sections.
- `steward ticket list` shows `status-report` and `status-track` rows.
- `steward doctor` lists each alias with its overview issue number and last write time; a missing overview before the first `steward run` is informational. When a webhook is configured it also prints the format and events (never the URL) and warns about failed webhook events.
- `steward status` prints the webhook format/events and recent failed webhook events when configured; `--json` includes the same without the URL.

## 9. Rollout

| Phase | Behaviour | Exit criterion |
|---|---|---|
| 0 | configuration and validation, `is_status_repo`, status-repository exclusion in scanners, daemon loops, doctor and the proxy check, Migration 3, `errors_by_repo`, fingerprint and renderer, `steward status` (no writes) | unit tests; `steward status` output reviewed by the owner |
| 1 | status pass, overview create/update with `status-report` validation, sequence idempotency, interval deferral, marker-bound recovery | in CI, a disposable status repository receives exactly one rewrite per state change, none while idle, and none while a ticket is `needs_human` |
| 2 | tracking issues with open/close/human-close states and recovery | in CI, a `needs_human` ticket opens one tracking issue, a reset closes it, a human-closed issue is not reopened, and a crash between create and commit adopts the existing issue |
| 3 | chat webhook as a second sink (Revision 8): optional `status_reports.<alias>.webhook` (`url`, `format`, `events`), Migration 4 `status_webhook_events`, payload built from trusted identifiers, at-most-once delivery, fail-closed sanitization | unit tests with a mock transport; in CI, the Gitea live-provider leg delivers to a loopback sink and observes one message per state change, none while idle, track open/close messages, and no secret in any payload |

## 10. Acceptance tests

1. An alias whose `(repo, provider)` matches no repository, whose provider is unknown, or whose status repository is in `observe` mode fails config validation.
2. A status repository with maintenance settings or with `status_report` set fails validation; `retro.target_repo` pointing at a status repository fails validation when retro is enabled.
3. A repository referencing an alias of a different provider fails validation; an unreferenced alias fails validation; uncovered repositories produce a warning that excludes status repositories.
4. A status repository is skipped by every scanner and by `_discover_security_and_janitor` and `_finalize_exhausted`; `doctor` and `_ensure_proxy` compute `all_observe_process` without it and `doctor` does not probe its CI.
5. `validate_write` rejects every non-status operation whose target repository has `is_status_repo`.
6. The fingerprint is identical across two idle cycles with different timestamps; adding or removing a zero-ticket repository, changing a repository's `mode`, or adding a scan error changes it.
7. Two aliases on one status repository keep separate state rows and overview issues.
8. A state cycle A → B → A writes three sequences and never reuses a work key.
9. A write attempted within `min_interval_seconds` is deferred with no ticket; a `needs_human` `status-report` ticket blocks new sequences until reset; after reset a new sequence claims.
10. No marker present: `create_issue` runs once and the number is stored; the next cycle calls only `update_issue_body`.
11. A non-bot marker is ignored; two bot-authored markers fail closed; an issue marked as a pull request is never updated or closed.
12. A 40-character token in a title is fully redacted; a fragment that neutralization would lengthen past a pattern threshold is redacted after neutralization; the assembled body passes `detect_secrets` with canaries present.
13. A tracking title longer than 200 characters is truncated; the full reason is in the body.
14. A crash between `create_issue` and the local commit recovers on the next cycle by adopting the existing issue for both overview and tracking; an interrupted overview update whose remote marker carries the sequence completes without writing.
15. A ticket entering `needs_human` opens one tracking issue; a second cycle does not; resetting the ticket closes it although its row keeps `needs_human`; a `--reopen-closed-cr` reset makes the parent ticket non-current and closes its tracking issue.
16. A `tracking_only` `ci-wait` ticket never opens a tracking issue.
17. A human-closed tracking issue is marked `closed_by_human` and not reopened; the overview still lists the item.
18. Removing a repository's alias reference closes its tracking issue; retargeting an alias to another repository clears its state before any write.
19. Status tickets never set `notification_pending`; `run_due_retry_wait`, `_resume_recovery_finalize` and `_reconcile_interrupted` never touch them.
19a. A `done` or `superseded` `status-report` ticket does not block the next sequence; a `needs_human` one does until `steward ticket reset`, after which a new sequence claims; a ticket on a second alias neither blocks nor is blocked by resetting the first.
19b. A `tracking_only` `ci-wait` ticket in `needs_human` appears in the overview and opens no tracking issue; a retargeted alias supersedes its old-repository tickets of both kinds and re-opens tracking issues on the new repository.
19c. A `ci-fix`, `ready`, `review` or `dep-review` ticket that is `needs_human` after a CR reset is listed and tracked until the CR is reset again; a `needs_human` `status-track` ticket, once reset, is followed by a fresh key that claims successfully; a 404-deleted tracking issue is re-created as a new issue.
20. `steward scan` and partial cycles never write `repo_scan_state`; a full cycle writes it from `errors_by_repo`.
21. `steward status` prints the same sections as the issue body, exits 2 on an unknown alias, and performs no provider write.
22a. A repository converted to a status repository with interrupted, retrying and waiting-CI tickets of other kinds produces no provider write from any legacy path, and `doctor` lists them as orphaned.
22b. The same physical repository under two provider names with one status entry fails validation.
22c. A configured secret containing punctuation or longer than the title cap is fully redacted from a fragment and the assembled body; a sibling provider's runtime credential is redacted.
22d. A crash immediately after claim ends in `interrupted` and is recovered by the next pass.
22e. An issue created and closed by a human before local completion is adopted, not recreated; an incomplete listing fails closed.
22f. An overview for a busy alias stays within the body budget and names the overflow counts; the Uncovered section never appears in the issue body.
22. The three adapters implement the three methods; contract tests cover pull-request marking on GitHub and Gitea, idempotent close, and `ProviderAuthError` / `ProviderRateLimitError` / `ProviderError(404)`.
23. Webhook config validation: unknown webhook fields, unknown format, empty/unknown events, non-loopback http, embedded credentials, fragment and over-long URLs are rejected; an unreferenced `env:` variable fails at load; a literal URL warns and is resolved.
24. Webhook delivery: one message per state change (overview fingerprint, track open, track close), none while idle, none for `closed_by_human`; `events` filtering is honored; `slack` and `json` payload formats match §6.8; a 3xx or 5xx response is recorded as failed without following redirects and is never retried; the webhook URL and other secrets never appear in payloads, stored errors or CLI output.
25. The webhook URL is treated as a secret in `validate_write`, `Publisher`, tracking content redaction and doctor/status output; a payload attempt to include it fails closed before any HTTP request.

## 11. Open questions

1. **Pinning the overview issue**: only GitHub exposes a pin API; This revision leaves pinning to the operator.
2. **Non-retryable `failed` tickets** are treated as needing human and are included in tracking issues.
3. **Chat sink**: resolved by Revision 8 — a daemon-side optional webhook with its own egress decision (§6.8), built from operator-trusted identifiers.

## 12. Documentation and implementation impact

On approval, in one change set:

- `docs/specs/2026-12-27-steward-design.md`: Revision 34 (updated in Revision 36) — §2 and §4 record the status-repository carve-out from worker-safety requirements; §4 gains `status_reports` and `repos[].status_report`; §9 validator gains the two operations and the status-repository exclusion; §10 links this spec; §11 records Migration 3.
- `AGENTS.md`: project structure and the status-repository rule.
- `docs/plans/2026-12-27-steward-implementation.md`: one task for Phases 0–2.
- `config/steward.example.yaml`: a commented `status_reports` block with one repository reference.
- `src/steward/config.py`, `models.py` (`Issue.is_pull_request`), `scan.py` (`errors_by_repo`, exclusions), `orchestrator.py` (status pass, recovery exclusions, `all_secrets` over all providers), `store.py` (Migration 3, atomic claim/complete, `ticket_is_current`), `state.py` (work-key kinds), `publish.py`, `validation.py`, `reconcile.py` (reason persistence, exclusions), `retro.py` (reason persistence), `cli.py` (status command, doctor, reset), `providers/*.py`, `sanitize.py` (redaction helper exported from `_GENERIC_PATTERNS`).
- Five READMEs and five website topic pages.

## Appendix A — Decisions recorded

| Decision | Alternatives considered | Why |
|---|---|---|
| Named alias list with per-repository references, provider by name | org-keyed automatic resolution; global conventional name; URL-only alias | consistent with `dependency_bots` as a named directory while differing where semantics differ (provider **name** for a specific repository instance); explicit per-repository opt-in; no URL-to-organization derivation. Silent non-reporting is mitigated by the load warning, the Uncovered section and `steward status` |
| Overview rewritten in place plus one tracking issue per needs-human item | overview only; comments only | editing a body notifies nobody; opening an issue notifies watchers |
| Monotonic per-alias sequence plus a fingerprint | content-hash work key | a content hash churns on timestamps or deadlocks on repeated states under unique work keys |
| "Needs human now" on current reset generation via a shared store helper | `status` leaving `needs_human` | a reset never mutates the old row; `--reopen-closed-cr` resets the parent kind, not the CR |
| Self-contained end-of-cycle status pass with atomic claim/complete | status tickets through the generic execution loop | the generic loop, retry and recovery paths assume workspaces, proxies and label notifications that status tickets must not touch |
| Status repository as a `draft-pr` entry exempt from worker-safety requirements | separate list; self-contained entry | keeps the allowlist and validator as the single boundaries while acknowledging status repositories never run workers |

## Appendix B — Changes after review round 1 (Revision 1 → 2)

Content-hash work key replaced by sequence and fingerprint; tracking issues keyed on reset generation with distinct open/close keys; bot-authored non-pull-request marker ownership; scan health written only by writer-locked cycles; recovery, single-writer and notification exemption specified; titles sanitized and untrusted text redacted; status repositories excluded from every daemon loop and from non-status validator operations; `repo_key` normalization; Migration 3; per-provider adapter contracts.

## Appendix C — Changes after review round 2 (Revision 2 → 3)

| Finding | Correction |
|---|---|
| new sequences claimed every cycle while a ticket was active or `needs_human`; stale sequences accepted | at-most-one active or un-reset terminal ticket per alias enforced in the claim transaction; `seq == write_sequence` required; recovery retries the same sequence |
| two-poller claim was false | single writer delegated to `WriterLock`; the at-most-one rule prevents self-racing |
| recovery could not run with null issue numbers or a 16-character fingerprint | full fingerprint in `payload`; `list_open_issues` discovery for both overview and tracking recovery |
| tracking keys collided across aliases and resets; human-close had no trigger | keys carry alias and generation; `status_track_state` keyed by `(ticket_work_key, alias)`; `closed_by_human` state with periodic detection |
| tracking issue title could exceed provider limits | 200-character cap; reason in body |
| fingerprint ignored uncovered repositories, mode and retryability | included |
| redaction order leaked prefixes; neutralization could create credential-like strings | redact → escape → truncate → neutralize → redact again |
| pull requests undetectable | `Issue.is_pull_request` populated by adapters |
| status kinds leaked into retry, recovery and notification paths | dedicated status pass; explicit exclusions |
| non-atomic claim/complete | `claim_status_report` and `complete_status_ticket` |
| secrets collected from one provider; flat scan errors | all providers' `active_secrets()`; `errors_by_repo` |
| doctor and proxy checks broke for observe-only fleets with a status repository | excluded from `all_observe_process` |
| alias retarget used a stale issue number | state reset on retarget |

## Appendix D — Changes after review round 3 (Revision 3 → 4)

| Finding | Correction |
|---|---|
| the blocking set was worded as "terminal", which includes `done` and `superseded` | blocking = active, or `needs_human` / non-retryable `failed` at the ticket's current generation; `done` and `superseded` never block |
| reset-generation suffixes on `number=None` tickets break `Store.claim`, currency and `ticket reset` | status work keys carry no generation suffix; reset works through the watermark keyed by the ticket's own work key; new claims always use fresh keys |
| `cmd_ticket_reset`'s active-sibling guard compared `number`, which is `None` for all status tickets | the guard compares the logical target (alias, token) for tickets without a number |
| `_reconcile_interrupted` intercepted interrupted status tickets before the status pass | status kinds excluded there and in `_retry_pending_notifications` |
| `ticket_is_current` re-derived currency and hid `tracking_only` tickets | uses the store's own target-id derivation; `tracking_only` tickets are listed in the overview but never open tracking issues |
| human-close throttling had no persisted column | `last_human_close_check_at` in `status_report_state` |
| human-close detection skipped ownership checks and error handling | bot-authored, non-pull-request, marker-verified; 404 closes the row, transient errors defer |
| alias retarget left in-flight tickets and tracking rows on the old repository | retarget supersedes old-repository tickets, closes old tracking rows, and validation binds tickets to the alias's current repository |
| `claim_status_report` left sequence and row creation to the caller | the method upserts and locks the state row, computes the sequence, and runs on one connection |
| §6.5 batched completion and mixed scan-state sources | completion immediately after each write; scan state from `errors_by_repo` only |

## Appendix E — Changes after review round 4 (Revision 4 → 5)

| Finding | Correction |
|---|---|
| `ticket_is_current` required kind-level generation equality on CR-bound tickets, hiding every post-reset `ci-fix`/`ready`/`review`/`dep-review` ticket and reopened-issue `ci-wait` tickets | CR-bound tickets are current on the CR generation only, with the kind-level watermark added just for non-tracking parent kinds that `--reopen-closed-cr` advances |
| `status-track` work keys had no sequence, so `Store.claim` returned `terminal` forever after a reset, a 404, an alias move or a retarget | per-target monotonic sequence and `claim_status_track` with the same blocking rule as the overview |
| alias retarget left `status-track` tickets and the state row's repository stale | retarget supersedes both kinds, updates `status_repo_key`, and runs in one transaction |
| `status_track_state` lacked the reasons the text referred to | `close_reason` column |
| ticketless writes named `store.update` | dedicated store methods over `write_tx()` |
| reset guard compared the token alone | `(alias, token)` |
| §7 still said "un-reset terminal"; repository mismatch was not mapped to `superseded` | blocking wording; `stale` reason |

## Appendix F — Changes after review round 5 (Revision 5 → 6)

| Finding | Correction |
|---|---|
| `claim_status_track` upserted a row state before any write and kept a stale `issue_number` on re-open | the row describes completed writes only; the ticket `payload` carries `alias`, `token`, `status_repo_key` and `issue_number`; open validation and recovery read the payload, close reads the row |
| alias retarget superseded tickets and closed rows without scoping to the alias | supersession and closing match `payload.alias` and the old repository; other aliases sharing the repository are untouched |
| `status-report` repository mismatch was not mapped to `superseded` | mismatch, like a lower sequence, is a `stale` reason |
| method count | three atomic store methods |

## Appendix G — Changes after review round 6 (Revision 6 → 7)

A fresh-model review found classes of issues the earlier rounds had not covered: repository role changes with in-flight tickets, secret checking versus text transformations, crashes between claim and execution, recovery ambiguity, body size, and visibility.

| Finding | Correction |
|---|---|
| legacy tickets could still write to a repository that became a status repository through recovery paths that bypass `validate_write` | every legacy execution and recovery path exits early on `is_status_repo`; the direct recovery write is brought behind the validator; conversion is tested |
| one physical repository could be a sink under one provider name and a target under another | physical identity (provider type, host, path) may not appear under two provider names when any entry is a status repository |
| configured secrets were checked only after escaping and truncation, which can split them | secrets are redacted from raw fragments first; the all-provider secret set is passed to both gates |
| tracking markers could not distinguish aliases or repeated opens | markers carry alias and open sequence; close and human-close verify the same identity |
| a first tracking claim had no representable row state | `state` is nullable; null means no completed write |
| a crash right after claim left a blocking `queued` ticket | claims set a lease; `recover_expired` and the status pass recover it |
| an open-issue listing could not prove a create did not happen | recovery lists open and closed issues; incomplete or inaccessible results fail closed |
| overview recovery could record a fingerprint for a body it did not publish | the claim stores the rendered snapshot; retries republish it; recovery requires an exact sequence and digest match |
| retargeting left terminal blockers and lost old issue numbers | all statuses are superseded; retired issue numbers are kept for manual cleanup |
| reporting is not a visibility boundary | audience policy stated; Uncovered stays out of the remote body; links are built from configured URLs and typed numbers |
| populating `is_pull_request` in listings could regress issue scanners | listings stay issue-only; the flag is populated by `get_issue`; a `state` parameter serves recovery |
| scan health and change detection ignored some diagnostics and error changes | error digest in the fingerprint; `last_ok_at` defined |
| no aggregate body budget | per-section caps and trimming order; per-alias isolation |

## Appendix H — Implementation notes (Phases 1–2)

- Store method names: `claim_status_report(alias, status_repo_key, provider, fingerprint, snapshot, now=None)` (adds `provider` and the rendered snapshot; `now` is the claim timestamp used as the validation/write clock) and `claim_status_track(ticket_work_key, alias, status_repo_key, provider, token, operation, title="", body="", close_reason="")`; completion is split into `complete_status_report` and `complete_status_track` instead of one generic `complete_status_ticket`. A public `insert_ticket` helper exists for tests.
- Status tickets carry `payload.claimed_at` (epoch seconds at claim). Publication validates and records `last_written_at` from that clock so a claim and its write share one time base; `min_interval_seconds` is checked with the same clock at claim time and again in `validate_write`.
- Status ticket currency uses the store's reset watermark keyed by the ticket's own work key: `ticket.reset_generation == current_reset_generation(repo_key, kind, ticket.work_key)`.
- Marker formats: overview `<!-- steward:status-report alias=<alias> seq=<n> fp=<16-hex digest> -->` (the fingerprint digest is part of the marker so recovery can compare it); tracking `<!-- steward:status-track ticket=<token> alias=<alias> seq=<n> -->`.
- Outbound assembly: overview and tracking bodies are finalized by `Publisher._sanitize_text(..., expected_marker=<marker>)` (`prepare_outbound_text` with marker stripping, command neutralization, secret detection and the single-marker assertion), and titles with `is_title=True`. The tracking title is `[needs human] <repo_key> <kind> <number or work key>: <reason>` truncated to 200 characters; the body is the sanitized reason followed by the provider link when one exists.
- Overview discovery and tracking recovery list issues with `state="all"` (open and closed) so a human-closed issue is never duplicated. Discovery or listing failures fail closed to `needs_human`.
- Close reasons are decided at claim time: `resolved` when the repository still references the alias, `reference removed` when it no longer does; a 404-marked row is `closed` with `close_reason = deleted`. Adapters raise `ProviderError` without a typed status code, so the 404 check accepts `exc.status_code == 404` or `404`/`not found` in the error text.
- `validate_write(operation="status-track")` performs the ownership/marker check with `get_issue` whenever an issue number is already known (open with `payload.issue_number`, or close with the row's number); the first open performs no remote read.
- `steward doctor` prints `status report <alias>: overview issue #<n>, last written <ts>` or `no overview issue yet (informational)`, and warns `ticket <work key> (<status>) is orphaned on status repository` for non-status tickets left on a status repository.

## Appendix I — Webhook sink revision (Revision 8)

Owner-approved Phase 3 addition: an optional chat webhook second sink for a status-report alias.

- Config: `status_reports.<alias>.webhook` with `url` (secret reference), `format` (`slack` default or `json`) and `events` (subset of `overview`, `track_open`, `track_close`, default all). Absent `webhook` keeps earlier behaviour unchanged.
- Egress decision: daemon-side POST only to the exact configured URL; workers gain no route, proxy token or secret. Non-loopback hosts require https; userinfo/fragment rejected; redirects disabled; 10 s timeout; response body capped at 16 KiB and discarded.
- Delivery semantics: at-most-once per state-derived event key in Migration 4 `status_webhook_events` (`claimed` before the POST, then `delivered`/`failed`); single attempt, no retry; failures never affect the status pass; `closed_by_human` sends no event.
- Sanitization: payloads contain only operator-trusted identifiers/counts (no titles or reasons); assembled JSON passes `prepare_outbound_text` and `detect_secrets` including the webhook URL as a secret; the URL is never stored, logged, or returned by `steward status`/`steward doctor`.
- Acceptance: unit tests cover config validation, payload formats, event filtering, dedupe, redirects/errors and secret handling; the Gitea live-provider CI leg delivers to a loopback HTTP sink and asserts overview/track_open/track_close events, idle silence, and no secret leakage.
