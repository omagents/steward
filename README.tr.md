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
- Web sitesi eğitimi (kurulum, yapılandırma, doğrulama, işletme, sorun giderme): <https://omagents.github.io/topics/tr-steward/>
- Tasarım belirtimi: `docs/specs/2026-12-27-steward-design.md`
- Uygulama planı: `docs/plans/2026-12-27-steward-implementation.md`
- Dağıtım kılavuzu: `docs/runbooks/deployment.md`
- Depo katılım kontrol listesi: `docs/runbooks/onboarding-repo.md`
- openstor pilotu: `docs/runbooks/pilot-openstor.md`
- drycc ön koşulları ve yerel dağıtım: `docs/runbooks/drycc-local.md`
- Retro / kendini geliştirme: `docs/runbooks/retro-and-evolution.md`
- Sürüm kabulü ve yayımlama: `docs/runbooks/release.md`

## Dağıtım

Steward, güvenilir daemon (Python 3.12 + steward + rootless Podman + Git, uid 10001) ve güvenilmeyen worker (Node + Pi + Git + `socat` + egress forwarder; imajın varsayılan entrypoint'i) rollerini birlikte üstlenen **tek bir konteyner imajı** `ghcr.io/omagents/steward` olarak dağıtılır. Daemon kendi konteynerinde çalışır ve worker'ları **daemon konteyneri içinde iç içe rootless Podman** ile başlatır (tasarım belirtimi seçenek B). Dağıtım yalnızca Helm chart veya docker compose ile yapılır; systemd unit yoktur ve `pip install` bir geliştirici iş akışıdır, dağıtım yöntemi değildir.

### 1. Ön koşullar

- Pod'ları/konteynerleri **ayrıcalıklı modda (privileged)** ve kullanıcı ad alanlarıyla çalıştırabilen bir Kubernetes kümesi (Helm) veya Docker ana makinesi (compose). İç içe rootless Podman her worker için yeni bir procfs/sysfs bağlar; çekirdek buna yalnızca daemon konteynerinin kendi `/proc` ve `/sys` dizinleri tamamen görünürken izin verir. Konteyner çalışma zamanlarının `/proc` altına varsayılan olarak bağladığı maskelenmiş/salt okunur yollar bunu engeller (`operation not permitted`). Bu nedenle chart ve compose dosyası daemon konteynerini `privileged: true` olarak çalıştırır; ancak daemon **süreci** yine de ayrıcalıksız uid/gid 10001 olarak çalışır.
- Daemon'dan `ghcr.io` kayıt defterine ağ erişimi. `/var/lib/steward` birimi önceden doldurulmamışsa, worker imajını ilk kullanımda iç içe konteyner depolamasına çekmek için gereklidir.
- `/var/lib/steward` için kalıcı bir birim (durum veritabanı, ticket'lar, bellek, worker depolaması). Chart varsayılan olarak 10Gi PVC oluşturur; compose `steward-data` adlı birimi kullanır.

### 2. İmaj

`ghcr.io/omagents/steward`: `:canary` `main` dalını izler ve her push'ta yayımlanır (en son sürüm `v0.3.1` yayımlandı). Bir sürüm (git etiketi `v*`) `:<version>` ve `:latest` imajlarını ve `ghcr.io/omagents/charts/steward:<version>` chart'ını yayımlar; chart yalnızca sürümde oluşturulur. Üretimde `agent.image` (worker imajı; daemon ile aynı artefakt) digest ile sabitlenir: `ghcr.io/omagents/steward@sha256:...`.

### 3. Tek satır kurulum (docker compose)

[`deploy/install.sh`](https://github.com/omagents/steward/blob/main/deploy/install.sh), Steward'ı varsayılan olarak `observe` modunda başlatır; bu mod yalnızca sağlayıcıdan okur ve depoya asla yazmaz. `steward.yaml` ve `docker-compose.yaml` dosyalarını işler, secret'ları yazdırmadan `.env` dosyasını `0600` modunda yazar, yapılandırmayı doğrular, imajı çeker, `steward db migrate` çalıştırır, daemon'u `up -d` ile başlatır, `steward doctor` çalıştırır ve yeniden çalıştırmak güvenlidir.

```bash
STEWARD_REPO_URL=... STEWARD_REPO_TOKEN=... STEWARD_MODEL_API_KEY=... curl -fsSL https://raw.githubusercontent.com/omagents/steward/main/deploy/install.sh | bash
```

Gerekli: `STEWARD_REPO_URL` (bir veya daha fazla depo URL'si, boşlukla ayrılmış), `STEWARD_REPO_TOKEN`, `STEWARD_MODEL_API_KEY`; hiçbir şey sorulmaz. Varsayılanlar: `STEWARD_MODE=observe`, `STEWARD_PROVIDER=github`, `STEWARD_IMAGE=ghcr.io/omagents/steward:canary`, `STEWARD_INSTALL_DIR=./steward`. Yazmaları etkinleştirmek için gerekli değişkenlere ek olarak `STEWARD_MODE=draft-pr STEWARD_REQUIRED_CHECKS=<check names>` (geçmesi gereken platform CI kontrol adları) ile yeniden çalıştırın ve pilot go/no-go listesini (`docs/runbooks/pilot-openstor.md`) tamamlayın. Aşağıdaki Helm ve docker compose adımları manuel alternatiflerdir.

### 4. Helm ile kurulum

```bash
helm upgrade --install steward oci://ghcr.io/omagents/charts/steward --version <v> -f values.yaml
kubectl exec deploy/steward -c steward -- steward doctor --config /etc/steward/steward.yaml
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

`config` olduğu gibi bir ConfigMap olarak işlenir ve `/etc/steward/steward.yaml` altına bağlanır; `secrets` (veya bir `existingSecret`) konteyner ortam değişkenleri olarak enjekte edilir ve `config` içindeki `env:NAME` referansları bunları çözer. Chart her başlatmada bir initContainer'da `steward db migrate` çalıştırır, tam olarak tek replika (`Recreate`) dağıtır ve PVC'yi `/var/lib/steward` altına bağlar.

### 5. docker compose ile kurulum

```bash
cp deploy/compose/docker-compose.yaml .     # üretimde imaj digest'ini sabitleyin
# ./steward.yaml (aşağıdaki "En küçük yapılandırma örneği" bölümüne bakın) ve env:NAME ile başvurulan secret'ları içeren .env dosyasını oluşturun
docker compose up -d
docker compose exec steward steward db migrate --config /etc/steward/steward.yaml
docker compose exec steward steward doctor --config /etc/steward/steward.yaml
```

Compose dosyası `./steward.yaml` dosyasını `/etc/steward/steward.yaml` olarak salt okunur bağlar, secret'ları `.env` dosyasından okur (`env:NAME` referansları için), konteyneri `privileged: true` olarak çalıştırır ve durumu `steward-data` biriminde `/var/lib/steward` altında tutar. Compose'ta initContainer yoktur; bu nedenle `doctor` öncesinde `steward db migrate` komutunu bir kez kendiniz çalıştırın (çalışan daemon o anda yazma kilidini tutuyorsa yeniden deneyin).

### 6. Yükseltme ve geri alma

- **Helm:** chart'ın `--version` değerini (ve `image.tag` değerini) yükseltip `helm upgrade --install` komutunu yeniden çalıştırın; geri almak için `helm history steward` ve `helm rollback steward <revision>` kullanın. `db-migrate` initContainer'ı her başlatmada çalışır.
- **docker compose:** `image:` değerini yeni, digest ile sabitlenmiş sürüme değiştirin ve `docker compose up -d` çalıştırın; geri almak için önceki imaj digest'ini geri yükleyip `docker compose up -d` komutunu yeniden çalıştırın. Yükseltmeden sonra `steward db migrate` çalıştırın.
- Worker imajı (`agent.image`), yeni veya önceki digest'i gösterecek şekilde değiştirilerek yükseltilir ve geri alınır.

Tam yapılandırma, işletme ve sorun giderme için web sitesi eğitimine bakın: <https://omagents.github.io/topics/tr-steward/>.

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

### Durum raporu hedefi

Steward, özel bir durum deposunda operatöre yönelik bir durum issue'sunu güncel tutabilir. Raporlama tek yönlüdür: Steward bir genel bakış issue'sunu yeniden yazar ve insan gerektiren her öğe için bir izleme issue'su açar; yorumları veya komutları asla geri okumaz.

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

- `status_reports` takma adları sağlayıcı **adı** ile anahtarlanır (`dependency_bots` sağlayıcı türüyle anahtarlanır). Her takma ad en az bir depo tarafından referans edilmelidir; hiçbir deponun referans etmediği takma ad yükleme sırasında reddedilir.
- Durum deposu izin listesinde yer alan bir `draft-pr` deposu olmalıdır. Worker güvenlik gereksinimlerinden (`required_checks`, `agent.sandbox: podman`) muaftır ve bakım ayarlarını (`review`, `janitor`, `security.ecosystem`, `dependency_review`) taşıyamaz.
- Hedef kitle politikası: durum deposunun okunabilirliği, rapor gönderen her deponun okunabilirliğinden daha geniş olamaz. Raporlar depo adlarını, ticket türlerini ve durumlarını, bağlantıları ve temizlenmiş başlık ve nedenleri içerir; asla gizli bilgi içermez.
- Davranış: genel bakış yalnızca raporlanabilir durum değiştiğinde ve `min_interval_seconds` başına en fazla bir kez yeniden yazılır. İzleme issue'sunun başlığı `[needs human] ...` şeklindedir; öğe artık insan gerektirmediğinde kapanır ve bir insan kapattıktan sonra yeniden açılmaz. `steward status [--alias <name>] [--json]` raporu salt okunur olarak gösterir; `steward doctor` her takma adı genel bakış issue durumuyla listeler.
- İsteğe bağlı sohbet webhook'u: `status_reports.<alias>.webhook`, her durum değişikliğinde (`overview`, `track_open`, `track_close`) Slack uyumlu (varsayılan `format: slack`) veya genel JSON uç noktasına tek bir mesaj gönderir. Olaylar en fazla bir kez iletilir ve bir insanın kapattığı issue için gönderilmez; yük yalnızca depo anahtarlarını, sayıları, bağlantıları ve kapanış nedenlerini içerir — issue başlıkları veya ticket nedenleri asla. URL bir gizli değer sayılır (`env:`/`file:` önerilir; loopback dışı HTTPS, yönlendirme izlenmez, 10 sn zaman aşımı) ve yalnızca daemon onu çağırır. Aynı hedef kitle politikası sohbet kanalı için de geçerlidir.

## Durum

MVP çalışma zamanı bu depoda uygulanmıştır ve her push'ta CI ile doğrulanır: Python 3.12 ve 3.13 üzerinde PostgreSQL ile birim/sözleşme testleri, dağıtım imajıyla gerçek bir rootless-podman sandbox testi, tek kullanımlık Gitea 1.22.6 ve GitLab CE 17.5.2 üzerinde gerçek sağlayıcı E2E'si ve kind tabanlı bir Helm chart E2E'si. Dağıtım **yalnızca** Helm chart veya docker compose aracılığıyla desteklenir (systemd unit yoktur; `pip install` bir geliştirici iş akışıdır). Üretim `draft-pr` yazmaları hâlâ saldırgan kabul test paketini ve pilot go/no-go kontrol listesini (`docs/runbooks/pilot-openstor.md`) geçmek zorundadır. En son yayımlanan sürüm `v0.3.1`'dir (ilk sürüm `v0.1.0`); `:latest` sürümleri izler ve `:canary` `main` dalını izler.

## Lisans

MIT — bkz. [LICENSE](LICENSE).
