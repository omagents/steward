# Steward 部署手册

目标：在一台机器上部署 `steward`，配置 provider（URL/type/token）和仓库清单，让它作为守护进程自动工作。

## 1. 机器要求

- **容器运行时**：Kubernetes（通过 Helm chart `charts/steward` 部署）或 docker compose（`deploy/compose/docker-compose.yaml`）。两者都必须允许 daemon 容器使用**选项 B 安全上下文**：`runAsNonRoot`（uid/gid 10001）、`allowPrivilegeEscalation: true`、`seccompProfile: Unconfined`、`capabilities.add: [SYS_ADMIN]`；docker compose 还需挂载 `/dev/fuse`（fuse-overlayfs 存储）。原因：daemon 在自己的容器内以 uid 10001 用**嵌套 rootless Podman** 启动 worker，setuid `newuidmap`/`newgidmap` 必须提权才能映射嵌套的用户命名空间。强制 `no-new-privileges` 或默认 seccomp 的受限环境无法启动 worker，Steward 也就无法执行 `draft-pr`。
- **内核**：支持非特权用户命名空间（unprivileged user namespaces）的 Linux 内核；镜像内已为 `steward` 用户内置 `steward:100000:65536` 的 subuid/subgid。
- **网络**：可访问 GitHub/Gitea/GitLab 实例、模型 API，以及镜像仓库（`ghcr.io`）——daemon 首次启动时需要把 worker 镜像（即同一交付镜像）拉入自己的嵌套容器存储（`/var/lib/steward`），除非该卷已预先填充。
- **持久卷**：`/var/lib/steward`（状态库、工单、记忆、worker 容器存储）；chart 默认 10Gi PVC，compose 默认命名卷 `steward-data`。
- 宿主机只需容器运行时（Kubernetes + Helm，或 docker compose）；**不需要**单独安装 Python、Pi 或 Podman，它们都在交付镜像 `ghcr.io/omagents/steward` 内。也**不需要**安装 helm/kind 来跑仓库测试——那些属于目标仓库自己的平台 CI runner，Steward 只读平台 CI 结果。
- 所有 `draft-pr` 仓库都强制 `agent.sandbox: podman`：worker 以独立低权限 UID 在嵌套容器中运行，只挂载任务 workspace、不挂载 daemon 配置/状态/HOME、无 SCM/DSN secrets、`--network=none`。`process` 仅用于 observe 或单元测试，不用于生产写操作，也不是部署方式。
- 可选：`ddslop`（Go/TS anti-slop 分析）、`patchbot`（依赖漏洞扫描分析）。

## 2. 安装

交付物只有一个镜像 `ghcr.io/omagents/steward`，同时承担 daemon 与 worker 两种角色（daemon 以 uid 10001 在自己的容器内用嵌套 rootless Podman 启动 worker）。部署方式只有两种：Helm chart 或 docker compose；systemd unit 与 `pip install` 部署已退役（pip 仅作为开发者工作流）。

### 2.1 Helm chart（推荐）

chart 在 release 时以 OCI artifact 发布为 `ghcr.io/omagents/charts/steward:<version>`（chart 仅在 release 时构建，普通 push 只发布镜像 `:canary`）：

```bash
helm upgrade --install steward oci://ghcr.io/omagents/charts/steward \
  --version <v> \
  -f values.yaml            # 自定义 values（config/secrets/image 等）
kubectl get pods -l app.kubernetes.io/name=steward
```

`values.yaml` 要点（默认值见 `charts/steward/values.yaml`）：

```yaml
image:
  repository: ghcr.io/omagents/steward
  tag: canary                 # 生产环境改为 release 版本号
config: |                     # 原样渲染为 ConfigMap，挂载到容器内 /etc/steward/steward.yaml
  version: 1
  server:
    state_dir: /var/lib/steward/state
  storage:
    backend: sqlite
    sqlite_path: /var/lib/steward/state/state.db
  providers: []
  agent:
    sandbox: podman
    image: ghcr.io/omagents/steward:canary   # worker 镜像 = 同一交付镜像；生产环境按 digest 固定
  repos: []
secrets:                      # 字面量 secret（stringData），在 config 中以 env:NAME 引用；或改用 existingSecret
  STEWARD_MODEL_API_KEY: ...
persistence:
  enabled: true
  size: 10Gi
podSecurityContext:           # 选项 B 安全上下文（见 §1），不要收紧
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  seccompProfile:
    type: Unconfined
containerSecurityContext:
  allowPrivilegeEscalation: true
  capabilities:
    add: [SYS_ADMIN]
```

