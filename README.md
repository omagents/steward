# Steward

[English](README.md) | [简体中文](README.zh-cn.md) | [日本語](README.ja.md) | [한국어](README.ko.md) | [Türkçe](README.tr.md)

Steward is a self-hosted multi-repository maintenance agent. Deploy it on one machine, configure the URL, type, token, and repository allowlist for GitHub, Gitea, and GitLab, and it automatically handles:

- Issue → branch + Draft PR/MR
- Automatic issue reply / triage (`steward:reply` label)
- Platform CI failure → read CI logs → Pi fix → push to the same branch (bounded attempts)
- All platform CI green → mark Ready for review
- PR/MR review (structured findings + verdict; never replaces human approve/merge; trusted authors/branches only, forks excluded)
- Security updates (with Renovate, Dependabot, patchbot, and similar tools)
- Periodic small refactors / anti-slop cleanup (ddslop, etc.)
- Retro learning and self-improvement proposals for prompts/docs (with evaluation gates; memory requires human approval)

**Important principle: Steward never integrates or runs repository CI itself.** It only pushes branches and opens Draft PRs. CI runs entirely through the git platform's native mechanisms (GitHub Actions, GitLab CI, Gitea Actions); Steward only reads check/pipeline results and failure logs through platform APIs.

## Documentation

- Website overview: <https://omagents.github.io/topics/steward/>
- Design spec: `docs/specs/2026-12-27-steward-design.md`
- Implementation plan: `docs/plans/2026-12-27-steward-implementation.md`
- Deployment runbook: `docs/runbooks/deployment.md`
- Repository onboarding checklist: `docs/runbooks/onboarding-repo.md`
- openstor pilot: `docs/runbooks/pilot-openstor.md`
- drycc prerequisites and local deployment: `docs/runbooks/drycc-local.md`
- Retro / self-improvement: `docs/runbooks/retro-and-evolution.md`

## Deployment

