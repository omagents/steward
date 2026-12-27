# OpenStor 试点手册

目标：在 2 周内验证 Steward 的完整闭环：issue → 分支 + Draft PR → GitHub Actions CI → 失败修复/全绿转 Ready → PR 评审 → 人工合并。Steward 只读 GitHub Actions 结果，不运行 CI。

## 1. 试点仓库

- `openstor/openstor`（Go，已有 GitHub Actions/Dependabot/AGENTS.md，#10–#13 等具体 issue）
- `openstor/openstor-kits`（Go，多个 workflows）
- `openstor/openstor-sdk`
- `openstor/openstor-cli`
- `openstor/migrator`

## 2. 一次性准备

### 2.1 Provider 凭据

按 GitHub 官方 REST API 文档，用户级 fine-grained PAT 不支持私有仓库读取 Checks API（`check-runs` 会 403），而 openstor 试点仓库均为**公开仓库**，因此：
- **推荐通用方案**（也直接适用于后续私有仓库）：配置 `auth_type: github_app`（GitHub App installation token），授予试点仓库 `contents: write`、`pull_requests: write`、`issues: write`、`checks: read`、`statuses: read`（Commit statuses: Read-only）、`actions: read`、`metadata: read`（可选 `administration: read`），不要授予 `workflow` 写权限；
- **公开仓库试点备选**：专用 bot 账号的 GitHub fine-grained PAT（`contents: write`、`pull_requests: write`、`issues: write`、`statuses: read`、`actions: read`、`metadata: read`，无 `workflow` 写权限），放到环境变量 `STEWARD_GITHUB_TOKEN`（或 `file:` 文件），并由 `steward doctor` 对每个试点仓库实测 `GET /commits/{head}/check-runs` 返回 200（若返回 403 则必须改用 `github_app` 或专用 bot classic PAT）。

### 2.2 Steward 机器配置

```yaml
providers:
  - name: github
    type: github
    url: https://github.com
    auth_type: token               # 公开试点可用 fine-grained PAT；私有仓库请改用 github_app
    token: env:STEWARD_GITHUB_TOKEN
repos:
  - url: https://github.com/openstor/openstor
    provider: github
    language: go
    mode: observe
    required_checks: [test]        # 按仓库实际 required check 名称填写；切 draft-pr 前必须非空
    approval_gated_checks: []      # 保护环境/审批部署 job 名称或 glob（不可与 required_checks 重叠）
    review: true
    allowed_authors: [duanhongyi]  # 非 fork 人类作者；steward/ 分支还要求本地 ticket + head == 最近 Steward-published/adopted head
    slop_gate: ddslop
    security: { ecosystem: go, feeds: [osv] }
  # 其余 4 个仓库先 observe
```

另需在 `agent` 配置中设置 `runtime: pi-rpc`、`sandbox: podman`、`image: <pinned-image-digest>` 和 `model_proxy_url`。确认 podman 沙箱可用（独立低权限 UID、无 daemon secrets、限制网络出口），daemon 侧模型代理只向 worker 发放带请求/token 预算的短期代理 token。`process` 不用于真实试点。

试点仓库的 `steward/*` 分支和 Draft PR 只能运行无 secrets 的检查，且仓库默认 **Workflow permissions 必须设为只读**（禁止 `GITHUB_TOKEN` 写仓库/tag/label/approve PR）；需要 secrets 的 job 必须配置人工审批（GitHub Environments 等）并列入 `approval_gated_checks`，不能在 agent push 后自动拿到。

确认 `egress_proxy.model_upstream_token` 已在 daemon 环境配置，且 `steward doctor` 能通过 `check-runs` 读取校验、default workflow permissions 校验、`pi --help` 启动参数校验并启动临时代理完成 Pi RPC 冒烟检查（无需在宿主机登录 Pi），然后：

```bash
steward validate-config --config ~/.config/steward/config.yaml
steward db migrate --config ~/.config/steward/config.yaml
steward doctor --config ~/.config/steward/config.yaml
```

### 2.3 Labels、分支与 Tag 保护

