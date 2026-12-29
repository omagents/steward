#!/usr/bin/env bash
# Steward one-line installer (docker compose).
#
#   curl -fsSL https://raw.githubusercontent.com/omagents/steward/main/deploy/install.sh | bash
#
# Everything comes from environment variables; nothing is prompted and no
# secret is ever printed. Defaults to observe mode, which only reads from the
# provider and never writes to a repository. Re-running is safe: it re-renders
# the configuration and compose file, keeps an existing .env unless secrets
# are supplied again, and re-runs migrate (idempotent) and `up -d`.
#
# Required:  STEWARD_REPO_URL (one or more, space-separated)
#            STEWARD_REPO_TOKEN   (provider API token; stored as env:STEWARD_REPO_TOKEN)
#            STEWARD_MODEL_API_KEY
# Optional:  STEWARD_INSTALL_DIR (default: ./steward)
#            STEWARD_IMAGE       (default: ghcr.io/omagents/steward:canary)
#            STEWARD_MODE        (observe | draft-pr; default observe)
#            STEWARD_REQUIRED_CHECKS (draft-pr only, e.g. "test"; required when STEWARD_MODE=draft-pr)
#            STEWARD_PROVIDER    (github | gitea | gitlab; default github)
#            STEWARD_PROVIDER_URL (default: the public instance of the provider type)
#            STEWARD_MODEL_UPSTREAM_URL (default https://api.openai.com), STEWARD_API_PROTOCOL
#            (default openai-responses), STEWARD_MODEL (default gpt-5.4),
#            STEWARD_AGENT_PROVIDER (default openai), STEWARD_LOG_LEVEL (default info)
#            STEWARD_NO_START=1  render and validate only (no docker commands)
#            STEWARD_COMPOSE_OVERRIDE  path of an extra compose file appended with -f
#                                  (e.g. a network or storage override)
set -euo pipefail

IMAGE="${STEWARD_IMAGE:-ghcr.io/omagents/steward:canary}"
MODE="${STEWARD_MODE:-observe}"
PROVIDER="${STEWARD_PROVIDER:-github}"
INSTALL_DIR="${STEWARD_INSTALL_DIR:-$PWD/steward}"
LOG_LEVEL="${STEWARD_LOG_LEVEL:-info}"
MODEL_UPSTREAM="${STEWARD_MODEL_UPSTREAM_URL:-https://api.openai.com}"
MODEL="${STEWARD_MODEL:-gpt-5.4}"
API_PROTOCOL="${STEWARD_API_PROTOCOL:-openai-responses}"
AGENT_PROVIDER="${STEWARD_AGENT_PROVIDER:-openai}"

case "$PROVIDER" in
  github) DEFAULT_URL="https://github.com" ;;
  gitea)  DEFAULT_URL="https://gitea.example.com" ;;
  gitlab) DEFAULT_URL="https://gitlab.com" ;;
  *) echo "error: STEWARD_PROVIDER must be github, gitea or gitlab (got '$PROVIDER')" >&2; exit 2 ;;
esac
PROVIDER_URL="${STEWARD_PROVIDER_URL:-$DEFAULT_URL}"

missing=()
[ -n "${STEWARD_REPO_URL:-}" ] || missing+=("STEWARD_REPO_URL")
[ -n "${STEWARD_REPO_TOKEN:-}" ] || missing+=("STEWARD_REPO_TOKEN")
[ -n "${STEWARD_MODEL_API_KEY:-}" ] || missing+=("STEWARD_MODEL_API_KEY")
if [ "$MODE" = "draft-pr" ] && [ -z "${STEWARD_REQUIRED_CHECKS:-}" ]; then
  missing+=("STEWARD_REQUIRED_CHECKS (required for draft-pr: the platform CI check names that must pass)")
