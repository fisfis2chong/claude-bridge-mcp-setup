#!/usr/bin/env bash
# bridge-svc helper — register a long-running service that MUST survive the
# idle-reaper tearing down the job's tmux.
#
# Usage:
#   scripts/start-service.sh <name> <workdir> [--port N] [--env K=V ...] -- <command> [<args>...]
#
# Writes ~/.config/systemd/user/bridge-svc-<name>.service, enables it in the
# user session, starts it, and records the unit + port in the bridge-wide
# registry at $BRIDGE_ROOT/services.json (0600, atomic rewrite). No sudo, no
# linger, no reboot persistence — this is a bridge-session-scoped helper.
#
# The reaper reads services.json and refuses to stop any bridge-svc-* unit
# when a job's tmux session is torn down. The watcher also port-probes
# registered services each tick and restarts a dead one once; a failed
# restart beeps OWNER.
set -euo pipefail

BRIDGE_ROOT="${BRIDGE_ROOT:-/path/to/home/claude-code-bridge}"
BRIDGE_TASK_GID="${BRIDGE_TASK_GID:-}"
BRIDGE_JOB_DIR="${BRIDGE_JOB_DIR:-}"
BRIDGE_DISPLAY_NAME="${BRIDGE_DISPLAY_NAME:-}"
UID_NUM="$(id -u)"
# The user systemd socket. Needed because the watcher runs as OWNER
# but without a login session, so XDG_RUNTIME_DIR isn't auto-set.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/${UID_NUM}}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=${XDG_RUNTIME_DIR}/bus}"

die() { echo "start-service.sh: $*" >&2; exit 2; }

usage() {
  cat >&2 <<EOF
Usage: scripts/start-service.sh <name> <workdir> [--port N] [--env K=V]... -- <command> [<args>...]

  <name>    [a-z0-9][a-z0-9_-]{0,31}; unit becomes bridge-svc-<name>.service
  <workdir> absolute path, must exist
  --port N  TCP port the service listens on (optional, used by the watcher's
            health probe)
  --env K=V repeatable; passed through as systemd Environment= lines
  <command> absolute path or in PATH; everything after -- is ExecStart
EOF
  exit 2
}

[[ $# -ge 3 ]] || usage
NAME="$1"; shift
WORKDIR="$1"; shift

[[ "$NAME" =~ ^[a-z0-9][a-z0-9_-]{0,31}$ ]] || die "invalid <name> '$NAME' — lowercase alnum + _/-, 1..32 chars"
[[ -d "$WORKDIR" ]] || die "workdir does not exist: $WORKDIR"

PORT=""
ENV_LINES=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --port)
      PORT="${2:-}"; shift 2
      [[ "$PORT" =~ ^[0-9]{1,5}$ ]] || die "invalid --port '$PORT'"
      ;;
    --env)
      [[ -n "${2:-}" && "$2" == *=* ]] || die "bad --env K=V"
      ENV_LINES+=("Environment=$2"); shift 2
      ;;
    --)
      shift; break
      ;;
    *)
      die "unknown option before --: $1"
      ;;
  esac
done
[[ $# -ge 1 ]] || die "no <command> after --"

# Escape ExecStart args for the unit file. systemd parses %, $, and quoted
# strings — our escaping just needs to survive a %s doubling (so literal %
# doesn't become a systemd specifier) and wrap the whole thing in one line.
EXEC_PARTS=()
for arg in "$@"; do
  EXEC_PARTS+=("${arg//%/%%}")
done
EXEC_START="${EXEC_PARTS[*]}"

UNIT="bridge-svc-${NAME}.service"
UNIT_DIR="${HOME}/.config/systemd/user"
UNIT_PATH="${UNIT_DIR}/${UNIT}"
mkdir -p "$UNIT_DIR"

# Per-service log: keep it inside the job folder so it gets cleaned up with
# the rest of the job's state. Fall back to the bridge services/ dir if the
# helper is invoked outside a job (e.g. from an admin shell).
if [[ -n "$BRIDGE_JOB_DIR" && -d "$BRIDGE_JOB_DIR" ]]; then
  LOG_PATH="$BRIDGE_JOB_DIR/service-${NAME}.log"
else
  mkdir -p "$BRIDGE_ROOT/services"
  LOG_PATH="$BRIDGE_ROOT/services/${NAME}.log"
fi

# Atomic write: stage the unit next to its final path, fsync by using mv -f.
TMP_UNIT="${UNIT_PATH}.new"
{
  echo "[Unit]"
  echo "Description=Bridge service ${NAME} (owner: ${BRIDGE_DISPLAY_NAME:-unknown}, task: ${BRIDGE_TASK_GID:-unknown})"
  echo "After=network-online.target"
  echo ""
  echo "[Service]"
  echo "Type=simple"
  echo "WorkingDirectory=${WORKDIR}"
  echo "Environment=PYTHONUNBUFFERED=1"
  for line in "${ENV_LINES[@]}"; do
    echo "$line"
  done
  echo "ExecStart=${EXEC_START}"
  echo "Restart=on-failure"
  echo "RestartSec=3"
  echo "StandardOutput=append:${LOG_PATH}"
  echo "StandardError=append:${LOG_PATH}"
  echo ""
  echo "[Install]"
  echo "WantedBy=default.target"
} > "$TMP_UNIT"
chmod 0644 "$TMP_UNIT"
mv -f "$TMP_UNIT" "$UNIT_PATH"

systemctl --user daemon-reload
# enable so default.target wants it — survives `systemctl --user restart`
# cycles within this login. Does NOT survive a reboot (no linger).
systemctl --user enable "$UNIT" >/dev/null 2>&1 || true
systemctl --user restart "$UNIT"

# Register in the bridge-wide registry so the reaper and the health check
# both see it. Lock with flock to serialize concurrent calls.
REGISTRY="${BRIDGE_ROOT}/services.json"
LOCK="${BRIDGE_ROOT}/.services.lock"
touch "$LOCK"
exec 9>"$LOCK"
flock 9
if [[ ! -s "$REGISTRY" ]]; then
  echo '{"services":{}}' > "$REGISTRY"
  chmod 0600 "$REGISTRY"
fi

python3 - "$REGISTRY" "$NAME" "$UNIT" "$WORKDIR" "$LOG_PATH" "$PORT" "$BRIDGE_TASK_GID" "$BRIDGE_DISPLAY_NAME" "$EXEC_START" <<'PY'
import json, os, sys, tempfile, time
reg_path, name, unit, workdir, logp, port, gid, disp, exec_start = sys.argv[1:10]
with open(reg_path) as f:
    reg = json.load(f)
reg.setdefault("services", {})
reg["services"][name] = {
    "unit": unit,
    "workdir": workdir,
    "log": logp,
    "port": int(port) if port else None,
    "task_gid": gid or None,
    "display_name": disp or None,
    "exec_start": exec_start,
    "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
dir_ = os.path.dirname(reg_path)
fd, tmp = tempfile.mkstemp(prefix=".services.", dir=dir_)
try:
    with os.fdopen(fd, "w") as f:
        json.dump(reg, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, reg_path)
except Exception:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
PY

# Quick readback — not a full health probe, just confirm systemd thinks it's
# active. The watcher's health check does the real port probe each tick.
if ! systemctl --user is-active --quiet "$UNIT"; then
  echo "start-service.sh: WARNING: ${UNIT} not active after start; see ${LOG_PATH}" >&2
  systemctl --user status --no-pager "$UNIT" >&2 || true
  exit 1
fi

echo "start-service.sh: ${UNIT} active; log=${LOG_PATH}${PORT:+; port=${PORT}}"