### 2.2 docker compose

```bash
mkdir -p ~/steward && cd ~/steward
# 复制仓库中的 deploy/compose/docker-compose.yaml 到本目录，并准备：
#   ./steward.yaml —— Steward 配置（参考 config/steward.example.yaml），只读挂载到 /etc/steward/steward.yaml
#   .env          —— provider/model secrets，供 steward.yaml 中的 env:NAME 引用
docker compose -f docker-compose.yaml up -d
docker compose -f docker-compose.yaml logs -f steward
```

compose 文件已声明选项 B 所需的 `cap_add: [SYS_ADMIN]`、`devices: /dev/fuse`、`security_opt: [seccomp=unconfined, apparmor=unconfined, label=disable]`，并把命名卷 `steward-data` 挂载到 `/var/lib/steward`。生产环境把 `image:` 改为 digest 固定的 release 版本。

两种方式都以 `steward run --config /etc/steward/steward.yaml` 启动 daemon；交付镜像的默认 entrypoint 是 **worker** 角色（forwarder + Pi），由 chart/compose 覆盖为 daemon 角色。

## 3. 配置 providers 和 repos

配置文件就是 `steward.yaml`（参考 `config/steward.example.yaml`）：Helm 部署写入 values 的 `config`（渲染为 ConfigMap，容器内路径 `/etc/steward/steward.yaml`），compose 部署放在与 compose 文件同目录的 `./steward.yaml`。容器内的状态路径固定为持久卷 `/var/lib/steward/...`，不再使用宿主家目录：

```yaml
version: 1
server:
  name: steward
  state_dir: /var/lib/steward/state
  poll_interval_seconds: 60
  log_level: info

storage:
  backend: sqlite              # sqlite（默认，零运维）| postgres（可选，MVP 单写者）
  sqlite_path: /var/lib/steward/state/state.db
  postgres_dsn: env:STEWARD_DATABASE_URL

providers:
  - name: github
    type: github
    url: https://github.com
    auth_type: token               # 公开仓库可用 fine-grained PAT；私有仓库推荐 github_app（或专用 bot classic PAT）
    token: env:STEWARD_GITHUB_TOKEN
    # 私有仓库推荐 GitHub App（支持 checks:read）：
    # auth_type: github_app
    # app_id: 123456
    # installation_id: 789012
    # private_key: file:/etc/steward/github-app.pem
  - name: gitea
    type: gitea
    url: https://gitea.example.com
    token: env:STEWARD_GITEA_TOKEN
    wip_prefixes: ["WIP: ", "[WIP] "]  # 需与 Gitea 服务端 WORK_IN_PROGRESS_PREFIXES 一致
  - name: gitlab
    type: gitlab
    url: https://gitlab.example.com
    token: env:STEWARD_GITLAB_TOKEN

agent:
  runtime: pi-rpc
  timeout_seconds: 3600
  sandbox: podman          # 所有 draft-pr 写操作必须；process 仅 observe/测试
  image: ghcr.io/omagents/steward@sha256:<digest>  # 交付镜像本身（daemon + worker）；生产按 digest 固定，首次启动时拉入嵌套容器存储
  provider: openai                 # 上游/鉴权 provider
  api_protocol: openai-responses   # Pi 协议：openai-completions|openai-responses|anthropic-messages
  model: gpt-5.4
  model_proxy_url: http://127.0.0.1:18765  # 容器内 forwarder 根路径；/v1 由 provider 路径拼接一次
  # 唯一 socket 配置见下方 egress_proxy.socket_path（不再单独设置 proxy_socket）
  proxy_token_ttl_seconds: 3600  # worker 只拿短期代理 token，不拿真实模型 key

egress_proxy:
  socket_path: /var/lib/steward/state/run/egress.sock  # daemon 创建；父目录 0750，socket 0660，按映射后的容器 UID/GID 授权（podman unshare 或 setfacl）
  model_upstream_url: https://api.openai.com  # 仅 origin，不重复 /v1
  model_upstream_token: env:STEWARD_MODEL_API_KEY
  model_auth_header: Authorization
  max_requests_per_task: 100       # 单任务推理请求上限；超限转 needs_human
  max_total_tokens_per_task: 500000 # 单任务总 token 上限；超限转 needs_human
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
    mode: observe          # 先观察，再切 draft-pr
    required_checks: [test]        # draft-pr 默认要求非空 required_checks
    approval_gated_checks: []      # 需人工审批的保护环境/部署 job（不与 required_checks 重叠）
    non_blocking_checks: []        # 可选/信息性外部检查（不与 required_checks 重叠）
    review: false          # 默认关闭；开启后仅 steward 分支和 allowed_authors 非 fork PR
    allowed_authors: []
    janitor: false
```

