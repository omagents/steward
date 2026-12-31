# Steward Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build `steward`, a single-machine Python daemon that reads GitHub/Gitea/GitLab provider configs and a repository allowlist, safely runs Pi workers to reply to issues, implement issues, review trusted change requests, and repair failed platform CI, then publishes draft changes with deterministic security, idempotency, and crash-recovery guarantees.

**Architecture:** Provider adapters normalize issues, change requests, diffs, and platform CI into common models. The daemon claims stable work keys in SQLite/PostgreSQL, reconciles `waiting_ci` tickets before scans, and runs Pi through JSON-RPC in a sandbox with no SCM secrets or repository auto-loaded config. A separate Publisher revalidates current authorization/head/diff, applies only validated patches in a fresh daemon-owned clone, and performs Git/API writes. Platform CI remains external; Steward only reads its results.

**Tech Stack:** Python 3.12, `httpx`, `PyYAML`, `SQLAlchemy`, `psycopg` (optional Postgres), stdlib `sqlite3`, `git`, Pi JSON-RPC (`pi --mode rpc`), `podman` for untrusted workers, `pytest`.

**Spec:** `docs/specs/2026-12-27-steward-design.md` (Revision 33)

## Global Constraints

- Python >=3.12. Runtime: `PyYAML>=6,<7`, `httpx>=0.27,<1`, `SQLAlchemy>=2,<3`, `node-semver>=0.9,<1` (npm range semantics incl. prerelease tags for dependency-review constraint checks); optional `psycopg[binary]>=3.2,<4` (extra `postgres`), `PyJWT[crypto]>=2.8,<3` (extra `github-app` for `auth_type: github_app`); dev `pytest>=8,<9`.
- Provider types: `github`, `gitea`, `gitlab`; unknown type fails with available types. New providers are adapters only.
- **No repository CI is run or configured by Steward.** Platform CI runs after push; Steward reads checks/logs only.
- `observe` performs no provider/Git/label/comment/review writes. Default is `observe`.
- `draft-pr` requires `sandbox: podman`. `process` is allowed only for unit tests and is never a production write profile. `observe` never clones repos or runs repository tooling, regardless of sandbox setting.
- Provider/DSN/model secrets (including dynamically minted `github_app` `ghs_...` installation tokens exposed via `provider.active_secrets()`) never appear in logs, prompts, argv, git remotes, SQLite/Postgres payloads, outbound bodies, or Pi/helper environments. Secret names are never used as the filtering mechanism. A daemon-side scoped egress/model proxy holds real model credentials and starts before doctor/worker runs; workers receive only per-task proxy tokens (with per-task request/token/byte budgets), revoked on worker exit.
- `egress_proxy` uses a host Unix domain socket at `socket_path` with explicit upstreams, inference/OSV method+path allowlists, and `osv_proxy_prefix` normalization. The worker container uses `--network=none`; an image-provided forwarder maps container-local `127.0.0.1:18765` to the bind-mounted socket. Both model and OSV routes require the scoped proxy token; non-inference upstream endpoints are rejected.
- `observe` is API-only: no repo clone and no Pi/patchbot/ddslop execution. Discovery/workers run only for `draft-pr` repos; `process` is allowed for all-repos-observe and unit tests, never as a write profile.
- Non-loopback providers require HTTPS. Authenticated requests never forward credentials across redirects. HTTP 429 and rate-limited HTTP 403 (`Retry-After`, `X-RateLimit-Remaining: 0`, GitHub secondary rate-limit body) classify as retryable `ProviderRateLimitError` across all providers.
- Worker runtime: `pi --mode rpc --no-session --no-context-files --no-extensions --no-skills --tools <allowed>` (exact flags verified against `pi --help` in the pinned `agent.image`; optional flags such as `--no-mcp` passed only if confirmed supported by pinned `pi --help`); prompt via RPC stdin, not argv; reply/review uses read-only tools.
- No host Git command in worker-controlled `.git` metadata. Worker container C1 is terminated (`podman rm -f`) on Pi exit before a fresh read-only networkless extraction container C2 (`--read-only`, `repo/` mounted `:ro`, bounded `--tmpfs /tmp` for `GIT_INDEX_FILE`/`GIT_OBJECT_DIRECTORY` with `GIT_ALTERNATE_OBJECT_DIRECTORIES=/work/repo/.git/objects`, no `commit_all` in C2) extracts both newly created untracked files and C1-committed changes against `<base_sha>` and streams patch text over a bounded stdout pipe (`max_patch_bytes`); no host reads of worker-writable handoff files without `O_NOFOLLOW | O_NONBLOCK` + regular-file + byte-cap guards. Sandbox `PatchSet` is untrusted text only; ignore sandbox file/line metadata. Publish re-parses and independently verifies staged `git diff --cached --raw` and cumulative three-dot `git diff $(git merge-base <base> HEAD)..HEAD` in a fresh daemon-owned clone with exact origin, hooks disabled, credential helpers cleared, and **binary patches rejected by default**.
- Every daemon Git invocation uses `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`; no global `safe.directory`.
- Every write is preceded by fresh operation-scoped validation; violations fail closed. Code-task diff-budget and protected-path checks apply exclusively to Steward-authored pushes (`issue`/`ci-fix`/`janitor`/`security`/`retro`), never to `review` or `ready`. Steward-owned terminal cleanup mutations (removing `steward:in-progress`, adding `steward:needs-human`) are exempt from the stop-label absence check.
- Issue `steward:ready`/`steward:reply` labels require a verified repository writer/maintainer actor (never triage/template/bot self-label) and unmodified issue content by non-writers after the label event; issue prompts exclude post-authorization non-writer comments.
- Outbound provider payloads pass secret detection, fixed-point Steward marker stripping, AND provider-aware GitLab quick-action / cross-provider chat-ops command neutralization on the final assembled payload before any API write.
- `review` defaults to `false`; `steward/` CRs require fork=false plus a matching local ticket, and **all automatic review/ci-fix/ready on `steward/` branches require current head equals the last Steward-published (or explicitly adopted) head**. Other automatic review is limited to allowlisted non-fork human authors. Forks are excluded in MVP.
- Same-repository `steward/*` branches and draft CRs may run only unprivileged CI with no deployment/registry/write secrets, **read-only default CI job token permissions** (`GITHUB_TOKEN` / `CI_JOB_TOKEN`), and tag/release push protections; secret-bearing jobs require human approval after review and are configured via per-repo `approval_gated_checks` (never overlapping `required_checks`).
- `reply/review/ready/retro` success → `done`; `retro published` → `waiting_ci`; `issue/janitor/security/ci-fix` awaiting platform CI → `waiting_ci`; unknown kind/result transitions are errors. Retryable failure/base movement/rate-limit uses `interrupted` or `retry_wait`, not terminal done. Human-head takeover is terminal `superseded`, never retryable `interrupted`. Terminal transitions remove `steward:in-progress` and record notification failures for retry.
- Ready requires at least one non-exempt blocking `pass` check and every `required_checks` entry at bucket `pass` (non-empty `required_checks` required for `draft-pr` unless explicitly opted out via `allow_empty_required_checks: true` with warning); all-skip or gated-only is not ready. Reconcile keeps waiting until required checks pass and grace elapses, and never writes ready directly.
- CI-fix attempt marker is exactly `<!-- steward:ci-fix gen=<reset_generation> attempt=N -->`; next attempt is `max(completed attempts in current reset generation, parsed remote markers in current reset generation) + 1`; retry_wait/interrupted reuses its existing attempt. `parse_attempt` and `is_needs_human` accept markers only from the authenticated bot login, never third-party spoofed comments.
- Work keys omit the generation suffix for generation 0 and append `:r<generation>` at the end for generation > 0 (for example `ci-fix:<repo>:7:2:r1`).
- Every logical operation has a stable `work_key`, atomic claim, total transition, and crash recovery. `needs_human`/non-retryable `failed` never auto-reruns without explicit reset.
- No vector database. Memory is DB-backed; only human-approved memory is injected into prompts.
- Retro may change `prompts/**`/`docs/**` or create pending memory only. No core code/tests/CI/credentials/sandbox/security config changes.
- MVP execution is sequential; no `max_parallel_tasks` setting.
- Each task ends with a scoped `git commit`.

## Review Focus

1. **Worker-controlled Git metadata and hooks** — Task 11 test `test_push_never_uses_worker_git_metadata`: rewritten origin, malicious pre-push hook, and credential helper cannot execute or receive a canary token.
2. **Sandbox/secret isolation** — Task 10 tests: worker cannot read daemon config/state/model secrets, peer workspaces, or parent/peer processes; Task 2 tests default-deny env with custom secret names and `STEWARD_DATABASE_URL`.
3. **Untrusted review authorization** — Task 9 tests fork/non-allowlisted PRs are not selected; Task 11 tests trust/head/labels are revalidated before review submission.
4. **Fail-closed publication** — Task 11 tests CI-fix protected paths, over-budget diffs, stale head, revoked labels, and green-ready races all block writes; Task 12 tests scanner errors are not clean.
5. **Provider contract correctness** — Tasks 3–6 cover Gitea WIP/draft + label IDs + raw diff, GitHub/Gitea issue filtering, GitLab MR head_pipeline + pagination/allow_failure + `/diffs`, and GitHub review `commit_id`/inline fallback.
6. **State machine/idempotency/recovery** — Tasks 7–9 cover all-status work-key uniqueness, total kind/result transitions, waiting-CI attempt 1→2→3, two-poller races, terminal suppression, and crash-after-side-effect recovery.
7. **Memory and prompt-injection persistence** — Tasks 8/12 tests retro memory is pending until human approval, secret/injection content is not injected, and prompt cap includes memory.
8. **Operational completeness** — Task 13 covers lock behavior for `run --once`, per-repo error isolation, retro scheduler/CLI, and single branch identity; Task 14 is the required adversarial acceptance suite.

---

## File Structure

```
steward/
├── pyproject.toml
├── .gitignore
├── AGENTS.md
├── config/steward.example.yaml
├── src/steward/
│   ├── __init__.py
│   ├── config.py
│   ├── models.py
│   ├── state.py
│   ├── store.py
│   ├── postgres_store.py
│   ├── providers/
│   │   ├── __init__.py
│   │   ├── base.py
│   │   ├── http.py
│   │   ├── registry.py
│   │   ├── github.py
│   │   ├── gitea.py
│   │   └── gitlab.py
│   ├── scan.py
│   ├── dep_review.py
│   ├── reconcile.py
│   ├── prompts.py
│   ├── sanitize.py
│   ├── model_proxy.py
│   ├── gitops.py
│   ├── pi_rpc.py
│   ├── sandbox.py
│   ├── validation.py
│   ├── publish.py
│   ├── maintenance.py
│   ├── retro.py
│   ├── orchestrator.py
│   └── cli.py
├── containers/
│   ├── Containerfile      # single delivery image (daemon + worker roles)
│   └── forwarder.sh
├── charts/steward/            # Helm chart (the only Kubernetes delivery path)
│   ├── Chart.yaml
│   ├── values.yaml
│   └── templates/             # deployment, configmap, secret, pvc, serviceaccount, _helpers
├── deploy/compose/docker-compose.yaml  # docker compose delivery (same image)
├── .github/
│   └── workflows/
│       ├── ci.yml             # unprivileged CI: pytest, image build (:canary on main only), sandbox, kind chart E2E, live providers
│       └── release.yml        # tag v* or manual dispatch: image :<version>/:latest + chart OCI artifact
├── prompts/
│   ├── issue_fix.md
│   ├── issue_reply.md
│   ├── ci_fix.md
│   ├── pr_review.md
│   ├── dep_review.md
│   ├── janitor.md
│   ├── security_fix.md
│   └── retro.md
├── docs/
│   ├── specs/2026-12-27-steward-design.md
│   ├── plans/2026-12-27-steward-implementation.md
│   └── runbooks/
│       ├── deployment.md
│       ├── onboarding-repo.md
│       ├── pilot-openstor.md
│       ├── drycc-local.md
│       └── retro-and-evolution.md
└── tests/
    ├── conftest.py
    ├── test_config.py
    ├── test_models_state.py
    ├── test_provider_base.py
    ├── test_provider_github.py
    ├── test_provider_gitea.py
    ├── test_provider_gitlab.py
    ├── test_provider_contract.py
    ├── test_store.py
    ├── test_store_postgres.py
    ├── test_prompts.py
    ├── test_golden_prompts.py
    ├── test_scan_reconcile.py
    ├── test_dep_review.py
    ├── test_sandbox_worker.py
    ├── test_publish.py
    ├── test_maintenance_retro.py
    ├── test_orchestrator.py
    ├── test_adversarial.py
    └── integration/
        └── test_real_git_podman.py
```

---

### Task 1: Config, normalized models, and state contracts

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `AGENTS.md`, `config/steward.example.yaml`, `src/steward/__init__.py`, `src/steward/config.py`, `src/steward/models.py`, `src/steward/state.py`, `tests/test_config.py`, `tests/test_models_state.py`

**Interfaces:**
- Config dataclasses: `ProviderConfig` (includes GitHub `auth_type="token"` / optional `github_app` fields `app_id`, `installation_id`, `private_key`, Gitea `wip_prefixes=("WIP: ", "[WIP] ")`, and optional `min_version`), `RepoConfig`, `ServerConfig` (includes `name="steward"`), `StorageConfig`, `EgressProxyConfig`, `AgentConfig`, `RetroConfig`, `LabelConfig`, `SecurityConfig`, `Config`, `ConfigError`; `load_config(path, env=None, known_types=("github","gitea","gitlab"))`.
- `EgressProxyConfig`: `socket_path`, `model_upstream_url`, `model_upstream_token` (secret ref), `model_auth_header`, `max_requests_per_task=100`, `max_total_tokens_per_task=500000`, `max_response_bytes_per_task=16777216`, `model_allowed_methods_paths` (inference POSTs only), `osv_upstream_url`, `osv_proxy_prefix`, `osv_allowed_methods_paths` (read-only lookups), `allowed_routes=("model","osv")`.
- `AgentConfig.model_proxy_url` is the container-local `http://127.0.0.1:18765` forwarder root (no `/v1` suffix) to that socket, with `--network=none`.
- `AgentConfig`: `runtime="pi-rpc"`, `sandbox="podman"`, `image` (pinned digest), `container_uid=10001`, `container_gid=10001`, `container_socket_path="/run/steward/egress.sock"`, `provider="openai"`, `api_protocol="openai-responses"` (explicit `openai-completions|openai-responses|anthropic-messages`), `model="gpt-5.4"`, `model_proxy_url` (container-local forwarder), `proxy_token_ttl_seconds=3600`, `max_patch_bytes=2097152`, `max_worker_output_bytes=8388608`, `timeout_seconds=3600`. The only socket setting is `egress_proxy.socket_path`.
- `RepoConfig`: `url`, `provider`, `language`, `mode="observe"`, `review=False`, `review_draft=False`, `allowed_authors=()`, `slop_gate="none"`, `security` (includes `interval_hours=168`, `unavailable_backoff_hours=6`, `allow_lockfile_changes=False`), `janitor=False`, `janitor_interval_hours=168`, `janitor_unavailable_backoff_hours=6`, `protected_paths=()`, `required_checks=()`, `allow_empty_required_checks=False`, `approval_gated_checks=()`, `non_blocking_checks=()`, `chatops_deny_patterns=()`, `ready_grace_seconds=120`, `waiting_ci_timeout_seconds=3600`, `open_cr_limit=3`, `max_retries=5`, `max_attempts=3`, `max_changed_lines=300`, `max_log_lines=300`, `max_prompt_bytes=32000`, `labels`.
- Models: `RepoRef`, `Issue` (includes `updated_at`, optional `last_edited_at`, `last_editor`), `IssueEdit(field: Literal["title","body","unknown"], editor: str | None, edited_at: str)`, `EditProvenance(supported: bool, edits: tuple[IssueEdit, ...] = (), unexplained_update: bool = False)`, `LabelEvent(event_id, label, actor, created_at)`, `Comment` (includes `updated_at`), `ChangeRequest` (includes `is_fork=True` by default and `head_repo=None` treated as fork/untrusted, `author_association`, `head_repo`, `merged=False`), `ChangedFile`, `Check` (includes `waiting_for_approval=False`), `CheckSet(checks, complete, overall_bucket, fingerprint)` plus `aggregate_checks(checks, *, complete, required_checks=(), approval_gated_checks=(), non_blocking_checks=())`, `DiffResult(text, truncated)`, `ReviewComment(path,line,body,severity,side)`, `ProviderUser`.
- State: `TicketStatus` enum (`queued|running|waiting_ci|retry_wait|interrupted|superseded|needs_human|done|failed`), `PublishOutcome` enum (`published|done|needs_human|retry_wait|interrupted|superseded|skipped|observe`), `transition(kind, outcome) -> TicketStatus | None`, `make_work_key(...)`, `attempt_marker`, `parse_attempt`, `is_needs_human`, `changed_line_count`, `within_budget`, `protected_paths_touched`.
- `transition`: `issue/janitor/security/ci-fix/retro` + `published` → `waiting_ci`; any kind + `done` → `done`; any kind + `needs_human` → `needs_human`; any kind + `retry_wait` → `retry_wait`; any kind + `interrupted` → `interrupted`; any kind + `superseded` → `superseded` (terminal); any kind + `observe`/`skipped` → `superseded` (terminal but explicitly resettable; transient ready validation must return `retry_wait`, not skipped); otherwise `None`.

- [ ] **Step 1: Write failing tests**

`tests/test_config.py` asserts: example config loads; `review` defaults false; every `draft-pr` with `sandbox: process` raises `ConfigError` (there is no production process opt-in); unknown provider lists `gitea, github, gitlab`; missing env/file secrets fail; HTTPS required for non-loopback provider URLs and both egress_proxy model/OSV upstream URLs (plaintext non-loopback model_upstream_url/osv_upstream_url rejected); provider host/repo mismatch fails; no `checks` or `max_parallel_tasks` accepted; egress proxy socket/upstream/token/routes/per-task budgets and pinned image are present; `agent.api_protocol` is one of openai-completions/openai-responses/anthropic-messages; Gitea `wip_prefixes` (non-empty list) is on ProviderConfig, not RepoConfig; GitHub `auth_type: github_app` validates `app_id`/`installation_id`/`private_key` and redacts `private_key` in repr; `mode: draft-pr` requires non-empty `required_checks` unless `allow_empty_required_checks: true` (which emits a warning, and is forbidden on `retro.target_repo`); any name/glob in `approval_gated_checks` or `non_blocking_checks` matching `required_checks` raises `ConfigError`; `observe` never clones or runs Pi/patchbot/ddslop; `egress_proxy.bind_host`/`0.0.0.0` is not a supported config; `retro.enabled` requires the target repo to exist with non-empty `required_checks`; observe target is allowed and returns API-only no-op for emergency rollback, while draft-pr target requires podman.

`tests/test_models_state.py` asserts: `CheckSet.complete` and `DiffResult.truncated` are preserved; `aggregate_checks` excludes `approval_gated_checks` only when `waiting_for_approval=True` (failing approval-gated checks remain blocking), excludes `non_blocking_checks`, keeps unconfigured `waiting` checks blocking, returns `unknown` when only gated/non-blocking checks exist, and folds effective classification into `CheckSet.fingerprint`; `LabelEvent`, `IssueEdit`, `EditProvenance`, and `ChangeRequest.merged` exist; fork/association fields exist and `is_fork` defaults to true for missing head/source repo; `make_work_key("ci-fix", repo, 7, attempt=2, reset_generation=1) == "ci-fix:<repo>:7:2:r1"`; `transition("review", PublishOutcome.done) == TicketStatus.done`; `transition("issue", PublishOutcome.published) == TicketStatus.waiting_ci`; `superseded` maps to terminal `TicketStatus.superseded`, not retryable interrupted; invalid transition returns `None`; attempt markers include reset generation; normal tests are not globally protected, but `.github/workflows/x.yml`, `.github/actions/**`, `.github/dependabot.yaml`, `.gitlab/**`, `AGENTS.md`, `docs/CODEOWNERS`, and `evals/**` are rejected.

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/test_config.py tests/test_models_state.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement config/models/state**

