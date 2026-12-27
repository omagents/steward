# 目标仓库接入清单

把仓库加入 Steward 管理前，逐项确认。任何一项未完成，保持 `mode: observe` 或不加入。

## 1. 前置条件

- [ ] 仓库在已配置的 provider（GitHub / Gitea / GitLab）上，并明确加入 `config.yaml` 的 `repos` 白名单（不是自动发现）。
- [ ] 仓库有可用的 `AGENTS.md`（或引用的平台规则，如 drycc 仓库引用 `../workflow/AGENTS.md`）。它只作为 daemon 渲染 prompt 的不可信规则来源，Pi 不自动加载；普通回归测试仍允许修改，CI/安全/评测路径才受保护。
- [ ] **仓库已有平台原生 CI**，并且会在分支 push / **Draft Pull Request / Draft Merge Request** 上运行（确认必需检查不会因 `if: !github.event.pull_request.draft` 等条件在 Draft 阶段被跳过）：
  - GitHub：`.github/workflows`；
  - GitLab：`.gitlab-ci.yml`（注意 Draft MR pipeline 配置）；
  - Gitea：Gitea Actions workflow 或已接入的 CI。
- [ ] 平台 CI 能产出可读取的 check/pipeline 状态；需要自动修 CI 的仓库还要能读取失败日志（GitHub Actions / GitLab job trace；Gitea 若 API 不支持日志则失败时会转 `needs-human`）。
- [ ] **CI secrets、只读 job token 与发布面保护前置门（强制）**：
  - `steward/*` 分支和 Draft PR 只能运行无部署/内部 registry/写权限 secrets 的检查；需要 secrets 的 job 必须配置为人工审批后才运行（GitHub Environments required reviewers、GitLab protected variables/environments 或等价规则），并将其名称/glob 配入该仓库的 `approval_gated_checks`（不可与 `required_checks` 重叠）。
  - 自动 CI job token 必须默认只读：GitHub 设置 **Workflow permissions: Read repository contents** 且关闭 Actions approve PR（或 PR workflow 显式 `permissions: read-all` / `contents: read`）；GitLab 限制 `CI_JOB_TOKEN` 范围且禁止向受保护 ref push。
  - 启用 tag/release 保护规则（如 `v*`）和默认/发布分支保护，防止未经 review 的源码/测试代码推送 tag 触发发布流程或给其他 issue 贴 `steward:ready` 标签。
- [ ] 仓库团队知晓标签授权规则：只有具备写权限的维护者添加的 `steward:ready` / `steward:reply` 才会生效（triage 角色、issue 模板自动标签与 bot 自贴都会被拒绝），且贴标后非写权限用户修改标题或正文会阻断执行（Gitea 若无已验证的正文编辑历史 API，贴标后发生 `updated_at` 变更会 fail closed，需维护者复核后重新贴标）。
- [ ] 不是归档/空壳仓库（如 `provider-aws` 等先不接入）。

## 2. Provider 与 token

- [ ] 在 `providers` 中已有对应 provider 条目（`name/type/url/token` 或 GitHub App 凭据）。
- [ ] token 权限最小化且覆盖该仓库：
  - **GitHub**：按 GitHub 官方文档，fine-grained PAT 不支持私有仓库读取 Checks API（`check-runs` 会 403）。
    - **私有仓库（推荐）**：`auth_type: github_app`（`contents: write`, `pull_requests: write`, `issues: write`, `checks: read`, `statuses: read`, `actions: read`, `metadata: read`，可选 `administration: read`；无 `workflow` 写权限），或专用 bot 账号 classic PAT（`repo`，无 `workflow`，仅授予白名单仓库权限）。
    - **公开仓库**：可用 fine-grained PAT（`contents: write`, `pull_requests: write`, `issues: write`, `statuses: read`, `actions: read`, `metadata: read`；无 `workflow` 写权限），且必须通过 `steward doctor` 对 `check-runs` 返回 200 的实测校验。
  - **GitLab**：`draft-pr` 必须 `api`（创建 MR、发 note、改 label、转 draft）；`read_api` 仅 observe；`write_repository` 只负责 Git-over-HTTP push，不能代替 API 写权限。另需读取 pipeline/job trace。
  - **Gitea**：仓库读写、issue/PR 读写、读取 commit status；`ProviderConfig.wip_prefixes` 需匹配服务端 `WORK_IN_PROGRESS_PREFIXES`。
- [ ] 私有仓库单独确认 token 范围、`check-runs` 实测通过与合规要求。

## 3. 创建 labels

在目标仓库创建（名称可按配置覆盖）：