Token 支持三种写法：
- `env:VAR_NAME`（推荐）：daemon 容器环境里有该变量（Helm：写入 values `secrets` 或 `existingSecret`；compose：写入 `.env`）；
- `file:/path/to/token`：从文件读取（`chmod 600`）；
- 字面量：仅本地临时测试，注意配置文件权限 `chmod 600`，绝不提交到 git。

Token 权限建议：
- **GitHub 凭据（按公开/私有仓库区分；部署前由 `steward doctor` 实测 `check-runs` 验证）**：
  - 按 GitHub 官方 REST API 文档，用户级 fine-grained PAT **不支持** Checks API（`GET /commits/{ref}/check-runs`），在**私有仓库**上会返回 HTTP 403（公开仓库因为公开可读而可能掩盖此问题）。
  - **私有仓库（推荐）**：使用 `auth_type: github_app`（交付镜像已内置 `PyJWT[crypto]`；自动签发与刷新 1 小时 installation token，并在每次 Git HTTPS clone/push 前由 daemon `askpass` 主动续期，动态 token 同样纳入日志/出站脱敏），最小权限：目标仓库 `contents: write`、`pull_requests: write`、`issues: write`、`checks: read`、`statuses: read`（Commit statuses: Read-only）、`actions: read`、`metadata: read`（可选 `administration: read` 用于 `doctor` 自动校验 workflow 默认只读权限）；不需要 `workflow` 写权限。`check_auth` 通过 `GET /app` 解析 `{slug}[bot]` 身份。
  - **私有仓库备选**：专用 bot 账号的 classic PAT（仅 `repo` scope，绝不授予 `workflow` scope，并通过专用 bot 账号仅向白名单仓库授予协作者权限限制影响面）。
  - **公开仓库（如 openstor 试点）**：可使用 fine-grained PAT（`contents: write`、`pull_requests: write`、`issues: write`、`statuses: read`、`actions: read`、`metadata: read`，无 `workflow` 写权限），前提是 `steward doctor` 对每个目标仓库实测 `GET /commits/{ref}/check-runs` 返回 200；遇到 403 时 `doctor` 会 fail closed 并提示切换 `github_app` 或专用 bot classic PAT。
- GitLab token：`draft-pr` 必须 `api` 才能创建 MR、发 note、改 label、转 draft（REST v4 没有布尔 `draft` 字段，Steward 用 `Draft: ` 标题前缀并在写后回读校验）；`read_api` 仅 observe，不能用于 `draft-pr` 写操作；`write_repository` 只负责 Git-over-HTTP push，不能代替 API 写权限。另需读取 MR/pipeline/job trace/bridges，并校验受保护的 `CI_JOB_TOKEN` 范围与 protected tags。受保护环境审批等待（`blocked`）或无 `allow_failure` 的 manual job 可通过仓库 `approval_gated_checks` 豁免，`waiting_for_resource`（resource group 锁）不属于人工审批门、默认保持阻塞。Publisher 会对所有 GitLab 出站 note/review/MR 标题与正文执行 quick-action（`/` 行首命令）和 chat-ops 中和，防止 prompt injection 触发 `/approve`、`/merge` 或 `/label`。
- Gitea token：仓库读写、issue/PR 读写、读取 commit status；日志能力取决于服务端版本。`wip_prefixes` 需匹配服务端 `WORK_IN_PROGRESS_PREFIXES`。

## 3.1 存储与记忆选择