fi
if [ ${#missing[@]} -gt 0 ]; then
  echo "error: missing required environment variables:" >&2
  printf '  - %s\n' "${missing[@]}" >&2
  echo "example: STEWARD_REPO_URL=https://github.com/org/repo STEWARD_REPO_TOKEN=... STEWARD_MODEL_API_KEY=... bash install.sh" >&2
  exit 2
fi
case "$MODE" in observe|draft-pr) ;; *) echo "error: STEWARD_MODE must be observe or draft-pr" >&2; exit 2 ;; esac

# Render a template: tokens written as @@NAME@@ are replaced with the value of
# the named variable. Values are never evaluated as code.
render() {
  local template="$1" name value
  while IFS='=' read -r name value; do
    [ -n "$name" ] || continue
    value="${!name}"
    value="${value//&/\\&}"; value="${value//|/\\|}"
    template="${template//@@$name@@/$value}"
  done < <(printf '%s\n' IMAGE MODE PROVIDER PROVIDER_URL INSTALL_DIR LOG_LEVEL MODEL_UPSTREAM MODEL API_PROTOCOL AGENT_PROVIDER)
  printf '%s' "$template"
}

esc_yaml_dq() { printf '%s' "${1//\"/\\\"}"; }

mkdir -p "$INSTALL_DIR"
cd "$INSTALL_DIR"

# --- steward.yaml -----------------------------------------------------------------
required_checks_block=""
if [ "$MODE" = "draft-pr" ]; then
  required_checks_block="    required_checks: [$(echo "$STEWARD_REQUIRED_CHECKS" | sed 's/[[:space:]]\+/,/g')]"
fi

repo_blocks=""
for url in $STEWARD_REPO_URL; do
  repo_blocks+="  - url: \"$(esc_yaml_dq "$url")\"
    provider: ${PROVIDER}
    mode: ${MODE}
    review: true
    language: \"\"
${required_checks_block}
"
done

render_steward_yaml() {
  cat <<EOF
version: 1

server:
  name: steward
  state_dir: /var/lib/steward/state
  poll_interval_seconds: 60
  log_level: ${LOG_LEVEL}

storage:
  backend: sqlite
  sqlite_path: /var/lib/steward/state/state.db

providers:
  - name: ${PROVIDER}
    type: ${PROVIDER}
    url: "${PROVIDER_URL}"
    auth_type: token
    token: env:STEWARD_REPO_TOKEN

agent:
  runtime: pi-rpc
  sandbox: podman
  image: "${IMAGE}"
  container_uid: 10001
  container_gid: 10001
  container_socket_path: /var/lib/steward/state/run/egress.sock
  provider: ${AGENT_PROVIDER}
  api_protocol: ${API_PROTOCOL}
  model: ${MODEL}
  model_proxy_url: http://127.0.0.1:18765
  proxy_token_ttl_seconds: 3600
  max_patch_bytes: 2097152
  max_worker_output_bytes: 8388608
  timeout_seconds: 3600

egress_proxy:
  socket_path: /var/lib/steward/state/run/egress.sock
  model_upstream_url: ${MODEL_UPSTREAM}
  model_upstream_token: env:STEWARD_MODEL_API_KEY
  model_auth_header: Authorization
  max_requests_per_task: 100
  max_total_tokens_per_task: 500000
  max_response_bytes_per_task: 16777216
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
  allowed_routes: [model, osv]

retro:
  enabled: false
  target_repo: ""
  interval_days: 7

repos:
${repo_blocks}
EOF
}
render_steward_yaml > steward.yaml
chmod 0644 steward.yaml

# --- .env (secrets; never echoed) -----------------------------------------------
if [ -n "${STEWARD_REPO_TOKEN:-}" ] && [ -n "${STEWARD_MODEL_API_KEY:-}" ]; then
  umask 077
  printf 'STEWARD_REPO_TOKEN=%s\nSTEWARD_MODEL_API_KEY=%s\n' "$STEWARD_REPO_TOKEN" "$STEWARD_MODEL_API_KEY" > .env
  umask 022
