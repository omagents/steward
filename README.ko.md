# Steward

[English](README.md) | [简体中文](README.zh-cn.md) | [日本語](README.ja.md) | [한국어](README.ko.md) | [Türkçe](README.tr.md)

Steward는 자체 호스팅 멀티 리포지토리 유지보수 에이전트입니다. 한 대의 머신에 배포하고 GitHub / Gitea / GitLab의 URL, 유형, token, 리포지토리 허용 목록을 구성하면 다음을 자동으로 처리합니다:

- Issue → 브랜치 + Draft PR/MR
- Issue 자동 응답 / triage (`steward:reply` 라벨)
- 플랫폼 CI 실패 → CI 로그 읽기 → Pi 수정 → 같은 브랜치로 push (시도 횟수 제한 있음)
- 플랫폼 CI 전체 green → Ready for review로 변경
- PR/MR 리뷰 (구조화된 findings + verdict, 사람의 approve/merge를 대체하지 않음, 신뢰할 수 있는 작성자/브랜치만, fork 제외)
- 보안 업데이트 (Renovate / Dependabot / patchbot 등과 연동)
- 주기적 소규모 리팩터링 / anti-slop 정리 (ddslop 등)
- Retro 학습 및 prompts/docs 자체 개선 제안 (평가 게이트 포함, 메모리는 사람의 승인 필요)

**중요한 원칙: Steward는 리포지토리 CI를 직접 통합하거나 실행하지 않습니다.** 브랜치를 push하고 Draft PR을 생성할 뿐입니다. CI는 전적으로 Git 플랫폼 기본 메커니즘(GitHub Actions / GitLab CI / Gitea Actions)으로 실행되며, Steward는 플랫폼 API를 통해 check/pipeline 결과와 실패 로그만 읽습니다.

## 문서

- 웹사이트 개요: <https://omagents.github.io/topics/ko-steward/>
- 웹사이트 튜토리얼(설치, 구성, 검증, 운영, 문제 해결): <https://omagents.github.io/topics/ko-steward/>
- 설계 사양: `docs/specs/2026-12-27-steward-design.md`
- 구현 계획: `docs/plans/2026-12-27-steward-implementation.md`
- 배포 런북: `docs/runbooks/deployment.md`
- 리포지토리 온보딩 체크리스트: `docs/runbooks/onboarding-repo.md`
- openstor 파일럿: `docs/runbooks/pilot-openstor.md`
- drycc 전제 조건과 로컬 배포: `docs/runbooks/drycc-local.md`
- Retro / 자체 개선: `docs/runbooks/retro-and-evolution.md`
- 릴리스 수용 및 게시 절차: `docs/runbooks/release.md`

## 배포

Steward는 **하나의 컨테이너 이미지** `ghcr.io/omagents/steward`로 배포되며, 신뢰할 수 있는 daemon(Python 3.12 + steward + rootless Podman + Git, uid 10001)과 신뢰할 수 없는 worker(Node + Pi + Git + `socat` + egress forwarder, 이미지의 기본 entrypoint) 역할을 모두 담당합니다. daemon은 자체 컨테이너 안에서 실행되고, **daemon 컨테이너 안에 중첩된 rootless Podman**으로 worker를 시작합니다(설계 사양 옵션 B). 배포 방법은 Helm chart 또는 docker compose뿐이며, systemd unit은 없고 `pip install`은 개발자 워크플로일 뿐 배포 방법이 아닙니다.

### 1. 사전 조건