```bash
for label in "steward:ready" "steward:reply" "steward:replied" "steward:in-progress" "steward:needs-human" "steward:skip"; do
  gh label create "$label" -R <org>/<repo> --force \
    --description "Steward automation label" --color "0E8A16"
done
```

（GitLab/Gitea 用各自 UI/API 创建同名 label。）

## 4. 加入 `config.yaml`

```yaml
  - url: https://github.com/<org>/<repo>
    provider: github
    language: go             # go|python|node|typescript|shell|helm|docker|other
    mode: observe            # 先 observe，确认后再改 draft-pr
    required_checks: [test]  # 切 draft-pr 时默认要求非空（防止慢注册外部 CI 导致提前 ready）
    approval_gated_checks: [] # 保护环境/人工审批 job 名称或 glob（不可与 required_checks 重叠）
    non_blocking_checks: []  # 其他不阻塞 ready/ci-fix 的信息性检查（不可与 required_checks 重叠）
    chatops_deny_patterns: [] # 仓库自定义 chat-ops 拒绝正则（叠加内置默认规则）
    review: false            # 默认关闭；仅 steward 分支和 allowed_authors 的非 fork PR
    review_draft: false
    allowed_authors: []      # 例如 [duanhongyi]；fork PR 始终不自动评审
    janitor: false
    slop_gate: none          # Go/TS 可设 ddslop
    security:
      ecosystem: none        # go|python|node|helm|docker|none
      feeds: [osv]
    protected_paths: []
```

注意：配置里**没有** CI 命令字段；Steward 不定义、不运行 CI。所有 `draft-pr` 仓库都需要 `agent.sandbox: podman` 和非空 `required_checks`（除非显式设置 `allow_empty_required_checks: true`，且 `validate-config`/`doctor` 会告警），`process` 仅用于 observe/单元测试。自动评审只覆盖有本地 ticket 且 head 与最后 Steward-published/adopted head 相同的 `steward/` 分支，以及 `allowed_authors` 的非 fork 作者（大 PR 或修改 workflow 的人类 PR 可正常评审，不受代码写入 diff 预算限制），其他 PR 需要人工处理。

校验：

```bash
steward validate-config --config ~/.config/steward/config.yaml
steward doctor --config ~/.config/steward/config.yaml
```

## 5. 分支、Tag 保护与 CI 权限

- [ ] 默认分支与发布分支：require pull/merge request、require 平台 CI 的 status checks、禁止 force push、禁止直接 push。
- [ ] Release tag（如 `v*`）与 release 保护：已配置 tag protection / rulesets，CI job token 和 Steward bot 均无法推送 release tag 或编辑 release。
- [ ] CI job token 默认只读：GitHub `Workflow permissions` 为 Read-only（无 approve PR 权限），GitLab `CI_JOB_TOKEN` 作用域受限。
- [ ] 确认 Steward 使用的 token 账号**不能**绕过保护规则；Agent 不直接 push 默认分支。
- [ ] 确认平台 CI 的 `required_checks` 会在 **Draft PR/MR** 上运行（未因 `!github.event.pull_request.draft` 被跳过）；否则 Draft PR 永远不会变 Ready。

## 6. 验证 observe 模式

- [ ] `steward scan --once --config ...` 输出包含预期仓库/issue/PR，且没有任何写入。
- [ ] 运行一个轮询周期（`poll_interval_seconds` 或 `steward run --once`），日志无错误、无 token 输出。
- [ ] 给一个 issue 打 `steward:reply` 或 `steward:ready`（observe 模式只报告不写入），确认扫描识别。
- [ ] 先通过 `tests/test_adversarial.py` 的安全、幂等和崩溃恢复用例，确认 podman 沙箱与 provider API 兼容性，再把 `mode` 改为 `draft-pr`，重启/等待一轮。

## 7. 平台 CI 触发验证

在测试仓库手动创建并 push 一个分支，确认平台 CI 自动触发并产生 check/pipeline 结果；再确认 Steward `list_checks` 能读到。**不要依赖 Steward 去跑测试。**

## 8. 回滚

- `mode: observe` 或从 `repos` 移除后重启；
- 给 issue/PR 加 `steward:skip` 或 `steward:needs-human`；
- 停止 service 或撤销/轮换 token。

## 接入检查（已实现 CLI）

完成 provider 与仓库配置后，依次执行 `steward db migrate`、`steward validate-config --config ...` 和 `steward doctor --config ...`；`doctor` 会校验 provider 认证、仓库检查/状态/日志读取能力、Actions workflow 默认权限、Pi CLI 隔离参数、schema 迁移状态与模型代理临时 socket。所有仓库初始使用 `mode: observe`，确认扫描结果后再切换 `draft-pr`。
