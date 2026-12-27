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
  image: <pinned-image-digest>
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

## Project status and implementation

The repository currently holds the approved design spec, implementation plan, and runbooks; runtime code has not been implemented yet. Implementation starts from **Task 1** in `docs/plans/2026-12-27-steward-implementation.md`. Deployment steps are in `docs/runbooks/deployment.md`.

## License

MIT — see [LICENSE](LICENSE).

## Status

The MVP runtime, CLI, provider adapters, SQLite/PostgreSQL store, Publisher, sandboxed Pi RPC worker, prompt/memory layer, retro flow, and safety tests are implemented in this repository. Production `draft-pr` writes still require the adversarial acceptance suite and the pilot go/no-go checklist.