- pod/컨테이너를 **특권 모드(privileged)**와 사용자 네임스페이스로 실행할 수 있는 Kubernetes 클러스터(Helm) 또는 Docker 호스트(compose). 중첩 rootless Podman은 worker마다 새로운 procfs/sysfs를 마운트하는데, 커널은 daemon 컨테이너 자체의 `/proc`와 `/sys`가 완전히 보일 때만 이를 허용합니다. 컨테이너 런타임이 기본적으로 `/proc` 아래에 마운트하는 마스크된/읽기 전용 경로가 있으면 마운트가 실패합니다(`operation not permitted`). 따라서 chart와 compose 파일은 daemon 컨테이너를 `privileged: true`로 실행하지만, daemon **프로세스** 자체는 여전히 비특권 uid/gid 10001로 실행됩니다.
- daemon에서 `ghcr.io`로의 레지스트리 접근. `/var/lib/steward` 볼륨을 미리 채워 두지 않은 경우, 처음 사용할 때 worker 이미지를 중첩 컨테이너 저장소로 pull하기 위해 필요합니다.
- `/var/lib/steward`용 영구 볼륨(상태 데이터베이스, 티켓, 메모리, worker 저장소). chart는 기본적으로 10Gi PVC를 만들고, compose는 이름 있는 볼륨 `steward-data`를 사용합니다.

### 2. 이미지

`ghcr.io/omagents/steward`: `:canary`는 `main`을 추적하며 push마다 공개됩니다(최신 릴리스 `v0.3.0` 공개됨). 릴리스(git tag `v*`)에서는 `:<version>`과 `:latest`, 그리고 chart `ghcr.io/omagents/charts/steward:<version>`이 공개되며, chart는 릴리스 시에만 빌드됩니다. 프로덕션에서는 `agent.image`(worker 이미지, daemon과 동일한 아티팩트)를 digest로 고정합니다: `ghcr.io/omagents/steward@sha256:...`.

### 3. 원라인 설치 스크립트 (docker compose)

