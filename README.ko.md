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
- 설계 사양: `docs/specs/2026-12-27-steward-design.md`
- 구현 계획: `docs/plans/2026-12-27-steward-implementation.md`
- 배포 런북: `docs/runbooks/deployment.md`
- 리포지토리 온보딩 체크리스트: `docs/runbooks/onboarding-repo.md`
- openstor 파일럿: `docs/runbooks/pilot-openstor.md`
- drycc 전제 조건과 로컬 배포: `docs/runbooks/drycc-local.md`
- Retro / 자체 개선: `docs/runbooks/retro-and-evolution.md`

## 배포

Steward는 **하나의 컨테이너 이미지** `ghcr.io/omagents/steward`로 배포되며, 신뢰할 수 있는 daemon(Python 3.12 + steward + rootless Podman + Git, uid 10001)과 신뢰할 수 없는 worker(Node + Pi + Git + `socat` + egress forwarder, 이미지의 기본 entrypoint) 역할을 모두 담당합니다. daemon은 자체 컨테이너 안에서 실행되고, **daemon 컨테이너 안에 중첩된 rootless Podman**으로 worker를 시작합니다(설계 사양 옵션 B). 배포 방법은 Helm chart 또는 docker compose뿐이며, systemd unit은 없고 `pip install`은 개발자 워크플로일 뿐 배포 방법이 아닙니다.

**이미지 태그:** `main`에 push할 때마다 `ghcr.io/omagents/steward:canary`가 공개됩니다. 릴리스(git tag `v*`)에서는 `ghcr.io/omagents/steward:<version>`과 `:latest`, 그리고 chart `ghcr.io/omagents/charts/steward:<version>`이 공개됩니다. chart는 릴리스 시에만 빌드됩니다. 프로덕션에서는 `agent.image`(worker 이미지, daemon과 동일한 아티팩트)를 digest로 고정합니다: `ghcr.io/omagents/steward@sha256:...`.

### Helm chart

```bash
helm upgrade --install steward oci://ghcr.io/omagents/charts/steward --version <v> -f values.yaml
kubectl logs -f deploy/steward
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

### docker compose

```bash
docker compose -f deploy/compose/docker-compose.yaml up -d
```

compose 파일은 `./steward.yaml`을 `/etc/steward/steward.yaml`에 읽기 전용으로 마운트하고, `.env`에서 secret을 읽어(`env:NAME` 참조용) 상태를 `steward-data` 볼륨의 `/var/lib/steward`에 저장합니다. 프로덕션에서는 이미지를 digest로 고정하세요.

### 보안 컨텍스트(옵션 B)

중첩 rootless Podman은 daemon 컨테이너가 `runAsNonRoot`(uid/gid 10001), `allowPrivilegeEscalation: true`(setuid `newuidmap`이 중첩된 사용자 네임스페이스를 매핑하기 위해 권한 상승해야 함), `seccompProfile: Unconfined`, `capabilities.add: [SYS_ADMIN]`로 실행되어야 합니다. docker compose는 추가로 fuse-overlayfs 저장소를 위해 `/dev/fuse`를 마운트합니다. chart와 compose 파일이 요청하는 것이 바로 이 컨텍스트입니다. worker 컨테이너는 이 중 어느 것도 상속하지 않습니다. `--network=none`으로 실행되고 SCM token이나 daemon 비밀 정보 없이 별도의 사용자 네임스페이스를 사용합니다. daemon은 처음 사용할 때 worker 이미지를 중첩 저장소로 pull해야 하므로 레지스트리에 대한 네트워크 접근이 필요합니다(또는 `/var/lib/steward` 볼륨을 미리 채워 둡니다).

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

## 프로젝트 상태와 구현

현재 리포지토리에는 승인된 설계 사양, 구현 계획, 런북이 포함되어 있으며 런타임 코드는 아직 구현되지 않았습니다. 구현은 `docs/plans/2026-12-27-steward-implementation.md`의 **Task 1**부터 시작합니다. 배포 단계는 `docs/runbooks/deployment.md`를 참고하세요.

## 라이선스

MIT — [LICENSE](LICENSE) 참고.

## 상태

이 저장소에는 MVP 런타임, CLI, 공급자 어댑터, SQLite/PostgreSQL 저장소, Publisher, 샌드박스 Pi RPC 워커, 프롬프트/메모리 계층, retro 흐름 및 안전성 테스트가 구현되어 있습니다. 프로덕션 `draft-pr` 쓰기는 여전히 적대적 수용 테스트 스위트와 파일럿 go/no-go 체크리스트를 통과해야 합니다.
