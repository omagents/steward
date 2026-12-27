# Steward

[English](README.md) | [简体中文](README.zh-cn.md) | [日本語](README.ja.md) | [한국어](README.ko.md) | [Türkçe](README.tr.md)

Steward 是自托管的多仓库维护 Agent：在一台机器上部署，配置 GitHub / Gitea / GitLab 的地址、类型、token 和仓库清单，它就会自动处理：

- Issue → 分支 + Draft PR/MR
- 自动回复 / triage Issue（`steward:reply` 标签）
- 平台 CI 失败 → 读取 CI 日志 → Pi 修复 → 推送同一分支（有次数上限）
- 平台 CI 全绿 → 标记 Ready for review
- PR/MR 评审（结构化 findings + verdict，不代替人工 approve/merge；仅可信作者/分支，排除 fork）
- 安全更新（配合 Renovate/Dependabot/patchbot 等）
- 周期性小重构 / anti-slop 清理（ddslop 等）
- Retro 学习与 prompts/docs 自改进（带评测闸门；记忆需人工批准）

**重要原则：Steward 不自己集成或运行仓库 CI。** 它只提交分支/创建 Draft PR；CI 完全走 Git 平台自带机制（GitHub Actions / GitLab CI / Gitea Actions），Steward 只通过平台 API 读取 check/pipeline 结果和失败日志。

## 文档

- 网站概览：<https://omagents.github.io/topics/zh-cn-steward/>
- 设计规格：`docs/specs/2026-12-27-steward-design.md`
- 实施计划：`docs/plans/2026-12-27-steward-implementation.md`
- 部署手册：`docs/runbooks/deployment.md`
- 仓库接入清单：`docs/runbooks/onboarding-repo.md`
- openstor 试点：`docs/runbooks/pilot-openstor.md`
- drycc 前置条件与本地部署：`docs/runbooks/drycc-local.md`
- Retro / 自改进：`docs/runbooks/retro-and-evolution.md`

## 最简配置示例

```yaml
version: 1
server:
  state_dir: ~/.local/state/steward
  poll_interval_seconds: 60

storage:
  backend: sqlite              # sqlite（默认）或 postgres
  sqlite_path: ~/.local/state/steward/state.db
  postgres_dsn: env:STEWARD_DATABASE_URL   # backend=postgres 时使用

providers:
  - name: github
    type: github
    url: https://github.com
    auth_type: token               # 公开仓库可用 fine-grained PAT；私有仓库需 github_app（推荐）或专用 bot classic PAT
    token: env:STEWARD_GITHUB_TOKEN
  - name: gitea
    type: gitea
    url: https://gitea.example.com
    token: env:STEWARD_GITEA_TOKEN
    wip_prefixes: ["WIP: ", "[WIP] "]  # 匹配服务端 WORK_IN_PROGRESS_PREFIXES
  - name: gitlab
    type: gitlab
    url: https://gitlab.example.com
    token: env:STEWARD_GITLAB_TOKEN

agent:
  runtime: pi-rpc
  sandbox: podman        # 所有 draft-pr 写操作必须沙箱；process 仅 observe/测试
  image: <pinned-image-digest>
  provider: openai
  api_protocol: openai-responses  # 或 openai-completions / anthropic-messages
  model: gpt-5.4
  model_proxy_url: http://127.0.0.1:18765  # 容器内 forwarder 根路径；/v1 由 provider 路径拼接一次
  # 唯一 socket 配置见下方 egress_proxy.socket_path（不再单独设置 proxy_socket）
  proxy_token_ttl_seconds: 3600  # worker 只拿短期代理 token，不拿真实模型 key
  timeout_seconds: 3600

egress_proxy:
  socket_path: ~/.local/state/steward/run/egress.sock  # daemon 创建；父目录 0750，socket 0660，按映射后的容器 UID/GID 授权（podman unshare 或 setfacl）
  model_upstream_url: https://api.openai.com  # 仅 origin，不重复 /v1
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
  allowed_routes: [model, osv]  # 仅推理和 OSV；非推理端点拒绝

repos:
  - url: https://github.com/openstor/openstor
    provider: github
    language: go
    mode: draft-pr        # 先 observe 观察，再 draft-pr
    required_checks: [test]       # draft-pr 默认要求非空 required_checks
    approval_gated_checks: []     # 人工审批部署/secret job 列表（不与 required_checks 重叠）
    review: true          # 默认 false；仅 steward 分支和 allowed_authors 的非 fork PR
    allowed_authors: [duanhongyi]
    janitor: false
```

## 项目状态与实施

仓库目前包含已批准的设计规格、实施计划和运维手册；运行时代码尚未实现。实施从 `docs/plans/2026-12-27-steward-implementation.md` 的 **Task 1** 开始。部署步骤见 `docs/runbooks/deployment.md`。

## 许可证

MIT —— 详见 [LICENSE](LICENSE)。

## 当前状态

本仓库已实现 MVP 运行时、CLI、provider 适配器、SQLite/PostgreSQL 存储、Publisher、沙箱化 Pi RPC worker、提示词与记忆层、retro 流程及安全测试。生产环境的 `draft-pr` 写入仍需通过对抗验收测试套件与试点 go/no-go 清单。
