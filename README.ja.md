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

### 依存関係更新の互換性レビュー

Steward は、Dependabot や Renovate などの bot アカウントが作成した依存関係アップグレードの変更リクエストをレビューできます。この機能はオプトインで、デフォルトでは無効です。リポジトリで有効にすると、Steward は作者が設定された bot リストに含まれる、open かつ未マージ、fork でない変更リクエストを選択し、依存関係の manifest と lockfile のみを変更する変更リクエストに対して、証拠に基づく `compatible` / `incompatible` / `unverifiable` の判定を下します。証拠は決定的なもの、すなわち daemon が実行するアライメントグループと engines / peer 依存の制約チェック、そして manifest と lockfile の diff です。リリースノートは証拠としては扱いません。

設定キー:

- `dependency_bots` —— bot 作者リストを最上位で一度だけ宣言し、各リポジトリから名前で参照します。bot のログイン名はプラットフォームごとに異なるため、各エイリアスはプロバイダーの**種類**（`github`、`gitea`、`gitlab`）ごとに分けます。参照するリポジトリのプロバイダー種類に対応するリストを持たないエイリアスは設定の読み込み時に失敗し、どのリポジトリからも参照されないエイリアスは無効な設定として拒否されます。
- `dependency_review.enabled` —— デフォルトは `false` です。有効にするには同じリポジトリで `review: true` が必要です。
- `dependency_review.authors` —— `dependency_bots` のエイリアス、または単一リポジトリ向けの空でない bot ログイン名のインラインリスト。
- `dependency_review.post_comment` —— デフォルトは `false` で、判定はローカルの ticket にのみ保存されます。`true` にすると、判定が 1 件のレビューコメントとして投稿されます。
- `dependency_review.groups` —— アライメントと制約のルール。各グループは `name`（リポジトリ内で一意）、`packages`（正確なパッケージ識別子。グロブ不可）、`require_aligned: true`（すべてのパッケージが変更された manifest 全体で 1 つのバージョンに解決される必要がある）、および省略可能な `engines`（engine キー → 同じグループ内のパッケージ）で構成されます。
- `dependency_review.max_manifest_paths`（デフォルト `20`）と `dependency_review.max_manifest_bytes`（デフォルト `1048576`）—— 変更された manifest パスがこの数を超えると分類を拒否し、manifest がこのバイト数を超えると読み取りを拒否します。

安全性: 判定は助言であり、変更リクエストを approve したり merge したりすることはありません。Steward は lockfile を作成せず、lockfile は変更リクエストに含まれて届きます。bot リストは `allowed_authors` とは別物です。`allowed_authors` は任意の diff の通常レビューを許可するものであり、bot アカウントを `allowed_authors` に追加しないでください。依存関係レビューは label を追加も削除もせず、fork および bot 以外の作者による変更リクエストがこのパスでレビューされることはありません。

## プロジェクトの状態と実装

このリポジトリには現在、承認済みの設計仕様、実装計画、運用手順が含まれています。ランタイムコードはまだ実装されていません。実装は `docs/plans/2026-12-27-steward-implementation.md` の **Task 1** から開始します。デプロイ手順は `docs/runbooks/deployment.md` を参照してください。

## ライセンス

MIT — [LICENSE](LICENSE) を参照してください。

## ステータス

本リポジトリには MVP のランタイム、CLI、プロバイダーアダプター、SQLite/PostgreSQL ストア、Publisher、サンドボックス化された Pi RPC ワーカー、プロンプト/メモリ層、retro フロー、安全性テストが実装されています。本番の `draft-pr` 書き込みには、敵対的受入テストスイートとパイロット go/no-go チェックリストの通過が引き続き必要です。
