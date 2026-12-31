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
- 网站教程（安装、配置、验证、操作、故障排查）：<https://omagents.github.io/topics/zh-cn-steward/>
- 设计规格：`docs/specs/2026-12-27-steward-design.md`
- 实施计划：`docs/plans/2026-12-27-steward-implementation.md`
- 部署手册：`docs/runbooks/deployment.md`
- 仓库接入清单：`docs/runbooks/onboarding-repo.md`
- openstor 试点：`docs/runbooks/pilot-openstor.md`
- drycc 前置条件与本地部署：`docs/runbooks/drycc-local.md`
- Retro / 自改进：`docs/runbooks/retro-and-evolution.md`
- 发布验收与发布流程：`docs/runbooks/release.md`

## 部署

Steward 以**单一容器镜像** `ghcr.io/omagents/steward` 交付，同时承担两种角色：可信的 daemon（Python 3.12 + steward + rootless Podman + Git，uid 10001）和不可信的 worker（Node + Pi + Git + `socat` + 出口 forwarder，即镜像的默认 entrypoint）。daemon 运行在自己的容器内，并通过**在 daemon 容器内嵌套 rootless Podman** 启动 worker（设计规格选项 B）。部署方式只有 Helm chart 或 docker compose；没有 systemd unit，`pip install` 只是开发者工作流，不是部署方式。

### 1. 前置条件

- 一个 Kubernetes 集群（Helm）或 Docker 宿主机（compose），其 pod/容器可以**以特权模式（privileged）**运行并使用用户命名空间。嵌套 rootless Podman 会为每个 worker 挂载全新的 procfs/sysfs，而内核只允许在 daemon 容器自身的 `/proc` 和 `/sys` 完全可见时这样做；容器运行时默认在 `/proc` 下挂载的屏蔽/只读路径会导致挂载失败（`operation not permitted`）。因此 chart 与 compose 文件把 daemon 容器以 `privileged: true` 运行，而 daemon **进程**仍以非特权的 uid/gid 10001 运行。
- daemon 需要能访问 `ghcr.io` 镜像仓库，以便在首次使用时把 worker 镜像拉入自己的嵌套容器存储，除非 `/var/lib/steward` 卷已预先填充。
- 用于 `/var/lib/steward` 的持久卷（状态数据库、工单、记忆、worker 存储）：chart 默认创建 10Gi PVC；compose 使用命名卷 `steward-data`。

### 2. 镜像

`ghcr.io/omagents/steward`：`:canary` 跟踪 `main`，每次推送都会发布（最新版本 `v0.3.0` 已发布）；发布（git tag `v*`）会发布 `:<version>` 和 `:latest`，以及 chart `ghcr.io/omagents/charts/steward:<version>`，chart 仅在发布时构建。生产环境请把 `agent.image`（worker 镜像，与 daemon 是同一制品）按 digest 固定：`ghcr.io/omagents/steward@sha256:...`。

### 3. 一行安装器（docker compose）

