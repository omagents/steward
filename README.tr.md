# Steward

[English](README.md) | [简体中文](README.zh-cn.md) | [日本語](README.ja.md) | [한국어](README.ko.md) | [Türkçe](README.tr.md)

Steward, kendi kendine barındırılan çoklu depo bakım ajanıdır. Tek bir makinede dağıtın; GitHub, Gitea ve GitLab için URL, tür, token ve depo izin listesini yapılandırın; şunları otomatik olarak yapar:

- Issue → dal + Draft PR/MR
- Otomatik issue yanıtı / triage (`steward:reply` etiketi)
- Platform CI hatası → CI günlüklerini oku → Pi düzeltmesi → aynı dala push (sınırlı deneme)
- Platform CI tamamen yeşil → Ready for review durumuna geçir
- PR/MR incelemesi (yapılandırılmış findings + verdict; insan approve/merge işleminin yerini almaz; yalnızca güvenilir yazar/dallar, fork'lar hariç)
- Güvenlik güncellemeleri (Renovate, Dependabot, patchbot vb. ile birlikte)
- Dönemsel küçük refactor / anti-slop temizliği (ddslop vb.)
- Retro öğrenimi ve prompts/docs için kendini geliştirme önerileri (değerlendirme kapılarıyla; bellek insan onayı gerektirir)

**Önemli ilke: Steward depo CI'sını kendisi entegre etmez veya çalıştırmaz.** Yalnızca dal push eder ve Draft PR açar. CI tamamen git platformunun yerel mekanizmasıyla (GitHub Actions, GitLab CI, Gitea Actions) çalışır; Steward platform API'leri üzerinden yalnızca check/pipeline sonuçlarını ve hata günlüklerini okur.

## Belgeler

- Web sitesi genel bakış: <https://omagents.github.io/topics/tr-steward/>
- Tasarım belirtimi: `docs/specs/2026-12-27-steward-design.md`
- Uygulama planı: `docs/plans/2026-12-27-steward-implementation.md`
- Dağıtım kılavuzu: `docs/runbooks/deployment.md`
- Depo katılım kontrol listesi: `docs/runbooks/onboarding-repo.md`
- openstor pilotu: `docs/runbooks/pilot-openstor.md`
- drycc ön koşulları ve yerel dağıtım: `docs/runbooks/drycc-local.md`
- Retro / kendini geliştirme: `docs/runbooks/retro-and-evolution.md`

## Dağıtım

Steward, güvenilir daemon (Python 3.12 + steward + rootless Podman + Git, uid 10001) ve güvenilmeyen worker (Node + Pi + Git + `socat` + egress forwarder; imajın varsayılan entrypoint'i) rollerini birlikte üstlenen **tek bir konteyner imajı** `ghcr.io/omagents/steward` olarak dağıtılır. Daemon kendi konteynerinde çalışır ve worker'ları **daemon konteyneri içinde iç içe rootless Podman** ile başlatır (tasarım belirtimi seçenek B). Dağıtım yalnızca Helm chart veya docker compose ile yapılır; systemd unit yoktur ve `pip install` bir geliştirici iş akışıdır, dağıtım yöntemi değildir.

**İmaj etiketleri:** `main` dalına her push `ghcr.io/omagents/steward:canary` imajını yayımlar. Bir sürüm (git etiketi `v*`) `ghcr.io/omagents/steward:<version>` ve `:latest` imajlarını ve `ghcr.io/omagents/charts/steward:<version>` chart'ını yayımlar. Chart yalnızca sürümde oluşturulur. Üretimde `agent.image` (worker imajı; daemon ile aynı artefakt) digest ile sabitlenir: `ghcr.io/omagents/steward@sha256:...`.

### Helm chart

```bash
helm upgrade --install steward oci://ghcr.io/omagents/charts/steward --version <v> -f values.yaml
kubectl logs -f deploy/steward
```

Asgari `values.yaml` (varsayılanlar `charts/steward/values.yaml` içinde):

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

Compose dosyası `./steward.yaml` dosyasını `/etc/steward/steward.yaml` olarak salt okunur bağlar, secret'ları `.env` dosyasından okur (`env:NAME` referansları için) ve durumu `steward-data` biriminde `/var/lib/steward` altında tutar. Üretimde imajı digest ile sabitleyin.

### Güvenlik bağlamı (seçenek B)

İç içe rootless Podman, daemon konteynerinin `runAsNonRoot` (uid/gid 10001), `allowPrivilegeEscalation: true` (setuid `newuidmap` iç içe kullanıcı ad alanını eşlemek için yükselmelidir), `seccompProfile: Unconfined` ve `capabilities.add: [SYS_ADMIN]` ile çalıştırılmasını gerektirir; docker compose ayrıca fuse-overlayfs depolaması için `/dev/fuse` bağlar. Chart ve compose dosyası tam olarak bu bağlamı ister. Worker konteynerleri bunların hiçbirini miras almaz: `--network=none` ile çalışır, SCM token'ı veya daemon sırrı taşımaz ve ayrı bir kullanıcı ad alanı kullanır. Daemon, worker imajını ilk kullanımda iç içe depolamasına çekmek için kayıt defterine (registry) ağ erişimine ihtiyaç duyar (veya önceden doldurulmuş bir `/var/lib/steward` birimi gereklidir).

## En küçük yapılandırma örneği

```yaml
version: 1
server:
  state_dir: ~/.local/state/steward
  poll_interval_seconds: 60

storage:
  backend: sqlite              # sqlite (varsayılan) veya postgres
  sqlite_path: ~/.local/state/steward/state.db
  postgres_dsn: env:STEWARD_DATABASE_URL   # backend=postgres olduğunda kullanılır

providers:
  - name: github
    type: github
    url: https://github.com
    auth_type: token               # genel depolar fine-grained PAT kullanabilir; özel depolar github_app (önerilir) veya özel bot classic PAT gerektirir
    token: env:STEWARD_GITHUB_TOKEN
  - name: gitea
    type: gitea
    url: https://gitea.example.com
    token: env:STEWARD_GITEA_TOKEN
    wip_prefixes: ["WIP: ", "[WIP] "]  # sunucu tarafı WORK_IN_PROGRESS_PREFIXES ile eşleşmeli
  - name: gitlab
    type: gitlab
    url: https://gitlab.example.com
    token: env:STEWARD_GITLAB_TOKEN

agent:
  runtime: pi-rpc
  sandbox: podman        # tüm draft-pr yazmaları sandbox gerektirir; process yalnızca observe/test içindir
  image: ghcr.io/omagents/steward@sha256:<digest>  # the delivery image itself (daemon + worker roles); pin the digest
  provider: openai
  api_protocol: openai-responses  # veya openai-completions / anthropic-messages
  model: gpt-5.4
  model_proxy_url: http://127.0.0.1:18765  # konteyner içi forwarder kökü; /v1 sağlayıcı yolu tarafından bir kez eklenir
  # Tek socket ayarı aşağıdaki egress_proxy.socket_path'tir (ayrı proxy_socket yok)
  proxy_token_ttl_seconds: 3600  # worker yalnızca kısa ömürlü proxy token alır, gerçek model anahtarını almaz
  timeout_seconds: 3600

egress_proxy:
  socket_path: ~/.local/state/steward/run/egress.sock  # daemon oluşturur; üst dizin 0750, socket 0660, eşlenen konteyner UID/GID'ye verilir (podman unshare veya setfacl)
  model_upstream_url: https://api.openai.com  # yalnızca origin, /v1 tekrarlanmaz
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
  allowed_routes: [model, osv]  # yalnızca çıkarım ve OSV; çıkarım dışı uç noktalar reddedilir

repos:
  - url: https://github.com/openstor/openstor
    provider: github
    language: go
    mode: draft-pr        # önce observe ile izleyin, sonra draft-pr
    required_checks: [test]       # draft-pr varsayılan olarak boş olmayan required_checks ister
    approval_gated_checks: []     # insan onayı gerektiren dağıtım/secret job adları (required_checks ile çakışmamalı)
    review: true          # varsayılan false; yalnızca steward dalları ve allowed_authors için fork olmayan PR'lar
    allowed_authors: [duanhongyi]
    janitor: false
```

### Bağımlılık güncellemesi uyumluluk incelemesi

Steward, Dependabot veya Renovate gibi bot hesaplarının açtığı bağımlılık yükseltme değişiklik isteklerini inceleyebilir. Bu özellik isteğe bağlıdır ve varsayılan olarak kapalıdır. Bir depo için etkinleştirildiğinde Steward, yazarı yapılandırılmış bot listesinde olan, açık ve birleştirilmemiş, fork olmayan değişiklik isteklerini seçer ve yalnızca bağımlılık manifest'leri ile lockfile'ları değiştiren istekler için kanıta dayalı bir `compatible` / `incompatible` / `unverifiable` kararı verir. Kanıt belirleyicidir: daemon'ın yürüttüğü hizalama grupları ile engines / peer bağımlılığı kısıt denetimleri ve manifest ile lockfile diff'i. Sürüm notları kanıt olarak kullanılmaz.

Yapılandırma anahtarları:

- `dependency_bots` —— bot yazar listeleri; en üst düzeyde bir kez tanımlanır ve depolar tarafından ada göre referans verilir. Bot oturum adları platforma göre farklılık gösterdiğinden her takma ad sağlayıcı **türüne** (`github`, `gitea`, `gitlab`) göre anahtarlanır. Bir deponun sağlayıcı türü için liste içermeyen bir takma ad yükleme sırasında hataya yol açar; hiçbir deponun referans vermediği bir takma ad geçersiz yapılandırma olarak reddedilir.
- `dependency_review.enabled` —— varsayılan `false`. Etkinleştirmek aynı depoda `review: true` gerektirir.
- `dependency_review.authors` —— `dependency_bots` içindeki bir takma ad veya tek depolu kurulumlar için boş olmayan bir bot oturum adı satır içi listesi.
- `dependency_review.post_comment` —— varsayılan `false`: karar yalnızca yerel ticket'ta saklanır. `true` olduğunda tek bir inceleme yorumu olarak gönderilir.
- `dependency_review.groups` —— hizalama ve kısıt kuralları. Her grubun `name` (depo içinde benzersiz), `packages` (tam paket tanımlayıcıları, glob yok), `require_aligned: true` (her paket değişen manifest'lerde tek bir sürüme çözülmelidir) alanları ve isteğe bağlı olarak bir engine anahtarını aynı gruptaki bir pakete eşleyen `engines` eşlemesi bulunur.
- `dependency_review.max_manifest_paths` (varsayılan `20`) ve `dependency_review.max_manifest_bytes` (varsayılan `1048576`) —— değişen manifest yolu sayısı bu sayıyı aşarsa sınıflandırmayı reddeder; bir manifest bu bayt sayısını aşarsa okumayı reddeder.

Güvenlik: karar tavsiye niteliğindedir ve bir değişiklik isteğini asla onaylamaz veya birleştirmez. Steward hiçbir zaman lockfile yazmaz; lockfile'lar değişiklik isteği içinde gelir. Bot listesi `allowed_authors` listesinden ayrıdır; `allowed_authors` rastgele diff'lerin normal incelemesini yetkilendirir, bu nedenle bot hesaplarını `allowed_authors` listesine eklemeyin. Bağımlılık incelemesi hiçbir zaman label eklemez veya kaldırmaz; fork'lar ve bot olmayan yazarlar bu yol üzerinden asla incelenmez.

## Proje durumu ve uygulama

Depoda şu anda onaylanmış tasarım belirtimi, uygulama planı ve kılavuzlar bulunmaktadır; çalışma zamanı kodu henüz uygulanmamıştır. Uygulama `docs/plans/2026-12-27-steward-implementation.md` içindeki **Task 1**'den başlar. Dağıtım adımları `docs/runbooks/deployment.md` içindedir.

## Lisans

MIT — bkz. [LICENSE](LICENSE).

## Durum

Bu depoda MVP çalışma zamanı, CLI, sağlayıcı bağdaştırıcıları, SQLite/PostgreSQL deposu, Publisher, sandboxed Pi RPC worker, prompt/bellek katmanı, retro akışı ve güvenlik testleri uygulanmıştır. Üretim `draft-pr` yazımları hâlâ saldırgan kabul test paketini ve pilot go/no-go kontrol listesini geçmek zorundadır.
