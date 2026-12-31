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
- ウェブサイトチュートリアル（インストール、設定、検証、運用、トラブルシューティング）：<https://omagents.github.io/topics/ja-steward/>
- 設計仕様：`docs/specs/2026-12-27-steward-design.md`
- 実装計画：`docs/plans/2026-12-27-steward-implementation.md`
- デプロイ手順：`docs/runbooks/deployment.md`
- リポジトリ導入チェックリスト：`docs/runbooks/onboarding-repo.md`
- openstor パイロット：`docs/runbooks/pilot-openstor.md`
- drycc の前提条件とローカルデプロイ：`docs/runbooks/drycc-local.md`
- Retro / 自己改善：`docs/runbooks/retro-and-evolution.md`
- リリース受け入れと公開手順：`docs/runbooks/release.md`

## デプロイ

Steward は**単一のコンテナイメージ** `ghcr.io/omagents/steward` として配布され、信頼できる daemon（Python 3.12 + steward + rootless Podman + Git、uid 10001）と信頼できない worker（Node + Pi + Git + `socat` + egress forwarder。イメージのデフォルト entrypoint）の 2 つの役割を担います。daemon は自身のコンテナ内で動作し、**daemon コンテナ内のネストされた rootless Podman** で worker を起動します（設計仕様のオプション B）。デプロイ方法は Helm chart または docker compose のみです。systemd unit はなく、`pip install` は開発者ワークフローでありデプロイ方法ではありません。

### 1. 前提条件

- pod/コンテナを**特権モード（privileged）**とユーザー名前空間付きで実行できる Kubernetes クラスター（Helm）または Docker ホスト（compose）。ネストされた rootless Podman は worker ごとに新しい procfs/sysfs をマウントしますが、カーネルがそれを許可するのは daemon コンテナ自身の `/proc` と `/sys` が完全に可視な場合だけです。コンテナランタイムがデフォルトで `/proc` 配下にマウントするマスク済み/読み取り専用パスがあると、マウントは失敗します（`operation not permitted`）。そのため chart と compose ファイルは daemon コンテナを `privileged: true` で実行しますが、daemon **プロセス**自体は引き続き非特権の uid/gid 10001 で動作します。
- daemon から `ghcr.io` へのレジストリ通信。`/var/lib/steward` ボリュームを事前に用意していない限り、初回使用時に worker イメージをネストされたコンテナストレージへ pull するために必要です。
- `/var/lib/steward` 用の永続ボリューム（状態データベース、チケット、メモリ、worker ストレージ）。chart はデフォルトで 10Gi の PVC を作成し、compose は名前付きボリューム `steward-data` を使用します。

### 2. イメージ

`ghcr.io/omagents/steward`: `:canary` は `main` を追跡し、push のたびに公開されます（最新リリース `v0.3.0` を公開済み）。リリース（git tag `v*`）では `:<version>` と `:latest`、および chart `ghcr.io/omagents/charts/steward:<version>` が公開され、chart がビルドされるのはリリース時のみです。本番環境では `agent.image`（worker イメージ。daemon と同じアーティファクト）を digest で固定します: `ghcr.io/omagents/steward@sha256:...`。

### 3. ワンラインインストーラー（docker compose）

