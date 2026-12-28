#!/usr/bin/env bash
# Provision a disposable GitLab CE 17.5.2 (+ project shell runner) for the
# live-provider E2E job. Requires tests/e2e/ci/docker-compose.gitlab.yaml to be
# up with the `gitlab` service healthy. Prints the environment variables the
# harness expects, and writes the runner config.toml for the runner service,
# which the workflow starts afterwards. Never run this against a GitLab you
# care about.
set -euo pipefail

URL="${STEWARD_E2E_GITLAB_URL:-http://127.0.0.1:18080}"
GITLAB_CONTAINER="${GITLAB_CONTAINER:-steward-e2e-gitlab}"
RUNNER_CONFIG_DIR="${RUNNER_CONFIG_DIR:?required}"
ROOT_TOKEN="${ROOT_TOKEN:-$(openssl rand -hex 20)}"
WRITER_USER="e2e-writer"
WRITER_PASS="Wq3!kT8zLp5^Rm9x"
GROUP_PATH="e2e-group"
PROJECT_PATH="steward-e2e"

# Parse one key from a JSON body; on a non-JSON body print it so the failing
# request is visible in the job log.
json() {
  local body
  body="$(cat)"
  python3 -c 'import sys, json; print(json.loads(sys.stdin.read())[sys.argv[1]])' "$1" <<<"${body}" \
    || { echo "request returned a non-JSON body: $(head -c 400 <<<"${body}")" >&2; return 1; }
}

echo "==> waiting for GitLab readiness at ${URL}" >&2
for _ in $(seq 1 120); do
  if curl -fsS "${URL}/-/readiness" >/dev/null 2>&1; then break; fi
  sleep 5
done
curl -fsS "${URL}/-/readiness" >/dev/null
# Rails keeps answering 502 for a while after readiness while it warms up. Wait
# for the API to answer consistently (401 = Rails is serving, just not
# authenticated) so creation requests are not retried into duplicate conflicts.
echo "==> waiting for the API to settle" >&2
settled=0
for _ in $(seq 1 60); do
  code=$(curl -sS -o /dev/null -w '%{http_code}' "${URL}/api/v4/version" || true)
  case "${code}" in 401|200) settled=$((settled + 1)) ;; *) settled=0 ;; esac
  [ "${settled}" -ge 3 ] && break
  sleep 5
done

echo "==> root API token (gitlab-rails runner inside the container)" >&2
docker exec "${GITLAB_CONTAINER}" gitlab-rails runner \
  "t = User.find_by(username: 'root').personal_access_tokens.create(scopes: ['api'], name: 'e2e-root', expires_at: 1.day.from_now); t.set_token('${ROOT_TOKEN}'); t.save!" >/dev/null
auth=(-H "PRIVATE-TOKEN: ${ROOT_TOKEN}")

# api METHOD PATH KEY [curl data args...]: prints the step, and on a non-2xx
# answer prints the status and body before failing.
api() {
  local method="$1" path="$2" key="$3"; shift 3
  local out status body attempt
  echo "==> ${method} ${path}" >&2
  # GitLab answers 502/503/504 for a few minutes after boot while Rails warms
  # up; retry those, but fail immediately on real 4xx errors.
  for attempt in 1 2 3 4 5 6 7 8; do
    out=$(curl -sS -w '\n%{http_code}' "${auth[@]}" -X "${method}" "${URL}/api/v4${path}" "$@")
    status="${out##*$'\n'}"
    body="${out%$'\n'*}"
    case "${status}" in
      2*) break ;;
      502|503|504) echo "HTTP ${status} for ${method} ${path} (attempt ${attempt}); retrying" >&2; sleep 5 ;;
      *) echo "HTTP ${status} for ${method} ${path}: $(head -c 400 <<<"${body}")" >&2; exit 1 ;;
    esac
  done
  case "${status}" in 2*) ;; *) echo "HTTP ${status} for ${method} ${path} after retries: $(head -c 400 <<<"${body}")" >&2; exit 1 ;; esac
  python3 -c 'import sys, json; print(json.loads(sys.stdin.read())[sys.argv[1]])' "${key}" <<<"${body}"
}

