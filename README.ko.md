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
  image: <pinned-image-digest>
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

## 프로젝트 상태와 구현

현재 리포지토리에는 승인된 설계 사양, 구현 계획, 런북이 포함되어 있으며 런타임 코드는 아직 구현되지 않았습니다. 구현은 `docs/plans/2026-12-27-steward-implementation.md`의 **Task 1**부터 시작합니다. 배포 단계는 `docs/runbooks/deployment.md`를 참고하세요.

## 라이선스

MIT — [LICENSE](LICENSE) 참고.

## 상태

이 저장소에는 MVP 런타임, CLI, 공급자 어댑터, SQLite/PostgreSQL 저장소, Publisher, 샌드박스 Pi RPC 워커, 프롬프트/메모리 계층, retro 흐름 및 안전성 테스트가 구현되어 있습니다. 프로덕션 `draft-pr` 쓰기는 여전히 적대적 수용 테스트 스위트와 파일럿 go/no-go 체크리스트를 통과해야 합니다.