- 按 `docs/runbooks/onboarding-repo.md` 创建 labels；注意 `steward:ready` / `steward:reply` 仅认具备仓库写权限的维护者贴标；
- 确认每个试点仓库默认分支有 branch protection、required checks，且 release tag（如 `v*`）已启用 tag protection / rulesets；
- 确认 GitHub Actions 默认 `Workflow permissions` 为 Read-only；
- 确认现有 CI 在 `pull_request` 事件触发且**不会跳过 Draft PR**（例如未加 `if: !github.event.pull_request.draft`；openstor 的 workflow 通常是 `pull_request`，所以 Steward 创建 Draft PR 后 CI 才会跑；在 PR 创建前，仅 push 分支不会触发这些检查）。

## 3. 运行顺序

### 3.1 Observe（1–2 天）

- 5 个仓库均 `mode: observe`；
- 运行 `steward run --once`（或 `steward scan --once --kind issue/review/ready`），确认扫描结果；
- 确认没有任何分支、PR、评论、label 写入；
- 给 `openstor/openstor` 一个测试 issue 打 `steward:reply` 或 `steward:ready`，observe 模式只记录。

### 3.2 Draft-PR + 回复 + 评审（第 1 周）

先运行并通过 `pytest -q`（含 `tests/test_adversarial.py`），并在部署机运行 `STEWARD_RUN_SANDBOX_TESTS=1 pytest tests/integration/test_real_git_podman.py`，确认真实安全、幂等、崩溃恢复和 provider fixture 全部通过，再把 `openstor/openstor`、`openstor-kits` 改为 `mode: draft-pr`：

1. **自动回复**：给一个 issue 打 `steward:reply` → Pi 读取 issue/comments → 在 issue 评论回复 → 加 `steward:replied`、去掉 `steward:reply`。
2. **Issue→Draft PR**：给一个明确 issue（如 #10–#13 之一）打 `steward:ready` → Pi 改代码 → 推送 `steward/issue-<n>-<ts>` 分支并创建 Draft PR → GitHub Actions 自动触发。
3. **CI 修复循环**：若 CI 失败 → Steward 读 `get_check_log`（GitHub Actions job log，截断）→ Pi 在同一分支修复并 push（同一 PR 的 synchronize 触发 CI）→ 最多 3 次；无新提交/超限 → `steward:needs-human`。
4. **Ready 转换**：CI 全绿且 checks 非空 → Steward 将 Draft PR 标记 Ready for review（仅一次）。
5. **PR 评审**：Ready 的非 draft PR（`steward/` 分支或 `allowed_authors` 中的非 fork 人类作者）由 Pi reviewer 在只读沙箱中读取 diff/comments → 输出结构化 JSON → 发布 review（`comment` 或 `request_changes`，**绝不 approve**）；同一 head SHA 只评审一次，其他/fork PR 不自动评审。
6. 人工 review/合并。

### 3.3 第 2 周扩量

- 逐步把其余 openstor 仓库切到 `draft-pr`；
- 在 Go 仓库上用 ddslop 做 janitor 候选分析（Steward 本地分析，结果交给 Pi 提小 PR，CI 仍由 GitHub Actions 跑）；
- 记录指标，确认无误后考虑 janitor/security 定时任务。

## 4. 验收标准

- [ ] observe 零写入，扫描结果符合预期；
- [ ] 至少 1 次 issue→Draft PR→GitHub Actions→Ready→review 全流程完成并人工合并；
- [ ] 至少 1 次 CI 失败被修复循环处理，且不超过 3 次；
- [ ] 至少 1 次 issue 自动回复（`steward:reply` → `steward:replied`）；
- [ ] 至少 1 个 PR 得到结构化 review，未出现 approve/merge；
- [ ] 无保护路径/默认分支写入；无 token 泄露；
- [ ] Steward 机器没有运行仓库 CI（所有检查来自 GitHub Actions）。

## 5. 度量（每周）

| 指标 | 说明 |
|---|---|
| 扫描任务 / 产出 PR 数 | 日志/SQLite |
| PR 接受率 | merged vs closed |
| CI 修复成功率 | 修复后转绿比例 |
| 误修复率 | 被关闭/回退比例 |
| `needs-human` 比例 | label 统计 |
| 评审 comment 数量/接受度 | review 输出 |
| 人工时间 / token 成本 | 估算 |

## 6. 回滚

- 仓库改回 `mode: observe` 或从 `repos` 移除并重启；
- 在途 issue/PR 加 `steward:needs-human` 或 `steward:skip`；
- 停止 Steward service；轮换 token。