fi
[ -f .env ] || { echo "error: .env missing and secrets not supplied" >&2; exit 2; }
chmod 0600 .env

# --- docker-compose.yaml (mirrors deploy/compose/docker-compose.yaml) -----------
cat > docker-compose.yaml <<'EOF'
# Rendered by deploy/install.sh; mirrors deploy/compose/docker-compose.yaml.
services:
  steward:
    image: @@IMAGE@@
    container_name: steward
    restart: unless-stopped
    command: ["steward", "run", "--config", "/etc/steward/steward.yaml"]
    environment:
      STEWARD_CONFIG: /etc/steward/steward.yaml
    env_file:
      - path: .env
        required: false
    # Nested rootless podman mounts a fresh procfs per worker; the kernel only
    # allows that when this container's /proc is fully visible, which docker's
    # default masked/read-only paths defeat. privileged lifts those; the daemon
    # process itself still runs as uid 10001 (see the image).
    privileged: true
    volumes:
      - ./steward.yaml:/etc/steward/steward.yaml:ro
      - steward-data:/var/lib/steward
    shm_size: 256m

volumes:
  steward-data:
EOF
render "$(cat docker-compose.yaml)" > docker-compose.yaml.tmp && mv docker-compose.yaml.tmp docker-compose.yaml

echo "==> rendered $INSTALL_DIR/steward.yaml (mode: $MODE, provider: $PROVIDER, repos: $(echo $STEWARD_REPO_URL | wc -w))"

if [ "${STEWARD_NO_START:-0}" = "1" ]; then
  echo "==> STEWARD_NO_START=1: configuration rendered, not started"
  exit 0
fi

command -v docker >/dev/null || { echo "error: docker is required (https://docs.docker.com/engine/install/)" >&2; exit 2; }
docker compose version >/dev/null 2>&1 || { echo "error: the docker compose plugin is required" >&2; exit 2; }
COMPOSE=(docker compose -f docker-compose.yaml)
if [ -n "${STEWARD_COMPOSE_OVERRIDE:-}" ]; then
  [ -f "$STEWARD_COMPOSE_OVERRIDE" ] || { echo "error: STEWARD_COMPOSE_OVERRIDE file not found: $STEWARD_COMPOSE_OVERRIDE" >&2; exit 2; }
  COMPOSE+=(-f "$(realpath "$STEWARD_COMPOSE_OVERRIDE")")
fi

echo "==> pulling $IMAGE"
"${COMPOSE[@]}" pull --quiet

echo "==> validating configuration"
"${COMPOSE[@]}" run --rm --no-deps steward steward validate-config --config /etc/steward/steward.yaml

echo "==> migrating the database"
"${COMPOSE[@]}" run --rm --no-deps steward steward db migrate --config /etc/steward/steward.yaml

echo "==> starting"
"${COMPOSE[@]}" up -d --wait 2>/dev/null || "${COMPOSE[@]}" up -d

echo "==> verifying (this starts the egress proxy and runs the Pi smoke inside the sandboxed worker)"
"${COMPOSE[@]}" exec steward steward doctor --config /etc/steward/steward.yaml

cat <<EOF

Steward is running in $MODE mode.
  logs:    docker compose -f $INSTALL_DIR/docker-compose.yaml logs -f steward
  tickets: docker compose -f $INSTALL_DIR/docker-compose.yaml exec steward steward ticket list --config /etc/steward/steward.yaml
  scan:    docker compose -f $INSTALL_DIR/docker-compose.yaml exec steward steward scan --config /etc/steward/steward.yaml
  stop:    docker compose -f $INSTALL_DIR/docker-compose.yaml down
To allow writes, re-run with STEWARD_MODE=draft-pr and STEWARD_REQUIRED_CHECKS set to the
repository's platform CI check names after the pilot go/no-go checklist (docs/runbooks/pilot-openstor.md).
EOF