# create PATH KEY LOOKUP [curl data args...]: POST a resource idempotently. A
# 502 can hide a successful creation (nginx gave up while Rails was slow), so
# a retry that answers "already been taken" is resolved by GETting LOOKUP.
create() {
  local path="$1" key="$2" lookup="$3"; shift 3
  local out status body attempt
  echo "==> POST ${path}" >&2
  for attempt in 1 2 3 4 5 6; do
    out=$(curl -sS -w '\n%{http_code}' "${auth[@]}" -X POST "${URL}/api/v4${path}" "$@")
    status="${out##*$'\n'}"
    body="${out%$'\n'*}"
    case "${status}" in
      2*) break ;;
      502|503|504) echo "HTTP ${status} for POST ${path} (attempt ${attempt}); retrying" >&2; sleep 5 ;;
      400) if grep -q 'already been taken' <<<"${body}"; then
            echo "POST ${path} already applied (created during a 502); fetching ${lookup}" >&2
            out=$(curl -sS -w '\n%{http_code}' "${auth[@]}" "${URL}/api/v4${lookup}")
            status="${out##*$'\n'}"
            body="${out%$'\n'*}"
            break
          fi
          echo "HTTP ${status} for POST ${path}: $(head -c 400 <<<"${body}")" >&2; exit 1 ;;
      *) echo "HTTP ${status} for POST ${path}: $(head -c 400 <<<"${body}")" >&2; exit 1 ;;
    esac
  done
  case "${status}" in 2*) ;; *) echo "HTTP ${status} for POST ${path} after retries: $(head -c 400 <<<"${body}")" >&2; exit 1 ;; esac
  python3 -c 'import sys, json; print(json.loads(sys.stdin.read())[sys.argv[1]])' "${key}" <<<"${body}"
}

WRITER_ID=$(create /users id "/users?username=${WRITER_USER}" -d "name=E2E Writer" -d "username=${WRITER_USER}" -d "email=writer@steward-e2e.invalid" -d "password=${WRITER_PASS}" -d "force_random_password=false" -d "skip_confirmation=true")
GROUP_ID=$(create /groups id "/groups/${GROUP_PATH}" -d "name=E2E Group" -d "path=${GROUP_PATH}")
PROJECT_ID=$(create /projects id "/projects/${GROUP_PATH}%2F${PROJECT_PATH}" -d "name=${PROJECT_PATH}" -d "path=${PROJECT_PATH}" -d "namespace_id=${GROUP_ID}" -d "visibility=private" -d "initialize_with_readme=true")
api POST "/projects/${PROJECT_ID}/members" id -d "user_id=${WRITER_ID}" -d "access_level=30" >/dev/null
# Tokens have unique names per user; drop a same-named one (a 502 retry may
# have created it) before issuing the writer's token.
for id in $(curl -fsS "${auth[@]}" "${URL}/api/v4/users/${WRITER_ID}/personal_access_tokens" | python3 -c 'import sys, json; print(" ".join(str(t["id"]) for t in json.load(sys.stdin) if t.get("name") == "e2e-writer"))'); do
  curl -fsS "${auth[@]}" -X DELETE "${URL}/api/v4/users/${WRITER_ID}/personal_access_tokens/${id}" >/dev/null
done
WRITER_TOKEN=$(api POST "/users/${WRITER_ID}/personal_access_tokens" token -d "name=e2e-writer" -d "scopes[]=api" -d "expires_at=$(date -u -d '+1 day' +%F)")

echo "==> project shell runner (API-created, run_untagged=true)" >&2
# Created through the API rather than `gitlab-runner register`. The pipeline the
# harness pushes is untagged, so the runner record must accept untagged jobs:
# a job that stays pending forever is the symptom of run_untagged=false. Set it
# explicitly after creation and print the final record for the job log.
runner_json=$(curl -fsS "${auth[@]}" -X POST "${URL}/api/v4/user/runners" \
  -d "runner_type=project_type" -d "project_id=${PROJECT_ID}" -d "run_untagged=true" \
  -d "description=steward-e2e-shell" -d "tag_list=")
RUNNER_ID=$(json id <<<"${runner_json}")
RUNNER_TOKEN=$(json token <<<"${runner_json}")
curl -fsS "${auth[@]}" -X PUT "${URL}/api/v4/runners/${RUNNER_ID}" -d "run_untagged=true" -d "active=true" >/dev/null
echo "==> runner ${RUNNER_ID}: $(curl -fsS "${auth[@]}" "${URL}/api/v4/runners/${RUNNER_ID}" | python3 -c 'import sys,json; r=json.load(sys.stdin); print("status=%s run_untagged=%s active=%s" % (r.get("status"), r.get("run_untagged"), r.get("active")))')" >&2
mkdir -p "${RUNNER_CONFIG_DIR}"
cat > "${RUNNER_CONFIG_DIR}/config.toml" <<EOF
concurrent = 1
check_interval = 0

[[runners]]
  name = "steward-e2e-shell"
  url = "http://gitlab/"
  token = "${RUNNER_TOKEN}"
  executor = "shell"
  clone_url = "http://gitlab/"
EOF
chmod 0644 "${RUNNER_CONFIG_DIR}/config.toml"

cat <<EOF
STEWARD_E2E_GITLAB_URL=${URL}
STEWARD_E2E_GITLAB_REPO=${GROUP_PATH}/${PROJECT_PATH}
STEWARD_E2E_GITLAB_TOKEN=${ROOT_TOKEN}
STEWARD_E2E_GITLAB_WRITER_TOKEN=${WRITER_TOKEN}
EOF
