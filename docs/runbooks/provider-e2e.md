# Provider live E2E runbook

本页描述如何使用**一次性服务与一次性仓库**运行 Steward provider 适配器的真实 E2E。覆盖 Gitea、GitLab CE（含真实 shell runner pipeline）和 GitHub（含真实 Actions 与日志读取）。它不是 unit-test fixture，也不替代 `pytest -q` 的离线契约测试。

## 安全边界

- 只使用专用一次性实例和专用测试仓库；禁止指向生产项目。
- 服务只绑定 `127.0.0.1`；Gitea 为 `13000`，GitLab 为 `18080`。
- token 只写入本机 `0600` 临时 env 文件，不能写入 Git remote、日志或测试报告。
- harness 会真实创建 issue、label、branch、PR/MR、comment/review 和 CI job；不会自动删除仓库，便于审计。
- 默认全部跳过。只有显式设置 `STEWARD_RUN_PROVIDER_E2E=1` 的 pytest live suite 才会运行。

## 验证内容

`tests/e2e/live_provider_smoke.py` 对每个 provider 执行：

1. 创建 issue，并由独立 writer（GitHub 为 token 用户自己，验证 self-bot 拒绝规则）应用授权 label。
2. 真实 Git HTTPS push 一个 `steward/e2e-*` 分支。
3. 创建 Draft PR/MR，验证 `is_fork=false`、head 和 raw diff。
4. 运行或设置真实 CI：
   - Gitea：通过 API 创建 commit status；
   - GitLab：由本地 shell runner 执行 pipeline；
   - GitHub：由 GitHub Actions 执行 workflow，并用 `gh run watch --exit-status` 验证。
5. 提交带确定性 marker 的 review，验证 recovery 读取。
6. 执行 Draft → Ready 转换并回读。

## Gitea 部署

当前验证版本：`1.22.6`。

```bash
podman run -d --name steward-e2e-gitea \
  --label steward.e2e=true \
  -p 127.0.0.1:13000:3000 \
  -e GITEA__server__ROOT_URL=http://127.0.0.1:13000/ \
  -e GITEA__server__HTTP_PORT=3000 \
  -e GITEA__service__DISABLE_REGISTRATION=true \
  -e GITEA__ssh__DISABLE_SSH=true \
  -v "$HOME/.local/state/steward-e2e/gitea:/data" \
  docker.io/gitea/gitea:1.22.6
```

首次安装必须 `POST /`，不是 `/install`。表单字段使用 `repo_root_path`、`lfs_root_path`、`log_root_path`（下划线结尾是 `_path`）。安装后：

- 创建 admin token（`write:admin,write:repository,write:issue`）。
- 创建独立 writer 用户和 writer token（`write:repository,write:issue`）。
- 创建私有测试仓库并把 writer 加为 `write` collaborator。
- 创建私有状态仓库 `steward-e2e-status`（`STEWARD_E2E_GITEA_STATUS_REPO`），供状态报告 E2E 使用（`run_gitea_status_report`：概览创建/空闲不写/变更重写、needs_human 阻塞、重置关闭追踪、人工关闭不复开、崩溃恢复收养已有 issue）。
- 用 writer 应用 `steward:ready`；admin/bot 自己的 label 必须被授权逻辑拒绝。

环境变量：

```bash
export STEWARD_E2E_GITEA_URL=http://127.0.0.1:13000
export STEWARD_E2E_GITEA_REPO=steward-e2e-admin/steward-e2e
export STEWARD_E2E_GITEA_TOKEN=<admin-token>
export STEWARD_E2E_GITEA_WRITER_TOKEN=<writer-token>
```

注意：普通 issue 在此版本会返回 `"pull_request": null`，不能按字段存在与否过滤；只有非 null 才是 PR。

## GitLab CE 与 runner

当前验证版本：GitLab CE `17.5.2`、GitLab Runner `17.5.2`。

```bash
podman run -d --name steward-e2e-gitlab \
  --label steward.e2e=true \
  --hostname gitlab-e2e.local --shm-size 256m \
  -p 127.0.0.1:18080:80 \
  -e GITLAB_ROOT_PASSWORD='<local-only-password>' \
  -e "GITLAB_OMNIBUS_CONFIG=external_url 'http://127.0.0.1:18080'; nginx['listen_port']=80; gitlab_rails['gitlab_shell_ssh_port']=2222; prometheus['enable']=false;" \
  -v "$HOME/.local/state/steward-e2e/gitlab/config:/etc/gitlab" \
  -v "$HOME/.local/state/steward-e2e/gitlab/logs:/var/log/gitlab" \
  -v "$HOME/.local/state/steward-e2e/gitlab/data:/var/opt/gitlab" \
  docker.io/gitlab/gitlab-ce:17.5.2-ce.0
```

使用 `gitlab-rails runner` 或 admin API 创建：

- root `api` token；
- writer 用户与 writer `api` token；
- 私有 group/project；
- writer 为 project Developer（`access_level=30`）。

注册本地 shell runner，并确保 runner 的 `run_untagged=true`（runner 数据库记录也必须更新，否则 untagged job 会永久 pending）。runner 通过 `podman logs -f steward-e2e-gitlab-runner` 观察实际 job 完成，harness 在 push 前分配预期的 next job id，避免 pipeline 注册竞态。