- **SQLite（默认）**：单机零依赖，状态/工单/记忆都在 `state_dir/state.db`；备份直接复制 db（或先停服务/WAL checkpoint）。
- **PostgreSQL（可选，MVP 仅单写者）**：
  ```bash
  export STEWARD_DATABASE_URL='postgresql://steward:password@127.0.0.1:5432/steward'
  ```
  配置 `storage.backend: postgres` 后启动会自动建表/迁移；需要读写 issue/MR 时仍用 provider token。MVP 只允许一个 writer，使用 Postgres advisory lock 作为第二重保护；多实例部署尚未启用，不能在多个机器/进程共享同一个数据库写状态。
- **记忆模型**：结构化 `memory_entries`（scope/global、repo_key、kind、content、tags、source_ticket、confidence、approved、时间戳），不是 Markdown blob，也不用 git 记忆分支；检索 = SQL 按 scope/repo/kind 过滤 + 全文检索（SQLite FTS5；Postgres `tsvector`）。Retro 生成的记忆默认 `approved=false`，只有人工 `steward memory approve --id <id>` 后才会注入 prompt。
- **不引入向量数据库/embedding 服务**：MVP 不需要语义检索；如未来有评估证据表明全文检索不够，再通过 `MemoryStore.search` 接口加适配器。
- **可选导出**：`steward memory export --dir ...` 可生成 `memory/global.md`、`memory/<provider>/<org>/<repo>.md` 快照，仅用于人工阅读/版本化；运行时永远读 DB。

## 3.2 模型代理与沙箱

- daemon 按 `egress_proxy.socket_path` 在宿主 Unix domain socket 启动出口/模型代理。worker 容器使用 `--network=none`，通过镜像内 forwarder 把容器内 `127.0.0.1:18765` 转发到该 socket；真实模型 key 只存在 daemon 侧。worker 通过 `model_proxy_url` + 每任务短期代理 token 调用模型，**不要**把宿主 Pi auth 目录或真实模型 key 挂载进容器。doctor 会在 `egress_proxy.socket_path` 同目录创建独立的 `egress-doctor-<pid>.sock`（相同映射权限）执行 Pi RPC 冒烟检查，退出只删除自己的临时 socket，绝不绑定或 unlink 正在运行的 daemon socket；worker 退出即撤销该任务 token。
- socket 权限保留 daemon 用户所有权，通过 worker GID 或 POSIX ACL 授权，不依赖宿主 GID 映射。以下命令作用于 **daemon 容器内**（选项 B 下即 daemon 自己的容器，不是 Kubernetes 节点或 compose 宿主机）的 `egress_proxy.socket_path`（示例 `/var/lib/steward/state/run/egress.sock`），不是容器内 `agent.container_socket_path=/run/steward/egress.sock`：容器 UID/GID 固定为 10001 时，执行 `podman unshare chown 0:10001 /var/lib/steward/state/run` + `podman unshare chmod 0750 /var/lib/steward/state/run`，socket 创建后执行 `podman unshare chown 0:10001 /var/lib/steward/state/run/egress.sock` + `podman unshare chmod 0660 /var/lib/steward/state/run/egress.sock`；或等价 ACL：父目录只给 traverse 权限 `setfacl -m u:<host_worker_uid>:--x,g:<host_worker_gid>:--x /var/lib/steward/state/run`，socket 给读写 `setfacl -m u:<host_worker_uid>:rw,g:<host_worker_gid>:rw /var/lib/steward/state/run/egress.sock`，绝不在父目录授予 `w`/unlink 权限。rootless 映射公式是 `subuid_start + container_uid - 1`（例如 `100000 + 10001 - 1 = 110000`），container UID 0 才是宿主 daemon UID；应通过 `podman unshare stat -c '%u:%g' ...` 或 `/etc/subuid`/`/etc/subgid` 实测，不要写死。不要把整个 run 目录 chown 给 worker，否则 daemon 重启时可能失去 unlink/restart 权限。
- `model_auth_header` 与 provider 映射明确（OpenAI 用 `Authorization: Bearer`，Anthropic 用 `x-api-key`）；`/osv` 代理前缀在规范化时剥离，按 `/v1/...` 匹配 allowlist，禁止重复 `/v1`、路径穿越和上游重定向。
- 代理 token 必须可撤销、过期、仅允许配置好的模型路由，并受单任务 `max_requests_per_task` / `max_total_tokens_per_task` / `max_response_bytes_per_task` 预算约束（超限立即撤销 token 并转 `needs_human`）；容器只挂任务 workspace，使用独立低权限 UID，并打上 `steward.managed=true` / `steward.state_dir_hash` / `steward.ticket` 标签（daemon 启动时在恢复工单前自动 `podman rm -f` 清理上次异常退出遗留的孤儿容器）。Pi 退出后先撤销 token 并强制删除工作容器，再在新的只读无网提取容器（`--read-only`、`repo/` 以 `:ro` 挂载、通过有界 `/tmp` tmpfs 承载临时 Git index/objects 相对起始 `<base_sha>` 提取）中通过有界 stdout 管道（`max_patch_bytes`）流式导出 patch，同时覆盖新增未跟踪文件与容器内提交，且避免宿主机直接读取 worker 可写目录中的符号链接或 FIFO。
- 使用 `--network=none` 和挂载的 Unix socket 作为 MVP 网络边界，不需要宿主 nftables 规则。daemon 用 `podman unshare` 或 `setfacl` 给映射后的容器 UID/GID 授予 socket 访问权限（不要使用未映射的宿主组名）。
- 固定镜像 digest 和 Pi 版本，`doctor` 会先在固定镜像内运行 `pi --help` 校验启动参数（不假设不同 Pi 发行版未验证的 flag），再检查镜像、Podman、Pi RPC 与 `agent_settled` 事件。

