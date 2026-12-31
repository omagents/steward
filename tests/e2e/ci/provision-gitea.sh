#!/usr/bin/env bash
# Provision a disposable Gitea 1.22.6 for the live-provider E2E job.
#
# Idempotent per fresh container: performs the first-run install form, creates
# the admin and writer users with scoped tokens, a private test repository with
# the writer as a write collaborator, and prints the four environment variables
# the harness expects (logs go to stderr; stdout is the env block). Never run
# this against a Gitea you care about.
set -euo pipefail

URL="${STEWARD_E2E_GITEA_URL:-http://127.0.0.1:3000}"
ADMIN_USER="steward-e2e-admin"
ADMIN_PASS="steward-e2e-admin-pw"
WRITER_USER="e2e-writer"
WRITER_PASS="steward-e2e-writer-pw"
REPO_NAME="steward-e2e"

json() { python3 -c 'import sys, json; print(json.loads(sys.stdin.read())[sys.argv[1]])' "$1"; }

# Create a token for USER, replacing a same-named one so reruns succeed.
user_token() {
  local user="$1" pass="$2" name="$3" scopes="$4"
  for id in $(curl -fsS -u "${user}:${pass}" "${URL}/api/v1/users/${user}/tokens" | python3 -c 'import sys, json; print(" ".join(str(t["id"]) for t in json.load(sys.stdin) if t.get("name") == sys.argv[1]))' "${name}"); do
    curl -fsS -u "${user}:${pass}" -X DELETE "${URL}/api/v1/users/${user}/tokens/${id}" >/dev/null
  done
  curl -fsS -u "${user}:${pass}" -X POST "${URL}/api/v1/users/${user}/tokens" \
    -H 'Content-Type: application/json' -d "{\"name\":\"${name}\",\"scopes\":[${scopes}]}" | json sha1
}

echo "==> waiting for Gitea at ${URL}" >&2
for _ in $(seq 1 60); do
  if curl -fsS "${URL}/api/healthz" >/dev/null 2>&1; then break; fi
  sleep 2
done
curl -fsS "${URL}/api/healthz" >/dev/null

if curl -fsS "${URL}/api/v1/version" >/dev/null 2>&1; then
  echo "==> already installed (API answers); skipping the install form" >&2
else
  echo "==> first-run install (POST / form; 1.22 field names)" >&2
  # Required by InstallForm (services/forms/user_form.go at v1.22.6): db_type,
  # app_name, repo_root_path, run_user, domain, http_port, app_url, log_root_path.
  # Gitea re-listens its web server once the install completes, which can reset
  # the connection mid-response; retry and re-check rather than fail.
  install_form() {
    curl -sS -o /tmp/gitea-install.html -X POST "${URL}/" \
      --data-urlencode "db_type=sqlite3" \
      --data-urlencode "db_path=/data/gitea/gitea.db" \
      --data-urlencode "app_name=Steward E2E Gitea" \
      --data-urlencode "repo_root_path=/data/git/repositories" \
      --data-urlencode "lfs_root_path=/data/git/lfs" \
      --data-urlencode "run_user=git" \
      --data-urlencode "domain=127.0.0.1" \
      --data-urlencode "ssh_port=22" \
      --data-urlencode "http_port=3000" \
      --data-urlencode "app_url=${URL}/" \
      --data-urlencode "log_root_path=/data/gitea/log" \
      --data-urlencode "offline_mode=true" \
      --data-urlencode "disable_registration=true" \
      --data-urlencode "admin_name=${ADMIN_USER}" \
      --data-urlencode "admin_passwd=${ADMIN_PASS}" \
      --data-urlencode "admin_confirm_passwd=${ADMIN_PASS}" \
      --data-urlencode "admin_email=admin@steward-e2e.invalid" || true
  }
  installed=false
  for _ in $(seq 1 6); do
    if curl -fsS "${URL}/api/v1/version" >/dev/null 2>&1; then installed=true; break; fi
    install_form
    # Gitea 1.22 answers a successful install with an HTTP 200 "post-install"
    # loading page that links to /user/login; a rejected form re-renders the
    # install page with an error flash instead.
    if grep -q 'post-install' /tmp/gitea-install.html 2>/dev/null; then installed=true; break; fi
    if [ -s /tmp/gitea-install.html ] && grep -qiE 'class="[^"]*error[^"]*"' /tmp/gitea-install.html; then
      echo "install form rejected:" >&2
      grep -oE 'class="[^"]*error[^"]*"[^<]*<[^>]*>[^<]{0,300}' /tmp/gitea-install.html >&2 || true
      exit 1
    fi
    sleep 3
  done
  rm -f /tmp/gitea-install.html
  if [ "${installed}" != true ]; then
    # The form may still have been applied before the reset: give the API a moment.
    for _ in $(seq 1 20); do
      if curl -fsS "${URL}/api/v1/version" >/dev/null 2>&1; then installed=true; break; fi
      sleep 3
    done
  fi
  [ "${installed}" = true ] || { echo "Gitea install did not complete" >&2; exit 1; }