环境变量：

```bash
export STEWARD_E2E_GITLAB_URL=http://127.0.0.1:18080
export STEWARD_E2E_GITLAB_REPO=e2e-group/steward-e2e
export STEWARD_E2E_GITLAB_TOKEN=<root-api-token>
export STEWARD_E2E_GITLAB_WRITER_TOKEN=<writer-api-token>
```

注意：此部署的 `/merge_requests/:iid/diffs?per_page=100` 会返回 500，默认 `per_page=20` 正常；适配器固定使用 20 并分页。MR 创建后 diff 也可能短暂 500，harness 使用有界 retry 等待生成。

## GitHub 私有测试仓库

当前验证仓库：`duanhongyi/steward-e2e-20261228`（private，专用一次性仓库）。不要换成生产仓库。

```bash
gh repo create duanhongyi/steward-e2e-20261228 --private \
  --description 'Disposable Steward provider E2E validation'
export STEWARD_E2E_GITHUB_REPO=duanhongyi/steward-e2e-20261228
export GITHUB_TOKEN=<repo-scoped-token>
```

harness 在测试分支加入只读 workflow，并用 `gh run watch` 等待成功；还验证 Actions job log 经预签名 URL 重定向读取且不转发 Authorization/Cookie。

## 执行

```bash
# 全部三家
STEWARD_E2E_PROVIDERS=gitea,gitlab,github \
PYTHONPATH=src .omagents/venv/bin/python tests/e2e/live_provider_smoke.py

# 或只运行某一家
STEWARD_E2E_PROVIDERS=gitea PYTHONPATH=src .omagents/venv/bin/python tests/e2e/live_provider_smoke.py

# pytest live suite（需要所有对应 env；未配置者跳过）
STEWARD_RUN_PROVIDER_E2E=1 .omagents/venv/bin/python -m pytest tests/e2e/test_live_providers.py -q
```

成功输出形如：

```json
{"ok": true, "results": [{"provider": "gitea", "checks": "pass"}]}
```

## 在 GitHub Actions 中运行

`.github/workflows/ci.yml` 把上述流程拆成独立作业，provisioning 脚本在 `tests/e2e/ci/`：

| 作业 | 触发 | 内容 | 需要准备 |
|---|---|---|---|
| `test` | push / PR / 定时 / 手动 | 离线单元与契约测试，Python 3.12 与 3.13，PostgreSQL 16 service 容器 | 无 |
| `image` | 同上 | 构建单一交付镜像 `containers/Containerfile`（daemon 与 worker 同一工件），冒烟两个角色并保存为构件；push main 时推送 `ghcr.io/omagents/steward:canary` | 无 |
| `sandbox` | 同上 | 以 worker 角色运行该交付镜像，执行真实 rootless podman 集成测试 | 无 |
| `e2e-gitea` | 同上 | Gitea 1.22.6 service 容器 + `provision-gitea.sh`（安装表单、admin/writer 用户与令牌、私有仓库、状态仓库与协作者），然后运行 Gitea 腿（含状态报告 E2E） | 无 |
| `e2e-gitlab` | **非 PR**（push main / 定时 / 手动） | `docker-compose.gitlab.yaml` 拉起 GitLab CE 17.5.2 与带 git 的 shell runner；`provision-gitlab.sh` 通过 API 创建 root/writer 令牌、group/project、runner（`run_untagged=true`） | 无 |
| `e2e-github` | **非 PR** | 真实 GitHub 腿 | 仓库 secret `STEWARD_E2E_GITHUB_TOKEN`（仅限专用测试仓库的 PAT）+ 仓库变量 `STEWARD_E2E_GITHUB_REPO`（专用私有测试仓库，如 `duanhongyi/steward-e2e-20261228`）；未配置时该作业会以警告跳过 |

两条非 PR 作业的原因是设计规范不变量 11：带 secret 的作业绝不暴露给 `steward/*` 分支或 bot 作者的 PR 运行；GitLab 腿因镜像体积与启动时间也只在这些事件运行。

本地复现某个作业（例如 Gitea）：

```bash
podman run -d --rm --name steward-ci-gitea -p 127.0.0.1:3000:3000 \
  -e GITEA__server__ROOT_URL=http://127.0.0.1:3000/ -e GITEA__server__HTTP_PORT=3000 \
  -e GITEA__service__DISABLE_REGISTRATION=true -e GITEA__ssh__DISABLE_SSH=true \
  docker.io/gitea/gitea:1.22.6
tests/e2e/ci/provision-gitea.sh > /tmp/gitea.env
set -a && . /tmp/gitea.env && set +a
STEWARD_RUN_PROVIDER_E2E=1 PYTHONPATH=src python -m pytest tests/e2e/test_live_providers.py -q -k gitea
```

任何失败都必须视为 go/no-go 阻断，不得通过修改测试来隐藏 provider 协议差异。

## 清理

服务和仓库默认保留用于审计。删除 GitHub 测试仓库或销毁 Gitea/GitLab 数据卷属于破坏性操作，必须由操作者单独明确授权后执行；测试 harness 不自动执行清理。