## 4. 启动前检查

以下 CLI 在 daemon 容器内执行（Helm：`kubectl exec deploy/steward -- steward ...`；compose：`docker compose -f docker-compose.yaml exec steward steward ...`），配置路径固定为 `/etc/steward/steward.yaml`。secret 由 chart 的 `secrets`/`existingSecret` 或 compose 的 `.env` 注入容器环境，不写进配置文件：

```bash
steward validate-config --config /etc/steward/steward.yaml
#  fresh install: writer lock 下执行 DDL；doctor/scan/memory 不会并发迁移
steward db migrate --config /etc/steward/steward.yaml
steward doctor --config /etc/steward/steward.yaml
steward scan --once --kind issue --config /etc/steward/steward.yaml
```

- `doctor` 会以只读模式检查 `schema_migrations` 迁移状态（不并发执行 DDL），调用 provider 校验 token、每个仓库的可访问性、GitHub `check-runs` 读取能力（403 直接失败）和默认 workflow 权限（`draft-pr` 若为 `write` 直接失败，无权限读取时显式告警），并在固定镜像内校验 `pi --help` 参数后启动临时 `egress_proxy` 做 Pi RPC/`agent_settled` 冒烟检查——该检查通过 daemon 容器内的嵌套 rootless Podman 启动 worker 镜像（首次会从 registry 拉取），不打印 token。
- `scan --once` 只读扫描，不写任何分支/评论/标签；先确认 observation 结果正常。
- 使用 `steward memory search --query "..."` 可检查记忆检索是否返回预期条目。

### 4.1 工单与记忆运维

```bash
# 查看 needs_human/superseded/waiting_ci 工单
steward ticket list --config /etc/steward/steward.yaml
# 先从 provider 移除 steward:needs-human / steward:skip（reset 前仍拒绝带 stop label 的工单）
# 移除 provider 标签不会解除本地 terminal suppression；必须显式 reset
steward ticket reset --work-key '<work_key>' --config /etc/steward/steward.yaml
# 人类关闭但未合并的 Steward PR/MR 如需重新实现（生成新分支与新 Draft PR）：
steward ticket reset --work-key '<issue_or_maintenance_work_key>' --reopen-closed-cr --config /etc/steward/steward.yaml
# steward/ 分支 live head 已不同于最近 published/adopted head 时：
steward ticket reset --work-key '<work_key>' --adopt-head '<sha>' --config /etc/steward/steward.yaml
# clean reset 后、尚无新 generation 工单时人类又 push 了新 head：只记录 adoption，不再递增 watermark
steward ticket adopt-head --repo '<repo_key>' --cr <number> --sha '<sha>' --config /etc/steward/steward.yaml
# 记忆审批/拒绝
steward memory list --pending --config /etc/steward/steward.yaml
steward memory approve --id <id> --config /etc/steward/steward.yaml
steward memory reject --id <id> --config /etc/steward/steward.yaml
```