Steward is distributed as **one container image**, `ghcr.io/omagents/steward`, that serves both roles: the trusted daemon (Python 3.12 + steward + rootless Podman + Git, uid 10001) and the untrusted worker (Node + Pi + Git + `socat` + the egress forwarder, which is the image's default entrypoint). The daemon runs inside its own container and launches workers with **nested rootless Podman inside the daemon container** (design spec option B). It is deployed only through the Helm chart or docker compose; there is no systemd unit, and `pip install` is a developer workflow, not a deployment.

**Image tags:** every push to `main` publishes `ghcr.io/omagents/steward:canary`; a release (git tag `v*`) publishes `ghcr.io/omagents/steward:<version>` and `:latest` plus the chart `ghcr.io/omagents/charts/steward:<version>`. The chart is built only on release. Production pins `agent.image` (the worker image — the same artifact) by digest: `ghcr.io/omagents/steward@sha256:...`.

### Helm chart

```bash
helm upgrade --install steward oci://ghcr.io/omagents/charts/steward --version <v> -f values.yaml
kubectl logs -f deploy/steward
```

Minimal `values.yaml` (defaults in `charts/steward/values.yaml`):

```yaml
image:
  repository: ghcr.io/omagents/steward
  tag: <v>                       # release version; :canary tracks main
config: |                        # rendered verbatim into a ConfigMap at /etc/steward/steward.yaml
  version: 1
  server:
    state_dir: /var/lib/steward/state
  storage:
    backend: sqlite
    sqlite_path: /var/lib/steward/state/state.db
  providers: []
  agent:
    sandbox: podman
    image: ghcr.io/omagents/steward@sha256:<digest>   # same image as the daemon; pinned by digest
  repos: []
secrets:                         # referenced from config as env:NAME (or use existingSecret)
  STEWARD_MODEL_API_KEY: ...
persistence:
  enabled: true
  size: 10Gi
```

### docker compose

```bash
docker compose -f deploy/compose/docker-compose.yaml up -d
```

The compose file mounts `./steward.yaml` read-only at `/etc/steward/steward.yaml`, reads secrets from `.env` (for `env:NAME` references), and keeps state in the `steward-data` volume at `/var/lib/steward`. Pin the image digest in production.

### Security context (option B)

Nested rootless Podman needs the daemon container to run with `runAsNonRoot` (uid/gid 10001), `allowPrivilegeEscalation: true` (the setuid `newuidmap` must elevate to map the nested user namespace), `seccompProfile: Unconfined`, and `capabilities.add: [SYS_ADMIN]`; docker compose additionally mounts `/dev/fuse` for fuse-overlayfs storage. The chart and compose file request exactly this context. Worker containers inherit none of it: they run `--network=none` with no SCM token, no daemon secrets, and a separate user namespace. The daemon needs registry egress to pull the worker image into its nested storage on first use (or a pre-seeded `/var/lib/steward` volume).

## Minimal configuration example

```yaml
version: 1
server:
  state_dir: ~/.local/state/steward
  poll_interval_seconds: 60

storage:
  backend: sqlite              # sqlite (default) or postgres
  sqlite_path: ~/.local/state/steward/state.db
  postgres_dsn: env:STEWARD_DATABASE_URL   # used when backend=postgres

providers:
  - name: github
    type: github
    url: https://github.com
    auth_type: token               # public repos may use a fine-grained PAT; private repos need github_app (recommended) or a dedicated bot classic PAT
    token: env:STEWARD_GITHUB_TOKEN
  - name: gitea
    type: gitea
    url: https://gitea.example.com
    token: env:STEWARD_GITEA_TOKEN
    wip_prefixes: ["WIP: ", "[WIP] "]  # match the server-side WORK_IN_PROGRESS_PREFIXES
  - name: gitlab
    type: gitlab
    url: https://gitlab.example.com
    token: env:STEWARD_GITLAB_TOKEN

agent:
  runtime: pi-rpc
  sandbox: podman        # all draft-pr writes must be sandboxed; process is for observe/tests only
  image: ghcr.io/omagents/steward@sha256:<digest>  # the delivery image itself (daemon + worker roles); pin the digest
  provider: openai
  api_protocol: openai-responses  # or openai-completions / anthropic-messages
  model: gpt-5.4
  model_proxy_url: http://127.0.0.1:18765  # in-container forwarder root; /v1 is appended once by the provider path
  # The only socket setting is egress_proxy.socket_path below (no separate proxy_socket)
  proxy_token_ttl_seconds: 3600  # workers receive only a short-lived proxy token, never the real model key
  timeout_seconds: 3600

egress_proxy:
  socket_path: ~/.local/state/steward/run/egress.sock  # created by the daemon; parent 0750, socket 0660, granted to the mapped container UID/GID (podman unshare or setfacl)
  model_upstream_url: https://api.openai.com  # origin only, do not repeat /v1
  model_upstream_token: env:STEWARD_MODEL_API_KEY
  model_auth_header: Authorization
  max_requests_per_task: 100
  max_total_tokens_per_task: 500000
  model_allowed_methods_paths:
    - [POST, /v1/chat/completions]
    - [POST, /v1/responses]
    - [POST, /v1/messages]
  osv_upstream_url: https://api.osv.dev
  osv_proxy_prefix: /osv
  osv_allowed_methods_paths:
    - [POST, /v1/query]
    - [POST, /v1/querybatch]
    - [GET, /v1/vulns/*]
  allowed_routes: [model, osv]  # inference and OSV only; non-inference endpoints are rejected

repos:
  - url: https://github.com/openstor/openstor
    provider: github
    language: go
    mode: draft-pr        # start with observe, then move to draft-pr
    required_checks: [test]       # draft-pr requires non-empty required_checks by default
    approval_gated_checks: []     # manual-approval deployment/secret job names (must not overlap required_checks)
    review: true          # default false; only steward/ branches and allowlisted non-fork PRs
    allowed_authors: [duanhongyi]
    janitor: false
```

### Dependency-update compatibility review

Steward can review dependency-upgrade change requests opened by bot accounts such as Dependabot or Renovate. The feature is opt-in and disabled by default. When it is enabled for a repository, Steward selects open, unmerged, non-fork change requests whose author is in the configured bot list and, for change requests that touch only dependency manifests and lockfiles, produces an evidence-based `compatible` / `incompatible` / `unverifiable` verdict. The evidence is deterministic: alignment groups and engine/peer-dependency constraints checked by the daemon, plus the manifest and lockfile diff. Release notes are not evidence.

Configuration keys:

- `dependency_bots` — top-level bot author lists, declared once and referenced by name. Each alias is keyed by provider **type** (`github`, `gitea`, `gitlab`) because bot login names differ per platform. An alias with no list for a referencing repository's provider type fails at load time, and an alias that no repository references is rejected as dead configuration.
- `dependency_review.enabled` — `false` by default. Enabling it requires `review: true` on the same repository.
- `dependency_review.authors` — an alias from `dependency_bots`, or an inline non-empty list of bot logins for a single-repository deployment.
- `dependency_review.post_comment` — `false` by default: the verdict is stored on the local ticket only. When `true`, it is posted as one review comment.
- `dependency_review.groups` — alignment and constraint rules. Each group has `name` (unique within the repository), `packages` (exact package identifiers, no globs), `require_aligned: true` (every package must resolve to one version across the changed manifests), and an optional `engines` mapping from engine key to a package in the same group.
- `dependency_review.max_manifest_paths` (default `20`) and `dependency_review.max_manifest_bytes` (default `1048576`) — refuse classification above this many changed manifest paths, and refuse to read a manifest above this byte cap.

Safety: the verdict is advisory and never approves or merges a change request. Steward never authors lockfiles; they arrive inside the change request. The bot list is separate from `allowed_authors`, which authorizes ordinary review of arbitrary diffs — do not add bot accounts to `allowed_authors`. Dependency review never adds or removes labels, and forks and non-bot authors are never reviewed by this path.

## Project status and implementation

The repository currently holds the approved design spec, implementation plan, and runbooks; runtime code has not been implemented yet. Implementation starts from **Task 1** in `docs/plans/2026-12-27-steward-implementation.md`. Deployment steps are in `docs/runbooks/deployment.md`.

## License

MIT — see [LICENSE](LICENSE).

## Status

The MVP runtime, CLI, provider adapters, SQLite/PostgreSQL store, Publisher, sandboxed Pi RPC worker, prompt/memory layer, retro flow, and safety tests are implemented in this repository. Production `draft-pr` writes still require the adversarial acceptance suite and the pilot go/no-go checklist.
