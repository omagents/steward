# drycc / drycc-addons 前置条件与部署

Steward 不运行仓库 CI，也不创建 CI workflow。drycc/drycc-addons 的测试仍由**平台自带的 CI**执行（通常是 GitHub Actions，跑在带 podman/内部 `DEV_REGISTRY` 的 self-hosted runner 上，或 GitLab CI runner 等）。Steward 只做：

1. 读取平台的 issue/PR/check 状态与失败日志；
2. 本地用 Pi 修改代码、推送分支；
3. 等平台 CI 运行并读取结果。

## 1. 先决条件：平台 CI 必须存在

对每个要接入的 drycc / drycc-addons 仓库确认：

- [ ] 仓库的平台（GitHub/GitLab/Gitea）已有 CI 配置，并且会在分支 push / **Draft Pull Request / Draft Merge Request** 上触发（必需检查不得被 `!github.event.pull_request.draft` 等条件跳过）。
- [ ] CI 能运行仓库测试（如 `make test` / `make test-unit` / Helm lint / conformance）；需要 `podman`、内部 `DEV_REGISTRY` 镜像、`helm`、`kind`/Kubernetes 的，由平台 CI 的 runner 提供。
- [ ] **CI secrets、只读 job token 与发布面保护前置门（drycc 特别需要）**：
  - `steward/*` 分支和 Draft PR 只能运行无 DEV_REGISTRY/部署/写权限 secrets 的检查；需要这些凭据的 job 必须配置为人工审批后运行（GitHub Environments required reviewers、GitLab protected variables/environments 或等价规则），并将审批等待 job 填入该仓库的 `approval_gated_checks`（不可与 `required_checks` 重叠），以免阻塞 `ready`/`ci-fix`。
  - 默认自动 CI job token 必须只读：GitHub 设为 **Workflow permissions: Read repository contents** 且禁止 Actions approve PR；GitLab 限制 `CI_JOB_TOKEN` 范围且禁止向受保护分支/tag push。
  - 启用 release tag（如 `v*`）与发布分支保护，防止未经 review 的测试代码推送 tag 触发带 DEV_REGISTRY/发布凭据的流水线。
- [ ] CI 会产生可读取的 check/pipeline 结果和失败日志；Steward 通过 provider API 读取。
- [ ] 如果尚未配置 CI：先在平台侧配置 runner + workflow（这属于仓库/平台运维，不属于 Steward 的代码或部署）。

**没有平台 CI 的仓库，不要把 Steward 的 `mode` 设为 `draft-pr`**：Steward 推送分支后拿不到检查结果，Draft PR 不会转为 Ready。可以先用 `observe` 做 issue/PR 扫描；或等平台 CI 配好后再接入。

## 2. Steward 机器要求

Steward 机器只需要：

- Python >= 3.12、`git`、固定版本的 `agent.image`（内含 Pi 与工具）；
- 访问 GitHub/GitLab/Gitea API 和 `egress_proxy` 上游模型/OSV 服务；模型凭据只配置在 daemon 侧，不需要在宿主机登录 Pi；
- 可选在镜像内安装 `ddslop`、`patchbot` 用于沙箱内分析（它们不是仓库 CI，只产出候选/扫描结果交给 Pi）。

**不需要**在 Steward 机器安装 DEV_REGISTRY/helm/kind 来跑仓库测试；这些属于目标仓库的 CI runner。所有 `draft-pr` 仓库都需要 `podman` 用于 worker 沙箱（不是运行 CI），worker 容器使用 `--network=none`，仅通过挂载的 Unix socket 访问 daemon 的模型/OSV 代理。

## 3. 配置示例

```yaml
providers:
  - name: github
    type: github
    url: https://github.com
    auth_type: github_app          # 公开/私有仓库通用且推荐（支持私有仓库 checks:read）；公开仓库也可用 auth_type: token
    app_id: 123456
    installation_id: 789012
    private_key: file:/etc/steward/github-app.pem
repos:
  - url: https://github.com/drycc/signpost
    provider: github
    language: go
    mode: observe
    required_checks: [test]
    approval_gated_checks: []
    review: true
    allowed_authors: [duanhongyi]
    janitor: false
  - url: https://github.com/drycc-addons/api
    provider: github
    language: python
    mode: observe
    required_checks: [test]
    approval_gated_checks: [deploy-staging]
    review: true
    allowed_authors: [duanhongyi]
```

