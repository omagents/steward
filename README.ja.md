# Steward

[English](README.md) | [简体中文](README.zh-cn.md) | [日本語](README.ja.md) | [한국어](README.ko.md) | [Türkçe](README.tr.md)

Steward はセルフホスト型のマルチリポジトリ保守エージェントです。1 台のマシンにデプロイし、GitHub / Gitea / GitLab の URL、種類、token、リポジトリの許可リストを設定すると、以下を自動で処理します：

- Issue → ブランチ + Draft PR/MR
- Issue への自動返信 / triage（`steward:reply` ラベル）
- プラットフォーム CI の失敗 → CI ログを読み取り → Pi が修正 → 同じブランチへ push（試行回数に上限あり）
- プラットフォーム CI がすべて green → Ready for review に変更
- PR/MR レビュー（構造化された findings + verdict。人間による approve/merge の代わりにはならず、信頼できる作者/ブランチのみ対象で fork は除外）
- セキュリティ更新（Renovate / Dependabot / patchbot などと連携）
- 定期的な小規模リファクタリング / anti-slop クリーンアップ（ddslop など）
- Retro 学習と prompts/docs の自己改善提案（評価ゲート付き。メモリは人間の承認が必要）

**重要な原則：Steward はリポジトリ CI を統合も実行もしません。** ブランチを push して Draft PR を作成するだけです。CI は Git プラットフォーム標準の仕組み（GitHub Actions / GitLab CI / Gitea Actions）で実行され、Steward はプラットフォーム API から check/pipeline の結果と失敗ログのみを読み取ります。

## ドキュメント

- ウェブサイト概要：<https://omagents.github.io/topics/ja-steward/>
- 設計仕様：`docs/specs/2026-12-27-steward-design.md`
- 実装計画：`docs/plans/2026-12-27-steward-implementation.md`
- デプロイ手順：`docs/runbooks/deployment.md`
- リポジトリ導入チェックリスト：`docs/runbooks/onboarding-repo.md`
- openstor パイロット：`docs/runbooks/pilot-openstor.md`
- drycc の前提条件とローカルデプロイ：`docs/runbooks/drycc-local.md`
- Retro / 自己改善：`docs/runbooks/retro-and-evolution.md`

## 最小構成例

```yaml
version: 1
server:
  state_dir: ~/.local/state/steward
  poll_interval_seconds: 60

storage:
  backend: sqlite              # sqlite（デフォルト）または postgres
  sqlite_path: ~/.local/state/steward/state.db
  postgres_dsn: env:STEWARD_DATABASE_URL   # backend=postgres の場合に使用

providers:
  - name: github
    type: github
    url: https://github.com
    auth_type: token               # 公開リポジトリは fine-grained PAT 可。私有リポジトリは github_app（推奨）または専用 bot の classic PAT が必要
    token: env:STEWARD_GITHUB_TOKEN
  - name: gitea
    type: gitea
    url: https://gitea.example.com
    token: env:STEWARD_GITEA_TOKEN
    wip_prefixes: ["WIP: ", "[WIP] "]  # サーバー側の WORK_IN_PROGRESS_PREFIXES と一致させる
  - name: gitlab
    type: gitlab
    url: https://gitlab.example.com
    token: env:STEWARD_GITLAB_TOKEN

agent:
  runtime: pi-rpc
  sandbox: podman        # すべての draft-pr 書き込みはサンドボックス必須。process は observe/テスト専用
  image: <pinned-image-digest>
  provider: openai
  api_protocol: openai-responses  # または openai-completions / anthropic-messages
  model: gpt-5.4
  model_proxy_url: http://127.0.0.1:18765  # コンテナ内 forwarder のルート。/v1 は provider パスが 1 回だけ付加
  # ソケット設定は下の egress_proxy.socket_path のみ（proxy_socket は別に設けない）
  proxy_token_ttl_seconds: 3600  # worker は短期プロキシ token のみを受け取り、実際のモデル key は受け取らない
  timeout_seconds: 3600

egress_proxy:
  socket_path: ~/.local/state/steward/run/egress.sock  # daemon が作成。親ディレクトリ 0750、socket 0660、マッピング済みコンテナ UID/GID に付与（podman unshare または setfacl）
  model_upstream_url: https://api.openai.com  # origin のみ、/v1 を重複させない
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
  allowed_routes: [model, osv]  # 推論と OSV のみ。非推論エンドポイントは拒否

repos:
  - url: https://github.com/openstor/openstor
    provider: github
    language: go
    mode: draft-pr        # まず observe で観察してから draft-pr
    required_checks: [test]       # draft-pr はデフォルトで非空の required_checks を要求
    approval_gated_checks: []     # 人間承認が必要なデプロイ/secret job 名（required_checks と重複不可）
    review: true          # デフォルト false。steward ブランチと allowed_authors の非 fork PR のみ
    allowed_authors: [duanhongyi]
    janitor: false
```

## プロジェクトの状態と実装

このリポジトリには現在、承認済みの設計仕様、実装計画、運用手順が含まれています。ランタイムコードはまだ実装されていません。実装は `docs/plans/2026-12-27-steward-implementation.md` の **Task 1** から開始します。デプロイ手順は `docs/runbooks/deployment.md` を参照してください。

## ライセンス

MIT — [LICENSE](LICENSE) を参照してください。

## ステータス

本リポジトリには MVP のランタイム、CLI、プロバイダーアダプター、SQLite/PostgreSQL ストア、Publisher、サンドボックス化された Pi RPC ワーカー、プロンプト/メモリ層、retro フロー、安全性テストが実装されています。本番の `draft-pr` 書き込みには、敵対的受入テストスイートとパイロット go/no-go チェックリストの通過が引き続き必要です。