`ticket reset` 会在同一逻辑目标仍有 active ticket、或命名 ticket 属于旧 reset generation 时拒绝操作；普通 `ticket reset`（不带 `--reopen-closed-cr`）对已关闭 CR 会直接拒绝，若未合并则提示使用 `--reopen-closed-cr`。`--reopen-closed-cr` 允许对任意终态（`done`/`needs_human`/`failed`/`superseded`）的 `issue`/`janitor`/`security` 父工单使用，且仅在远端 CR 确认已关闭且未合并（`merged=false`）、父目标与旧 CR 均无活跃工单时生效，已合并 CR 始终拒绝。`adopt-head` 会校验 live same-repo CR head。注意：`steward:ready` / `steward:reply` 标签仅接受具备仓库写权限的维护者添加（triage/模板自动标签/bot 自贴均被拒绝），且贴标后非写权限用户编辑标题或正文、或新增评论均不会被信任执行（Gitea 若无已验证的正文编辑历史 API，贴标后出现 `updated_at` 变更会 fail closed，需维护者确认后重新贴标）。手动执行 `steward retro --once` 需要持有单写者锁，若常驻 daemon 正在运行，请先把 Deployment 缩容为零副本（`kubectl scale deployment/steward --replicas=0`）或执行 `docker compose -f docker-compose.yaml stop steward`，执行完再恢复。

## 5. 运行方式

常驻运行只有两种方式，二者都只允许单个 writer 实例访问同一状态目录/数据库（chart 为 `replicas: 1` + `strategy: Recreate`；compose 为单个服务）。

### 5.1 Helm chart（推荐）

```bash
helm upgrade --install steward oci://ghcr.io/omagents/charts/steward --version <v> -f values.yaml
kubectl logs -f deploy/steward
```

chart 已内置选项 B 安全上下文（`runAsNonRoot` uid/gid 10001、`allowPrivilegeEscalation: true`、`seccompProfile: Unconfined`、`capabilities.add: [SYS_ADMIN]`）和 `/var/lib/steward` PVC。不要把这些值改回 `allowPrivilegeEscalation: false` 或 `RuntimeDefault`——setuid `newuidmap` 必须提权才能映射嵌套用户命名空间，否则 `steward doctor` 会在 Podman 冒烟检查处 fail closed。

### 5.2 docker compose

```bash
docker compose -f docker-compose.yaml up -d
docker compose -f docker-compose.yaml logs -f steward
```

compose 已声明 `cap_add: [SYS_ADMIN]`、`devices: /dev/fuse`、`security_opt: [seccomp=unconfined, apparmor=unconfined, label=disable]`；宿主机 docker 必须允许这些选项且 `/dev/fuse` 存在。

### 5.3 手动 CLI

`steward run --once`、`steward scan --once`、`steward ticket ...`、`steward memory ...` 等 CLI 通过 `kubectl exec deploy/steward -- steward ...` 或 `docker compose -f docker-compose.yaml exec steward steward ...` 在容器内执行；不再支持宿主机 systemd unit 或裸进程部署。`run --once` 与常驻 daemon 共享同一写锁，常驻 daemon 运行时不要并发执行。

## 6. 首次启用顺序

1. 所有仓库先设为 `mode: observe`，跑 `steward scan --once` 和至少一个轮询周期；
2. 先通过 `tests/test_adversarial.py` 的全部安全/幂等/恢复用例，并在部署机运行 `STEWARD_RUN_SANDBOX_TESTS=1 pytest tests/integration/test_real_git_podman.py`，确认真实 git/podman 隔离可用；
3. 先只把 trial 仓库（例如 `openstor/openstor`）改为 `mode: draft-pr`；
4. 验证 issue→分支→Draft PR→平台 CI→修复/ready→可信作者 review 全流程；
5. 再扩大仓库；发现异常立即改回 `observe` 或从 `repos` 移除。自动 review 默认关闭，只为 `steward/` 分支和 `allowed_authors` 中的非 fork 作者开启。