**凭据重要说明（尤其是私有仓库）**：按 GitHub 官方 REST API 文档，用户级 fine-grained PAT 无法在私有仓库读取 Checks API（`GET /commits/{ref}/check-runs` 会返回 403）。因此接入 `drycc/dashboard`、`drycc/devops` 等私有仓库时，必须使用 **`auth_type: github_app`**（推荐；安装 `pip install -e ".[github-app]"` 提供 `PyJWT[crypto]`，具备 `checks: read`、`statuses: read`、`actions: read`、`contents/pull_requests/issues: write`，无 `workflow` 写权限；API 与 Git HTTPS `askpass` 均会自动提前续期并脱敏动态签发的 `ghs_...` token）或专用 bot 账号的 classic PAT（`repo` scope，无 `workflow`，仅授予白名单仓库权限），并通过 `steward doctor` 对每个仓库实测 `check-runs` 返回 200。

## 4. 推荐接入顺序

1. `drycc/signpost`（已有 GitHub Actions，Go，验证分支触发 CI 与 Steward 读取结果）；
2. `drycc/workflow-cli`、`drycc/controller-sdk-go`、`drycc/pkg`、`drycc/builder`（先确认平台 CI 能跑 `make test` 等命令）；
3. `drycc-addons/api`（podman + helm + conformance；CI 需在带 podman/DEV_REGISTRY 的 runner 上）；
4. `drycc-addons/addons`（Helm lint/checker；先做 issue triage/security 更新）；
5. `drycc/stacks`（自动 new-build issue，如 php/rabbitmq/mongodb；适合专门 updater 规则）；
6. `drycc/controller`（issues 已关闭，仅 PR review/security 更新；e2e 需 kind/K8s，CI 资源要准备）；
7. `drycc/workflow`（跨仓库集成/E2E，建议在平台侧作为定时/手动 CI，不要让 Steward 每次 PR 都跑重型 e2e）；
8. `drycc/dashboard`、`drycc/devops`（私有仓库，单独审批与 token 范围）。

每个仓库先 `mode: observe`，运行 `steward doctor` 和 `steward scan --once`，确认能读到平台 CI 结果后再切 `draft-pr`。

## 5. 跨仓库规则与 sibling checkout

部分 drycc 仓库的 `AGENTS.md` 引用 `../workflow/AGENTS.md`，openstor 文档仓库在 `../website`。Steward 的 per-ticket workspace 默认只 clone 当前仓库。Pi 使用 `--no-context-files --no-skills`，不会自动加载这些规则。兄弟仓库内容注入属于 **post-MVP 的可选 `extra_context_files` 有界只读配置**；当前 MVP 不自动读取或注入 sibling 文档，也不要把内部凭据写进 workspace。

## 6. 安全与回滚

- Steward 凭据最小权限，仅 allowlist 仓库；不授予 `workflow` 写权限；
- 平台 CI 默认 job token（`GITHUB_TOKEN`/`CI_JOB_TOKEN`）必须只读，且启用 release tag 与默认分支保护；
- 平台 CI runner 的凭据（DEV_REGISTRY 等）只放在平台 CI 侧并受人工审批保护，不放 Steward 机器；
- 出现异常：对应仓库改回 `mode: observe` 或从 `repos` 移除；给在途 PR 打 `steward:needs-human`；必要时停 service、轮换 token。

## 本地运行提示

使用 `steward validate-config` 校验配置，`steward db migrate` 初始化状态库，`steward scan --once` 做只读发现，`steward run --once` 执行一轮受锁控制的任务。监听运行使用 Helm chart 或 docker compose 部署（见 `deployment.md` §5），并确保只有单个 writer 实例访问同一状态目录/数据库。