[`deploy/install.sh`](https://github.com/omagents/steward/blob/main/deploy/install.sh) は、デフォルトで `observe` モードの Steward を起動します。このモードはプロバイダーから読み取るだけで、リポジトリに書き込むことはありません。`steward.yaml` と `docker-compose.yaml` をレンダリングし、secret を表示せずに `0600` モードで `.env` を書き込み、設定を検証してイメージを pull し、`steward db migrate` を実行し、`up -d` で daemon を起動し、`steward doctor` を実行します。再実行も安全です。

```bash
STEWARD_REPO_URL=... STEWARD_REPO_TOKEN=... STEWARD_MODEL_API_KEY=... curl -fsSL https://raw.githubusercontent.com/omagents/steward/main/deploy/install.sh | bash
```

必須: `STEWARD_REPO_URL`（1 つ以上のリポジトリ URL、スペース区切り）、`STEWARD_REPO_TOKEN`、`STEWARD_MODEL_API_KEY`。対話入力はありません。デフォルト: `STEWARD_MODE=observe`、`STEWARD_PROVIDER=github`、`STEWARD_IMAGE=ghcr.io/omagents/steward:canary`、`STEWARD_INSTALL_DIR=./steward`。書き込みを許可するには、必須変数に加えて `STEWARD_MODE=draft-pr STEWARD_REQUIRED_CHECKS=<check names>`（パスする必要があるプラットフォーム CI のチェック名）を指定して再実行し、pilot go/no-go チェックリスト（`docs/runbooks/pilot-openstor.md`）を完了してください。以下の Helm と docker compose の手順は手動の代替手段です。

### 4. Helm でインストール

```bash
helm upgrade --install steward oci://ghcr.io/omagents/charts/steward --version <v> -f values.yaml
kubectl exec deploy/steward -c steward -- steward doctor --config /etc/steward/steward.yaml
```

最小限の `values.yaml`（デフォルト値は `charts/steward/values.yaml`）:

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

`config` はそのまま ConfigMap としてレンダリングされ、`/etc/steward/steward.yaml` にマウントされます。`secrets`（または `existingSecret`）はコンテナ環境変数として注入され、`config` 内の `env:NAME` 参照がそれを解決します。chart は起動のたびに initContainer で `steward db migrate` を実行し、レプリカを 1 つだけ（`Recreate`）デプロイして、PVC を `/var/lib/steward` にマウントします。

### 5. docker compose でインストール

```bash
cp deploy/compose/docker-compose.yaml .     # 本番環境ではイメージの digest を固定してください
# ./steward.yaml（下の「最小構成例」を参照）と、env:NAME が参照するシークレットを含む .env を作成
docker compose up -d
docker compose exec steward steward db migrate --config /etc/steward/steward.yaml
docker compose exec steward steward doctor --config /etc/steward/steward.yaml
```

compose ファイルは `./steward.yaml` を `/etc/steward/steward.yaml` に読み取り専用でマウントし、`.env` からシークレットを読み込み（`env:NAME` 参照用）、コンテナを `privileged: true` で実行し、状態を `steward-data` ボリュームの `/var/lib/steward` に保存します。compose には initContainer がないため、`doctor` の前に `steward db migrate` を一度実行してください（実行中の daemon が一時的に書き込みロックを保持している場合は再試行します）。

### 6. アップグレードとロールバック

- **Helm:** chart の `--version`（と `image.tag`）を上げて `helm upgrade --install` を再実行します。ロールバックは `helm history steward` と `helm rollback steward <revision>` で行います。`db-migrate` initContainer は起動のたびに実行されます。
- **docker compose:** `image:` を新しい digest 固定のリリースに変更して `docker compose up -d` を実行します。ロールバックは前のイメージ digest に戻してもう一度 `docker compose up -d` を実行します。アップグレード後には `steward db migrate` を実行してください。
- worker イメージ（`agent.image`）は、新しい digest または前の digest を指すことでアップグレード/ロールバックします。

完全な設定、運用、トラブルシューティングはウェブサイトのチュートリアルを参照してください: <https://omagents.github.io/topics/ja-steward/>。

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
  image: ghcr.io/omagents/steward@sha256:<digest>  # the delivery image itself (daemon + worker roles); pin the digest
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

### ステータスレポートの出力先

Steward は専用のステータスリポジトリで、運用者向けのステータス issue を最新に保つことができます。レポートは一方向の出力です。Steward は概要 issue を 1 つ書き換え、人手が必要な項目ごとに追跡 issue を 1 つ作成します。コメントやコマンドを読み返すことはありません。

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

- `status_reports` の別名は provider の**名前**で指定します（provider タイプで指定する `dependency_bots` とは異なります）。すべての別名は少なくとも 1 つのリポジトリから参照される必要があり、参照されない別名は読み込み時に拒否されます。
- ステータスリポジトリは許可リストにある `draft-pr` リポジトリである必要があります。worker の安全性要件（`required_checks`、`agent.sandbox: podman`）は適用されず、保守設定（`review`、`janitor`、`security.ecosystem`、`dependency_review`）を持ってはいけません。
- 閲覧者ポリシー：ステータスリポジトリの閲覧範囲は、そこへ報告するどのリポジトリよりも厳しいか同等でなければなりません。レポートにはリポジトリ名、ticket の種類と状態、リンク、無害化されたタイトルと理由が含まれ、秘密情報は含まれません。
- 動作：概要の書き換えは報告対象の状態が変化した場合のみで、`min_interval_seconds` ごとに最大 1 回です。追跡 issue のタイトルは `[needs human] ...` で、項目が人手を必要としなくなると閉じられ、人が閉じた後は再び開かれません。`steward status [--alias <name>] [--json]` はレポートを読み取り専用で表示し、`steward doctor` は各別名と概要 issue の状態を一覧します。
- 任意のチャット webhook：`status_reports.<alias>.webhook` は状態変化（`overview`、`track_open`、`track_close`）ごとに Slack 互換（デフォルト `format: slack`）または汎用 JSON エンドポイントへ 1 件のメッセージを投稿します。イベントは最大 1 回だけ配信され、人が閉じた issue では送信されません。ペイロードはリポジトリキー、件数、リンク、クローズ理由のみを含み、issue タイトルや ticket の理由は含みません。URL はシークレットとして扱い（`env:`/`file:` を推奨、非 loopback は HTTPS、リダイレクト不追従、タイムアウト 10 秒）、呼び出すのは daemon のみです。閲覧者ポリシーはチャットチャネルにも適用されます。

## ステータス

MVP ランタイムは本リポジトリに実装されており、push のたびに CI で検証されています。Python 3.12 と 3.13 で PostgreSQL を使ったユニット/契約テスト、配布イメージを使った実際の rootless-podman サンドボックステスト、使い捨ての Gitea 1.22.6 と GitLab CE 17.5.2 に対する実際のプロバイダー E2E、kind ベースの Helm chart E2E です。デプロイは Helm chart または docker compose の**み**でサポートされます（systemd unit はありません。`pip install` は開発者ワークフローです）。本番の `draft-pr` 書き込みには、敵対的受入テストスイートとパイロット go/no-go チェックリスト（`docs/runbooks/pilot-openstor.md`）の通過が引き続き必要です。最新の公開リリースは `v0.3.0` です（最初のリリースは `v0.1.0`）。`:latest` はリリースに追従し、`:canary` は `main` を追跡します。

## ライセンス

MIT — [LICENSE](LICENSE) を参照してください。