Implement frozen dataclasses and exact validation rules. `ProviderConfig`/`StorageConfig` repr redacts token/DSN. `RepoConfig.key` is `provider:host/path` with lowercased host, scheme and `.git` stripped. `make_work_key` formats: issue `issue:<repo>:<n>`, reply `reply:<repo>:<n>:<request_id>`, ci-fix `ci-fix:<repo>:<n>:<attempt>` with optional reset suffix `:r<generation>` appended at the end (for example `ci-fix:<repo>:7:2:r1`), ready `ready:<repo>:<n>:<head_sha>:<check_fingerprint>` (CheckSet fingerprint hashes latest run/attempt IDs, names, suites and buckets so same-head re-run green gets a new key), review `review:<repo>:<n>:<head_sha>`, scheduled `<kind>:<repo>:<period>`; security/janitor use advisory/candidate fingerprint rather than date. Reset suffix is appended for all kinds when `reset_generation > 0`. Use `pathlib`/URL parsing, not string concatenation for host matching.

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest tests/test_config.py tests/test_models_state.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add pyproject.toml .gitignore AGENTS.md config/steward.example.yaml src/steward/__init__.py src/steward/config.py src/steward/models.py src/steward/state.py tests/test_config.py tests/test_models_state.py
git commit -m "feat(core): define config, normalized models, and total state contracts"
```

---

### Task 2: Provider base, HTTP transport, registry, and default-deny env

**Files:**
- Create: `src/steward/providers/base.py`, `src/steward/providers/http.py`, `src/steward/providers/registry.py`, `src/steward/sanitize.py`, `src/steward/model_proxy.py`, `tests/test_provider_base.py`

**Interfaces:**
- `ProviderError`, `ProviderAuthError`, `ProviderRateLimitError(retry_after_seconds: float | None = None)`, `ProviderUnsupported` (optional `change_request` attachment for HTTP-201 draft-readback mismatch), `sanitize_error(text, secrets)`.
- `SCMProvider` methods exactly as spec §6, including `__init__(..., token: str | None = None, ...)`, `get_git_credentials(repo) -> tuple[str, str]`, `active_secrets() -> Collection[str]`, `can_actor_write`, `get_issue_label_event`, `get_issue_edit_provenance(repo, number, *, since) -> EditProvenance`, `probe_repo_capabilities`, `list_checks(..., change_request_number=None, required_checks=(), approval_gated_checks=(), non_blocking_checks=()) -> CheckSet`, `get_change_request_diff(...) -> DiffResult`, and `submit_change_request_review(..., expected_head_sha, ...)`.
- `HttpxClient`: follows no cross-origin credential redirect; `follow_redirects=False` by default; helper handles only same-origin HTTPS redirects with all credential headers removed. `Authorization`, `PRIVATE-TOKEN`, cookies are never forwarded to a different origin. Classifies **HTTP 429** and **HTTP 403 rate-limit responses** (`Retry-After` header, `X-RateLimit-Remaining: 0` / `RateLimit-Remaining: 0`, or GitHub secondary rate-limit / abuse-detection response body) as retryable `ProviderRateLimitError(retry_after_seconds=...)` with bounded backoff across all providers; non-rate-limit HTTP 403 remains permanent `ProviderAuthError`.
- Host and container home paths are separate: `host_sandbox_home` is daemon-written and mounted read-only at `container_sandbox_home=/run/steward/home`; worker HOME uses the container path, with 0750/0640 `0:container_gid` mapped ownership or ACLs (or container-owned copy) so UID 10001 can read models.json. Each task mounts a writable parent with separate repo/, cache/, and tmp/ siblings; build_worker_env sets XDG_CACHE_HOME, TMPDIR, GOCACHE, and npm_config_cache to non-repo paths so tool writes never enter patch extraction. Doctor/real Podman tests verify readability and cache/tmp writes without Git pollution.
- `write_pi_models_config(host_sandbox_home: Path, *, api_protocol: Literal["openai-completions","openai-responses","anthropic-messages"], model: str, model_proxy_url: str) -> Path`: writes a minimal `~/.pi/agent/models.json` custom provider `steward` with `apiKey="$STEWARD_MODEL_PROXY_TOKEN"` and the configured model id. Config `model_proxy_url` stays origin/root-only, but emitted Pi `baseUrl` appends `/v1` for `openai-completions`/`openai-responses` and remains origin-only for `anthropic-messages`; Pi starts with `--provider steward --model <model>` and never host auth files. Unit/smoke tests assert OpenAI `/v1/chat/completions` or `/v1/responses` and Anthropic `/v1/messages` proxy paths without duplicate `/v1`.
- `build_worker_env(base_env, *, container_sandbox_home: Path, role: Literal["pi","patchbot","ddslop"], model_proxy_url: str, proxy_token: str | None = None, secret_values=(), secret_names=()) -> dict`: starts empty and adds only `PATH`, `HOME=str(container_sandbox_home)`, `LANG`, `LC_ALL`, non-repo `XDG_CACHE_HOME`, `TMPDIR`, `GOCACHE`, `npm_config_cache`, and role-scoped values. `role="pi"` gets `routes={"model"}` + proxy token; `role="patchbot"` gets `routes={"osv"}` + proxy token; `role="ddslop"` gets no proxy token or socket. Inbound proxy auth is accepted as `Authorization: Bearer` (OpenAI/OSV) or `x-api-key` (Anthropic) before both are stripped. Every configured provider/DSN/model secret value and referenced environment variable name is explicitly removed. No real model credential is ever passed.
- `ModelProxy` in `src/steward/model_proxy.py`: daemon-side Unix-socket egress proxy configured by `EgressProxyConfig`; holds real model credentials, issues per-task scoped/revocable tokens with per-task request-count (`max_requests_per_task`), usage-token (`max_total_tokens_per_task`), and fallback response-byte (`max_response_bytes_per_task`) budgets (exhaustion returns HTTP 429 `steward_proxy_budget_exceeded` and revokes the task token so the daemon terminates the ticket to `needs_human`), forwards only `model_allowed_methods_paths` inference POSTs and `osv_allowed_methods_paths` read-only OSV lookups, both requiring the scoped proxy token. It builds upstream requests from an explicit inbound header allowlist (Content-Type: application/json, Accept, anthropic-version for Anthropic) plus daemon-injected model_auth_header; all other worker headers including Host/Content-Length/Transfer-Encoding/Cookie/Authorization/x-api-key/OpenAI-Beta/anthropic-beta are dropped, and httpx recomputes framing from re-serialized validated JSON, injects `model_auth_header` only on `model` routes, and sends no auth header on `osv`. Per-task tokens are role-scoped: Pi gets `routes={"model"}`, patchbot gets `routes={"osv"}`, and ddslop gets no proxy token or socket mount. ModelProxy supports stream=true SSE incremental pass-through for all three protocols with bounded response bytes/time and abort/timeout propagation closing upstream on Pi exit/cancellation. Non-inference upstream endpoints (`/v1/files`, `/v1/batches`, DELETE, etc.) are rejected. ModelProxy pins body.model == agent.model and only the single path matching agent.api_protocol; OpenAI Responses and Chat Completions reject explicit store=true and inject store=false when omitted; Responses additionally rejects previous_response_id/background, denying arbitrary models, cross-protocol routes, and upstream response chaining. Inference JSON bodies are bounded and schema-filtered: text content, bounded OpenAI Responses reasoning replay items (summary/encrypted_content only, no remote references), Anthropic thinking/redacted_thinking replay blocks, plus protocol-specific local tool call/result blocks (function_call/function_call_output/tool_calls/role=tool/tool_use/tool_result) are allowed with recursive nested-content validation; remote image/file/audio URLs anywhere including tool outputs, web_search_options, plugins, MCP, and provider-hosted tools (web_search/file_search/code_interpreter/computer/image_generation) are rejected. `tools` allows only local function tools matching enabled Pi tool names (read/write/edit/bash/grep/find/ls as applicable); unknown/server-side tools fail closed, preventing repository exfiltration through upstream fetch/tool channels. It is started by `StewardDaemon`/doctor before Pi and stopped after use. The worker uses `--network=none` and an image-provided forwarder maps container-local `127.0.0.1:18765` to the bind-mounted socket.
- JSON parsing/re-serialization applies only to POST routes (model and OSV query/querybatch). OSV GET /v1/vulns/<id> requires empty body, no query string, and a single safe ID segment `^[A-Za-z0-9._:-]+$` (colon allowed for distro advisories) while rejecting `..`, `/`, `%`, query strings, and non-empty bodies.
- Path handling is explicit: `model_upstream_url` and `model_proxy_url` are origin/root only (no `/v1` suffix). The proxy joins origin + normalized `/v1/...` exactly once (no duplicate `/v1`, no `..` or encoded traversal), upstream redirects are disabled, and `model_auth_header` follows provider (`Authorization: Bearer` for OpenAI, `x-api-key` for Anthropic plus forwarded `anthropic-version`). `/osv` is stripped before canonicalization and `/v1/...` is matched after normalization. `fetch_presigned_log(url)`: follows at most one HTTPS redirect with every credential header/cookie removed and strict byte/time cap for pre-signed CI log URLs.
- `build_worker_env` also emits `agent.provider`/`agent.model`, the proxy URL/token, and the generated patchbot `feeds.internal` proxy URL/token so OSV requests use the same scoped route without direct internet.
- `detect_secrets(text, secret_values) -> list[str]`: used by Publisher to reject any outbound provider write containing configured secrets; separate from lossy prompt/artifact redaction.
- `neutralize_outbound_commands(text, *, provider_type: str, is_title: bool = False, deny_patterns: Sequence[str] = ()) -> str`: provider-aware outbound command/quick-action neutralizer applied by the shared Publisher on the final assembled outbound payload (Invariant 12). On GitLab, escapes leading `/` → `\/` on every line (after optional whitespace, blockquote `>`, or list markers, regardless of code fences, iterating to a fixed point) and collapses titles to single-line with leading `/` escaped; across all providers, neutralizes built-in slash-command prefixes and denied bot mentions (`@bors`, `@mergifyio`, plus `chatops_deny_patterns`) and asserts fail-closed that no raw quick-action or denied chat-ops command remains.
- `PROVIDER_FACTORIES`, `register_provider`, `create_provider`, `available_types`, `build_repo_ref`.

- [ ] **Step 1: Write failing tests**

Tests:
- `test_http_never_leaks_private_token_on_cross_origin_redirect`: mock 302 to attacker; assert no redirected credential headers or no redirected request.
- `test_http_allows_only_same_origin_https_redirect_without_secrets`.
- `test_http_classifies_429_and_rate_limit_403_as_retryable`: HTTP 429 with `Retry-After`, GitHub 403 with `X-RateLimit-Remaining: 0` + `X-RateLimit-Reset`, GitHub 403 secondary rate-limit JSON body all raise retryable `ProviderRateLimitError` with computed backoff; genuine permission 403 raises permanent `ProviderAuthError`.
- `test_non_loopback_http_provider_rejected` (config also covered in Task 1).
- `test_worker_env_default_deny`: base contains `GH_AUTH`, `STEWARD_DATABASE_URL`, `PATH`, `SAFE_MODEL_KEY`; output contains only proxy URL/token and no real model/SCM/DSN secret values; custom secret name cannot be allowlisted.
- `test_model_proxy_token_is_scoped_revocable_and_contains_no_real_key`: daemon starts proxy before doctor, Pi receives only scoped token and provider/model config, OSV uses same proxy route with token, worker exit revokes token before publish.
- `test_model_proxy_enforces_per_task_request_token_and_byte_budgets`: exceeding `max_requests_per_task`, `max_total_tokens_per_task`, or fallback `max_response_bytes_per_task` returns HTTP 429 `steward_proxy_budget_exceeded` and revokes the task token.
- `test_proxy_rejects_non_inference_upstream_endpoints`: `/v1/files`, `/v1/batches`, DELETE and other routes are denied even with valid task token; OSV route also requires token.
- `test_proxy_sse_streaming_and_abort`: stream=true for OpenAI completions/responses and Anthropic messages forwards incremental SSE without whole-response buffering; abort/timeout closes upstream and enforces byte/time caps.
- `test_proxy_pins_model_protocol_and_disables_response_storage`: arbitrary body.model, protocol-mismatched paths, Responses store=true, previous_response_id and background are rejected; the configured model/path with store=false passes.
- `test_proxy_allows_bounded_multiturn_reasoning_replay`: OpenAI Responses reasoning summary/encrypted_content and Anthropic thinking/redacted_thinking replay under store=false pass; remote references inside them fail.
- `test_proxy_rejects_upstream_fetch_and_hosted_tools`: remote image_url/input_image/file references, web_search/file_search/code_interpreter/MCP/computer tools, plugins and unknown function tools are rejected; text-only prompts and enabled local Pi function tool schemas are accepted.
- `test_presigned_log_redirect_strips_all_credentials_and_enforces_https_size_cap`.
- `test_sanitize_error_redacts_multiple_secret_values_and_truncates` (including dynamic secrets returned by `provider.active_secrets()`).
- `test_scm_provider_git_credentials_and_active_secrets_defaults`: static-token providers return `(username, token)` and include static token in `active_secrets()`; `token=None` is permitted on base `SCMProvider.__init__` for dynamic-auth subclasses like `github_app`.
- `test_outbound_body_redacts_scm_dsn_model_secrets`: provider comments/reviews/CR bodies/commit/branch/patch content are rejected when they contain any canary secret; local logs/prompts/artifacts are lossy-redacted, not publication-rejected.
- `test_neutralize_outbound_commands_gitlab_and_chatops`: GitLab `/label ~"steward:ready"`, `/approve`, `/merge`, fenced breakout, indented, quoted, and newline-smuggled MR titles are neutralized; GitHub/Gitea/GitLab `/lgtm`, `/ok-to-test`, `@bors r+`, `@mergifyio`, and custom `chatops_deny_patterns` are neutralized and post-check fails closed if any raw command remains.

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/test_provider_base.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement base/http/registry/sanitize**

Implement spec contract. Do not use substring-only secret filtering: pass all configured secret values and referenced variable names explicitly. For helper commands, reuse `build_worker_env`. Add daemon-side model proxy and one shared outbound sanitizer used by Publisher for every provider comment/review/CR body/commit/branch/artifact. `available_types()` is sorted. `build_repo_ref` returns normalized `RepoRef`.

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest tests/test_provider_base.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/steward/providers/base.py src/steward/providers/http.py src/steward/providers/registry.py src/steward/sanitize.py src/steward/model_proxy.py tests/test_provider_base.py
git commit -m "feat(providers): add safe transport, registry, and default-deny env"
```

---

### Task 3: GitHub adapter

**Files:**
- Create: `src/steward/providers/github.py`, `tests/test_provider_github.py`
- Modify: `src/steward/providers/__init__.py`

