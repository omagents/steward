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
- Website tutorial (install, configure, verify, operate, troubleshoot): <https://omagents.github.io/topics/steward/#install>
- Design spec: `docs/specs/2026-12-27-steward-design.md`
- Implementation plan: `docs/plans/2026-12-27-steward-implementation.md`
- Deployment runbook: `docs/runbooks/deployment.md`
- Repository onboarding checklist: `docs/runbooks/onboarding-repo.md`
- openstor pilot: `docs/runbooks/pilot-openstor.md`
- drycc prerequisites and local deployment: `docs/runbooks/drycc-local.md`
- Retro / self-improvement: `docs/runbooks/retro-and-evolution.md`
- Release acceptance and publication: `docs/runbooks/release.md`

## Deployment

Steward is distributed as **one container image**, `ghcr.io/omagents/steward`, that serves both roles: the trusted daemon (Python 3.12 + steward + rootless Podman + Git, uid 10001) and the untrusted worker (Node + Pi + Git + `socat` + the egress forwarder, which is the image's default entrypoint). The daemon runs inside its own container and launches workers with **nested rootless Podman inside the daemon container** (design spec option B). It is deployed only through the Helm chart or docker compose; there is no systemd unit, and `pip install` is a developer workflow, not a deployment.

### 1. Prerequisites

- A Kubernetes cluster (Helm) or a Docker host (compose) whose pods/containers may run **privileged** with user namespaces. Nested rootless Podman mounts a fresh procfs/sysfs for every worker, and the kernel only allows that when the daemon container's own `/proc` and `/sys` are fully visible; the masked and read-only paths that container runtimes mount under `/proc` by default defeat it (`operation not permitted`). The chart and compose file therefore run the daemon container as `privileged: true`, while the daemon **process** still runs as the unprivileged uid/gid 10001.
- Registry egress from the daemon to `ghcr.io`, so it can pull the worker image into its nested container storage on first use, unless the `/var/lib/steward` volume is pre-seeded.
- A persistent volume for `/var/lib/steward` (state database, tickets, memory, worker storage): the chart creates a 10Gi PVC by default; compose uses the `steward-data` named volume.

### 2. Image

`ghcr.io/omagents/steward`: `:canary` tracks `main` and is published on every push (latest release `v0.3.0` published); a release (git tag `v*`) publishes `:<version>` and `:latest` together with the chart `ghcr.io/omagents/charts/steward:<version>`, and the chart is built only on release. In production, pin `agent.image` — the worker image, the same artifact as the daemon — by digest: `ghcr.io/omagents/steward@sha256:...`.

### 3. One-line installer (docker compose)

[`deploy/install.sh`](https://github.com/omagents/steward/blob/main/deploy/install.sh) starts Steward in `observe` mode by default, which only reads from the provider and never writes to a repository. It renders `steward.yaml` and `docker-compose.yaml`, writes `.env` with mode `0600` without echoing secrets, validates the configuration, pulls the image, runs `steward db migrate`, starts the daemon with `up -d`, runs `steward doctor`, and is safe to re-run.

```bash
STEWARD_REPO_URL=... STEWARD_REPO_TOKEN=... STEWARD_MODEL_API_KEY=... curl -fsSL https://raw.githubusercontent.com/omagents/steward/main/deploy/install.sh | bash
```

Required: `STEWARD_REPO_URL` (one or more repository URLs, space-separated), `STEWARD_REPO_TOKEN`, and `STEWARD_MODEL_API_KEY`; nothing is prompted. Defaults: `STEWARD_MODE=observe`, `STEWARD_PROVIDER=github`, `STEWARD_IMAGE=ghcr.io/omagents/steward:canary`, `STEWARD_INSTALL_DIR=./steward`. To allow writes, re-run with `STEWARD_MODE=draft-pr STEWARD_REQUIRED_CHECKS=<check names>` (the platform CI check names that must pass) in addition to the required variables, after the pilot go/no-go checklist (`docs/runbooks/pilot-openstor.md`). The Helm and docker compose steps below remain the manual alternatives.

### 4. Install with Helm

```bash
helm upgrade --install steward oci://ghcr.io/omagents/charts/steward --version <v> -f values.yaml
kubectl exec deploy/steward -c steward -- steward doctor --config /etc/steward/steward.yaml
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

`config` is rendered verbatim into a ConfigMap mounted at `/etc/steward/steward.yaml`; `secrets` (or an `existingSecret`) becomes the container environment that `env:NAME` references in `config` resolve against. The chart runs `steward db migrate` in an initContainer on every start, deploys exactly one replica (`Recreate`), and mounts the PVC at `/var/lib/steward`.

### 5. Install with docker compose

```bash
cp deploy/compose/docker-compose.yaml .     # pin the image digest for production
# Create ./steward.yaml (see "Minimal configuration example" below) and .env with the env:NAME secrets
docker compose up -d
docker compose exec steward steward db migrate --config /etc/steward/steward.yaml
docker compose exec steward steward doctor --config /etc/steward/steward.yaml
```

The compose file mounts `./steward.yaml` read-only at `/etc/steward/steward.yaml`, reads secrets from `.env` (for `env:NAME` references), runs the container as `privileged: true`, and keeps state in the `steward-data` volume at `/var/lib/steward`. Compose has no initContainer, so run `steward db migrate` yourself once before `doctor` (retry if the running daemon momentarily holds the writer lock).

### 6. Upgrade and rollback

- **Helm:** bump the chart `--version` (and `image.tag`) and re-run `helm upgrade --install`; roll back with `helm history steward` and `helm rollback steward <revision>`. The `db-migrate` initContainer runs on every start.
- **docker compose:** change `image:` to the new digest-pinned release and run `docker compose up -d`; roll back by restoring the previous image digest and running `docker compose up -d` again. Run `steward db migrate` after an upgrade.
- The worker image (`agent.image`) is upgraded and rolled back by pointing it at the new or previous digest.

The website tutorial covers full configuration, operation, and troubleshooting: <https://omagents.github.io/topics/steward/#install>.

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

### Status report sink

Steward can keep an operator-facing status issue up to date in a dedicated status repository. Reporting is outbound only: Steward rewrites one overview issue and opens one tracking issue per item that needs a human, and never reads comments or commands back.

```yaml
status_reports:
  drycc-status:
    provider: github                # provider name, as in repos[]
    repo: https://github.com/drycc/steward-status
    issue_title: Steward status     # default
    min_interval_seconds: 300       # minimum seconds between overview rewrites
    # webhook:                      # optional chat sink; absent = disabled
    #   url: env:STEWARD_STATUS_WEBHOOK_URL   # secret reference; https for non-loopback hosts, no redirects
    #   format: slack               # slack (default) | json
    #   events: [overview, track_open, track_close]   # default: all three

repos:
  - url: https://github.com/drycc/steward-status
    provider: github
    mode: draft-pr                  # status repository; not scanned, runs no workers
  - url: https://github.com/drycc/builder
    provider: github
    mode: observe
    status_report: drycc-status     # report this repository under this alias
```

- `status_reports` aliases are keyed by provider **name** (unlike `dependency_bots`, which is keyed by provider type). Every alias must be referenced by at least one repository; an alias no repository references is rejected at load time.
- The status repository must be an allowlisted `draft-pr` repository. It is exempt from the worker-safety requirements (`required_checks`, `agent.sandbox: podman`) and must not carry maintenance settings (`review`, `janitor`, `security.ecosystem`, `dependency_review`).
- Audience policy: the status repository's readership must be at least as restricted as every repository reported into it. Reports contain repository names, ticket kinds and statuses, links, and sanitized titles and reasons — never secrets.
- Behaviour: overview rewrites happen only when reportable state changed and at most once per `min_interval_seconds`. A tracking issue is titled `[needs human] ...`, closes when the item no longer needs a human, and is not reopened after a human closes it. `steward status [--alias <name>] [--json]` renders the report read-only; `steward doctor` lists each alias with its overview issue state.
- Optional chat webhook: `status_reports.<alias>.webhook` posts one message per state change (`overview`, `track_open`, `track_close`) to a Slack-compatible (`format: slack`, default) or generic JSON endpoint. Events are delivered at most once and never for an issue a human closed; payloads carry only repository keys, counts, links and close reasons — never issue titles or ticket reasons. The URL is a secret (`env:`/`file:` recommended; HTTPS for non-loopback hosts, no redirects, 10 s timeout) and only the daemon calls it. The same audience policy applies to the chat channel.

## Status

The MVP runtime is implemented in this repository and verified by CI on every push: unit/contract tests on Python 3.12 and 3.13 with PostgreSQL, a real rootless-podman sandbox test with the delivery image, live-provider E2E against disposable Gitea 1.22.6 and GitLab CE 17.5.2, and a kind-based Helm chart E2E. Deployment is supported **only** through the Helm chart or docker compose (no systemd unit; `pip install` is a developer workflow). Production `draft-pr` writes still require the adversarial acceptance suite and the pilot go/no-go checklist (`docs/runbooks/pilot-openstor.md`). Release `v0.3.0` is the latest published release (`v0.1.0` was the first); `:latest` follows releases and `:canary` tracks `main`.

## License

MIT — see [LICENSE](LICENSE).