fi

# The API needs the admin to exist; right after install it may still be coming up.
login_code=""
for _ in $(seq 1 30); do
  login_code=$(curl -sS -o /dev/null -w '%{http_code}' -u "${ADMIN_USER}:${ADMIN_PASS}" "${URL}/api/v1/user" || true)
  [ "${login_code}" = "200" ] && break
  sleep 1
done
[ "${login_code}" = "200" ] || { echo "admin login failed (HTTP ${login_code})" >&2; exit 1; }

echo "==> admin token" >&2
ADMIN_TOKEN=$(user_token "${ADMIN_USER}" "${ADMIN_PASS}" e2e-admin '"write:admin","write:repository","write:issue","write:user"')
admin_auth=(-H "Authorization: token ${ADMIN_TOKEN}")

echo "==> writer user + token" >&2
create_user_status=$(curl -sS -o /dev/null -w '%{http_code}' "${admin_auth[@]}" -X POST "${URL}/api/v1/admin/users" -H 'Content-Type: application/json' \
  -d "{\"username\":\"${WRITER_USER}\",\"email\":\"writer@steward-e2e.invalid\",\"password\":\"${WRITER_PASS}\",\"must_change_password\":false}" || true)
case "${create_user_status}" in 201) ;; 422) echo "writer user already exists" >&2 ;; *) echo "creating writer failed (HTTP ${create_user_status})" >&2; exit 1 ;; esac
WRITER_TOKEN=$(user_token "${WRITER_USER}" "${WRITER_PASS}" e2e-writer '"write:repository","write:issue"')

echo "==> private test repository with writer as write collaborator" >&2
create_repo_status=$(curl -sS -o /dev/null -w '%{http_code}' "${admin_auth[@]}" -X POST "${URL}/api/v1/user/repos" -H 'Content-Type: application/json' \
  -d "{\"name\":\"${REPO_NAME}\",\"private\":true,\"auto_init\":true,\"default_branch\":\"main\"}" || true)
case "${create_repo_status}" in 201) ;; 409) echo "repository already exists" >&2 ;; *) echo "creating repository failed (HTTP ${create_repo_status})" >&2; exit 1 ;; esac
curl -fsS "${admin_auth[@]}" -X PUT "${URL}/api/v1/repos/${ADMIN_USER}/${REPO_NAME}/collaborators/${WRITER_USER}" \
  -H 'Content-Type: application/json' -d '{"permission":"write"}' >/dev/null

echo "==> private status repository (report sink)" >&2
STATUS_REPO_NAME="steward-e2e-status"
create_status_repo=$(curl -sS -o /dev/null -w '%{http_code}' "${admin_auth[@]}" -X POST "${URL}/api/v1/user/repos" -H 'Content-Type: application/json' \
  -d "{\"name\":\"${STATUS_REPO_NAME}\",\"private\":true,\"auto_init\":true,\"default_branch\":\"main\"}" || true)
case "${create_status_repo}" in 201) ;; 409) echo "status repository already exists" >&2 ;; *) echo "creating status repository failed (HTTP ${create_status_repo})" >&2; exit 1 ;; esac

cat <<EOF
STEWARD_E2E_GITEA_URL=${URL}
STEWARD_E2E_GITEA_REPO=${ADMIN_USER}/${REPO_NAME}
STEWARD_E2E_GITEA_STATUS_REPO=${ADMIN_USER}/${STATUS_REPO_NAME}
STEWARD_E2E_GITEA_TOKEN=${ADMIN_TOKEN}
STEWARD_E2E_GITEA_WRITER_TOKEN=${WRITER_TOKEN}
EOF