## 7. 平台 CI 前置条件

Steward 不创建 CI workflow，也不执行仓库测试。每个接入的仓库必须**已经在自己的 Git 平台配置好原生 CI**，并且会在分支 push / **Draft Pull Request / Draft Merge Request** 事件上运行（不要在必需检查上使用 `if: !github.event.pull_request.draft` 等跳过条件，否则 Draft PR 永远无法转 Ready）。

此外，以下平台侧安全前置门对所有 `draft-pr` 仓库**强制生效**（单靠 protected paths 不够，因为普通源码和测试文件本身会在 CI 中执行）：

- **无 secrets 检查 + 审批门**：`steward/*` 分支和 Draft PR 只能跑无部署/内部 registry/写权限 secrets 的检查；需要 secrets 的 job 必须在平台侧设置为人工审批后才可运行（GitHub Environments required reviewers、GitLab protected variables/environments 或等价规则），并将这些审批等待 job 列入仓库配置的 `approval_gated_checks`（不可与 `required_checks` 重叠），以免 `waiting`/`manual` 状态无限阻塞 `ready` 或延迟 `ci-fix`。
- **只读默认 CI job token**：
  - GitHub：仓库/组织 Settings → Actions → General → **Workflow permissions 设为 Read repository contents and packages permissions**，取消勾选 Allow GitHub Actions to create and approve pull requests；PR 触发的 workflow 显式声明 `permissions: read-all`（或仅 `contents: read`），禁止授予 `issues: write` / `pull-requests: write` / `contents: write`。
  - GitLab：收紧 `CI_JOB_TOKEN` 访问范围并禁止其向受保护分支/tag push；确保 `steward/*` 不在 protected branches 内。
  - Gitea：确保 PR workflow 的自动 token 无 tag/release/分支写权限与受保护 secrets。
- **Tag / Release / 分支推送保护**：启用 release tag 保护规则（如 `v*` 的 GitHub Tag Protection / Rulesets、GitLab Protected Tags、Gitea Protected Tags）和默认/发布分支保护，防止未经 review 的测试代码或 Steward bot 推送 tag 触发带 secrets 的发布流水线或篡改 release。

- GitHub：`.github/workflows/*`（GitHub Actions）；
- GitLab：`.gitlab-ci.yml`（GitLab CI/CD，MR pipeline 或分支 pipeline）；
- Gitea：`.gitea/workflows/*` 或仓库自身的 CI 集成。

没有平台 CI 的仓库，Steward push 分支后拿不到 check 结果，不会把 Draft PR 标记为 Ready；请先在平台侧配置好 CI。

## 8. 回滚与停止

- 立即停止：Helm `kubectl scale deployment/steward --replicas=0`（保留 PVC 与状态）；compose `docker compose -f docker-compose.yaml stop steward`；
- 回滚到上一版本：Helm `helm history steward` 后 `helm rollback steward <revision>`；compose 把 `image:` 改回上一个 digest 固定的 release 版本后 `docker compose -f docker-compose.yaml up -d`；
- 固定镜像：`agent.image`（worker 镜像）生产环境按 digest 固定（`ghcr.io/omagents/steward@sha256:...`），回滚即切回上一个 digest；daemon 镜像在 Helm 中用 release 版本号（`image.tag`）、在 compose 中用 digest 固定。`:canary` 仅用于跟踪 `main`，不要用于生产；
- 全局观察模式：把所有仓库 `mode` 改回 `observe` 并重启；
- 单仓库停止：从 `steward.yaml` 的 `repos` 移除，或加 `steward:skip` label；
- 正在处理的 PR：加 `steward:needs-human`；
- 轮换 token：更新 chart `secrets`/`existingSecret` 或 `.env` 后重启。

## 已实现运行时命令

当前实现提供 `steward validate-config`、`steward db migrate`、`steward doctor`、`steward scan --once [--kind ...]`、`steward run [--once]`、`steward retro --once`、`steward ticket list|reset|adopt-head` 与 `steward memory search|list|approve|reject|export`。`run` 与 `retro --once` 持有同一写锁；`scan --once` 只读；`draft-pr` 必须使用 `agent.sandbox: podman`，worker 通过 `--network=none` 与 daemon 侧 Unix socket 代理访问模型/OSV。