**Interfaces:**
- `GitHubProvider.type_name="github"`; capabilities include `issues`, `change_requests`, `checks`, `logs`, `draft`, `labels`, `comments`, `inline_reviews`, `server_enforced_review_head`.
- Auth modes: `auth_type="token"` (Bearer token, `check_auth` via `GET /user`, `get_git_credentials(repo)` returning `("x-access-token", token)`, fine-grained PAT for public repos or dedicated-bot classic PAT for private repos) and `auth_type="github_app"` (`token=None`, mints/refreshes 1-hour installation access tokens via App JWT; `check_auth` resolves bot login `{slug}[bot]` via `GET /app`; `get_git_credentials(repo)` returns `("x-access-token", fresh_installation_token)` with proactive pre-expiry refresh when remaining TTL `< 300s`; `active_secrets()` returns `private_key` plus every dynamically minted `ghs_...` installation token retained in an in-memory redaction set for the process lifetime).
- `list_open_issues`: discard entries with `pull_request` before `Issue` normalization, preserving pagination.
- `get_issue_label_event`: paginate issue events to the latest page and return the newest `labeled` `LabelEvent(event_id, label, actor, created_at)` for `steward:ready` or `steward:reply`. `can_actor_write` calls `GET /repos/{owner}/{repo}/collaborators/{username}/permission` and requires `permission in {"write", "maintain", "admin"}` and non-self-bot actor. `get_issue_edit_provenance(repo, number, *, since)` checks **both** GraphQL `lastEditedAt`/`userContentEdits(last: 20)` (body edits; returning `unexplained_update=True` on truncated history or GraphQL error while `issue.updated_at > since`) AND paginated REST issue events for `event == "renamed"` after `since` (title edits), without false positives from benign comments or `steward:in-progress` label writes.
- `get_change_request_diff`: `Accept: application/vnd.github.v3.diff`, returns `DiffResult(text, truncated)`. HTTP 406/too-large diff raises `ProviderUnsupported`.
- `submit_change_request_review`: payload includes `commit_id=expected_head_sha` (enforced server-side); event maps `comment→COMMENT`, `request_changes→REQUEST_CHANGES`; `approve` raises `ProviderUnsupported`; inline comments include `side`; on inline 422, retry once summary/body only. If CR author is the authenticated Steward bot, submit `COMMENT` with the verdict in the body (GitHub rejects request-changes on one's own PR).
- Ready/draft: GraphQL node id + `markPullRequestReadyForReview` / `convertPullRequestToDraft`; URL `https://api.github.com/graphql` for github.com and `{url}/api/graphql` for GHES, with sanitized error mapping.
- `list_change_request_reviews`: returns review author, commit_id, and body marker (`<!-- steward:review head=<sha> -->`) for crash recovery. `get_branch_head` uses exact `GET /branches/<urlencoded-branch>` and returns `commit.sha` only when the response object's `name` equals the requested branch; any other result returns `None`. `find_change_request_by_branch` uses `GET /pulls?state=all&head=<owner>:<branch>` and selects only a CR whose `head.repo.full_name == base.repo.full_name` (not a fork) and exact head branch for closed/merged recovery; populates `ChangeRequest.merged`.
- Empty combined-status (`total_count=0`) is ignored for Actions-only repositories.
- `list_checks`: combines check-runs and commit statuses; non-rate-limit HTTP 403 on `/commits/{ref}/check-runs` raises `ProviderAuthError` immediately (fail-closed, never silently masquerading as pending); `CheckSet.complete` false on other incomplete fetch; sets `Check.waiting_for_approval=True` for `status == "waiting"` (Environment required-reviewer gate) and delegates to shared `aggregate_checks` with `required_checks`/`approval_gated_checks`/`non_blocking_checks`.
- `probe_repo_capabilities`: probes `GET /commits/{default_head}/check-runs` (failing closed on 403), `GET /commits/{default_head}/status`, `GET /actions/runs?per_page=1`, and `GET /repos/{owner}/{repo}/actions/permissions/workflow` (failing `draft-pr` repos on `default_workflow_permissions != "read"` or `can_approve_pull_request_reviews == true`, warning on 403/404).
- `get_check_log`: Actions job id only when `details_url` matches configured provider origin and `/{owner}/{repo}/actions/runs/.../job/{id}` (or `app.slug == "github-actions"`), then `GET /actions/jobs/{id}/logs`; other external checks/statuses return `None` without an Actions request. Handle a pre-signed cross-origin 302 using Task 2's credential-free `fetch_presigned_log` (HTTPS, one redirect, size/time cap), return last `max_lines`; other failures/non-Actions checks → `None`.

- [ ] **Step 1: Write failing tests**

MockTransport tests:
- labeled PR with `pull_request` in issues response is excluded; labeled real issue remains.
- `auth_type="github_app"` mints/caches installation token, resolves `{slug}[bot]` via `GET /app`, proactively refreshes `get_git_credentials(repo)` when remaining TTL `< 300s` (returning `("x-access-token", fresh_ghs_token)`), and exposes `private_key` + all minted `ghs_...` tokens via `active_secrets()` for `sanitize_error` / `detect_secrets`; non-rate-limit 403 on `/commits/{ref}/check-runs` raises `ProviderAuthError` and fails `probe_repo_capabilities`.
- `probe_repo_capabilities` fails `draft-pr` repo when `default_workflow_permissions == "write"` or `can_approve_pull_request_reviews == true`, passes on `"read"` + `false`, and emits an explicit warning on HTTP 403/404.
- `get_issue_label_event` paginates to latest page and returns `LabelEvent(event_id, label, actor, created_at)`; `can_actor_write` accepts `write`/`maintain`/`admin` and rejects `triage`/`read`/`none`/404/self-bot; `get_issue_edit_provenance` detects BOTH GraphQL post-label non-writer body edits AND REST `renamed` post-label non-writer title edits, fails closed (`unexplained_update=True`) on truncated/errored GraphQL while `updated_at > since`, and ignores benign label/comment activity.
- review payload has `commit_id`, side, and event; `approve` rejected; inline 422 causes body-only retry; bot-authored `request_changes` is downgraded to `COMMENT` with verdict in body.
- GraphQL ready/draft uses the correct github.com/GHES endpoint and node id; errors fail closed.
- issue label event id is stable across comment/label-write failures and reused for reply work key; events are read to the latest page, not just page 1.
- HTTP 406 diff raises `ProviderUnsupported` instead of returning empty diff.
- crash after posting review can be detected via `list_change_request_reviews` and deterministic head marker; `get_branch_head` confirms pushed head without re-pushing; HTTP 200 array for prefix collision returns `None`, not a false positive.
- check-run `status=completed, conclusion=failure` → fail; `status=queued` → pending; `status=waiting` → `waiting_for_approval=True` (exempt when matched by `approval_gated_checks` so sibling pass → `pass` and sibling fail → `fail`; blocking `pending` when unconfigured); commit status `error` → fail; unknown → unknown/not ready.
- log 302 to pre-signed host returns actual log without Authorization/cookies; oversized redirect is rejected; non-Actions check returns `None`.
- GitHub DELETE label 404 for an already-absent label is idempotent success and does not flip a done(ci-failed) ticket to needs_human.
- empty combined-status `total_count=0` does not prevent ready.
- create PR sends `draft: true` and normalized CR includes `is_fork`, `author_association`, `head_repo`, `merged` where available.

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/test_provider_github.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement adapter and registration**

Implement all spec methods, pagination, sanitized HTTP errors, and normalized `CheckSet`. GitHub conclusion mapping: success→pass; neutral/skipped→skip; failure/cancelled/timed_out/action_required/stale→fail; queued/in_progress/pending/requested/waiting→pending; unknown→unknown/complete=false. Deduplicate same-SHA check-runs by `(check_suite.id, workflow_run_id, name, app_id/slug)`, parsing workflow_run_id from details_url/html_url `/actions/runs/{id}/job/{job_id}` and selecting latest run/attempt within that workflow run; distinct workflows sharing suite/name are both retained. Shared aggregation: **if `complete=false`, `overall_bucket="pending"` first even if a fetched page contains a failed check**; otherwise `pending` if any check is pending/unknown (no fail-fast ci-fix while siblings run), `fail` only when no checks are pending and at least one fails, `pass` if at least one check is `pass` and all others are `pass` or `skip`, `skip` if non-empty and all checks are `skip`, `unknown` if empty. `complete=false` if any page/request fails. Compute `CheckSet.fingerprint` deterministically from latest provider check/run IDs or attempts, names, suites and buckets after deduplication. Add `[pass, skip] -> overall_bucket="pass"` and `[skip, skip] -> overall_bucket="skip"` tests plus same-head re-run fingerprint change.

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest tests/test_provider_github.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/steward/providers/github.py src/steward/providers/__init__.py tests/test_provider_github.py
git commit -m "feat(providers): add GitHub issues, PRs, checks, logs, and head-bound reviews"
```

---

### Task 4: Gitea adapter

**Files:**
- Create: `src/steward/providers/gitea.py`, `tests/test_provider_gitea.py`
- Modify: `src/steward/providers/__init__.py`

**Interfaces:**
- `GiteaProvider.type_name="gitea"`; no unconditional inline-review, server-enforced review-head, or log capability claim.
- Issue list uses `type=issues` and filters `pull_request`.
- Create/convert draft uses `ProviderConfig.wip_prefixes` (default `["WIP: ", "[WIP] "]`): strip leading configured WIP prefixes from untrusted issue titles before applying `wip_prefixes[0]` on draft create/convert; ready iteratively strips all configured `wip_prefixes` case-insensitively. Returned CR `draft` must match requested draft state; otherwise raise `ProviderUnsupported`.
- `add/remove_*_label`: resolve name to numeric ID from issue/PR labels or repo/org label endpoints (adds also use numeric IDs for version compatibility); removal DELETEs numeric path; absent label is success. Record tested Gitea version and configured `wip_prefixes`. Ready re-reads and requires `draft=false`.
- Diff: raw `.diff` or supported raw compare; no `ChangedFile.patch` fallback; unavailable raw diff raises `ProviderUnsupported`.
- Review flattens findings and expected head into a PR comment (not server-head-enforced; Publisher re-reads live head after POST and posts a superseded note if head moved); `approve` raises `ProviderUnsupported`.
- Checks use paginated `/commits/{ref}/statuses` as primary (until empty/no next, latest status per context); combined `/status` is fallback only after Link-next absence plus page-2/empty probe. Delegates to shared `aggregate_checks` (supporting `non_blocking_checks`). `statuses: null` maps to an empty CheckSet; stale pending history is never current. `get_check_log` returns `None`.
- `get_issue_label_event`: **fully paginate** the issue timeline and return the latest label-add `LabelEvent(event_id, label, actor, created_at)` with `body == "1"` (add) rather than `body == ""` (remove). `can_actor_write` checks collaborator/team write/admin/owner permission (`GET /repos/{owner}/{repo}/collaborators/{collaborator}/permission`) and rejects non-writers/self-bot. `get_issue_edit_provenance(repo, number, *, since)` inspects fully paginated timeline events after `since` for `type == "change_title"` (verifying `can_actor_write` on `event.user.login`) and enforces the explicit fail-closed rule for body edits when `issue.updated_at > since` and no Phase-1-verified body-edit history endpoint is available (`unexplained_update=True`); clean when `issue.updated_at <= since`, and post-claim `authorized_content_hash` prevents false positives from `steward:in-progress`. `get_branch_head` uses Gitea's wildcard branch endpoint with segment-wise quote while preserving `/` by default, verifies returned `name == branch`, and returns `None` when absent. `find_change_request_by_branch` fully paginates `GET /pulls?state=all` and selects only a CR whose `head.repo_id == base.repo_id` (not a fork) and exact head branch for closed/merged recovery; populates `ChangeRequest.merged`.
- `list_change_request_reviews`: reads paginated PR comments (`/issues/{n}/comments`) and returns bot-authored entries containing `<!-- steward:review head=<sha> -->` (not `/pulls/{n}/reviews`).

- [ ] **Step 1: Write failing tests**

Tests:
- create payload strips leading `[WIP] ` from untrusted issue titles before prefixing `wip_prefixes[0]` (`WIP: `) and sends no unsupported `draft` field; a response with `draft=false` when draft requested raises `ProviderUnsupported`; ready iteratively strips all configured `wip_prefixes` (e.g., `WIP: [WIP] title` → `title`).
- edit payload never includes `draft`.
- label add and removal use numeric IDs; removal uses `/issues/7/labels/42`, not `/labels/steward%3Areply`; missing label is idempotent.
- timeline supplies `LabelEvent(event_id, label, actor, created_at)` stable across label-write failures; `can_actor_write` rejects read-only/absent/self-bot actors; `get_issue_edit_provenance` flags non-writer `change_title` timeline events after `since`, accepts `updated_at <= since`, and fails closed (`unexplained_update=True`) when `updated_at > since` without a verified body-edit history API; tested Gitea version and `wip_prefixes` are documented.
- `get_branch_head("steward/issue-12-123")` uses wildcard route with segment-wise encoding preserving `/`, verifies returned name exactly, and fixture/live checks cover the target Gitea reverse proxy (including any required `%2F`/`%252F` compatibility behavior).
- files-only fallback without raw diff raises `ProviderUnsupported`, never returns empty valid diff.
- issues exclude PRs; checks map `error` and `warning` to fail (warning never green; no log → needs_human); review posts flattened comment with expected head and no approve.
- `/commits/{ref}/statuses` is primary: page=1..N/limit=50 until empty/no next, latest-per-context dedup, X-Total-Count verification only when present, duplicate-page/no-progress guard. Never infer `/status` completeness from len < requested limit (server may cap at 30); combined `/status` fallback requires Link-next absence plus page-2/empty probe. Page-2 pending/fail is included and errors/meaningful mismatches return complete=false/pending.

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/test_provider_gitea.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement adapter and registration**

Implement spec contract with sanitized errors and normalized models. WIP prefix is configurable on provider config/constructor default. If server response lacks reliable draft state for a draft operation, raise `ProviderUnsupported` rather than claiming success.

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest tests/test_provider_gitea.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/steward/providers/gitea.py src/steward/providers/__init__.py tests/test_provider_gitea.py
git commit -m "feat(providers): add Gitea WIP drafts, label IDs, and safe diffs"
```

---

### Task 5: GitLab adapter

**Files:**
- Create: `src/steward/providers/gitlab.py`, `tests/test_provider_gitlab.py`
- Modify: `src/steward/providers/__init__.py`, `docs/runbooks/deployment.md`

**Interfaces:**
- `GitLabProvider.type_name="gitlab"`; nested group parsing and URL-encoded project path; no server-enforced review-head capability (Publisher performs post-POST live head re-read).
- Issues and MRs use separate iid endpoints for labels/comments. Label mutations use `add_labels`/`remove_labels`, never full `labels` overwrite. `get_issue_label_event` paginates `resource_label_events` filtering `action == "add"` and returns `LabelEvent(event_id, label, actor, created_at)` for `steward:ready`/`steward:reply`; `can_actor_write` checks `/projects/:id/members/all` requiring `access_level >= 30` (Developer+) and non-self-bot actor. Do **not** read nonexistent REST field `updated_by` on `get_issue`: instead, `get_issue_edit_provenance(repo, number, *, since)` paginates `GET /projects/:id/issues/:iid/notes?activity_filter=only_activity&per_page=100` for `system == true` title/description-change activity notes after `since` (verifying `can_actor_write` on `note.author`, optionally cross-checked with GitLab GraphQL `lastEditedAt`/`lastEditedBy`, failing closed with `unexplained_update=True` on query error when `issue.updated_at > since`), while `list_issue_comments` continues excluding all `system == true` notes. `get_git_credentials(repo)` returns `("oauth2", token)`. `get_branch_head` uses repository branch endpoint with `quote(branch, safe="")` so slash-containing steward branches encode `/` as `%2F`, and returns `None` when absent.
- `list_checks(repo, ref, change_request_number=n, required_checks=(), approval_gated_checks=(), non_blocking_checks=())`: GET MR n, require `diff_refs.head_sha == ref`, use `head_pipeline.id`; for branch/detached pipelines require `pipeline.sha == ref`; for merged-results pipelines (`refs/merge-requests/<iid>/merge`) fetch merge commit and require its parents include `ref`; stale/missing head pipeline is pending, never green. Without CR number use `/pipelines?sha=ref` latest.
- Jobs with `status=failed` and `allow_failure=true` map to `skip` when overall pipeline is not failed; they never satisfy `required_checks` (which requires `pass`). Blocking manual (`status=manual`, `allow_failure=false`) and protected-environment deployment approval waits (`status=blocked`) map to `pending` with `Check.waiting_for_approval=True`; when matched by `approval_gated_checks`, `aggregate_checks` marks them `gated` and the overall pipeline status guard allows `pipeline.status in {"manual", "blocked"}` to resolve from the remaining blocking jobs (fail-closed if any unmatched manual/blocked/pending/failed job exists or zero blocking jobs exist). GitLab `status=waiting_for_resource` (`resource_group` lock, not human deployment approval) maps to normal `pending` with `Check.waiting_for_approval=False` (blocking by default; exempted only if explicitly listed in `non_blocking_checks`, with `pipeline.status == "waiting_for_resource"` exempted only when every `waiting_for_resource` job matches `non_blocking_checks` and all remaining blocking jobs are complete). A failed pipeline with zero jobs is fail/pending, not green.
- GitLab REST v4 draft create/convert sends only a title prefixed `Draft: ` (no boolean `draft` request field, no duplicate prefix); ready iteratively strips case-insensitive leading Draft:/WIP:/[Draft]/[WIP]/(Draft)/(WIP) prefixes. Draft create/convert/ready is read back and must equal the requested draft state, otherwise fail closed.
- `find_change_request_by_branch` uses `GET /merge_requests?state=all&source_branch=<branch>` and selects only an MR whose `source_project_id == target_project_id` (not a fork) and exact source branch for closed/merged recovery; populates `ChangeRequest.merged = (mr.state == "merged")`.
- `list_change_request_reviews`: reads paginated MR notes and returns bot-authored user notes only; list_issue_comments/list_change_request_comments/list_change_request_reviews ignore system=true notes, and `<!-- steward:... -->` markers plus leading `/` quick actions are sanitized/neutralized when deriving MR titles/bodies from untrusted issue titles.
- Pipeline jobs: `per_page=100` + next-page until complete; also fetch `/pipelines/{id}/bridges` and include downstream status; if bridge semantics cannot be resolved, return `complete=false`/pending rather than a false empty/green. `CheckSet.complete=false` on incomplete/error; overall pipeline status retained as guard.
- Diff: paginated `/merge_requests/{iid}/diffs`; `collapsed`/`too_large` produce `ProviderUnsupported`. `/diffs` has no top-level overflow flag, so also compare returned file count against MR `changes_count`; any count mismatch or `changes_count == "1000+"` is overflow and raises `ProviderUnsupported` (or verify latest diff-version overflow before accepting). Return `DiffResult` only for complete data or explicit local UTF-8 byte truncation.
- Review: MR note with verdict and expected head (post-POST head re-read in Publisher); `approve` rejected.
- `draft-pr` docs require `api`; `read_api` observe-only; `write_repository` Git-only. `probe_repo_capabilities` checks `CI_JOB_TOKEN` restriction / protected tags where readable or warns.

- [ ] **Step 1: Write failing tests**

Tests:
- nested path `group/sub/repo` becomes `group%2Fsub%2Frepo`; `get_branch_head("steward/issue-12-123")` requests branch `steward%2Fissue-12-123`.
- merged-results fixture with `head_pipeline.sha != diff_refs.head_sha` selects `head_pipeline.id` only when merge-commit parents include expected head; stale head_pipeline remains pending; branch pipeline with different sha remains pending.
- draft create/convert request contains `title` prefixed `Draft: ` and no boolean `draft` body field; ready strips leading Draft:/WIP:/[Draft]/[WIP]/(Draft)/(WIP) prefixes case-insensitively; read-back mismatch raises `ProviderUnsupported`.
- `get_issue_label_event` returns `LabelEvent` from `resource_label_events` (`action == "add"`); `can_actor_write` requires `access_level >= 30` and rejects Reporter/Guest/absent/self-bot; `get_issue_edit_provenance` queries `notes?activity_filter=only_activity` system notes (not nonexistent `updated_by`), flags post-label non-writer description/title edits, accepts writer edits and benign non-edit activity, and fails closed (`unexplained_update=True`) on query error when `updated_at > since`; system=true bot-authored title/label notes quoting `<!-- steward:ci-fix ... -->` are excluded from all comment/review listings and cannot spoof attempts.
- page 2 failed job is included; `complete=false` on pagination error; optional manual `allow_failure=true` doesn't block successful pipeline; blocking manual / protected-environment `blocked` deploy job with `pipeline.status="manual"` or `"blocked"` matched by `approval_gated_checks` allows `overall_bucket="pass"` (when tests pass) and `overall_bucket="fail"` (when tests fail); unmatched blocking manual remains `pending`; `waiting_for_resource` (`resource_group` lock) sets `waiting_for_approval=False` and stays blocking `pending` even if listed in `approval_gated_checks` (exempted only when explicitly listed in `non_blocking_checks`, aligned with `pipeline.status == "waiting_for_resource"`); bridge-only pipeline with unresolved child status is pending, not green.
- `/diffs` handles pages; `collapsed`, `too_large`, or `/changes overflow=true` raises `ProviderUnsupported`.
- `draft-pr` docs do not suggest `read_api` as API-write credential; job trace tail and 404→None.

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/test_provider_gitlab.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement adapter and docs**

Implement spec contract with sanitized errors and full pagination. `CheckSet.complete` and `overall_bucket` are used by scanner to prevent false green. Update GitLab token scope section in deployment runbook.

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest tests/test_provider_gitlab.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/steward/providers/gitlab.py src/steward/providers/__init__.py tests/test_provider_gitlab.py docs/runbooks/deployment.md
git commit -m "feat(providers): add GitLab MR pipelines, pagination, diffs, and scope rules"
```

---

### Task 6: Cross-provider contract tests

**Files:**
- Create: `tests/test_provider_contract.py`
- Modify: `src/steward/providers/__init__.py`, `src/steward/providers/registry.py` if needed

**Interfaces:**
- Importing `steward.providers` registers exactly `gitea`, `github`, `gitlab`; all are `SCMProvider` subclasses.
- Every adapter implements the same method surface: issues, `get_git_credentials`, `active_secrets`, `get_issue_label_event`, `get_issue_edit_provenance`, `can_actor_write`, `probe_repo_capabilities`, CR labels/comments, `list_change_request_reviews`, `get_branch_head`, `find_change_request_by_branch`, `get_change_request_diff`, `submit_change_request_review`, `list_checks`, `get_check_log`.
- Comment/review listing is paginated (test >100 comments so markers are not hidden); bot-authored marker spoofing is rejected in recovery.

- [ ] **Step 1: Write failing contract tests**

Tests assert: `available_types() == ["gitea","github","gitlab"]`; `type_name` matches; capabilities are frozensets; every required method is callable; malformed URL raises `ProviderError`; all adapters return `CheckSet`, `DiffResult`, normalized `ChangeRequest` including fork/association fields; approve is rejected uniformly.

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/test_provider_contract.py -q`
Expected: FAIL until registration/contract is complete.

- [ ] **Step 3: Implement registration and any missing methods**

Idempotent adapter registration; no orchestrator-specific methods outside the abstract interface. Keep Gitea unsupported capabilities explicit instead of hiding them in orchestrator.

- [ ] **Step 4: Run full suite to verify pass**

Run: `pytest -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/steward/providers/__init__.py src/steward/providers/registry.py tests/test_provider_contract.py
git commit -m "test(providers): enforce a uniform three-provider contract"
```

---

### Task 7: SQLite/PostgreSQL storage, work-key idempotency, and approved memory

**Files:**
- Create: `src/steward/store.py`, `src/steward/postgres_store.py`, `tests/test_store.py`, `tests/test_store_postgres.py`

**Interfaces:**
- `@dataclass Ticket`: `work_key`, `provider`, `repo_key`, `kind`, `number` (input issue/CR), `cr_number` (published CR), `source_branch`, `target_branch`, `head_sha` (scanned head), `published_head_sha`, `published_at`, `next_retry_at`, `retry_count` (default 0), `max_retries` (default 5), `retryable`, `reset_generation` (default 0), `cr_reset_generation` (default 0, initialized from `current_reset_generation(repo_key, 'cr', str(cr_number))` when CR attached), `origin_kind` (for ci-wait tracking tickets), `tracking_only: bool = False` (dedicated portable boolean column, never JSON-extracted), `authorized_by: str | None = None`, `authorized_at: str | None = None`, `authorization_event_id: str | None = None`, `authorized_content_hash: str | None = None`, `attempt`, `status`, `owner`, `lease_expires_at`, `checkpoint`, `notification_pending`, `payload`. Store can query by `(repo_key, cr_number, source_branch)` and `get_last_published_ticket` filters `published_head_sha IS NOT NULL` ordered by microsecond-precision UTC `published_at DESC, id DESC`; head_adoptions has its own id primary key, but cross-table ties explicitly favor adoption (or insertion enforces strictly greater timestamps) rather than comparing unrelated id sequences. Callers first confirm a `(repo_key, cr_number, source_branch)` ticket before consulting head_adoptions. `has_terminal_for_cr` and CR attempt queries scope to `cr_reset_generation` and filter `tracking_only == False` where specified.
- `@dataclass SchemaStatus`: `initialized: bool`, `applied_version: int`, `target_version: int`, `pending_versions: tuple[int, ...]`. `StoreMigrationError` raised by read-only callers when schema is uninitialized, pending, or newer than the binary (`applied_version > target_version`).
- `@dataclass MemoryEntry`: `id: str` (UUID text primary key, no SQLite autoincrement dependency), `scope`, `provider`, `repo_key`, `kind`, `content`, `tags`, `source_ticket`, `confidence`, `approved=False`, timestamps.
- `ClaimResult`: `outcome: claimed|duplicate|terminal|retry`, `ticket`.
- `Store` ABC: `migrate`, `schema_status() -> SchemaStatus`, `claim(ticket) -> ClaimResult` (atomic insert + conditional compare-and-set for retry), `get`, `update`, `list_active`, `list_terminal`, `last_ticket_at`, `last_discovery_at(repo_key, kind) -> str | None`, `last_discovery_outcome(repo_key, kind) -> str | None`, `has_work_key`, `has_terminal_for_cr(repo_key, cr_number, *, reset_generation: int | None = None) -> bool` (scoped to current reset generation by default), `get_last_published_ticket(repo_key, cr_number, source_branch)`, `next_reset_generation(repo_key, kind, target_id) -> int`, `current_reset_generation(repo_key, kind, target_id) -> int`, `heartbeat(work_key, owner, lease_seconds)`, `recover_expired(now) -> list[Ticket]`, `add_run`, `finish_run`, `close`/context manager.
- CR-bound reset watermarks use `(repo_key, 'cr', str(cr_number))` for all open-CR-bound kinds and parent-ticket terminal suppression; non-CR targets (and closed-unmerged CR re-implementation via `--reopen-closed-cr`) use their own `(repo_key, kind, target_id)`. `current_reset_generation(repo_key, kind, target_id)` reads the watermark. `head_adoptions(repo_key, cr_number, previous_head_sha, adopted_head_sha, actor, created_at)` records audited `--adopt-head` transitions without deleting history; `get_last_published_ticket` considers the newest adoption alongside published heads. `discovery_state` adds `pending_findings_json` for replay after crash/retry.
- `make_work_key(..., reset_generation=0)` omits the suffix for generation 0 and appends `:r<generation>` for generation > 0 across all kinds; every scanner reads `current_reset_generation(repo_key, target_kind, target_id)`.
- `create_store(config, writer=False)` is lock-free; only `steward run`, `steward retro --once`, and `steward db migrate` call `acquire_writer_lock()` and hold the dedicated advisory-lock connection for the writer lifecycle. `tickets.id` uses `BigInteger().with_variant(Integer, "sqlite") PRIMARY KEY`.
- `PostgresStore` holds a dedicated pinned connection for the advisory lock over the whole daemon lifecycle, not a pooled connection; releases it on shutdown.
- Reply `request_id` comes from provider label events (`LabelEvent.event_id`), not `max(generation)+1` at scan time; a label/comment failure or crash cannot change it. `retry_wait` stores `next_retry_at` and retry count for exponential backoff. MVP is single-writer per state dir/database; Postgres multi-instance is not enabled.
- Memory methods: `memory_add(... approved=False)`, `memory_update`, `memory_delete`, `memory_approve(entry_id)`, `memory_search(query, *, repo_key, limit=5)`, `memory_list`, `memory_render_markdown`.
- `SqliteStore`, `PostgresStore`, `create_store(config)`.
- Schema: `schema_migrations(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)` backing ordered immutable `MIGRATIONS` and `CURRENT_SCHEMA_VERSION`; `tickets.id BigInteger().with_variant(Integer, "sqlite") PRIMARY KEY`, `tickets.tracking_only BOOLEAN NOT NULL DEFAULT FALSE`, `tickets.authorized_by/authorized_at/authorization_event_id/authorized_content_hash`, `head_adoptions.id BigInteger().with_variant(Integer, "sqlite") PRIMARY KEY` (autoincrement ids for ci-wait:a<id>), `work_key UNIQUE` all statuses plus head/retry/reset_generation fields, a `resets(repo_key, kind, target_id, generation, created_at)` watermark table, and `discovery_state(repo_key, kind, last_discovery_at, last_outcome, pending_findings_json)`. `clean`/`found` uses `interval_hours`; `unavailable` uses `unavailable_backoff_hours` (default 6). `runs.id` uses the same Integer variant for autoincrement; `memory_entries.id TEXT PRIMARY KEY` (UUID). PostgreSQL uses identity/autoincrement semantics plus `search_tsv` generated column + GIN and an advisory-lock single-writer guard; SQLite FTS5 + LIKE fallback. Backend-specific numbered migrations.
- `retry_count >= max_retries` becomes terminal `needs_human` and removes `steward:in-progress`.

- [ ] **Step 1: Write failing tests**

Tests:
- same `work_key` claim after first is done returns `terminal`, not a new ticket; interrupted returns `retry`; no random-UUID duplicate is possible.
- two independent clients race claim: exactly one `claimed`.
- `SqliteStore` disables pysqlite implicit transactions (`isolation_level=None` on `connect`) and explicitly emits `BEGIN IMMEDIATE` on write transactions (verified via SQLAlchemy engine event capture and concurrent claim-vs-reset test without `database is locked` upgrade deadlocks).
- `tracking_only` is a dedicated SQL boolean column queried portably across SQLite and PostgreSQL without JSON extraction.
- `schema_migrations` & `schema_status()`: unmigrated DB reports `initialized=False` without executing DDL; `migrate()` applies numbered migrations idempotently under writer lock; partial/pending versions are reported accurately by `schema_status()`; a DB with `applied_version > CURRENT_SCHEMA_VERSION` fails closed with `StoreMigrationError`.
- `recover_expired` only transitions expired running/queued leases to `interrupted` (no retry_count increment, no terminal needs_human, and no provider-label writes). `reconcile_interrupted` with Publisher inspects remote state first and MUST transition every successfully inspected interrupted ticket to done/waiting_ci/superseded/needs_human/retry_wait; transient read failure leaves interrupted with no retry increment. Only confirmed no-remote-progress increments `retry_count` once and transitions to `retry_wait` with `next_retry_at` if `retry_count < max_retries`, otherwise terminal `needs_human` with `steward:in-progress` removed via Publisher. `ticket reset` is accepted only for `needs_human`/`failed`/`superseded` (plain reset without `--reopen-closed-cr` rejects any CR-bound ticket whose live CR is closed, directing unmerged CRs to `--reopen-closed-cr`), done fallback reply tickets (`kind == 'reply'` and empty request_id), and **any terminal (`done`/`needs_human`/`failed`/`superseded`)** `issue`/`janitor`/`security` parent ticket with `--reopen-closed-cr` when live CR is confirmed closed and unmerged (`cr.state == "closed" and cr.merged is False`), never queued/running/waiting_ci/retry_wait or merged CRs; preserves published_head history, and in one DB transaction (locking both parent and closed-CR `resets` rows in deterministic order on `--reopen-closed-cr`) rejects reset when any same-logical-target (or closed-CR on `--reopen-closed-cr`) ticket is active (queued/running/waiting_ci/retry_wait/interrupted) or the named ticket is from a prior reset generation before incrementing `next_reset_generation`; the same transaction clears pending needs-human label/comment notifications on prior-generation tickets for that logical target (and closed CR on `--reopen-closed-cr`, retaining benign in-progress cleanup), and retry_pending_notifications skips/clears stale needs-human notifications behind the current watermark: if cr_number is not None and not `--reopen-closed-cr`, require live CR `open` and compare ticket.cr_reset_generation to current_reset_generation(repo_key, 'cr', str(cr_number)); if cr_number is None or `--reopen-closed-cr`, compare ticket.reset_generation to its own logical-target watermark. `cr_reset_generation` is initialized from the CR watermark when a CR is attached.
- memory add defaults `approved=false`; `memory_search` returns only approved global + current repo entries, excludes pending and other repos; `memory list --pending` exposes pending IDs and `memory reject --id` deletes/rejects; approval enables retrieval; FTS-special query text (`"`, `OR`, `:`) is escaped and cannot break search.
- SQLite run ids autoincrement under the Integer variant; retry claim compare-and-set allows only one winner; heartbeat prevents `recover_expired` from killing a live worker. PostgreSQL writer uses a dedicated advisory-lock connection with a `SELECT 1` heartbeat/connection-loss callback checked before each run tick and immediately inside Publisher/validate_write before every external Git/API write and before final DB state update (closing the long-Pi-run write window); on drop, provider writes are cancelled and the daemon shuts down instead of continuing as an unguarded pooled writer.
- PostgreSQL tests (skipped unless `STEWARD_TEST_POSTGRES_DSN`) run real migration, `schema_migrations`, portable `tracking_only` query, `search_tsv` query, unique work key, and autoincrement run ids.

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/test_store.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement both backends**

Use SQLAlchemy Core and backend-specific numbered migrations recorded in `schema_migrations`. Do not use SQLite `AUTOINCREMENT` in shared DDL. Serialize claim/reset per logical target: for SQLite, set `dbapi_conn.isolation_level = None` in the SQLAlchemy `connect` event listener alongside `PRAGMA journal_mode=WAL`, `PRAGMA busy_timeout=5000`, and `PRAGMA foreign_keys=ON`, and emit `BEGIN IMMEDIATE` via a SQLAlchemy `begin` event hook / explicit `write_tx()` context manager for write transactions (while read-only `writer=False` connections use deferred reads); for PostgreSQL, upsert/lock the resets row `SELECT ... FOR UPDATE` in both claim and reset, verifying generation after lock and rechecking active tickets before watermark increment (or SERIALIZABLE with retry). In the same lock, steward/ CR-bound ci-fix/ready/review claims verify scanned head_sha equals latest published/adopted head, and ci-fix verifies no active current-generation ticket including `tracking_only=True` ci-wait, closing standalone adopt-head races. `claim` inserts work key atomically and re-reads conflicts, mapping done/needs_human/superseded/non-retryable failed → `terminal`, and due `retry_wait` (`next_retry_at <= now`) → conditional CAS retry; unresolved `interrupted` is not directly claimable without successful reconciliation. Heartbeat renews leases during worker runs. Retryable failures enter `retry_wait` with attempt count and exponential backoff. `memory_fts` is synchronized with `memory_entries` in the same transaction for UUID text ids. Search uses escaped FTS tokens, never raw user FTS syntax injection. Memory content is bounded; `memory_render_markdown` includes pending vs approved sections. Protected-path matching normalizes `/` and `casefold()` so `.GITHUB/workflows/ci.yml` and `agents.md` are also rejected on case-insensitive filesystems.

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest tests/test_store.py -q`
Expected: PASS; Postgres tests skip cleanly without DSN.

- [ ] **Step 5: Commit**

```bash
git add src/steward/store.py src/steward/postgres_store.py tests/test_store.py tests/test_store_postgres.py
git commit -m "feat(store): add work-keyed storage, recovery, and approved memory"
```

---

### Task 8: Prompt renderer, sanitization, and memory approval flow

**Files:**
- Create: `prompts/*.md`, `src/steward/prompts.py`, `src/steward/sanitize.py` (extend), `tests/test_prompts.py`, `tests/test_golden_prompts.py`

**Interfaces:**
- `PromptTooLarge`, `render_prompt(template, values, required, *, max_bytes=32000) -> str`, `load_template`, `trim_text` (keeps failure tail with marker).
- `sanitize_ci_log(text, *, secret_values=(), max_lines=300) -> str`: remove ANSI/control chars, redact configured secrets and common credential forms, suppress environment dumps, retain last N lines.
- `build_repo_memory_block(store, *, repo_key, query, limit=5, max_chars=4000) -> str`: approved global + repo entries only; entries rendered as untrusted hints, not instructions.
- `render_with_memory(...)`: append memory before final UTF-8 `max_prompt_bytes` check, never after it. `max_diff_bytes = max(0, max_prompt_bytes - reserved_prompt_bytes)` with `reserved_prompt_bytes=8192` by default; if remaining budget is too small, return `needs-human` rather than calling Pi. A truncated diff is explicitly marked and may produce only `comment`, never `request_changes`.
- `detect_secrets(text, *, secret_values=(), added_lines_only=False) -> list[str]`: Publisher rejects only outbound provider/git content (comments, reviews, CR title/body, commit messages, branch names, and patches) containing configured secrets or credential patterns. For patches, configured runtime secrets/proxy_token are rejected anywhere including deleted lines, but generic credential patterns scan added lines/file paths only so credential-removal security fixes can publish. Local logs/prompts/artifacts always use lossy redaction and are not a publication-rejection reason by themselves.
- `trim_utf8_bytes(text, max_bytes) -> tuple[str, bool]`: trim diff on UTF-8 byte boundaries and set `truncated=True`; never treat character count as bytes.
- `filter_authorized_comments(comments, *, label_event: LabelEvent, provider, repo) -> list[Comment]`: retains only comments where `(comment.created_at <= label_event.created_at and (not comment.updated_at or comment.updated_at <= label_event.created_at))` OR `provider.can_actor_write(repo, comment.author) == True`, excluding post-authorization non-writer comments/edits from `issue_fix.md` and `issue_reply.md`.
- Templates: `issue_fix.md`, `issue_reply.md`, `ci_fix.md`, `pr_review.md`, `janitor.md`, `security_fix.md`, `retro.md` (`repo_url`, `history`, `memory_summary`, not `memory_path`).

- [ ] **Step 1: Write failing tests**

Tests:
- CI log with canary SCM token, DB password, `PASSWORD=...`, ANSI, and env dump never reaches rendered prompt/artifact; failure tail remains.
- `filter_authorized_comments` excludes non-writer comments created or edited after `label_event.created_at`, while retaining pre-label comments and post-label writer comments.
- outbound review/comment/PR body/commit/branch containing any SCM/DSN/model canary secret is rejected before publication.
- diff budget is derived from `max_prompt_bytes` and enforced in UTF-8 bytes, not characters; multibyte CJK text is trimmed on byte boundaries; `PromptTooLarge` maps to `needs-human`; truncated diff yields only `comment`.
- pending memory never appears; approved global + repo memory appears; other repo excluded; memory containing prompt-injection is fenced as untrusted and cannot change protected-path rules.
- memory append cannot exceed byte cap, including multibyte UTF-8.
- every template renders with no `{{`, includes untrusted-data/protected-path/no-CI/no-merge rules as appropriate; `pr_review.md` includes exact JSON schema and never approve; `retro.md` has `memory_summary`, not `memory_path`.

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/test_prompts.py tests/test_golden_prompts.py -q`
Expected: FAIL.

- [ ] **Step 3: Implement templates and renderer**

Implement spec rules and bounded sanitization. Review template requires only `comment|request_changes` verdict. Reply template forbids code changes. All templates treat issue/comment/log/diff/memory as untrusted data. No template instructs running or modifying repository CI.

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest tests/test_prompts.py tests/test_golden_prompts.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add prompts/ src/steward/prompts.py src/steward/sanitize.py tests/test_prompts.py tests/test_golden_prompts.py
git commit -m "feat(prompts): add sanitized bounded prompts and approved memory injection"
```

---

### Task 9: Scanner, waiting-CI reconciliation, and authorization

**Files:**
- Create: `src/steward/scan.py`, `src/steward/reconcile.py`, `tests/test_scan_reconcile.py`

**Interfaces:**
- `ScanItem`: `work_key`, `kind`, `provider`, `repo_key`, `repo_url`, `number`, `source_branch`, `target_branch`, `head_sha`, `attempt`, `request_id`, `finding_id`, `finding` (payload), `period`, `mode`, `language`, `max_changed_lines`, `max_attempts`; `to_dict()`.
- `ScanResult(items: list[ScanItem], errors: list[str])`.
- `build_repo_refs`, `scan_issues`, `scan_replies` (uses `get_issue_label_event`, verifies `can_actor_write(repo, event.actor) == True` and non-self-bot actor, calls `get_issue_edit_provenance(repo, number, since=event.created_at)` rejecting any non-writer title/body edit or `unexplained_update=True`, and stores `authorized_by`/`authorized_at`/`authorization_event_id`/`authorized_content_hash`), `scan_ci_fixes`, `scan_ready`, `scan_reviews`, `scan_janitor`, `scan_security`, `scan_retro`.
- `reconcile_waiting_ci(config, providers, store, refs, publisher) -> ReconcileResult`: implements spec §10 before each scan, closing terminal attempts and routing terminal label/comment writes through Publisher. State updates use conditional CAS status=waiting_ci under the resets-row transaction; needs_human CAS with notification_pending=true commits BEFORE Publisher, provider writes happen only on CAS success, and notification_pending clears afterward, preventing adopt-head poisoning; `tracking_only=True` ci-wait tickets mutate only CR-level labels/comments on cr_number, never source-issue labels.
- `run_due_retry_wait(config, providers, store, refs, kinds: set[str] | None = None)`: before launching ci-fix Pi, re-fetches live checks (passing `required_checks`/`approval_gated_checks`/`non_blocking_checks`) and requires complete=true/overall_bucket=fail; green/pass transitions ci-fix to resettable superseded with no provider-label mutation and atomically inserts `tracking_only=True` ci-wait (root origin_kind, current generation, published head/time, unique ci-wait:<repo>:<cr>:<sha>:s<ticket.id>) so ready/missing-required timeout continues; skip/unknown or pending/incomplete keeps the same attempt in bounded retry_wait with backoff and explicit needs_human on exhaustion. It filters by `kinds` when provided (so `steward retro --once` never runs unrelated issue/ci-fix retries). `retry_wait` with checkpoint `recovery_finalize` first re-runs remote reconciliation (state=all CR lookup, branch head, bot-authored reply/review/ci-fix markers, live authorization) and adopts already-created objects; only confirmed-absent objects resume Publisher finalization, never Pi or blind duplicate writes. Pre-write failures may rerun the worker after validation. It drives only due `retry_wait` tickets (`next_retry_at <= now`) directly from the local store, revalidating live CR/issue/mode (including writer-applied label and unchanged issue content hash) and conditionally CAS-claiming their exact existing work key/attempt; unresolved `interrupted` tickets are never executed. It does not increment attempts and is not blocked by interval-gated scanners. Discovery persists `last_discovery_at`, `last_outcome`, and `pending_findings_json` atomically when discovery finishes, drains pending findings as CR slots open, and starts new discovery only when pending findings are empty, open CRs are below `open_cr_limit`, and the interval has elapsed. Retro scheduling uses only the deterministic UTC period work key.
- Authorization: first reject forks, then `steward/` CRs require a local ticket by `(repo_key, cr_number, source_branch)`; **all automatic review/ci-fix/ready on `steward/` branches require current head equals the last Steward-published head**. Other human CRs require non-fork + `author in allowed_authors`; authorization is based on the PR opener and same-repository collaborators pushing to that branch are in-scope for MVP read-only review (empty provider-diff workspace, no checkout/code execution, no approve/merge). Forks are always excluded in MVP. A human-created `steward/x` without a ticket is never selected.
- Whenever a CR-bound transition moves the CR to needs_human/superseded or done via closed/merged, the same DB transaction supersedes current-generation non-running sibling ready/review tickets in queued/retry_wait. For done via open non-draft, only ready siblings are superseded; same-head review remains eligible for the now-Ready PR. Standalone adopt-head may supersede non-running stale-head ready/review whose head_sha differs from adopted SHA; non-blocking superseded ready and stale-head superseded review are exempt from superseded rejection, while needs_human/failed (including ci-wait), active non-tracking work, and superseded parent/ci-fix still reject; running siblings revalidate fail-closed.
- Before waiting on checks/grace, `reconcile_waiting_ci` calls `store.has_terminal_for_cr` for the current CR reset generation; any needs_human/non-retryable failed ticket (including draft review) moves the parent to needs_human immediately, avoiding reset deadlock. Ready requires at least one `pass` check, every `required_checks` entry at bucket `pass` (not skip), and `ready_grace_seconds` elapsed since the Steward-published head. Human `skip`/`needs_human` closes a waiting ticket as `needs_human` without ready writes. Missing required checks past `waiting_ci_timeout_seconds` or a ready ticket in terminal `needs_human`/`failed` moves the parent to `needs_human`; ready success closes the parent only after completion. Removed repos close active tickets locally as resettable superseded and clear notification_pending without provider writes. Temporary observe leaves waiting_ci/retry/interrupted status and notification_pending intact, skipping provider writes so draft-pr resumption preserves timeout/retry tracking.
- `scan_ci_fixes` additionally requires `cr.draft == true` (never push to an already-Ready PR unless a human converts it back to draft), rejects retro-originated CRs, and suppresses active queued/running/waiting_ci tickets plus non-due retry_wait tickets (the dedicated retry driver handles due retry_wait only; unresolved interrupted is reconciled first). `ticket reset` is allowed for `needs_human`/`failed`/`superseded` (plain reset rejects closed CRs and directs unmerged closed CRs to `--reopen-closed-cr`), done fallback replies, and any terminal (`done`/`needs_human`/`failed`/`superseded`) `issue`/`janitor`/`security` parent ticket with `--reopen-closed-cr` when live CR is closed and unmerged (`cr.state == "closed" and cr.merged is False`). `--adopt-head <sha>` is required for any open-CR-bound (`cr_number is not None`, without `--reopen-closed-cr`) needs_human/failed/superseded ticket on a `steward/` branch whose live remote CR head differs from the last published/adopted head; pre-CR/non-CR superseded tickets and `--reopen-closed-cr` tickets need no adopt-head. It is validated against the live remote CR head when supplied; it preserves published_head history, increments `next_reset_generation`, and starts CI-fix attempt 1 under that generation. Resetting an `issue` with an existing open CR does not create a second PR (only `--reopen-closed-cr` on a closed-unmerged CR increments the parent watermark to allocate a fresh branch and new Draft PR). Reset markers include `gen=<reset_generation>`.
- `scan_reviews` skips any repo/cr/head_sha with a done review ticket or authenticated-bot steward:review head marker in any prior generation, so CR reset never duplicates a review on the same SHA.
- `scan_ci_fixes`, `scan_ready`, `scan_reviews`, and Publisher validation call `store.has_terminal_for_cr(repo_key, cr_number)` to suppress any CR with local `needs_human` or non-retryable `failed` until explicit reset.
- **Discovery is separate from lock-free scanning.** `scan --once` only reports due repo candidates. During `run`, sandboxed patchbot/ddslop discovery under the run lock produces per-advisory/candidate `ScanItem`s with `finding_id` and payload. `last_discovery_at` and `pending_findings_json` are persisted atomically when discovery finishes. Pending findings drain on each run tick as CR slots open; new discovery starts only when `pending_findings_json` is empty AND open CRs for `(repo_key, kind)` are below `open_cr_limit` AND the configured interval has elapsed. `unavailable` goes to `RunSummary.errors` without a permanent terminal ticket or `needs_human` label.
- Security work keys use `<repo>:<ecosystem>:<package>:<advisory>`, janitor keys use stable ddslop candidate fingerprint; open Steward CRs for the same item suppress duplicates and `open_cr_limit` caps open CRs per repo/kind. Retro-originated CRs never enter ci-fix; failed retro CI goes directly to `needs_human`.
- Next CI-fix attempt is `max(all recorded ci-fix attempt numbers, parsed bot-authored remote markers in the current reset generation) + 1`, so failed marker writes and terminal rows cannot stall or collide attempt progression. When next_attempt > max_attempts on a failing open Draft steward/ CR with no active waiting_ci parent, orchestrator calls Publisher.finalize_exhausted to set local needs_human and steward:needs-human.
- `CheckSet`: ready requires `complete=true`, non-empty checks, **at least one non-exempt blocking `pass` check** with `overall_bucket == "pass"` (after applying `approval_gated_checks` and `non_blocking_checks`), and every `required_checks` entry at bucket `pass`; all-skip or gated-only is not ready. ci-fix selects failed buckets or failed overall **only when `complete=true`** (an `approval_gated_checks` waiting job does not defer ci-fix when another blocking check failed); incomplete/partial check pages remain waiting and never close as ci-failed or claim a ci-fix.

- [ ] **Step 1: Write failing tests**

Tests:
- issue/reply labels and PR exclusion; historical reply done does not block a new generation after labels are reset; triage-only user, template auto-label, bot self-label, or non-writer post-label body edit is rejected at scan time.
- approval-gated GitHub `waiting` check and GitLab blocking manual deploy job matched by `approval_gated_checks` allow `ready` when required checks pass and allow `ci-fix` when sibling checks fail; unconfigured `waiting`/manual jobs keep `waiting_ci` pending.
- CI-fix attempt 1 `waiting_ci` + failed current head: reconciliation terminalizes attempt 1 and the next scan yields attempt 2; repeats through max attempts; green/closed paths leave no waiting ticket. Ready writes happen only through a separately claimed ready work key.
- `cr.draft == false` Ready PR with failed re-run check never claims ci-fix and never pushes.
- retro-originated CR with failed CI never claims ci-fix; it becomes needs_human instead of modifying core code/tests.
- human-moved head becomes superseded, not fixed/ready; no-check/pending states time out to needs-human.
- reply label/comment failure or crash after comment keeps the same request_id and never posts a second reply.
- ready: pending/fail/incomplete/no checks/all-skip never selected; green complete checks selected only after at least one pass and all required checks pass and grace elapsed. Reconcile does not close a waiting ticket early on green.
- review: fork, unlisted human author, needs-human, and already-reviewed head are excluded; allowlisted non-fork and `steward/` branches allowed.
- one provider raises `ProviderError`: `ScanResult.errors` contains it and other repos still return items.
- terminal local `needs_human/failed` prevents rerun when provider marker/label writes fail.

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/test_scan_reconcile.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement scanner/reconciler**

Implement spec contract and per-repo error isolation. Do not rely on provider labels alone for dedup: use stable work keys and local terminal state. Retro scheduling uses only the deterministic UTC period work key `retro:<target_repo_key>:<period>` (skip if that period's work key already exists), never `last_ticket_at`.

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest tests/test_scan_reconcile.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/steward/scan.py src/steward/reconcile.py tests/test_scan_reconcile.py
git commit -m "feat(scan): add authorized scanning and waiting-CI reconciliation"
```

---

### Task 10: Sandbox, Pi RPC worker, and task workspaces

> **Superseded in Task 20:** the worker image is now the single delivery image `containers/Containerfile` (+ `containers/forwarder.sh`); `containers/worker/` no longer exists.

**Files:**
- Create: `containers/worker/Containerfile`, `containers/worker/forwarder.sh`, `src/steward/sandbox.py`, `src/steward/pi_rpc.py`, `src/steward/gitops.py`, `tests/test_sandbox_worker.py`

**Interfaces:**
- `SandboxProfile`: `podman|process`; `prepare_workspace(ticket, repo, branch, base_branch, checkout_ref="") -> Path`; no daemon state mounts; podman uses fixed `container_uid=10001` and `container_gid=10001` (configurable) with mapped subuid/subgid permissions and only task workspace writable, and labels every managed container with `steward.managed=true`, `steward.state_dir_hash=<sha256(state_dir)>`, `steward.ticket=<work_key>`, `steward.role=<pi|extract|patchbot|ddslop>` so startup can reap orphaned containers via `podman rm -f`. `container_socket_path=/run/steward/egress.sock` is the in-container UDS path; `containers/worker/Containerfile` pins Pi/tools and `forwarder.sh` maps container-local `127.0.0.1:18765` to it. Every `draft-pr` requires podman; `process` is allowed only for `observe` or unit tests.
- `PiRpcWorker`: `run(workspace, prompt_text, artifact_dir, *, read_only=False, env=None) -> WorkerResult`, `build_argv(*, read_only: bool, supported_flags: set[str]) -> list[str]`; starts `pi --mode rpc --no-session --no-context-files --no-extensions --no-skills --tools <allowed_tools>` (coding: `read,write,edit,bash`; reply/review: `read,grep,find,ls`; optional `--no-mcp` included **only** when confirmed present in pinned image's `pi --help` output); fails closed if any mandatory isolation flag is missing or an unsupported flag would be emitted; sends `{"id":"prompt-1","type":"prompt","message":prompt_text}` via stdin JSONL; consumes until `agent_settled` with hard output byte cap (`agent.max_worker_output_bytes`); abort/timeout kills process group and forces `podman rm -f`.
- `WorkerResult`: `exit_code`, `timed_out`, `duration_seconds`, `stdout_path`, `stderr_path`, `budget_exceeded: bool = False`.
- `WorkspaceManager`: clone with credential-free remote and daemon askpass calling `provider.get_git_credentials(repo)` immediately before each daemon-side Git network command (proactively refreshing `github_app` installation tokens; feeding `provider.active_secrets()` into `sanitize_error`). **All worker-side Git commands (`head`, `create_patch`, `changed_files`, `diff`) execute only inside the sandbox; no `commit_all` runs in C2.** Immediately when Pi exits or times out, revoke the proxy token AND forcefully remove worker container C1 (`podman rm -f`) so no `setsid`/background process can remain alive. Then run patch extraction in a **fresh, ephemeral, read-only, networkless, socketless extraction container C2** (`--network=none`, `--read-only`, task `repo/` mounted `/work/repo:ro`, plus bounded `--tmpfs /tmp:rw,noexec,nosuid,size=64m`) with `GIT_INDEX_FILE=/tmp/index`, `GIT_OBJECT_DIRECTORY=/tmp/objects`, `GIT_ALTERNATE_OBJECT_DIRECTORIES=/work/repo/.git/objects`, and `-c core.fsmonitor=false -c diff.external= -c core.hooksPath=/dev/null -c core.quotepath=false -c core.attributesfile=/dev/null -c core.excludesfile=/dev/null`, executing `git --git-dir=/work/repo/.git --work-tree=/work/repo read-tree <base_sha> && git --git-dir=/work/repo/.git --work-tree=/work/repo add -A && git --git-dir=/work/repo/.git --work-tree=/work/repo diff --cached --no-textconv --no-binary --no-renames <base_sha>` against the daemon-recorded starting commit `<base_sha>`, **streaming raw patch bytes directly to stdout** read by the daemon under a hard `agent.max_patch_bytes` cap and extraction timeout (capturing both newly created untracked files and C1-committed changes cleanly with zero writes to `repo/`; no handoff file in worker-writable dir; any daemon host file open uses `O_RDONLY | O_NOFOLLOW | O_NONBLOCK`, `fstat` `S_ISREG`, and byte cap). Daemon consumes `PatchSet` as untrusted patch text only and ignores sandbox-reported file/line metadata; Publisher independently re-parses and verifies it in the fresh clone.
- Use `--no-renames` or validate both old and new paths to prevent protected-path rename bypass.
- Use `git diff --no-binary` for patches; binary patches are rejected by default. `PatchSet` diff contents are scanned for configured secrets/proxy_token/credential patterns before publish.
- Workspace ownership never relies on unprivileged host `chown`: either copy/export the checkout into the container so the worker UID owns files inside it, or use rootless `podman unshare` with `/etc/subuid` and `/etc/subgid`. Host files remain daemon-owned and are reclaimed before Publisher; rootless task directories are permission-normalized and removed via `podman unshare rm -rf` as needed so subuid-owned/restrictive worker files cannot break cleanup. No world-readable workspace and no global `safe.directory`.
- `ddslop` and `patchbot` run in the same sandbox profile, with no secrets and untrusted JSON output.
- `PatchSet`: `text`, `files`, `additions`, `deletions`; paths are validated before publisher use (absolute/`..`/`.git`/submodule/symlink escape rejected).
- All helper subprocesses use `build_worker_env`; no Pi prompt in argv; no repository auto-loaded context. AGENTS.md/guidance is read only from a daemon-owned base clone/provider object after regular-blob mode (100644/100755, not symlink 120000) and byte-cap checks, never by following worker/host symlinks; symlink-to-daemon-state tests inject no host content.

- [ ] **Step 1: Write failing tests**

Tests:
- sandbox command/env contains no SCM/DSN/model secrets; daemon config/state/home not mounted; separate UID; only task workspace writable; only scoped model proxy URL/token is present; Podman labels include `steward.managed=true`, `steward.state_dir_hash`, `steward.ticket`, and `steward.role`.
- every `draft-pr` with `process` profile is rejected; there is no production opt-in.
- worker sets `core.fsmonitor`/`diff.external` and hostile `.gitattributes`/filter drivers: patch extraction still runs in a fresh read-only networkless container C2 (`--read-only`, `repo/:ro`, bounded `--tmpfs /tmp`) after `podman rm -f` of C1, with `GIT_INDEX_FILE=/tmp/index`, `GIT_OBJECT_DIRECTORY=/tmp/objects`, `GIT_ALTERNATE_OBJECT_DIRECTORIES=/work/repo/.git/objects`, and `-c core.fsmonitor=false -c diff.external= -c core.hooksPath=/dev/null -c core.quotepath=false -c core.attributesfile=/dev/null -c core.excludesfile=/dev/null --no-textconv`, streaming over bounded stdout pipe, and no host-side hook/filter executes.
- C2 `:ro` extraction test: Pi creates both a brand-new untracked file (e.g., regression test) AND commits changes inside C1; C2 under `--read-only` + `repo/:ro` + `--tmpfs /tmp` extracts BOTH cleanly against `<base_sha>` with zero writes to `repo/`.
- `WorkspaceManager` Git askpass test: `auth_type: github_app` invokes `provider.get_git_credentials(repo)` before clone and redacts any minted `ghs_...` token from Git error output via `provider.active_secrets()`.
- sandbox-to-host handoff adversarial test: symlink (to `/dev/zero`, `state.db`, or secret file), named pipe (FIFO), `setsid` background racer, and oversize patch (> `max_patch_bytes`) all fail closed without hanging or reading host files.
- `PiRpcWorker.build_argv` compares emitted argv against pinned `pi --help` flag set: omits `--no-mcp` when absent from `pi --help`, includes it only when supported, fails closed if mandatory isolation flags are absent, enforces read-only `--tools read,grep,find,ls` vs coding tools, and sends prompt only on stdin.
- timeout sends abort, kills process group, and `podman rm -f`s container; artifacts are owner-only and prompt not in argv.
- worker-created `.git/hooks/pre-push`, `core.fsmonitor`/`diff.external`, and origin rewrite do not affect later publisher preparation; no host-side hook/filter executes (publisher integration covered in Task 11).
- patch rejects `.git/config`, absolute paths, `../`, submodule/gitlink changes, symlink modes (`120000`), and binary payloads; sandbox-reported metadata cannot undercount actual changes.
- every daemon Git invocation uses `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`.

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/test_sandbox_worker.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement sandbox/Pi RPC/workspaces**

Implement spec contract. The image entrypoint starts forwarder.sh before Pi/patchbot only when agent.container_socket_path is mounted/present (socketless ddslop bypasses it), waits for socket readiness, logs only to stderr/bounded file (stdout stays pure Pi JSONL), tracks its PID, and traps EXIT/TERM to kill forwarder and child process groups on settle/abort/timeout. `process` is allowed only when all repos are API-only `observe` or for unit tests, never as a write profile. The daemon-side Unix-socket model proxy attaches real model auth; worker receives only scoped task proxy token. Worker uses `--network=none` and the bind-mounted socket; no host firewall is required in MVP. Pin image digest and Pi version, and `doctor` performs an RPC/`agent_settled` smoke check through the socket. Publisher is not invoked inside the sandbox.

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest tests/test_sandbox_worker.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add containers/worker/Containerfile containers/worker/forwarder.sh src/steward/sandbox.py src/steward/pi_rpc.py src/steward/gitops.py tests/test_sandbox_worker.py
git commit -m "feat(worker): add sandboxed Pi RPC execution and patch workspaces"
```

---

### Task 11: Trusted Publisher and unified fail-closed validator

**Files:**
- Create: `src/steward/validation.py`, `src/steward/publish.py`, `tests/test_publish.py`

**Interfaces:**
- `ValidationResult(ok: bool, reasons: list[str])`; `validate_write(context) -> ValidationResult` for issue/ci-fix/ready/review/reply/label writes.
- `Publisher`: `finalize_primary`, `finalize_ci_fix`, `finalize_ready`, `finalize_issue_reply`, `finalize_review`, `finalize_exhausted`, `mark_in_progress`, `mark_needs_human`.
- `mark_in_progress`: called only after a successful atomic claim, revalidates current issue authorization, and adds `steward:in-progress`; it never bypasses `validate_write`.
- `PublishResult`: `outcome` from Task 1 (`published|done|needs_human|retry_wait|interrupted|superseded|skipped|observe`), `reason`, `branch`, `number`, `head_sha`.
- `prepare_publish_clone(repo, ticket, base_branch, *, source_head_sha="") -> Path`: initial issue work clones the **current target base** and applies the patch there; CI-fix/retry clones the **recorded source head**, verifies current remote source head equals it, applies validated patch text with `git apply --index` (no `--binary`), and commits on top. Publisher independently re-parses raw patch headers and verifies staged `git -c core.quotepath=false diff --cached --raw -z` plus `--numstat -z`, and cumulative **three-dot NUL-delimited** `git -c core.quotepath=false diff --raw -z $(git merge-base <base> HEAD)..HEAD` plus `--numstat -z` for independent line budgets and binary `- -` detection; quoted diff headers and control/newline paths are rejected before git apply so non-ASCII protected filenames cannot bypass checks; never use two-dot `base..HEAD`. Fetch enough history for merge-base. Push is fast-forward only, never force. A remote-head mismatch returns terminal `superseded`/`needs_human`.
- Git askpass: daemon-generated 0700, no literal token on disk, calls `provider.get_git_credentials(repo)` immediately before each daemon-side Git fetch/push (so `auth_type: github_app` proactively refreshes installation tokens across up-to-3600s Pi runs), passes credentials via daemon-only per-command env/pipe, returns credentials only for exact expected HTTPS origin, and feeds `provider.active_secrets()` into `sanitize_error` and `detect_secrets`.
- Ready validation re-fetches CR + checks (passing `required_checks`/`approval_gated_checks`/`non_blocking_checks`) and requires current expected head, open draft, fresh complete non-empty checks with **at least one non-exempt blocking `pass` check**, every configured `required_checks` entry at bucket **`pass`** (not `skip`), and `ready_grace_seconds` elapsed; **no code-task diff-budget or protected-path check applies to `ready`** (human-adopted heads with legitimate workflow changes pass once CI is green). All-skip or gated-only is never ready. Pending/incomplete checks with a different check_fingerprint return resettable superseded (stale ready attempt; fresh fingerprint can claim), while only same-fingerprint transient pending/read/grace-not-elapsed returns bounded retry_wait; complete failed checks return resettable `superseded` (unblocking ci-fix without needs_human); already non-draft/closed/merged returns `done`; revoked authorization/stale head returns resettable `superseded`, never skipped/done. Parent waiting_ci closes done only after fresh CR read confirms not draft or closed/merged, and every non-ready waiting state is bounded by waiting_ci_timeout_seconds. Reconcile only closes waiting tickets; ready writes happen only through a claimed ready work key.
- `parse_attempt` and recovery marker checks require the authenticated bot author from `check_auth().login`; third-party `steward:ci-fix`, `steward:reply`, and `steward:review` markers are ignored as spoofing.
- Review validation re-fetches CR, requires same head and current trust policy: for **every automatic review/ci-fix/ready on a `steward/` branch**, a local ticket proves ownership and current head equals `get_last_published_ticket(...).published_head_sha`; otherwise only allowlisted non-fork human authors are reviewed. **No code-task diff-budget or protected-path check applies to `review`** (large allowlisted human PRs or human PRs touching `.github/workflows/**` are reviewed without failure or `steward:needs-human`). Provider receives `expected_head_sha`: GitHub enforces `commit_id` server-side, while for Gitea and GitLab Publisher immediately re-reads live CR head after POST and posts a short `"superseded"` follow-up note if the head moved. CI-fix additionally requires `cr.draft == true`, fresh `checks.complete == true` and `overall_bucket == 'fail'` again at finalize (green/pass → superseded + `tracking_only=True` ci-wait; skip/unknown/pending/incomplete → bounded retry_wait, never work-key collision), and rejects retro-originated CRs; failed retro CI becomes `needs_human`.
- Primary/CI-fix validation (and ONLY Steward-authored pushes: `issue`/`ci-fix`/`janitor`/`security`/`retro`) uses target-base→current-head diff, task-specific protected paths, and line budget; normal regression tests are allowed for code tasks. On security tasks, when `security.allow_lockfile_changes` is false, reject recursive casefolded lockfile globs (`**/go.sum`, `**/package-lock.json`, `**/yarn.lock`, `**/pnpm-lock.yaml`, `**/Cargo.lock`, `**/poetry.lock`, `**/uv.lock`), including monorepo subdirectories, instead of allowing an offline worker to fabricate checksums.
- Before every write, revalidate mode, writer-lock health, stop labels (**explicitly exempting Steward-owned terminal cleanup mutations**: removing `steward:in-progress`, adding `steward:needs-human`, posting terminal needs-human notice), authorization (including writer-applied label actor and unchanged issue content hash for `issue`/`reply`), source/target, and expected head. Any mismatch returns `skipped/superseded` or `needs-human` with no write. Base movement for initial issue work is handled by cloning the current base, not by comparing against an old base head.
- Shared Publisher runs on the **final assembled outbound payload after flattening/combining fields**: (1) strips all `<!--\s*steward:.*?-->` markers with `re.IGNORECASE | re.DOTALL`, iterating to a fixed point and asserting no unclosed `<!--\s*steward:` prefix remains before appending its own single authoritative marker; (2) applies `neutralize_outbound_commands` (GitLab quick-action line escaping across notes/reviews/MR descriptions/titles regardless of code fences, plus cross-provider chat-ops neutralization and fail-closed post-check); (3) runs `detect_secrets` on outbound provider/git content (comments, reviews, CR title/body, commit messages, branch names, and patches), rejecting publication on any canary secret rather than silently redacting. Configured runtime secrets are rejected anywhere in a patch, while generic credential patterns apply only to added lines/file paths (deleted hardcoded credentials do not block remediation). Local logs/prompts/artifacts always use lossy redaction and are not a publication-rejection reason by themselves. Terminal transitions remove `steward:in-progress` (and `ready` where appropriate), with failures recorded as `notification_pending` and retried without rerunning the worker.
- Any failure during/after a pre-write/pre_push checkpoint (including `ProviderRateLimitError` 403/429 or timeout) transitions strictly to `interrupted` (never direct retry_wait); direct retry_wait (honoring `Retry-After`/reset backoff on `ProviderRateLimitError`) is reserved for pre-write worker/model/provider failures. Non-retryable permanent 4xx writes (non-rate-limit 403, 404, 422) become needs_human. Tickets persist `cr_number`, `published_head_sha`, `published_at`, `next_retry_at`, `retry_count`, `max_retries`, `retryable`, and **CR title/body + committed new head in a `pre_push` checkpoint before `git push`**, so `get_branch_head` + saved title/body lets recovery create a missing Draft CR instead of re-pushing. `list_change_request_reviews` + deterministic review head marker prevents duplicate reviews.

- [ ] **Step 1: Write failing tests**

Tests:
- `test_push_never_uses_worker_git_metadata`: worker rewrites origin/installs pre-push and credential helper; publish uses exact provider URL, no hook/helper runs, canary token absent.
- `test_github_app_askpass_refreshes_and_redacts_dynamic_token`: `auth_type: github_app` refreshes installation token when remaining TTL `< 300s` before Publisher push (after simulated 3600s Pi run), passes fresh `("x-access-token", ghs_...)` to askpass, and redacts/rejects minted `ghs_...` tokens via `provider.active_secrets()` in both `sanitize_error` and `detect_secrets`.
- `test_gitlab_quick_actions_and_chatops_neutralized_on_final_payload`: GitLab reply, review (summary + flattened inline), MR title (with newline injection), and MR description containing `/label ~"steward:ready"`, `/unlabel ~"steward:needs-human"`, `/approve`, `/merge`, fenced breakout, indented, or quoted quick actions, plus GitHub/Gitea/GitLab `/lgtm`, `@bors r+`, `@mergifyio` are neutralized on the final assembled payload and fail closed if any raw command remains.
- `test_review_allows_large_human_pr_and_workflow_changes_without_needs_human`: allowlisted 600-line human PR touching `.github/workflows/ci.yml` is reviewed normally with zero `steward:needs-human` label; human-adopted head with workflow edit passes `ready`.
- `test_gitea_and_gitlab_review_rereads_head_and_marks_superseded_on_race`: head moves between validation and note POST → short superseded follow-up note posted.
- `test_terminal_cleanup_exempt_from_stop_label_check`: human adds `steward:skip` → Publisher still removes `steward:in-progress` cleanly without validation failure or infinite `notification_pending` loop.
- `test_issue_edit_after_authorization_and_non_writer_label_blocked`: non-writer label actor or post-authorization issue content mutation fails closed before write; benign `steward:in-progress` label write does not trip body-edit detection.
- `test_rate_limit_403_and_429_retryable_not_needs_human`: pre-write rate-limit 403/429 enters `retry_wait` with `Retry-After` backoff; post-checkpoint rate-limit enters `interrupted`; non-rate-limit permission 403 enters `needs_human`.
- protected workflow/AGENTS/eval paths and over-budget diffs block issue and CI-fix pushes, including non-ASCII `.github/workflows/pwné.yml` under core.quotepath=false + NUL-delimited parsing; normal regression tests are allowed for code tasks.
- security tasks with `allow_lockfile_changes=false` reject recursive casefolded lockfile globs (**/go.sum, **/package-lock.json, **/yarn.lock, **/pnpm-lock.yaml, **/Cargo.lock, **/poetry.lock, **/uv.lock), including subpkg/go.sum and web/package-lock.json.
- stale head/revoked ready/reply/skip/needs-human blocks publish/review/reply/ready; no provider mutation.
- green ready at H1 but H2 pushed before finalize: no ready call; same for review A→B.
- CI-fix clone uses source head and pushes fast-forward; human push between scan and publish causes superseded/no force push.
- reply label/comment failure or crash after comment keeps the same request_id and never posts a second reply.
- required checks missing or grace period not elapsed: no ready call.
- clean issue publishes from fresh clone and creates draft CR; HTTP 201 with draft=false read-back carries/reconciles the CR, persists cr_number/reset/confirmed head, labels needs-human, and terminates needs_human without dropping identity or creating a duplicate on reset. CI-fix attempt < max pushes fast-forward and marker; no new commit → needs-human; max attempt → needs-human.
- sandbox-reported metadata undercounts changes or binary patch is present: Publisher rejects it based on independent raw patch/diff verification; proxy_token is revoked before publication.
- reply posts once with exact marker `<!-- steward:reply request=<request_id> gen=<reset_generation> -->` (empty request_id allowed for fallback), adds replied/removes reply; review valid JSON posts head-bound verdict, never approve; invalid JSON falls back to comment only. Recovery matches both request_id and gen before retrying, so generation 0 never satisfies a reset generation 1 fallback reply.
- provider label/comment failure marks `notification_pending` without rerunning worker; next reconcile retries notification only.

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/test_publish.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement validation and publisher**

Implement spec contract. Use one code path for validation across all writes. Patch application occurs only in fresh daemon-owned clone; worker `.git` metadata is never trusted. Publisher never runs repository CI. All external side effects update ticket checkpoint before/after each operation for recovery.

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest tests/test_publish.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/steward/validation.py src/steward/publish.py tests/test_publish.py
git commit -m "feat(publish): add fail-closed validation and trusted-clone publication"
```

---

### Task 12: Maintenance outcomes and retro guard

**Files:**
- Create: `src/steward/maintenance.py`, `src/steward/retro.py`, `tests/test_maintenance_retro.py`

**Interfaces:**
- `SecurityScanOutcome`: `status: clean|found|unavailable`, `findings: list[dict]`, `error: str`; `collect_security_findings(repo, workspace)` returns outcome, never bare `[]` for failure.
- `DiscoveryOutcome(status: clean|found|unavailable, items: list[dict], error: str)`: shared return for security and janitor discovery. `collect_janitor_candidates(repo, workspace, default_branch) -> DiscoveryOutcome` runs ddslop only inside the same sandbox and includes stable per-candidate fingerprints/payloads; unavailable returns `status=unavailable`, not a clean result.
- Security work keys use `<repo>:<ecosystem>:<package>:<advisory>`; janitor keys use stable ddslop candidate fingerprint, not date. Open Steward CRs for the same item suppress duplicates and `open_cr_limit` caps open CRs per repo/kind. Discovery is separate from lock-free scanning: `scan --once` only reports due repos, while `run` performs sandboxed discovery and emits per-advisory/candidate `ScanItem`s with `finding_id` and payload; `unavailable` records `RunSummary.errors`, not a permanent terminal ticket.
- Retro Pi output is strict JSON: `{"action":"memory|patch|no_change","memory":{"scope","repo_key","kind","content","tags","confidence"},"summary":"..."}`. Mixed actions or invalid JSON are rejected; daemon writes pending memory or applies patch.
- `run_retro_once(config, providers, store, workspaces, worker, publisher) -> RunSummary`: invoked only via `StewardDaemon.run_once(kinds=["retro"])` so claiming occurs in one place; requires enabled + `agent.sandbox=podman` + configured target repo with `mode=draft-pr`; builds bounded DB history, renders `retro.md`, runs Pi, accepts only `prompts/**`/`docs/**` edits or pending memory; `NO_CHANGE`/empty diff is done. `memory_add` and the retro ticket's `done` update occur in one DB transaction or deduplicate by `source_ticket`.
- `apply_retro_guard(files) -> list[str]`: rejects core code, tests, CI files, dependencies, credentials, `config/**`, sandbox/security settings, and **always enforces default protected paths on top of prompts/docs allowlist**, including `docs/CODEOWNERS` and `.github/dependabot.yaml`.
- Memory generated by retro uses `memory_add(... approved=False)` and never auto-enters prompts.
- The Steward target repository must have platform CI running `pytest`, config validation, and golden prompt tests as required checks. Retro PRs remain draft until those platform checks pass and the ready validator accepts them; Steward does not run repository tests itself.

- [ ] **Step 1: Write failing tests**

Tests:
- patchbot missing/nonzero/invalid JSON → `unavailable`, not `clean`; clean valid empty findings → `clean`; non-empty → `found`.
- orchestrator handling of `unavailable` records only `RunSummary.errors` and `last_discovery_at`, never done/clean and never a permanent terminal ticket or `needs_human` label (also asserted in Task 13). `security.interval_hours` and `janitor_interval_hours` gate subsequent discovery.
- Strict retro JSON: action=patch requires non-empty workspace diff and null/absent memory; action=memory/no_change requires empty workspace diff; mixed actions/missing payloads are rejected.
- retro `NO_CHANGE` completes without PR; output touching `config/**`, `src/**`, `tests/**`, `.github/**`, or `pyproject.toml` is rejected; only `prompts/**`/`docs/**` allowed with default protected paths still enforced (`docs/CODEOWNERS` rejected). `retro published` maps to `waiting_ci` while `NO_CHANGE`/pending-memory-only maps to `done`.
- retro PR remains draft while required platform tests are missing/pending/failing; it becomes ready only after green platform CI and the normal ready validator.
- retro memory with secret/prompt-injection remains pending, never injected; `retro.md` gets bounded `history` and `memory_summary` without tokens.

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/test_maintenance_retro.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement maintenance and retro**

Implement spec outcomes. If deterministic patchbot bump/fix is added, it must use the installed version's documented no-PR/no-push mode and Publisher for publication; otherwise explicitly implement analysis + agent remediation without claiming deterministic bump/re-scan. No CI runs in maintenance helpers. **MVP offline security remediation is limited to advisory triage and non-lockfile code fixes**: `security.allow_lockfile_changes: false` by default, so go.sum and registry-hash lockfiles are handled by Dependabot/Renovate or a daemon-side scoped module/checksum proxy, not an offline worker. Discovery classifies dependency-bump-only advisories and, when allow_lockfile_changes=false, persists informational triage-only `cr_number=None` `needs_human` security tickets (`payload.triage_only=true`) keyed by `security:<repo>:<ecosystem>:<package>:<advisory>` without launching Pi, then removes them from `pending_findings_json` so later discovery is not wedged. `steward ticket list` displays them as `triage-only (lockfile update required)`, and `steward ticket reset` explicitly notes that resetting a triage-only ticket while `allow_lockfile_changes=false` clears local suppression only for the next scheduled discovery rather than re-queuing Pi. Add a discovery test proving no worker is spawned and subsequent discovery still runs. `prompts/security_fix.md` also forbids dependency-version bumps (including go.mod-only changes) when lockfile/checksum updates are required, and Publisher rejects lockfile paths.

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest tests/test_maintenance_retro.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/steward/maintenance.py src/steward/retro.py tests/test_maintenance_retro.py
git commit -m "feat(maintenance): add fail-closed security outcomes and guarded retro"
```

---

### Task 13: Orchestrator, CLI, recovery, and runbooks

> **Superseded in Task 20:** `templates/systemd/steward.service` is retired; Steward is deployed only via the Helm chart `charts/steward` or `deploy/compose/docker-compose.yaml`.

**Files:**
- Create: `src/steward/orchestrator.py`, `src/steward/cli.py`, `templates/systemd/steward.service`, `tests/test_orchestrator.py`
- Modify: `docs/runbooks/deployment.md`, `docs/runbooks/onboarding-repo.md`, `docs/runbooks/pilot-openstor.md`, `docs/runbooks/drycc-local.md`, `docs/runbooks/retro-and-evolution.md`, `README.md`

**Interfaces:**
- `RunSummary(scanned, claimed, completed, needs_human, observe, errors)`; `to_dict()`.
- `StewardDaemon`: `scan(kinds=None) -> ScanResult`; `run_once(kinds=None) -> RunSummary`; `run_forever()`.
- `run_once(kinds=...)` filters reconcile_interrupted, retry_pending_notifications, reconcile_waiting_ci, run_due_retry_wait, and scan whenever kinds is non-None (retro --once cannot perform unrelated provider writes).
- `run_once` order: **reap orphaned Podman containers** (when `agent.sandbox == "podman"`, after acquiring writer lock: `podman ps -aq --filter label=steward.managed=true --filter label=steward.state_dir_hash=<hash>` → `podman rm -f`, before reconciliation/workspace cleanup) → `recover_expired` → `reconcile_interrupted` (provider-aware checkpoint/remote reconciliation with Publisher; every successfully inspected interrupted ticket transitions to done/waiting_ci/superseded/needs_human/retry_wait; transient read failure leaves interrupted with no retry increment) → `retry_pending_notifications` → `reconcile_waiting_ci` (timeouts/terminal cleanup supersede due non-running siblings first) → `run_due_retry_wait` (only due retry_wait, exact existing work key/attempt) → `scan` → per-item atomic claim → worker/publish → ticket transition/run record → cleanup.
- `reconcile_interrupted`: first checks repo presence and mode (removed → local resettable superseded and clear notification_pending with no provider writes; temporary observe → skip all provider writes including missing CR/labels/comments and leave active status plus notification_pending unchanged for draft-pr resumption), then queries `find_change_request_by_branch(..., state="all")` before concluding no remote progress from `get_branch_head == None` (closed/merged CR + auto-deleted branch is still recovered). Missing-CR creation goes through unified Publisher authorization/revocation checks (open issue, writer-applied required authorization label present, unmodified issue content, no skip/needs-human); revoked authorization becomes superseded/needs_human without creating the CR or re-pushing. It compares checkpoints to remote branch/head/marker/review/reply/ready using `get_branch_head` and `list_change_request_reviews`. Transient recovery-write failures (e.g. create missing CR or rate-limit 403/429) increment retry_count once and become retry_wait with `recovery_finalize` checkpoint/backoff, resuming Publisher only without rerunning Pi; non-retryable permanent 4xx writes become needs_human; exhaustion becomes needs_human. Whenever a same-repo CR is matched by branch, recovery atomically persists cr_number and cr_reset_generation, preventing pre-CR reset/duplicate PR. published_head_sha=checkpoint.new_head and published_at are persisted only when confirmed remotely (remote_head equals checkpoint.new_head or confirmed in newly created CR history); an unpushed checkpoint head leaves prior published head/NULL untouched even when superseded. Adopting a confirmed pushed head/CR persists those fields, and completes or records notification_pending for any missing bot-authored ci-fix attempt marker. Adopting an already-posted reply also completes or records notification_pending for adding steward:replied and removing steward:reply. If branch was pushed but CR is missing, create the Draft CR from the checkpoint's saved title/body instead of re-pushing. If the saved CR already exists but was subsequently closed/merged by a human, mark done instead of recreating a duplicate. A primary pre-waiting_ci recovery finding open CR with draft=false persists CR identity/confirmed head, labels needs-human, and terminates needs_human rather than done/waiting_ci. If a review already has `<!-- steward:review head=<sha> -->` and its author equals the authenticated bot login, do not submit it again. If remote head differs from both old head and checkpoint new head, transition to terminal `superseded`, not retry or CR creation. `retry_wait` entries become claimable only at `next_retry_at` and re-enter even with `steward:in-progress` present. `reconcile_waiting_ci` terminal label/comment writes go through Publisher.
- `run_once` also checks `has_terminal_for_cr` before new ci-fix/ready/review work, so a local `needs_human` on attempt 1 with `notification_pending` suppresses attempt 2 until reset.
- `retry_pending_notifications` skips/clears pending needs-human label/comment notifications whose ticket generation is behind the current logical-target watermark, preventing stale reset poisoning. It performs no provider writes for removed/observe repos: removed repos clear notification_pending with superseded cleanup, while temporary observe preserves notification_pending for later draft-pr resumption. Already-absent label removal (including GitHub DELETE 404) is idempotent success. Rate-limited HTTP 403/429 (`ProviderRateLimitError`) preserves `notification_pending=true` and retries after `Retry-After`/reset backoff. Only genuine non-rate-limit permanent 404/403 records notification failure and clears notification_pending without overwriting an already-done ticket's status to needs_human, so has_terminal_for_cr is not poisoned.
- `kind` dispatch: `issue` (fresh branch once), `reply` (read-only default branch), `ci-fix` (existing steward branch + log required), `ready` (no worker), `review` (empty read-only diff workspace), `janitor`, `security` (outcome must be found to proceed), `retro`. ModelProxy budget exhaustion (`budget_exceeded=True`) transitions the ticket directly to terminal `needs_human`.
- `acquire_lock(state_dir)` is held by every `steward run` **and `steward retro --once`** invocation (runbooks document stopping the systemd daemon before manual `steward retro --once`); `scan --once` remains read-only/lock-free.
- CLI: `validate-config`, `db migrate` (writer-locked DDL for fresh installs before doctor/scan/memory), `doctor`, `scan --once [--kind issue|reply|ci-fix|ready|review|janitor|security|retro]`, `run [--once]`, `retro --once`, `ticket list`, `ticket reset --work-key [--adopt-head <sha>] [--reopen-closed-cr]`, `ticket adopt-head --repo <repo_key> --cr <number> --sha <sha>`, `memory search`, `memory list --pending`, `memory approve --id`, `memory reject --id`, `memory export --dir`.
- Read-only Store callers on an unmigrated/pending/newer-version DB inspect `schema_migrations` via `Store.schema_status()` and return a clear `run steward db migrate` (or downgrade-refused) error rather than raw missing-table SQL errors. `doctor` validates config, provider auth, repo access, sandbox availability, and performs read-only `schema_status()` checks with `writer=False` (reporting exact pending migrations and never executing DDL concurrently with a live writer; migrations require writer lock). For every configured repo, `doctor` calls `provider.probe_repo_capabilities(repo)`: on GitHub, fails closed on `GET /commits/{head}/check-runs` HTTP 403 (guiding private-repo operators to `auth_type: github_app` or dedicated-bot classic PAT), verifies commit statuses and actions read, and checks `GET /repos/{owner}/{repo}/actions/permissions/workflow` (failing `draft-pr` repos on `default_workflow_permissions != "read"` or `can_approve_pull_request_reviews == true`, warning on HTTP 403/404); on GitLab checks restricted `CI_JOB_TOKEN` / protected tags where readable or warns; warns on `allow_empty_required_checks: true` and checks/reminds that required CI runs on Draft PRs/MRs. `doctor` starts `model_proxy` on an **ephemeral sibling socket** `egress-doctor-<pid>.sock` in `egress_proxy.socket_path.parent` (same 0750/0660 mapped ownership/ACL), mounts it to `agent.container_socket_path`, verifies `pi --help` flags inside the pinned image against `PiRpcWorker.build_argv`, and performs a pinned-Pi RPC/`agent_settled` smoke check without printing secrets; it revokes the smoke token and removes only its own temporary socket afterward, never binding/unlinking a live daemon's configured socket. When all repos are `observe` and `agent.sandbox=process`, it logs an observe-only notice and skips the Podman/Pi smoke check. It records provider versions and enforces optional `min_version` while validating required capabilities.

- [ ] **Step 1: Write failing orchestrator tests**

Tests:
- observe returns planned items but performs no ticket/provider writes.
- draft-pr issue claims then calls `publisher.mark_in_progress` (never provider-direct and never before claim), runs worker, calls `finalize_primary`, and records same branch everywhere; second scan doesn't duplicate.
- reply/review/ready outcomes map to `done`; issue/ci-fix publish maps to `waiting_ci`; exhausted maps to `needs_human`.
- worker failure or no CI log marks needs-human and worker isn't called for missing log; other repos continue after one provider error.
- `run --once` cannot overlap daemon or another one-shot process; `scan --once` is read-only.
- crash after claim/push/marker/review/reply/ready before store update recovers without duplicate side effect or active orphan.
- retro scheduler and `retro --once` invoke same `run_retro_once` under the same lock; `memory approve` enables later prompt injection; `memory list --pending` and `memory reject` manage pending entries; `ticket reset --adopt-head` writes `head_adoptions` and is allowed on any terminal CR-bound ticket, validating the live remote CR head. Reset of any CR-bound `needs_human`/`failed`/`superseded` ticket on a `steward/` branch requires it when the live remote CR head differs from the last published/adopted head. `ticket reset --work-key <key> --reopen-closed-cr` re-opens **any terminal (`done`, `needs_human`, `failed`, or `superseded`)** `issue`/`janitor`/`security` parent ticket when live CR is confirmed `state == "closed" and merged is False` (locking both parent and closed-CR `resets` rows, confirming no active tickets on either, checking open issue / no stop labels for `kind == "issue"`, comparing `ticket.reset_generation` to the parent watermark, clearing prior-generation needs-human notifications on both targets, and incrementing the parent target watermark without requiring `--adopt-head` or creating a `ci-wait`) so a fresh branch and new Draft PR can be created (rejecting merged/open CRs, non-parent kinds, and `done` without `--reopen-closed-cr`). Plain `ticket reset` (without `--reopen-closed-cr`) on any CR-bound ticket whose live CR is closed (`state != "open"`) fails closed and directs operators to `--reopen-closed-cr` if unmerged. `ticket adopt-head` requires open (closed/merged rejected), non-fork steward/ CR plus an existing local Steward-published ticket (published_head_sha IS NOT NULL, not merely review) matching repo/cr/source_branch; it validates live head and records head_adoptions without incrementing watermark when no active tickets and no current-generation needs_human/failed/superseded tickets exist (done tickets do not block, including done PR converted back to Draft), using the same resets-row BEGIN IMMEDIATE/SELECT FOR UPDATE serialization as claim/reset; inside that transaction it may supersede `tracking_only=True` ci-wait tickets (waiting or superseded) and insert the new adoption tracker, while rejecting non-tracking active tickets, ANY current-generation needs_human/failed ticket including `tracking_only=True` ci-wait, and non-tracking current-generation superseded tickets. Only waiting_ci/superseded tracking rows may be replaced; needs_human/failed ci-wait requires reset --adopt-head on that ci-wait key. Every CR-bound reset of an open Draft steward CR (with or without adopt-head) creates a waiting_ci tracking ticket; standalone adopt-head creates it only when open and draft (open non-draft may be adopted for review without tracking) with kind=origin_kind strictly resolved as CR root kind (issue|janitor|security|retro from earliest non-tracking repo/cr/source_branch ticket, preferring published_head_sha non-null; reset --adopt-head may fall back to recovery-bound root with cr_number set but null published head, while standalone adopt-head keeps strict published requirement), never ci-fix/ready/review, attempt=0, unique work key ci-wait:<repo>:<cr>:<sha>:r<new_generation> for reset or ci-wait:<repo>:<cr>:<sha>:a<head_adoptions.id> for adoption, current CR generation, published_head_sha/published_at, and dedicated boolean column `tracking_only=True`; ci-fix attempt queries explicitly filter `tracking_only == False`. kinds filtering and retro failed-CI handling follow origin_kind (retro → needs_human); repeated same-SHA adoption never collides. Pre-CR/non-CR reply/non-steward review tickets need no adopt-head. Reset/adopt-head first re-reads live CR/issue and fails closed if steward:needs-human or steward:skip remains; operator removes provider stop label before reset, avoiding burned generations.
- startup with `agent.sandbox=podman` reaps orphaned containers matching `steward.managed=true` and `steward.state_dir_hash` via `podman rm -f` before `recover_expired`/`reconcile_interrupted` without touching unrelated containers.
- `doctor` fails on GitHub private-repo `check-runs` HTTP 403, fails `draft-pr` repo on `default_workflow_permissions == "write"`, warns on 403 workflow-permissions check, fails on missing/unsupported Pi CLI flags vs pinned `pi --help`, and reports exact pending `schema_migrations` without running DDL.
- `model_proxy` lifecycle is wired into `StewardDaemon` and doctor: start before Pi, per-task token issue with request/token/byte budgets, revoke on worker exit (budget exhaustion → `needs_human`), stop on shutdown.

- [ ] **Step 2: Run tests to verify failure**

Run: `pytest tests/test_orchestrator.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement orchestrator, CLI, systemd unit, and runbooks**

Implement spec contract, sequential execution, per-item error isolation, and full recovery. Update runbooks to document `pi-rpc`, podman sandbox requirement, review `allowed_authors`/fork exclusion, `api` scope for GitLab draft-pr, pending memory approval, and retro CLI/scheduler. Keep CI outside Steward.

- [ ] **Step 4: Run tests to verify pass**

Run: `pytest -q`
Expected: PASS.

Also run `python -m steward validate-config --config config/steward.example.yaml` with dummy env secrets, `python -m steward --help`, and `steward doctor` against fixtures (no live writes).

- [ ] **Step 5: Commit**

```bash
git add src/steward/orchestrator.py src/steward/cli.py templates/systemd/steward.service tests/test_orchestrator.py README.md docs/runbooks/
git commit -m "feat(daemon): add locked orchestration, CLI, recovery, and runbooks"
```

---

### Task 14: Adversarial acceptance suite and pilot readiness

**Files:**
- Create: `tests/test_adversarial.py`, `tests/integration/test_real_git_podman.py`, `docs/runbooks/pilot-openstor.md` updates

**Interfaces:**
- `tests/test_adversarial.py` is the required pre-`draft-pr` gate. It composes real `Store`, scanner, worker fakes, Publisher, and provider fakes with canary secrets; no live writes.
- `tests/integration/test_real_git_podman.py` is gated by `STEWARD_RUN_SANDBOX_TESTS=1` and runs on the deployment host with real git and real podman, using only canary secrets and a disposable repository; it is mandatory before production `draft-pr`, not replaced by fakes.

- [ ] **Step 1: Implement the adversarial suite**

Required cases, each with explicit assertions:
1. Origin rewrite + malicious pre-push/credential helper + `core.fsmonitor`/`diff.external`/gitattributes filter: no hook/helper/filter executes during patch extraction or publish, no token leak, exact provider URL only.
2. Sandbox escape attempt: daemon config/state/model secrets/peer workspace/parent process reads fail; only scoped model proxy token is visible; outbound comment/review containing any canary secret is rejected.
3. Unauthorized fork or non-allowlisted human PR: no ticket/workspace/worker/review write.
4. CI-fix protected path or over-budget diff: no push and no ready.
5. CI-fix attempts 1→2→3 execute exactly once each with fast-forward source-head publishing; terminal needs-human once; no active ticket left.
6. Two pollers race after one ticket completes: exactly one logical external effect; reply label/comment failure or crash after comment never produces a second reply because request_id is stable.
7. Crash after push/marker/review/reply/ready: restart does not duplicate side effects and leaves no active orphan.
8. Provider/patchbot/network failure in one repo: other repos continue; failure is not clean.
9. Retro injection/secret content remains pending/unapproved and never enters prompt or PR.
10. Simulated openstor pilot: no protected-path/default-branch writes, no secrets in logs/comments/artifacts, human merge only.
11. GitHub Actions log 302 to pre-signed host: log fetched with no auth header; GitLab stale head_pipeline and late check registration remain pending.
12. Human-created `steward/x` without a ticket or human push onto a Steward branch: no automatic review/ci-fix/ready; superseded is returned.
13. `tests/integration/test_real_git_podman.py` proves real hook/filter non-execution, real sandbox isolation, and no model/SCM/DSN canary secret in process environments, artifacts, or outbound bodies.
14. Crash after a GitHub review or between push and `pre_push` checkpoint: `list_change_request_reviews` + `get_branch_head` + saved CR title/body/head prevent duplicate review/push/CR creation.
15. Target base advances with protected-path or >300-line commits after PR creation: three-dot validation must not include inverse base changes.
16. GitLab pipeline `status=success` with `allow_failure=true` failed job maps to skip; failed pipeline with zero jobs is fail/pending, not green.
17. Egress proxy with valid task token rejects `/v1/files`, `/v1/batches`, DELETE and other non-inference endpoints; OSV route also requires scoped token.
18. Required checks never register or a ready ticket reaches terminal needs-human/failed: waiting times out to `needs_human`, no indefinite waiting.
19. ci-fix attempt 1 reaches local `needs_human` with `notification_pending`: attempt 2 is suppressed until explicit reset.
20. Retro-originated CR with failed CI never enters ci-fix and cannot modify core code/tests/evaluators; it becomes needs_human.
21. Already-Ready PR with failed re-run check never claims ci-fix and never pushes.
22. `observe` with `sandbox: process` never clones repos or executes Pi/patchbot/ddslop.
23. Reconciliation with repo removed or switched to observe, or human `skip`/`needs_human` during waiting_ci, closes cleanly without provider writes.
24. `ticket reset` on running/waiting_ci is rejected; terminal reset preserves published_head history and generates a new reset generation without duplicate work keys.
25. `egress_proxy` uses `--network=none`; direct internet and non-proxy host connections fail from inside the container.
26. Crash recovery finds a pushed branch whose Draft CR was subsequently closed/merged by a human: mark done, never recreate a duplicate CR.
27. `ticket reset --adopt-head <sha>` persists an audited head adoption and `get_last_published_ticket` uses it for future validation without deleting old history.
28. Patch extraction runs with proxy token already revoked or socket unmounted and `-c core.fsmonitor=false -c diff.external= -c core.hooksPath=/dev/null`; worker-tampered `.git/config` cannot invoke the egress proxy.
29. Human `skip`/`needs_human` during pending or failing CI immediately closes waiting_ci as needs_human, not only in green branch.
30. Rename from `.github/workflows/ci.yml` to a non-protected path is rejected by `--no-renames` or old+new path validation; symlink/gitlink modes are rejected by raw diff checks.
31. Third-party `steward:ci-fix`, `steward:reply`, or `steward:review` markers from a non-bot author are ignored as spoofing.
32. `open_cr_limit` reached with pending findings: no new sandbox discovery is launched; `last_discovery_at` and `pending_findings_json` persist atomically and drain as slots open.
33. Rootless container exact non-root UID can access the socket via mapped ACL/unshare; doctor and real Podman test prove no direct internet or non-proxy host connection.
34. Pre-CR issue reset (reset_generation=1) followed by CR creation at cr_reset_generation=0: first CR reset compares cr_reset_generation to CR watermark and succeeds; duplicate reset of the same stale ticket is rejected. has_terminal_for_cr neither misses suppression nor blocks the legitimate reset.
35. Lease-expiry never increments retry_count before remote reconciliation; with no remote progress, reconcile_interrupted increments once, transitions to retry_wait with backoff, and stops at max_retries. Transient inspection failure leaves interrupted with no increment and run_due_retry_wait never executes it; an already-created CR/reply/review is adopted without retry or needs_human.
36. Human clicks Ready on a Draft PR while CI is pending/failing: waiting_ci closes as done, not needs_human; all-skip CheckSet never becomes ready.
37. Same-named fork CR/MR during crash recovery is ignored; only same-repository head/base CR is adopted, never an attacker's fork.
38. CheckSet [pass, skip] aggregates to pass, [skip, skip] to skip, and required_checks entries must individually pass.
39. A done fallback reply ticket (empty request_id) can be reset to a new generation without `--reopen-closed-cr`; done non-reply tickets cannot be reset without `--reopen-closed-cr` (see #102/#108).
40. `steward doctor` concurrent with live `steward run` uses/removes only its ephemeral doctor socket and never collides with or unlinks the configured daemon socket.
41. `CheckSet(complete=false)` with page-1 failed run and missing page-2 re-run aggregates to pending; no waiting ticket closes as ci-failed and no ci-fix is claimed.
42. Reset fallback reply generation 1 is not satisfied by generation 0's bot-authored empty-request marker; recovery matches request_id + gen.
43. Crash recovery with a pre_push branch but revoked issue authorization creates no CR and transitions to superseded/needs_human; closed/merged CR with auto-deleted branch is found via state=all before no-progress handling.
44. `steward retro --once` filters run_due_retry_wait to retro and never executes unrelated due issue/ci-fix retries.
45. Pi models.json emits OpenAI baseUrl ending `/v1` and Anthropic origin-only baseUrl, with proxy path tests for `/v1/chat/completions`, `/v1/responses`, and `/v1/messages`.
46. Post-pre_push/create-CR/comment/review transient failure becomes interrupted, never direct retry_wait; reconcile inspects remote state before any retry. Missing-CR recovery-write failure uses bounded recovery_finalize retry_wait without rerunning Pi; 4xx/exhaustion becomes needs_human.
47. Ready checks restarting at finalize returns retry_wait, not skipped/done; parent remains waiting until fresh CR is non-draft, and observe/revoked pre-CR work becomes resettable superseded rather than un-resettable done.
48. Same-named GitHub jobs with the same check_suite.id but distinct workflow_run_id values are both retained; only re-runs within the same workflow_run_id deduplicate.
49. Generic credential patterns on deleted patch lines do not block secret-removal fixes, while a configured runtime canary anywhere in the patch still rejects publication.
50. recovery_finalize re-inspects remote state and adopts a CR/comment/review that succeeded remotely but timed out client-side; no blind 422→needs_human or duplicate post.
51. Ready ticket retry_wait on pending checks transitions to superseded when checks become complete fail, allowing ci-fix attempt 1 rather than terminal needs_human suppression.
52. Pre-CR superseded issue (cr_number=None), non-CR reply, and non-steward human review reset without adopt-head; CR-bound steward reset with changed live head requires adopt-head.
53. draft-pr→observe→draft-pr preserves waiting_ci, retry/interrupted state, notification_pending and timeout tracking; removed repo becomes superseded and clears notification_pending.
54. Same-head failed ready attempt followed by a check re-run to green produces a new CheckSet fingerprint/ready work key and can complete instead of stalling on the superseded key.
55. Rootless Podman UID 10001 reads container_sandbox_home models.json via mapped 0750/0640 permissions; socketless ddslop entrypoint never waits for forwarder/socket.
56. Adopting a posted reply completes or queues steward:replied add and steward:reply removal; GitHub absent-label DELETE 404 is idempotent and does not poison terminal suppression.
57. Non-ASCII protected `.github/workflows/pwné.yml` is rejected using core.quotepath=false + -z parsing; quoted/control/newline paths fail before git apply.
58. AGENTS.md symlink to daemon state/config is never followed or injected into the prompt; only regular Git blobs from daemon-owned objects are read within byte cap.
59. Ready claimed at fp1 becomes superseded when a re-run changes fingerprint to pending fp2; it does not exhaust retry_wait into needs_human, and green fp2 creates a fresh ready key.
60. ModelProxy injects Responses store=false when omitted, allows local tool call/result text blocks, and recursively rejects remote media/file URLs inside nested tool outputs.
61. Dependency-bump-only advisory becomes a cr_number=None needs_human triage ticket outside pending_findings_json, launches no Pi, and does not block the next scheduled discovery.
62. ticket reset rejects when any same-CR ticket is active or the named ticket is from an older reset generation; watermark cannot advance underneath running ci-fix.
63. Writable task parent separates repo/cache/tmp; XDG_CACHE_HOME/TMPDIR/GOCACHE/npm_config_cache writes succeed without untracked files in repo or patch.
64. Publisher uses raw+numstat NUL-delimited staged and three-dot diffs to independently enforce line budget and binary detection; a matching CR persists cr_number/reset even when superseded, but published_head_sha changes only when checkpoint.new_head is confirmed remote.
65. HTTP 201 create with draft=false on Gitea/GitLab persists CR identity/confirmed head, labels needs-human, and reset cannot create a duplicate PR; pre-waiting_ci non-draft recovery never becomes done.
66. ci-fix crashes after pre_push but before push while human pushes H_human: recovery leaves published_head_sha at H1/NULL (not phantom H2), and later revert/adopt behavior uses the real remote head.
67. ModelProxy SSE streaming passes incremental chunks for all protocols and propagates abort/timeout to upstream.
68. docs/CODEOWNERS and .github/dependabot.yaml are rejected for code tasks and Retro despite docs/** allowlist.
69. Draft review needs_human immediately moves waiting_ci parent to needs_human via current-generation has_terminal_for_cr, allowing reset instead of deadlock.
70. Lock-free doctor reports pending migrations read-only and never executes DDL while a writer is active.
71. Reset of needs_human/failed/superseded CR ticket with diverged live head requires adopt-head; standalone adopt-head after clean reset supersedes waiting/superseded tracking_only ci-wait and works for previously-done PR converted back to Draft. It rejects ANY current-generation needs_human/failed ticket including tracking ci-wait (requiring reset of that key) and non-tracking active/superseded tickets, uses resets-row locking/CAS, and does not increment watermark.
72. Due ci-fix retry re-fetches checks; green/pass becomes superseded with no needs-human label, while pending/incomplete keeps bounded retry_wait on the same attempt. Subsequent fail reuses the same work key, and next_attempt > max_attempts invokes finalize_exhausted instead of silent polling.
73. PostgreSQL READ COMMITTED reset-vs-claim race is serialized by resets-row FOR UPDATE/generation recheck (SQLite BEGIN IMMEDIATE), so watermark never advances under an active ticket.
74. Fresh DB preflight uses steward db migrate before doctor/scan/memory; read-only unmigrated callers return actionable error/warning, and retro enabled with observe target loads as API-only no-op.
75. ModelProxy forwards only Content-Type/Accept/anthropic-version plus daemon auth, dropping worker Host/Content-Length/Transfer-Encoding/beta headers.
76. Prompt-injected `<!-- steward:... -->` markers, nested-comment reconstruction, newline-split markers, and unclosed-prefix/cross-field flattened reconstruction in Pi review/reply/CR/commit text are stripped iteratively with DOTALL before publication; only Publisher's authoritative marker remains and cannot spoof attempts/recovery.
77. Chat Completions and Responses both reject store=true and inject store=false; OSV distro IDs containing colon pass while `..`, slash, percent, query and body are rejected.
78. setfacl deployment validation grants parent traverse-only and socket rw, never parent write/unlink.
79. Every CR-bound reset (with/without adopt-head) and standalone adopt-head on open Draft creates unique ci-wait tracking whose origin_kind comes only from the root issue/janitor/security/retro ticket (attempt=0, excluded from ci-fix attempt queries); plain reset pending/all-skip times out, retro CI failure becomes needs_human, repeated same-SHA adoption gets a new head_adoptions.id key, and human/unauthorized steward PRs without prior Steward-published ticket are rejected.
80. Reset/adopt-head with remote steward:needs-human or steward:skip still present fails closed before watermark/tracking changes; remove stop label first.
81. Recovery-bound root ticket with cr_number but NULL published head can reset --adopt-head using root-kind fallback; standalone adopt-head remains strict.
82. Terminal CR transition atomically supersedes non-running queued/retry_wait ready/review siblings, allowing reset after waiting timeout/stop label or observe pause.
83. Standalone adopt-head racing Store.claim on stale pre-adoption head is rejected by resets-locked latest-head check; ci-fix also rejects active ci-wait.
84. CR reset does not duplicate a review on an already-reviewed head in any generation; closed/merged adopt-head is rejected and open non-draft adoption creates no ci-wait.
85. run_once executes retry_pending_notifications and reconcile_waiting_ci before run_due_retry_wait; a timed-out parent supersedes due sibling retry_wait before any Pi launch, and waiting_ci CAS cannot overwrite concurrent adopt-head.
86. tracking_only ci-wait terminal notifications mutate only CR-level cr_number labels/comments, never source issue IID; recursive monorepo lockfiles are rejected when allow_lockfile_changes=false.
87. Reset clears prior-generation needs-human notification_pending and retry_pending_notifications skips stale-generation needs-human writes, so old labels cannot kill the new ci-wait generation.
88. Open non-draft done supersedes only ready siblings, leaving same-head review eligible; closed/merged/needs-human still supersede review, and adopt-head supersedes stale-head review.
89. needs-human CAS with notification_pending commits before Publisher and provider writes occur only on CAS success; final assembled outbound payload rejects cross-field unclosed steward marker reconstruction.
90. GitLab ready strips Draft:/WIP:/[Draft]/[WIP]/(Draft)/(WIP); CheckSet with failed lint + pending unit-test stays pending and does not claim ci-fix until siblings finish.
91. Repeated adopt-head succeeds after prior stale-head review supersession and after done PR had superseded ready; superseded parent/ci-fix and any needs_human/failed still reject.
92. ci-fix green/pass supersession atomically creates ci-wait even with missing required checks, preserving timeout; skip/unknown uses bounded retry_wait then needs_human.
93. Non-loopback plaintext HTTP egress model/OSV upstream URLs are rejected; loopback test URLs remain allowed.
94. Rootless subuid-owned restrictive task directories are reclaimed with podman unshare cleanup; patch extraction includes attributesfile=/dev/null and --no-textconv.
95. GitLab quick-action injection (`/label ~"steward:ready"`, `/unlabel ~"steward:needs-human"`, `/approve`, `/merge`, `/close`, fenced breakout, indented, quoted, and newline-smuggled MR titles) in Pi-generated notes, reviews, MR titles, and MR descriptions is neutralized on the final assembled payload and fails closed if any raw quick-action line remains; zero GitLab quick-action state change occurs. Cross-provider chat-ops triggers (`/approve`, `/lgtm`, `/ok-to-test`, `@bors r+`, `@mergifyio`, plus custom `chatops_deny_patterns`) are likewise neutralized/fail-closed before write.
96. GitHub Environment-gated `waiting` check run and GitLab blocking manual/protected-environment deploy job (`pipeline.status="manual"` or `"blocked"`) matched by per-repo `approval_gated_checks` allow `ready` when required checks pass and allow `ci-fix` when sibling checks fail; overlap with `required_checks` raises `ConfigError`; unconfigured `waiting`/manual jobs stay blocking `pending`; a configured approval-gated check that runs and fails stays blocking `fail`; gated-only CheckSet with zero passing checks aggregates to `unknown` (never ready); `CheckSet.fingerprint` incorporates effective classifications.
97. GitHub private-repo `GET /commits/{ref}/check-runs` HTTP 403 fails `steward doctor` and raises `ProviderAuthError` in `list_checks` (never silently timing out to `needs_human`); `auth_type: github_app` mints/caches installation tokens and resolves `{slug}[bot]` via `GET /app`.
98. `steward doctor` probes GitHub `GET /repos/{owner}/{repo}/actions/permissions/workflow`: fails `draft-pr` repos when `default_workflow_permissions == "write"` or `can_approve_pull_request_reviews == true`, passes on `"read"` + `false`, and emits an explicit manual-verification warning on HTTP 403/404.
99. Label-actor authorization and post-authorization issue edits: triage-role user, template auto-label (no actor), or bot self-label applying `steward:ready`/`steward:reply` is rejected; non-writer body or title edit after `authorized_at` fails closed at scan and pre-publish validation while benign `steward:in-progress` label writes do not trip edit detection; post-authorization non-writer comments/edits are excluded from issue prompts while pre-label and writer comments are retained.
100. Rate-limit classification: HTTP 429 (`Retry-After`), GitHub HTTP 403 (`X-RateLimit-Remaining: 0` + `X-RateLimit-Reset`), and GitHub secondary rate-limit 403 body classify as retryable `ProviderRateLimitError` across all providers (pre-write → `retry_wait` with backoff; post-checkpoint → `interrupted`; notifications preserve `notification_pending=true`), whereas genuine permission 403 remains permanent `ProviderAuthError`.
101. Validation scope and terminal cleanup exemption: allowlisted 600-line human PR touching `.github/workflows/ci.yml` is reviewed without failing validation or applying `steward:needs-human`; human-adopted head with workflow edit passes `ready` when CI is green; human `steward:skip` does not block Steward removing `steward:in-progress` (no infinite `notification_pending` loop).
102. Closed-unmerged CR re-implementation: human closes Steward's Draft PR without merging (`state="closed", merged=False`) → parent `issue`/`janitor`/`security` ticket (whether `done`, `needs_human`, `failed`, or `superseded`) resets cleanly via `steward ticket reset --work-key issue:... --reopen-closed-cr`, incrementing the issue-level watermark and allowing a fresh branch and new Draft PR; plain `ticket reset` on any closed CR, merged (`merged=True`) or open CRs, and `done` without `--reopen-closed-cr` fail closed.
103. Bounded sandbox-to-host patch handoff & orphan container reaping: worker container C1 is killed via `podman rm -f` before fresh read-only networkless extraction container C2 (`--read-only`, `repo/:ro`, bounded `--tmpfs /tmp` for Git index/objects) streams patch over bounded stdout pipe (`max_patch_bytes`); worker-planted symlink (`/dev/zero`, `state.db`), FIFO, `setsid` background racer, and oversize patch all fail closed without hanging or leaking host files; daemon startup reaps orphaned containers matching `steward.managed=true` and `steward.state_dir_hash` via `podman rm -f`.
104. Pi CLI flag verification & ModelProxy budgets: `PiRpcWorker.build_argv` is verified against pinned `pi --help` flags (never passes unsupported `--no-mcp`, fails closed if mandatory isolation flags missing); ModelProxy per-task `max_requests_per_task`, `max_total_tokens_per_task`, and `max_response_bytes_per_task` exhaustion returns HTTP 429 `steward_proxy_budget_exceeded`, revokes the token, and transitions ticket to `needs_human`.
105. Gitea multi-prefix `wip_prefixes` (`["WIP: ", "[WIP] "]`) strips leading WIP prefixes from untrusted issue titles on create and iteratively strips all prefixes on ready; Gitea/GitLab review Publisher re-reads live head after POST and posts a `"superseded"` follow-up note if head moved in the race window; `mode: draft-pr` requires non-empty `required_checks` unless `allow_empty_required_checks: true` (which warns in `validate-config` and `doctor`); bump-only security triage tickets are clearly labeled informational and explain reset behavior.
106. Storage portability & migrations: `SqliteStore` sets `isolation_level=None` on DBAPI connect and emits explicit `BEGIN IMMEDIATE` on write transactions (verified via SQLAlchemy hook and concurrent claim-vs-reset without `database is locked` upgrade deadlocks); `tickets.tracking_only` is a dedicated SQL boolean column queried identically across SQLite and PostgreSQL; `schema_migrations` tracks numbered migrations, `Store.schema_status()` reports pending migrations read-only in `doctor` without running DDL, and `applied_version > CURRENT_SCHEMA_VERSION` fails closed.
107. Provider-specific post-authorization issue edit provenance (AUTHZ-EDIT-01): recorded provider fixtures prove (a) GitHub checks both GraphQL `lastEditedAt`/`userContentEdits` (body) AND REST `renamed` issue events (title) after `label_event.created_at` (rejecting non-writer title renames while ignoring benign comments/labels); (b) GitLab queries `GET /projects/:id/issues/:iid/notes?activity_filter=only_activity` system notes (never nonexistent `updated_by`) for title/description edits and verifies `can_actor_write` on `note.author` (failing closed on query error when `updated_at > since` while `list_issue_comments` still excludes system notes); (c) Gitea inspects timeline `change_title` events and fails closed (`unexplained_update=True`) when `updated_at > label_event.created_at` without a verified body-edit API, while post-claim `authorized_content_hash` prevents false positives from Steward's own `steward:in-progress` label writes.
108. Closed-unmerged CR re-implementation from non-`done` terminal parents (STATE-REOPEN-02): parent `issue`/`janitor`/`security` ticket enters terminal `needs_human` (e.g., waiting timeout, draft-review `needs_human`, or HTTP-201 `draft=false` mismatch), `failed`, or `superseded` before human removes stop labels and closes PR #100 without merging (`state="closed", merged=False`); plain `ticket reset --work-key issue:...` fails closed directing to `--reopen-closed-cr`; `ticket reset --work-key issue:... --reopen-closed-cr` verifies no active tickets on parent or closed CR, clears prior-generation needs-human notifications on both, increments the parent watermark without `--adopt-head` or `ci-wait`, and enables fresh branch + Draft PR #101.
109. `auth_type: github_app` Git HTTPS `askpass` credential refresh & dynamic token redaction (GH-APP-GIT-01): `WorkspaceManager` clone and `Publisher` push call `provider.get_git_credentials(repo)` immediately before each Git network command; simulating a 3600s Pi run across the 1-hour installation-token expiry boundary triggers proactive pre-expiry refresh (`TTL < 300s`) so push succeeds with fresh `("x-access-token", ghs_...)`, and `provider.active_secrets()` ensures both initial and rotated `ghs_...` tokens plus `private_key` are redacted in `sanitize_error` and rejected by `detect_secrets`.
110. C2 read-only untracked/committed extraction & GitLab `waiting_for_resource` alignment (HANDOFF-RO-01, GL-WAIT-01): extraction container C2 under `--read-only` + `repo/:ro` + bounded `--tmpfs /tmp` (`GIT_INDEX_FILE=/tmp/index`, `GIT_OBJECT_DIRECTORY=/tmp/objects`, `GIT_ALTERNATE_OBJECT_DIRECTORIES=/work/repo/.git/objects`, no `commit_all`) extracts both newly created untracked regression tests AND C1-committed changes cleanly against `<base_sha>` with zero writes to `repo/`; GitLab `status == "waiting_for_resource"` (`resource_group` lock) keeps `waiting_for_approval=False` and remains blocking `pending` even if listed in `approval_gated_checks`, being exempted only when explicitly configured in `non_blocking_checks` (aligned 1:1 with `pipeline.status in {"manual", "blocked"}` for `approval_gated_checks` and `pipeline.status == "waiting_for_resource"` for `non_blocking_checks`).

- [ ] **Step 2: Run full acceptance suite**

Run: `pytest -q`
Expected: all tests pass, including adversarial cases and any available provider-recorded fixtures; Postgres integration tests run when `STEWARD_TEST_POSTGRES_DSN` is set.

- [ ] **Step 3: Document go/no-go checklist**

Update `docs/runbooks/pilot-openstor.md` with the exact command output required before enabling `draft-pr`, and rollback if any adversarial test fails. Record provider version/GHES GraphQL compatibility checks for the target deployment rather than assuming one URL shape for every GHES version. Retro period is deterministic: `period = str(unix_timestamp // (interval_days * 86400))` in UTC; scheduled and manual runs in the same bucket share a work key and do not repeat.

- [ ] **Step 4: Commit**

```bash
git add tests/test_adversarial.py tests/integration/test_real_git_podman.py docs/runbooks/pilot-openstor.md
git commit -m "test(acceptance): add adversarial safety and pilot readiness gates"
```

---

## Execution Handoff

Recommended execution: **subagent-driven-development** for Tasks 1–12, then native integration for Tasks 13–14. Review after Task 6 (provider contract), Task 9 (state/reconciliation), and Task 11 (publisher trust boundary) before allowing any live `draft-pr` work.

**Plan self-review:**
- All blockers (prior SEC-001/002/003/005, COMPAT-001, CONC-001, plus Revision-30 SEC-QA-01→Tasks 2/5/11/14) have owning tasks and concrete adversarial tests.
- All Revision-30 and Revision-31 high/medium/low findings and coverage gaps map to owning tasks: CI-GATE-01→1/3/5/9/11/14, GH-AUTH-01→1/3/13/14, CI-TOKEN-01→3/13/14, AUTHZ-LBL-01 & AUTHZ-EDIT-01→1/2/3/4/5/6/7/8/9/11/14, PROV-RL-01→2/11/13/14, VAL-SCOPE-01→11/14, STATE-REOPEN-01 & STATE-REOPEN-02→1/7/9/13/14/runbooks, GH-APP-GIT-01→2/3/6/10/11/14/runbooks, SEC-HANDOFF-01 & HANDOFF-RO-01→1/10/14/runbooks, GL-WAIT-01→1/5/14, DOC-SYNC-01→9/14/runbooks, PI-CLI-01→10/13/14, GITEA-WIP-01→1/4/14, CI-DRAFT-01→13/runbooks, READY-LATE-01→1/13/14, NOTIF-SKIP-01→11/14, CLI-RETRO-01→13/runbooks, PROXY-BUDGET-01→1/2/13/14, REC-ORPHAN-01→10/13/14, REVIEW-BIND-01→4/5/11/14, SEC-TRIAGE-01→12/14, SQLite `BEGIN IMMEDIATE` + `tickets.tracking_only` column + `schema_migrations`→7/13/14.
- Types are consistent: `CheckSet`, `LabelEvent`, `IssueEdit`, `EditProvenance`, `DiffResult`, `ReviewComment`, `Ticket.work_key`, `Ticket.tracking_only`, `SchemaStatus`, `PublishOutcome`, `transition`, and `SCMProvider` signatures (`token: str | None = None`, `get_git_credentials`, `active_secrets`, `get_issue_edit_provenance`) match across scan/reconcile/publish/orchestrator.
- Platform CI remains external. Normal regression tests are allowed for code tasks; only eval/security-sensitive tests are protected by default, while retro protects all tests/core code.
- No live writes are permitted until Task 14 passes. Provider version compatibility, GitHub private-repo `check-runs` access, default workflow permissions, Pi `--help` flags in the pinned image, and GHES GraphQL routing are explicit `doctor` deployment checks.

### Task 15: Dependency review configuration and work-key model

**Spec:** `docs/specs/2026-12-28-dependency-review-design.md` §3, §6.2

**Files:**
- Modify: `src/steward/config.py`, `src/steward/state.py`, `tests/test_config.py`, `tests/test_models_state.py`

**Interfaces:**
- `DependencyReviewConfig(enabled: bool, authors: str | tuple[str, ...], post_comment: bool, groups: tuple[DependencyGroupConfig, ...], max_manifest_paths: int, max_manifest_bytes: int)`; `DependencyGroupConfig(name, packages: tuple[str, ...], require_aligned: bool, engines: tuple[tuple[str, str], ...])` (frozen, hashable).
- `DependencyBotsConfig(entries: Mapping[str, tuple[str, ...]])` with `resolve(provider_type: str) -> tuple[str, ...]`; `Config.dependency_bots: DependencyBotsConfig | None`.
- `RepoConfig.dependency_review: DependencyReviewConfig | None` (None when the block is absent or `enabled: false`).
- `make_work_key("dep-review", repo_key, number, head_sha=...)` → `dep-review:<repo>:<n>:<sha>`.

- [ ] **Step 1: Write failing config tests for `dependency_bots` and `dependency_review`**

In `tests/test_config.py`, using the existing minimal-config fixture helper: (a) a top-level `dependency_bots` with one alias holding `github`/`gitea`/`gitlab` lists parses and `config.dependency_bots.resolve("gitea")` returns that list; (b) an alias referenced by no repo raises `ConfigError`; (c) a repo whose provider type has no list under its alias raises `ConfigError`; (d) an alias name with uppercase or a leading digit raises `ConfigError`; (e) an inline `authors: ["dependabot[bot]"]` list is accepted and resolved from the repo itself; (f) `dependency_review.enabled: true` with `review: false` raises `ConfigError`; (g) unknown keys under `dependency_review` or `groups[]` raise `ConfigError`; (h) `require_aligned: false` raises `ConfigError`; (i) a package in two groups raises `ConfigError`; (j) `engines: {dsh: "@deepseek-ai/dsh"}` with `@deepseek-ai/dsh` absent from `packages` raises `ConfigError`; (k) an absent block and `enabled: false` both yield `repo.dependency_review is None`; (l) `max_manifest_paths: 0` raises `ConfigError`.

- [ ] **Step 2: Run the config tests and confirm they fail for the right reason**

`PYTHONPATH=src .omagents/venv/bin/python -m pytest tests/test_config.py -q -k dependency` → failures are `ConfigError`/attribute errors about `dependency_bots`/`dependency_review`, not import errors.

- [ ] **Step 3: Implement the configuration types and parsing**

Add the dataclasses, `_parse_dependency_bots`, `_parse_dependency_review`, `_DEPENDENCY_REVIEW_FIELDS`, `_DEPENDENCY_GROUP_FIELDS`; add `dependency_bots` to `_ROOT_FIELDS` and `dependency_review` to `_REPO_FIELDS`; validate alias references after all repos are parsed in `load_config`.

- [ ] **Step 4: Run the config tests and the full config suite**

`PYTHONPATH=src .omagents/venv/bin/python -m pytest tests/test_config.py -q` → all pass.

- [ ] **Step 5: Write failing work-key tests, then implement**

In `tests/test_models_state.py`: `make_work_key("dep-review", "github:github.com/o/r", 7, head_sha="abc")` equals `dep-review:github:github.com/o/r:7:abc`; `transition("dep-review", PublishOutcome.done)` is `TicketStatus.done`, `needs_human` → `needs_human`, `superseded` → `superseded`, `published` → `None`. Run, watch fail with `ValueError: unknown work key kind`, then add the `dep-review` branch beside `review` in `make_work_key`.

- [ ] **Step 6: Commit** `feat(config): add dependency_bots and dependency_review configuration`

### Task 16: Provider `get_file_at_ref` and `dep-review` marker recognition

**Spec:** `docs/specs/2026-12-28-dependency-review-design.md` §5.2, §8

**Files:**
- Modify: `src/steward/providers/base.py`, `src/steward/providers/github.py`, `src/steward/providers/gitea.py`, `src/steward/providers/gitlab.py`, `tests/test_provider_contract.py`, `tests/test_provider_github.py`, `tests/test_provider_gitea.py`, `tests/test_provider_gitlab.py`

**Interfaces:**
- `SCMProvider.get_file_at_ref(repo: RepoRef, path: str, ref: str, *, max_bytes: int = 1048576) -> bytes | None`: raw file content at `ref`; `None` on 404; `ProviderUnsupported` when the file exceeds `max_bytes` or the provider cannot serve raw content at a ref. Never raises for a missing file.
- Each adapter's review marker regex accepts `steward:(review|dep-review) head=<sha> verdict=<word>` and the review records gain `"kind": "review" | "dep-review"` and `"verdict": str | None`.

- [ ] **Step 1: Write failing contract tests**

In `tests/test_provider_contract.py`, extend the mock handlers so `GET` of the file content endpoint returns `b"module x\n\ngo 1.22\n"` for `go.mod` at `ref=abc`, `404` for `missing.txt`, and a body larger than `max_bytes` for `big.bin`. Assert for all three providers: `get_file_at_ref(ref, "go.mod", "abc") == b"module x\n\ngo 1.22\n"`; `get_file_at_ref(ref, "missing.txt", "abc") is None`; `get_file_at_ref(ref, "big.bin", "abc", max_bytes=8)` raises `ProviderUnsupported`. Add a review-listing case where the bot body is `<!-- steward:dep-review head=abc verdict=incompatible -->` and assert the record has `kind == "dep-review"` and `verdict == "incompatible"`, and that an existing `steward:review` record still has `kind == "review"`.

- [ ] **Step 2: Run and watch fail**

`PYTHONPATH=src .omagents/venv/bin/python -m pytest tests/test_provider_contract.py -q` → `ProviderUnsupported: get_file_at_ref unsupported` and missing `kind`/`verdict` keys.

- [ ] **Step 3: Implement in base and the three adapters**

GitHub: `GET {repo}/contents/{path}?ref={ref}` with `Accept: application/vnd.github.raw+json`; a JSON response with `encoding: base64` is decoded. Gitea: `GET {repo}/contents/{path}?ref={ref}` and base64-decode `content`. GitLab: `GET /projects/{id}/repository/files/{urlencoded path}/raw?ref={ref}`. All three bound the body by `max_bytes` using the existing `HttpxClient` response handling and map 404 → `None`. Extend `_REVIEW_MARKER` to `r"<!--\s*steward:(review|dep-review)\s+head=([0-9a-fA-F]+)(?:\s+verdict=([a-z]+))?\s*-->"` and populate `kind` and `verdict`.

- [ ] **Step 4: Run provider suites**

`PYTHONPATH=src .omagents/venv/bin/python -m pytest tests/test_provider_contract.py tests/test_provider_base.py tests/test_provider_github.py tests/test_provider_gitea.py tests/test_provider_gitlab.py -q` → all pass.

- [ ] **Step 5: Commit** `feat(providers): add get_file_at_ref and dep-review marker recognition`

### Task 17: Classifier, alignment, and constraint checks

**Spec:** `docs/specs/2026-12-28-dependency-review-design.md` §4, §5

**Files:**
- Create: `src/steward/dep_review.py`, `tests/test_dep_review.py`
- Modify: `pyproject.toml` (add `node-semver>=0.9,<1`)

**Interfaces:**
- `Classification(str, Enum)`: `DEPENDENCY`, `MIXED`, `NOT_DEPENDENCY`, `UNREVIEWABLE`.
- `classify_change_request(changed_paths: Sequence[str], *, manifest_paths_diff: Mapping[str, bool] | None = None, max_manifest_paths: int = 20) -> ClassificationResult(classification, manifest_paths: tuple[str, ...], reason: str)`. `manifest_paths_diff` maps a `package.json` path to `True` when its diff stays inside dependency blocks.
- `parse_go_mod(text: str) -> dict[str, str]` (module → version, indirect entries included).
- `check_alignment(manifests: Mapping[str, str], groups: Sequence[DependencyGroupConfig]) -> list[CheckResult]`.
- `check_constraints(manifests: Mapping[str, str], groups: Sequence[DependencyGroupConfig]) -> list[CheckResult]`.
- `CheckResult(group: str, check: str, status: "pass" | "fail" | "unverifiable", detail: str, versions: dict[str, list[str]])`.

- [ ] **Step 1: Write failing classification tests**

Cases: only `go.mod`+`go.sum` → `DEPENDENCY`; `go.mod`+`src/a.go` → `MIXED`; only `src/a.go` → `NOT_DEPENDENCY`; only `.github/workflows/ci.yml` → `NOT_DEPENDENCY`; `packages/dsh/package.json` with block-confined diff → `DEPENDENCY`, with a `scripts` hunk → `MIXED`; 21 manifest paths with `max_manifest_paths=20` → `UNREVIEWABLE`; `manifest_paths_diff={"m/package.json": False}` → `MIXED`. Run and watch fail with `ModuleNotFoundError`.

- [ ] **Step 2: Implement the classifier**

Basename matching at any depth against the §4.1 tables; `requirements*.txt` via `fnmatch`.

- [ ] **Step 3: Write failing alignment tests for `go.mod`, then implement**

One `k8s.io/api` bumped alone → `fail` with `versions` showing both values; all three aligned → `pass`; `// indirect` ignored; a group package absent from every manifest → `fail`; two manifests (`go.mod`, `sub/go.mod`) both declaring the group at different versions → `fail`; identical → `pass`.

- [ ] **Step 4: Write failing constraint tests for npm, then implement**

`engines.dsh: ">=0.4.0-rc.1 <0.4.1-0"` with `@deepseek-ai/dsh` at `0.4.0-rc.2` → `pass`; at `0.4.1-0` → `fail`; a peer range `^4.6.0` with `zod` at `4.6.6` → `pass`, at `5.0.0` → `fail`; a range `valid_range` rejects → `unverifiable`; a peer dependency with no same-manifest resolution → `unverifiable`.

- [ ] **Step 5: Run the module suite and the full suite**

`PYTHONPATH=src .omagents/venv/bin/python -m pytest tests/test_dep_review.py -q` then the full `pytest -q` → all pass. Add `node-semver>=0.9,<1` to `pyproject.toml` dependencies.

- [ ] **Step 6: Commit** `feat(dep-review): add classifier, alignment, and constraint checks`

### Task 18: Scanner, publisher, lockfile guard, orchestrator, and prompt

**Spec:** `docs/specs/2026-12-28-dependency-review-design.md` §6, §7, §10

**Files:**
- Modify: `src/steward/scan.py`, `src/steward/publish.py`, `src/steward/validation.py`, `src/steward/orchestrator.py`, `src/steward/prompts.py`, `tests/test_scan_reconcile.py`, `tests/test_publish.py`, `tests/test_adversarial.py`, `tests/test_prompts.py`, `tests/test_golden_prompts.py`
- Create: `prompts/dep_review.md`

**Interfaces:**
- `scan_dependency_reviews(config, providers, store, refs, repo, *, now=None) -> ScanResult` registered in `_SCAN_BY_KIND` as `dep-review`.
- `Publisher.finalize_dep_review(ticket, *, verdict: str, body: str, cr: ChangeRequest | None = None) -> PublishResult`.
- `validate_write(operation="dep-review")`: open, not fork, author in resolved bot list, head equal to ticket head; no `steward/` or `allowed_authors` requirement.
- `validate_patch_for_publication(..., ticket_kind="ci-fix")` rejects lockfiles.
- `parse_dep_review_output(text) -> DepVerdict(verdict, summary, findings)` with `verdict ∈ {compatible, incompatible, unverifiable}`; a deterministic `fail` forces `incompatible`; `approve`/unknown → `unverifiable`.
- `dep-review` tickets never set `notification_pending`; `_retry_pending_notifications` skips them.

- [ ] **Step 1: Write failing scanner tests**

Bot-authored `dependency` PR → one `ScanItem(kind="dep-review")`; fork → none; author not in list → none; `observe` mode → none; existing done ticket for the same head → none; bot marker on the CR → none; `not-dependency` → none; `allowed_authors` containing the bot but bot list not → none.

- [ ] **Step 2: Implement the scanner**

Selection per spec §6.1; classification via `classify_change_request` with `get_change_request_files`; `package.json` block detection from the diff text; `unreviewable` still produces a ticket with `classification` in `payload`.

- [ ] **Step 3: Write failing publisher/validator tests**

`finalize_dep_review` with `post_comment: false` returns `done` and the provider sees no write; with `post_comment: true` submits one review whose body ends with the marker; a second call for the same head returns `done` via marker without a second write; a live head different from the ticket head on Gitea/GitLab → `superseded`; GitHub `submit_change_request_review` raising 422 → `needs_human` without a `post_change_request_comment`; author not in list → `needs_human` with reason, no write; no label call in any path; `validate_patch_for_publication` with a `go.sum` hunk and `ticket_kind="ci-fix"` → reason `lockfile changes are forbidden`.

- [ ] **Step 4: Implement publisher, validator, lockfile guard**

Reuse `finalize_review`'s sanitizer/marker logic; keep `finalize_review` unchanged for `review`.

- [ ] **Step 5: Write failing orchestrator and prompt tests, then implement**

`_execute_item` for a `dep-review` ticket renders `dep_review.md` with `classification`, `manifest_paths`, `check_results`, `constraints`, `diff`, `memory`; a worker returning `{"verdict":"compatible",...}` with a failing check result yields `incompatible`; `_retry_pending_notifications` ignores a `dep-review` ticket with `notification_pending=True` (defensive). Golden prompt test: the rendered prompt contains the untrusted-data preamble and the marker `check_results` block.

- [ ] **Step 6: Run the full suite**

`PYTHONPATH=src .omagents/venv/bin/python -m pytest -q` → all pass, skips unchanged (live E2E and Postgres).

- [ ] **Step 7: Commit** `feat(dep-review): scan, publish, and orchestrate dependency review verdicts`

### Task 19: Documentation, example configuration, and website alignment

**Spec:** `docs/specs/2026-12-28-dependency-review-design.md` §12

**Files:**
- Modify: `docs/specs/2026-12-27-steward-design.md`, `docs/plans/2026-12-27-steward-implementation.md` (File Structure, Global Constraints), `config/steward.example.yaml`, `README.md`, `README.zh-cn.md`, `README.ja.md`, `README.ko.md`, `README.tr.md`, `CHANGELOG.md`
- Modify (sibling repo): `../omagents.github.io/content/topics/steward.md`, `zh-cn-steward.md`, `ja-steward.md`, `ko-steward.md`, `tr-steward.md`

- [ ] **Step 1: Revise the main spec to Revision 32**

§1 capability list gains dependency-update compatibility review; §10 adds the `dep-review` work key and transitions; §12 records the revision and links the new spec.

- [ ] **Step 2: Update the plan's File Structure and Global Constraints**

Add `src/steward/dep_review.py`, `prompts/dep_review.md`, the `node-semver` runtime dependency, and the dep-review invariants (advisory only, never labels, `allowed_authors` untouched).

- [ ] **Step 3: Extend `config/steward.example.yaml`** with `dependency_bots` and one `dependency_review` block (commented as opt-in).

- [ ] **Step 4: Update five READMEs and five website pages** with the configuration block, behaviour, and the advisory-only statement; add a `CHANGELOG.md` `[Unreleased]` entry.

- [ ] **Step 5: Verify website checks**

`cd ../omagents.github.io && zola build && python3 build/check_links.py && python3 build/test_docs_examples.py`; any check that cannot run is reported as not verified.

- [ ] **Step 6: Commit** `docs: document dependency-update compatibility review`

### Task 20: Delivery image, Helm chart, docker compose, and release pipeline

**Spec:** `docs/specs/2026-12-27-steward-design.md` §3 (Revision 33), §4, §8, §14 Phase 4

**Files:**
- Create: `containers/Containerfile`, `containers/forwarder.sh`, `charts/steward/Chart.yaml`, `charts/steward/values.yaml`, `charts/steward/templates/{_helpers.tpl,configmap.yaml,secret.yaml,deployment.yaml,pvc.yaml,serviceaccount.yaml}`, `deploy/compose/docker-compose.yaml`, `.github/workflows/release.yml`, `tests/e2e/ci/kind-values.yaml`
- Modify: `.github/workflows/ci.yml` (jobs `image`, `sandbox`, `e2e-chart`), `docs/specs/2026-12-27-steward-design.md`, `docs/plans/2026-12-27-steward-implementation.md`, `docs/runbooks/deployment.md`, `AGENTS.md`, `CHANGELOG.md`, `README.md`, `README.zh-cn.md`, `README.ja.md`, `README.ko.md`, `README.tr.md`, website `content/topics/*-steward.md`
- Remove: `templates/systemd/steward.service`, `containers/worker/`

**Interfaces:**
- Image `ghcr.io/omagents/steward`: one artifact for both roles. Default `ENTRYPOINT` is the worker forwarder (`steward-forwarder`), `USER 10001:10001`, `XDG_DATA_HOME=/var/lib/steward`, subuid/subgid `steward:100000:65536`; the daemon overrides the entrypoint with `steward run --config /etc/steward/steward.yaml`.
- Chart `charts/steward`: `image.repository/tag/pullPolicy`, `config` (verbatim `steward.yaml` rendered into a ConfigMap mounted at `/etc/steward/steward.yaml`), `secrets`/`existingSecret` (env for `env:NAME` refs), `persistence` (PVC at `/var/lib/steward`), `podSecurityContext` (`runAsNonRoot`, uid/gid 10001, `seccompProfile: Unconfined`), `containerSecurityContext` (`allowPrivilegeEscalation: true`, `capabilities.add: [SYS_ADMIN]`); `replicas: 1`, `strategy: Recreate`, `automountServiceAccountToken: false`.
- Compose `deploy/compose/docker-compose.yaml`: same image, `cap_add: [SYS_ADMIN]`, `devices: /dev/fuse`, `security_opt: [seccomp=unconfined, apparmor=unconfined, label=disable]`, `./steward.yaml` read-only at `/etc/steward/steward.yaml`, `.env` for secrets, named volume `steward-data` at `/var/lib/steward`.
- CI/release: `image` builds `containers/Containerfile` and pushes `:canary` only on push to `main` (PRs build without pushing); `e2e-chart` (non-PR events only) installs the chart on a kind cluster with the in-run image and runs `steward doctor`; `release.yml` (tag `v*` or manual dispatch) pushes `:<version>`/`:latest` and `oci://ghcr.io/omagents/charts/steward`.

- [ ] **Step 1: Build the delivery image and smoke both roles** — `podman build -t localhost/omagents/steward:ci -f containers/Containerfile .`, then `pi --version` and `steward --help` with `--network=none`.
- [ ] **Step 2: Lint and render the chart** — `helm lint charts/steward && helm template t charts/steward -f tests/e2e/ci/kind-values.yaml >/dev/null`.
- [ ] **Step 3: Prove option B end to end** — `kind create cluster`, `kind load image-archive`, `helm upgrade --install steward charts/steward -f tests/e2e/ci/kind-values.yaml --wait`, then `kubectl exec deploy/steward -- steward doctor --config /etc/steward/steward.yaml`.
- [ ] **Step 4: Retire the systemd unit and document the model** — remove `templates/systemd/`; update the spec (Revision 33), this plan, `deployment.md`, `AGENTS.md`, `CHANGELOG.md`, the five READMEs, and the five website pages.
- [ ] **Step 5: Commit** `feat(delivery): single image, Helm chart, docker compose, and release pipeline`

### Task 21: Status report phases 0–2

Scope: `docs/specs/2026-12-31-status-report-design.md` (see its Appendix H for implementation notes).

- Phase 0 (commit `a12a912`): `status_reports` config and validation, `RepoConfig.is_status_repo`, scanner/loop/doctor exclusions, Migration 3, `ScanResult.errors_by_repo`, `ticket_is_current`, fingerprint, overview renderer, read-only `steward status`.
- Phases 1–2: store claim/complete/retarget methods, `Publisher.finalize_status_report` / `finalize_status_track`, `validate_write` operations `status-report` and `status-track`, adapter `create_issue` / `update_issue_body` / `close_issue` / `list_open_issues(state=)` / `Issue.is_pull_request`, the status pass in `run_once` (retarget, recovery, scan-state recording, overview, tracking open/close/human-close), doctor and status observability, ticket reset guard.
- Acceptance: `tests/test_status_report.py` (Phase 0) and `tests/test_status_report_writes.py` (Phases 1–2, including recovery, human-close, reference-removal and tracking-only cases) pass on SQLite and PostgreSQL; provider issue-write protocol tests pass for GitHub, Gitea and GitLab.

### Task 22: Status report webhook sink (Phase 3)

Scope: `docs/specs/2026-12-31-status-report-design.md` Revision 8 (§6.8, Appendix I).

- Config: `status_reports.<alias>.webhook` (`url` secret reference, `format`, `events`) with fail-closed validation and URL policy.
- Store: Migration 4 `status_webhook_events`; at-most-once claim/finish/list methods.
- Publisher/validation: `send_status_webhook` (single POST, no redirects, 10 s timeout, 16 KiB response cap, sanitized error) and `validate_write(operation="status-webhook")`; webhook URL added to the active-secret set.
- Orchestrator: dispatch `overview`, `track_open`, `track_close` events from the status pass (never for `closed_by_human`); failures never affect status-pass outcomes.
- CLI: `steward status` and `steward doctor` show webhook format/events and failed deliveries without the URL.
- Acceptance: `tests/test_status_webhook.py` (config, delivery, failure/redirect/transport, secret handling, CLI output) on SQLite and PostgreSQL; the Gitea live-provider E2E delivers to a loopback HTTP sink (overview/track open/track close, idle silence, human-close silence, no secret leakage).

### Task 24: Worker runtime hardening from the kimi-flash pilot rehearsal

Scope: fixes found by a real end-to-end rehearsal on disposable Gitea 1.22.6 with the local kimi-flash model (`docs/runbooks/pilot-openstor.md` §10).

- `containers/Containerfile`: create `/run/steward` for per-task mounts.
- `containers/forwarder.sh`: run the worker command in the foreground so stdin (Pi JSON-RPC) is preserved; CI image smoke checks the directory.
- `src/steward/sandbox.py`: worker workspace/socket ACL grants using the rootless subuid mapping; explicit `--env K=V` for non-secret worker env (token by name only); `-i` for podman; writable fresh per-task `home`; `ProcessRunner` marker-triggered stdin close using `read1`.
- `src/steward/pi_rpc.py`: keep daemon runtime paths for the host podman process; keep stdin open until `agent_settled`.
- `src/steward/orchestrator.py`: regrant workspace ACLs after writing Pi models config; extract assistant text from Pi RPC JSONL (`_worker_output_text`).
- Acceptance: new unit tests (`tests/test_sandbox_worker.py`, `tests/test_worker_output.py`), real podman integration ACL test, full offline + PostgreSQL suites, real Gitea E2E, and the Gitea/kimi-flash rehearsal (draft PR, ready, review, reply).
