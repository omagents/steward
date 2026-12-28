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
WRITER_PASS="steward-e2e-writer-pw"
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

echo "==> root API token (gitlab-rails runner inside the container)" >&2
docker exec "${GITLAB_CONTAINER}" gitlab-rails runner \
  "t = User.find_by(username: 'root').personal_access_tokens.create(scopes: ['api'], name: 'e2e-root', expires_at: 1.day.from_now); t.set_token('${ROOT_TOKEN}'); t.save!" >/dev/null
auth=(-H "PRIVATE-TOKEN: ${ROOT_TOKEN}")

echo "==> writer user, group, project (main initialized), Developer membership" >&2
WRITER_ID=$(curl -fsS "${auth[@]}" -X POST "${URL}/api/v4/users" \
  -d "username=${WRITER_USER}" -d "email=writer@steward-e2e.invalid" -d "password=${WRITER_PASS}" \
  -d "force_random_password=false" -d "skip_confirmation=true" | json id)
GROUP_ID=$(curl -fsS "${auth[@]}" -X POST "${URL}/api/v4/groups" \
  -d "name=E2E Group" -d "path=${GROUP_PATH}" | json id)
PROJECT_ID=$(curl -fsS "${auth[@]}" -X POST "${URL}/api/v4/projects" \
  -d "name=${PROJECT_PATH}" -d "path=${PROJECT_PATH}" -d "namespace_id=${GROUP_ID}" \
  -d "visibility=private" -d "initialize_with_readme=true" | json id)
curl -fsS "${auth[@]}" -X POST "${URL}/api/v4/projects/${PROJECT_ID}/members" \
  -d "user_id=${WRITER_ID}" -d "access_level=30" >/dev/null
WRITER_TOKEN=$(curl -fsS "${auth[@]}" -X POST "${URL}/api/v4/users/${WRITER_ID}/personal_access_tokens" \
  -d "name=e2e-writer" -d "scopes[]=api" -d "expires_at=$(date -u -d '+1 day' +%F)" | json token)

echo "==> project shell runner (API-created, run_untagged=true)" >&2
# Created through the API rather than `gitlab-runner register`: the DB record is
# created with run_untagged=true from the start, so untagged jobs never hang.
RUNNER_TOKEN=$(curl -fsS "${auth[@]}" -X POST "${URL}/api/v4/user/runners" \
  -d "runner_type=project_type" -d "project_id=${PROJECT_ID}" -d "run_untagged=true" \
  -d "description=steward-e2e-shell" -d "tag_list=" | json token)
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