[`deploy/install.sh`](https://github.com/omagents/steward/blob/main/deploy/install.sh)는 기본적으로 `observe` 모드로 Steward를 시작하며, 이 모드는 provider에서만 읽고 저장소에 절대 쓰지 않습니다. `steward.yaml`과 `docker-compose.yaml`을 렌더링하고, secret을 출력하지 않으면서 `.env`를 `0600` 모드로 작성하고, 구성을 검증하며, 이미지를 pull하고, `steward db migrate`를 실행하고, `up -d`로 daemon을 시작하고, `steward doctor`를 실행합니다. 다시 실행해도 안전합니다.

```bash
STEWARD_REPO_URL=... STEWARD_REPO_TOKEN=... STEWARD_MODEL_API_KEY=... curl -fsSL https://raw.githubusercontent.com/omagents/steward/main/deploy/install.sh | bash
```

필수: `STEWARD_REPO_URL`(하나 이상의 저장소 URL, 공백으로 구분), `STEWARD_REPO_TOKEN`, `STEWARD_MODEL_API_KEY`. 아무것도 입력을 요구하지 않습니다. 기본값: `STEWARD_MODE=observe`, `STEWARD_PROVIDER=github`, `STEWARD_IMAGE=ghcr.io/omagents/steward:canary`, `STEWARD_INSTALL_DIR=./steward`. 쓰기를 허용하려면 필수 변수에 더해 `STEWARD_MODE=draft-pr STEWARD_REQUIRED_CHECKS=<check names>`(통과해야 하는 플랫폼 CI 검사 이름)를 지정해 다시 실행하고, pilot go/no-go 체크리스트(`docs/runbooks/pilot-openstor.md`)를 통과하세요. 아래의 Helm과 docker compose 단계는 수동 대안입니다.

### 4. Helm으로 설치

```bash
helm upgrade --install steward oci://ghcr.io/omagents/charts/steward --version <v> -f values.yaml
kubectl exec deploy/steward -c steward -- steward doctor --config /etc/steward/steward.yaml
```

최소 `values.yaml`(기본값은 `charts/steward/values.yaml`):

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

`config`는 그대로 ConfigMap으로 렌더링되어 `/etc/steward/steward.yaml`에 마운트됩니다. `secrets`(또는 `existingSecret`)는 컨테이너 환경 변수로 주입되며, `config` 안의 `env:NAME` 참조가 이를 해석합니다. chart는 시작할 때마다 initContainer에서 `steward db migrate`를 실행하고, 레플리카를 하나만(`Recreate`) 배포하며, PVC를 `/var/lib/steward`에 마운트합니다.

### 5. docker compose로 설치

```bash
cp deploy/compose/docker-compose.yaml .     # 프로덕션에서는 이미지 digest를 고정하세요
# ./steward.yaml(아래 "최소 구성 예시" 참조)과 env:NAME이 참조하는 secret이 담긴 .env를 생성
docker compose up -d
docker compose exec steward steward db migrate --config /etc/steward/steward.yaml
docker compose exec steward steward doctor --config /etc/steward/steward.yaml
```

compose 파일은 `./steward.yaml`을 `/etc/steward/steward.yaml`에 읽기 전용으로 마운트하고, `.env`에서 secret을 읽어(`env:NAME` 참조용) 컨테이너를 `privileged: true`로 실행하며, 상태를 `steward-data` 볼륨의 `/var/lib/steward`에 저장합니다. compose에는 initContainer가 없으므로 `doctor` 전에 `steward db migrate`를 직접 한 번 실행하세요(실행 중인 daemon이 일시적으로 쓰기 잠금을 보유하고 있으면 다시 시도합니다).

### 6. 업그레이드와 롤백

- **Helm:** chart의 `--version`(과 `image.tag`)을 올린 뒤 `helm upgrade --install`을 다시 실행합니다. 롤백은 `helm history steward`와 `helm rollback steward <revision>`으로 합니다. `db-migrate` initContainer는 시작할 때마다 실행됩니다.
- **docker compose:** `image:`를 새 digest 고정 릴리스로 바꾸고 `docker compose up -d`를 실행합니다. 롤백은 이전 이미지 digest로 되돌린 뒤 `docker compose up -d`를 다시 실행합니다. 업그레이드 후에는 `steward db migrate`를 실행하세요.
- worker 이미지(`agent.image`)는 새 digest 또는 이전 digest를 가리키도록 바꿔 업그레이드하고 롤백합니다.

전체 구성, 운영, 문제 해결은 웹사이트 튜토리얼을 참고하세요: <https://omagents.github.io/topics/ko-steward/>.

## 최소 구성 예시

```yaml
version: 1
server:
  state_dir: ~/.local/state/steward
  poll_interval_seconds: 60

storage:
  backend: sqlite              # sqlite(기본) 또는 postgres
  sqlite_path: ~/.local/state/steward/state.db
  postgres_dsn: env:STEWARD_DATABASE_URL   # backend=postgres일 때 사용

providers:
  - name: github
    type: github
    url: https://github.com
    auth_type: token               # 공개 리포지토리는 fine-grained PAT 사용 가능. 비공개 리포지토리는 github_app(권장) 또는 전용 bot classic PAT 필요
    token: env:STEWARD_GITHUB_TOKEN
  - name: gitea
    type: gitea
    url: https://gitea.example.com
    token: env:STEWARD_GITEA_TOKEN
    wip_prefixes: ["WIP: ", "[WIP] "]  # 서버 측 WORK_IN_PROGRESS_PREFIXES와 일치
  - name: gitlab
    type: gitlab
    url: https://gitlab.example.com
    token: env:STEWARD_GITLAB_TOKEN

agent:
  runtime: pi-rpc
  sandbox: podman        # 모든 draft-pr 쓰기는 샌드박스가 필수. process는 observe/테스트 전용
  image: ghcr.io/omagents/steward@sha256:<digest>  # the delivery image itself (daemon + worker roles); pin the digest
  provider: openai
  api_protocol: openai-responses  # 또는 openai-completions / anthropic-messages
  model: gpt-5.4
  model_proxy_url: http://127.0.0.1:18765  # 컨테이너 내 forwarder 루트. /v1은 provider 경로가 한 번만 추가
  # 소켓 설정은 아래 egress_proxy.socket_path 하나뿐 (proxy_socket 별도 없음)
  proxy_token_ttl_seconds: 3600  # worker는 단기 프록시 token만 받고 실제 모델 key는 받지 않음
  timeout_seconds: 3600

egress_proxy:
  socket_path: ~/.local/state/steward/run/egress.sock  # daemon이 생성. 부모 디렉터리 0750, socket 0660, 매핑된 컨테이너 UID/GID에 부여(podman unshare 또는 setfacl)
  model_upstream_url: https://api.openai.com  # origin만, /v1 중복 금지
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
  allowed_routes: [model, osv]  # 추론과 OSV만. 비추론 엔드포인트는 거부

repos:
  - url: https://github.com/openstor/openstor
    provider: github
    language: go
    mode: draft-pr        # 먼저 observe로 관찰한 뒤 draft-pr로 전환
    required_checks: [test]       # draft-pr은 기본적으로 비어 있지 않은 required_checks 필요
    approval_gated_checks: []     # 수동 승인이 필요한 배포/secret job 이름(required_checks와 겹치면 안 됨)
    review: true          # 기본 false. steward 브랜치와 allowed_authors의 비 fork PR만
    allowed_authors: [duanhongyi]
    janitor: false
```

### 의존성 업데이트 호환성 리뷰

Steward는 Dependabot, Renovate 같은 bot 계정이 연 의존성 업그레이드 변경 요청을 리뷰할 수 있습니다. 이 기능은 옵트인이며 기본적으로 비활성화되어 있습니다. 리포지토리에서 활성화하면 Steward는 작성자가 설정된 bot 목록에 포함되고, 열려 있으며 병합되지 않았고 fork가 아닌 변경 요청을 선택해, 의존성 manifest와 lockfile만 변경하는 변경 요청에 대해 증거 기반의 `compatible` / `incompatible` / `unverifiable` 판정을 내립니다. 증거는 결정론적입니다. 즉 daemon이 수행하는 정렬 그룹과 engines / peer 의존성 제약 검사, 그리고 manifest와 lockfile diff입니다. 릴리스 노트는 증거로 사용하지 않습니다.

설정 키:

- `dependency_bots` —— bot 작성자 목록을 최상위에 한 번만 선언하고 각 리포지토리가 이름으로 참조합니다. bot 로그인 이름은 플랫폼마다 다르므로 각 별칭은 프로바이더 **유형**(`github`, `gitea`, `gitlab`)별로 구분합니다. 참조하는 리포지토리의 프로바이더 유형에 대한 목록이 없는 별칭은 설정 로드 시 실패하며, 어느 리포지토리도 참조하지 않는 별칭은 잘못된 설정으로 거부됩니다.
- `dependency_review.enabled` —— 기본값은 `false`입니다. 활성화하려면 같은 리포지토리에 `review: true`가 필요합니다.
- `dependency_review.authors` —— `dependency_bots`의 별칭 또는 단일 리포지토리 배포를 위한 비어 있지 않은 bot 로그인 인라인 목록.
- `dependency_review.post_comment` —— 기본값은 `false`이며 판정은 로컬 ticket에만 저장됩니다. `true`로 설정하면 판정이 리뷰 댓글 하나로 게시됩니다.
- `dependency_review.groups` —— 정렬 및 제약 규칙입니다. 각 그룹은 `name`(리포지토리 내 고유), `packages`(정확한 패키지 식별자, 글롭 불가), `require_aligned: true`(모든 패키지가 변경된 manifest 전체에서 하나의 버전으로 해결되어야 함), 그리고 선택적인 `engines`(engine 키 → 같은 그룹의 패키지) 매핑으로 구성됩니다.
- `dependency_review.max_manifest_paths`(기본값 `20`)와 `dependency_review.max_manifest_bytes`(기본값 `1048576`) —— 변경된 manifest 경로가 이 수를 넘으면 분류를 거부하고, manifest가 이 바이트 수를 넘으면 읽기를 거부합니다.

안전성: 판정은 참고용이며 변경 요청을 approve하거나 merge하지 않습니다. Steward는 lockfile을 직접 작성하지 않으며 lockfile은 변경 요청에 포함되어 들어옵니다. bot 목록은 `allowed_authors`와 별개입니다. `allowed_authors`는 임의의 diff에 대한 일반 리뷰를 권한을 부여하므로 bot 계정을 `allowed_authors`에 추가하지 마세요. 의존성 리뷰는 label을 추가하거나 제거하지 않으며, fork와 bot이 아닌 작성자의 변경 요청은 이 경로로 리뷰되지 않습니다.

### 상태 보고 출력 대상

Steward는 전용 상태 리포지토리에서 운영자용 상태 이슈를 최신으로 유지할 수 있습니다. 보고는 단방향 출력입니다. Steward는 개요 이슈 하나를 다시 쓰고 사람이 필요한 항목마다 추적 이슈 하나를 생성하며, 댓글이나 명령을 다시 읽지 않습니다.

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

- `status_reports` 별칭은 provider **이름**으로 지정합니다(provider 유형으로 지정하는 `dependency_bots`와 다릅니다). 모든 별칭은 최소 하나의 리포지토리에서 참조되어야 하며, 참조되지 않는 별칭은 로드 시 거부됩니다.
- 상태 리포지토리는 허용 목록에 있는 `draft-pr` 리포지토리여야 합니다. worker 안전 요구사항(`required_checks`, `agent.sandbox: podman`)은 적용되지 않으며 유지보수 설정(`review`, `janitor`, `security.ecosystem`, `dependency_review`)을 가질 수 없습니다.
- 열람 정책: 상태 리포지토리의 열람 범위는 보고되는 모든 리포지토리보다 좁거나 같아야 합니다. 보고서에는 리포지토리 이름, ticket 종류와 상태, 링크, 정제된 제목과 사유가 포함되며 비밀 정보는 없습니다.
- 동작: 개요 다시 쓰기는 보고할 상태가 바뀐 경우에만 일어나며 `min_interval_seconds`마다 최대 한 번입니다. 추적 이슈 제목은 `[needs human] ...`이며 항목이 더 이상 사람의 처리를 필요로 하지 않으면 닫히고, 사람이 닫은 뒤에는 다시 열리지 않습니다. `steward status [--alias <name>] [--json]`은 보고서를 읽기 전용으로 렌더링하고, `steward doctor`는 각 별칭과 개요 이슈 상태를 나열합니다.
- 선택적 채팅 webhook: `status_reports.<alias>.webhook`은 상태 변경(`overview`, `track_open`, `track_close`)마다 Slack 호환(기본 `format: slack`) 또는 일반 JSON 엔드포인트로 메시지 하나를 게시합니다. 이벤트는 최대 한 번만 전달되며 사람이 닫은 issue에는 전송되지 않습니다. 페이로드에는 저장소 키, 개수, 링크, 종료 사유만 포함되며 issue 제목이나 ticket 사유는 포함되지 않습니다. URL은 비밀로 취급하며(`env:`/`file:` 권장, 비-loopback은 HTTPS, 리다이렉트 미추적, 10초 타임아웃), daemon만이 호출합니다. 열람 정책은 채팅 채널에도 적용됩니다.

## 상태

MVP 런타임은 이 저장소에 구현되어 있으며 push마다 CI로 검증됩니다. Python 3.12와 3.13에서 PostgreSQL을 사용하는 단위/계약 테스트, 배포 이미지를 사용한 실제 rootless-podman 샌드박스 테스트, 일회용 Gitea 1.22.6 및 GitLab CE 17.5.2에 대한 실제 공급자 E2E, kind 기반 Helm chart E2E입니다. 배포는 Helm chart 또는 docker compose의**만** 지원됩니다(systemd unit은 없으며 `pip install`은 개발자 워크플로입니다). 프로덕션 `draft-pr` 쓰기는 여전히 적대적 수용 테스트 스위트와 파일럿 go/no-go 체크리스트(`docs/runbooks/pilot-openstor.md`)를 통과해야 합니다. 최신 공개 릴리스는 `v0.3.0`입니다(첫 릴리스는 `v0.1.0`). `:latest`는 릴리스를 따르고 `:canary`는 `main`을 추적합니다.

## 라이선스

MIT — [LICENSE](LICENSE) 참고.