[`deploy/install.sh`](https://github.com/omagents/steward/blob/main/deploy/install.sh) 默认以 `observe` 模式启动 Steward，该模式只从 provider 读取，绝不写入仓库。它会渲染 `steward.yaml` 和 `docker-compose.yaml`，以 `0600` 权限写入 `.env` 且不回显 secret，校验配置，拉取镜像，运行 `steward db migrate`，用 `up -d` 启动 daemon，运行 `steward doctor`，并且可以安全地重复执行。

```bash
STEWARD_REPO_URL=... STEWARD_REPO_TOKEN=... STEWARD_MODEL_API_KEY=... curl -fsSL https://raw.githubusercontent.com/omagents/steward/main/deploy/install.sh | bash
```

必填：`STEWARD_REPO_URL`（一个或多个仓库 URL，以空格分隔）、`STEWARD_REPO_TOKEN`、`STEWARD_MODEL_API_KEY`；不会有任何交互提示。默认值：`STEWARD_MODE=observe`、`STEWARD_PROVIDER=github`、`STEWARD_IMAGE=ghcr.io/omagents/steward:canary`、`STEWARD_INSTALL_DIR=./steward`。要允许写入，请在必填变量之外再加上 `STEWARD_MODE=draft-pr STEWARD_REQUIRED_CHECKS=<check names>`（必须通过的平台上 CI 检查名）重新运行，并通过 pilot go/no-go 清单（`docs/runbooks/pilot-openstor.md`）。下方的 Helm 与 docker compose 步骤是手动替代方案。

### 4. 使用 Helm 安装

```bash
helm upgrade --install steward oci://ghcr.io/omagents/charts/steward --version <v> -f values.yaml
kubectl exec deploy/steward -c steward -- steward doctor --config /etc/steward/steward.yaml
```

最简 `values.yaml`（默认值见 `charts/steward/values.yaml`）：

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

`config` 会原样渲染为 ConfigMap 并挂载到 `/etc/steward/steward.yaml`；`secrets`（或 `existingSecret`）会注入为容器环境变量，供 `config` 中的 `env:NAME` 引用解析。chart 每次启动都会在 initContainer 中运行 `steward db migrate`，只部署一个副本（`Recreate`），并把 PVC 挂载到 `/var/lib/steward`。

### 5. 使用 docker compose 安装

```bash
cp deploy/compose/docker-compose.yaml .     # 生产环境请固定镜像 digest
# 创建 ./steward.yaml（见下方“最简配置示例”）和包含 env:NAME 所引用 secret 的 .env
docker compose up -d
docker compose exec steward steward db migrate --config /etc/steward/steward.yaml
docker compose exec steward steward doctor --config /etc/steward/steward.yaml
```

compose 文件把 `./steward.yaml` 只读挂载到 `/etc/steward/steward.yaml`，从 `.env` 读取 secret（供 `env:NAME` 引用），以 `privileged: true` 运行容器，并把状态保存在 `steward-data` 卷的 `/var/lib/steward`。compose 没有 initContainer，因此请在 `doctor` 之前自行运行一次 `steward db migrate`（如果运行中的 daemon 恰好持有写锁，请重试）。

### 6. 升级与回滚

- **Helm：** 提升 chart 的 `--version`（以及 `image.tag`）后重新执行 `helm upgrade --install`；回滚使用 `helm history steward` 和 `helm rollback steward <revision>`。`db-migrate` initContainer 每次启动都会运行。
- **docker compose：** 把 `image:` 改为新的按 digest 固定的 release 版本并执行 `docker compose up -d`；回滚时恢复上一个镜像 digest 并再次执行 `docker compose up -d`。升级后请运行 `steward db migrate`。
- worker 镜像（`agent.image`）的升级与回滚通过把它指向新的或先前的 digest 完成。

完整配置、操作与故障排查见网站教程：<https://omagents.github.io/topics/zh-cn-steward/>。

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
  image: ghcr.io/omagents/steward@sha256:<digest>  # the delivery image itself (daemon + worker roles); pin the digest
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

### 依赖更新兼容性评审

Steward 可以评审由 Dependabot、Renovate 等 bot 账号发起的依赖升级变更请求。该功能为可选项，默认关闭。为仓库启用后，Steward 会筛选作者在已配置 bot 列表中、处于打开且未合并状态的非 fork 变更请求；对于只改动依赖清单（manifest）和 lockfile 的变更请求，给出基于证据的 `compatible` / `incompatible` / `unverifiable` 结论。证据是确定性的：daemon 执行的对齐分组以及 engines / peer 依赖约束检查，再加上 manifest 和 lockfile 的 diff。release notes 不作为证据。

配置项：

- `dependency_bots` —— 顶层 bot 作者列表，只声明一次，由各仓库按名称引用。每个别名按 provider **类型**（`github`、`gitea`、`gitlab`）分组，因为各平台的 bot 登录名不同。别名缺少引用仓库对应 provider 类型的列表时，加载配置失败；没有任何仓库引用的别名会被视为无效配置而拒绝。
- `dependency_review.enabled` —— 默认 `false`。启用时要求同一仓库设置 `review: true`。
- `dependency_review.authors` —— `dependency_bots` 中的别名，或用于单仓库部署的内联非空 bot 登录名列表。
- `dependency_review.post_comment` —— 默认 `false`：结论只保存在本地 ticket 上。设为 `true` 时，结论以一条 review comment 发布。
- `dependency_review.groups` —— 对齐与约束规则。每个分组包含 `name`（仓库内唯一）、`packages`（精确的包标识，不支持通配符）、`require_aligned: true`（所有包在改动的 manifest 中必须解析为同一个版本），以及可选的 `engines` 映射（engine 键 → 同一分组内的包）。
- `dependency_review.max_manifest_paths`（默认 `20`）与 `dependency_review.max_manifest_bytes`（默认 `1048576`）—— 改动的 manifest 路径数超过该上限时拒绝分类；manifest 超过该字节上限时拒绝读取。

安全说明：该结论仅为建议，永远不会 approve 或合并变更请求。Steward 从不编写 lockfile；lockfile 随变更请求一起提供。bot 列表独立于 `allowed_authors`——后者授权对任意 diff 的常规评审——请勿将 bot 账号加入 `allowed_authors`。依赖评审从不添加或移除 label；fork 以及非 bot 作者的变更请求永远不会走这条评审路径。

### 状态报告接收端

Steward 可以在专门的仓库中维护一个面向运维的状态 issue。报告是单向输出的：Steward 重写一个概览 issue，并为每个需要人工处理的条目创建一个追踪 issue，从不读取评论或命令。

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

- `status_reports` 的别名按 provider **名称**指定（不同于按 provider 类型分组的 `dependency_bots`）。每个别名必须被至少一个仓库引用；没有任何仓库引用的别名在加载配置时被拒绝。
- 状态仓库必须是白名单中的 `draft-pr` 仓库。它不受 worker 安全要求（`required_checks`、`agent.sandbox: podman`）约束，且不得带有维护类设置（`review`、`janitor`、`security.ecosystem`、`dependency_review`）。
- 受众策略：状态仓库的可见范围必须不比任何向其报告的仓库更宽。报告包含仓库名、ticket 类型与状态、链接，以及经过净化的标题和原因——绝不含密钥。
- 行为：仅当可报告状态发生变化时才重写概览，且每 `min_interval_seconds` 至多一次。追踪 issue 的标题为 `[needs human] ...`，当条目不再需要人工处理时关闭；被人工关闭后不会重新打开。`steward status [--alias <name>] [--json]` 以只读方式渲染报告；`steward doctor` 列出每个别名及其概览 issue 状态。
- 可选聊天 webhook：`status_reports.<alias>.webhook` 在每次状态变化（`overview`、`track_open`、`track_close`）时向 Slack 兼容（默认 `format: slack`）或通用 JSON 端点发送一条消息。事件至多发送一次，且人工关闭的 issue 不发送；载荷只包含仓库 key、数量、链接和关闭原因——绝不包含 issue 标题或 ticket 原因。URL 视为密钥（推荐 `env:`/`file:`；非 loopback 必须 HTTPS、不跟随重定向、10 秒超时），只有 daemon 会调用它。聊天频道同样适用受众策略。

## 状态

MVP 运行时已在本仓库实现，并由 CI 在每次推送时验证：Python 3.12 与 3.13 上带 PostgreSQL 的单元/契约测试、使用交付镜像的真实 rootless-podman 沙箱测试、针对一次性 Gitea 1.22.6 和 GitLab CE 17.5.2 的真实 provider E2E，以及基于 kind 的 Helm chart E2E。部署**仅**支持 Helm chart 或 docker compose（没有 systemd unit；`pip install` 只是开发者工作流）。生产环境的 `draft-pr` 写入仍需通过对抗验收测试套件与试点 go/no-go 清单（`docs/runbooks/pilot-openstor.md`）。`v0.3.0` 是最新已发布版本（`v0.1.0` 为首个版本）；`:latest` 跟随发布，`:canary` 跟踪 `main`。

## 许可证

MIT —— 详见 [LICENSE](LICENSE)。
