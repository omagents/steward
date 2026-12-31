#!/bin/sh
# Steward worker entrypoint/forwarder.
# The worker container runs with --network=none. When the daemon egress socket
# is mounted (Pi/patchbot roles), map container-local 127.0.0.1:18765 onto the
# bind-mounted Unix socket. Socketless roles (ddslop) skip the forwarder.
set -u

SOCKET_PATH="${STEWARD_EGRESS_SOCKET:-/run/steward/egress.sock}"
ROLE="${STEWARD_ROLE:-pi}"
LOCAL_HOST="${STEWARD_FORWARDER_HOST:-127.0.0.1}"
LOCAL_PORT="${STEWARD_FORWARDER_PORT:-18765}"

if [ "$ROLE" = "ddslop" ] || [ ! -S "$SOCKET_PATH" ]; then
  exec "$@"
fi

if [ ! -S "$SOCKET_PATH" ]; then
  echo "steward forwarder: socket not ready: $SOCKET_PATH" >&2
  exit 1
fi

socat "TCP-LISTEN:${LOCAL_PORT},bind=${LOCAL_HOST},reuseaddr,fork" \
  "UNIX-CONNECT:${SOCKET_PATH}" 2>/tmp/steward-forwarder.log &
FORWARDER_PID=$!

cleanup() {
  kill "$FORWARDER_PID" 2>/dev/null || true
  wait "$FORWARDER_PID" 2>/dev/null || true
}
trap cleanup EXIT TERM INT

# Preserve stdin for JSON-RPC clients; a bare background job in a
# non-interactive shell would get /dev/null as stdin.
# Run the worker command in the foreground so it keeps this process's stdin
# (POSIX non-interactive shells give background jobs /dev/null on stdin).
trap cleanup EXIT TERM INT
"$@"
STATUS=$?
exit "$STATUS"
