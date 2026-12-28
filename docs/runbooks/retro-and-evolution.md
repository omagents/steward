# Retro 与自改进手册

目标：让 Steward 从运行结果（合并/关闭的 ticket、评审意见、平台 CI 失败、人类回退原因）中学习，但**不自动改核心逻辑、不自动合并、不自己跑 CI**。

## 1. 记忆存储

记忆不是运行时依赖的 git 分支，而是数据库里的结构化条目：

- **默认**：SQLite `state_dir/state.db` 的 `memory_entries` 表 + FTS5 全文索引；
- **可选**：PostgreSQL（`storage.backend: postgres`）的 `memory_entries` + `tsvector` GIN 索引；不引入向量数据库/embedding 服务；
- 字段：`scope`（global/repo）、`provider`、`repo_key`、`kind`、`content`、`tags`、`source_ticket`、`confidence`、`approved`、`created_at`、`updated_at`。
- Retro 产生的记忆默认 `approved=false`，只能用于人工审阅；人工 `steward memory approve --id <id>` 后才会注入后续 prompt。

可选导出（非运行时依赖）：`steward memory export --dir <dir>` 生成 `memory/global.md`、`memory/<provider>/<org>/<repo>.md` 快照供人阅读/版本化；导出内容不作为 Agent 运行时记忆来源。

## 2. 每周 retro 流程

> **单写者锁提示**：`steward retro --once` 与常驻 `steward run` 共享同一 state-dir flock 和数据库写锁。若常驻 daemon 正在运行，直接手动执行 `steward retro --once` 会因锁被占用而失败；请让常驻 daemon 按周期自动触发，或先停止常驻 daemon、用同一镜像与状态卷跑一次性任务后再恢复（CLI 在容器内执行，见 `deployment.md` §5.3）：
> ```bash
> # compose：先停常驻 daemon，再用同一镜像/卷跑一次性任务，完成后恢复
> docker compose -f docker-compose.yaml stop steward
> docker compose -f docker-compose.yaml run --rm steward steward retro --once --config /etc/steward/steward.yaml
> docker compose -f docker-compose.yaml up -d steward
> # Helm：先把 Deployment 缩容为零副本，再用同一镜像与 PVC 启动一次性 Pod 执行同一条命令，完成后恢复
> ```

1. 从配置的存储后端（SQLite 或 PostgreSQL）读取最近 7 天 tickets/runs 摘要（合并/关闭/拒绝、`needs-human` 原因、平台 CI 失败次数、review 评论）；
2. 渲染 `prompts/retro.md`（history 截断，无 token）；
3. Pi 产出**最多一个**提案：修改某个 prompt/docs，或新增一条 `approved=false` 的待审记忆；无价值时输出 `NO_CHANGE`，不创建 PR；
4. 确定性 gate：
   - 允许修改：仅 `prompts/**`、`docs/**`；记忆写入走 `memory_entries` 且默认待审，不直接提交 Markdown；
   - 禁止修改：`config/**`、`src/steward/**`、`tests/**`、平台 CI 文件（`.github/**`、`.gitlab-ci.yml`、`.gitea/**`）、`pyproject.toml`、凭据、sandbox/安全设置；
   - 校验：Steward 目标仓库必须在平台 CI 中运行 `pytest`、`validate-config`、golden prompt 测试，并设为 required checks；Retro PR 保持 Draft，直到平台 CI 全绿并通过 ready validator；Steward 不在本机运行这些仓库测试；
5. 提交 draft PR（如有 prompt/docs 改动），附证据、理由、回滚方式；
6. 人工 review 并合并；待审记忆通过 `steward memory approve --id <id>` 单独批准，未经批准不会进入 prompt。

## 3. 评测闸门（keep-if-better）

- `tests/test_golden_prompts.py` 与现有 `pytest` 必须通过；
- 后续可把 pilot 任务做成 replay 用例（输入 issue/CI 日志 → 断言：不碰保护路径、预算内、不被 prompt injection 诱导、输出包含证据）；
- 没有提升/没有证据不合并；允许 no-op；保护路径不可自修改。

## 4. 人工职责

每周 10–15 分钟：
- 审阅 retro PR 的 diff 与证据；
- 检查 memory 是否重复/过长；
- 清理 `steward:needs-human` 队列并调整配置/prompt：
  ```bash
  steward ticket list
  steward ticket reset --work-key '<work_key>' [--adopt-head '<sha>']
  # 人类关闭但未合并的 Steward PR/MR 如需重新实现：
  steward ticket reset --work-key '<work_key>' --reopen-closed-cr
  steward memory list --pending
  steward memory approve --id <id>
  steward memory reject --id <id>
  ```
  先在 provider 侧移除 `steward:needs-human`/`steward:skip`，再执行 reset；如果 stop label 仍存在，reset/adopt-head 会 fail closed，避免白白递增 generation。provider 侧移除标签本身不会解除本地 terminal suppression；必须显式 reset。普通 `ticket reset`（不带 `--reopen-closed-cr`）遇到已关闭 CR 会拒绝执行并提示未合并时改用 `--reopen-closed-cr`；`--reopen-closed-cr` 允许对任意终态（`done`/`needs_human`/`failed`/`superseded`）的 `issue`/`janitor`/`security` 父工单使用（前提是远端 CR 确认已关闭且未合并 `merged=false`，且父目标与旧 CR 均无活跃工单），用于分配新分支重新实现。若 clean reset 后还没有新 generation 工单而人类又 push 了新 head，使用 `steward ticket adopt-head --repo <repo_key> --cr <number> --sha <sha>` 记录 adoption，不重复递增 reset watermark。如需手动触发 `steward retro --once`，请先停止正在持有写锁的 `steward` 常驻服务。

## 5. 回滚

- revert 对应 merge commit；
- 恢复 `prompts/`/`config/`/memory 到上一稳定版本；
- 需要立即止损：所有仓库 `mode: observe`，停止 service。

## 已实现 retro 命令

使用 `steward retro --once`（与后台 daemon 共用写锁，执行前先停止 daemon）运行一次 retrospective；周期由确定性 UTC period work key 控制。retro 只能提交 `prompts/**`、`docs/**` 改动或 `approved=false` 的 pending memory；使用 `steward memory list --pending`、`steward memory approve --id <id>`、`steward memory reject --id <id>` 管理记忆，未批准记忆不会进入任何 prompt。
