#!/usr/bin/env bash
# Move an Asana task to a named section inside the bridge project. Minimal,
# non-interactive helper used by maintenance tasks.
#
# Usage: move-to-section.sh <task_gid> <section_name>
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$ROOT/bridge.env"
# Source the env file; swallow comments and unrelated lines.
# shellcheck disable=SC1090
set -a; source "$ENV_FILE"; set +a
if [[ -z "${ASANA_TOKEN:-}" || -z "${ASANA_PROJECT_GID:-}" ]]; then
  echo "ASANA_TOKEN/ASANA_PROJECT_GID not loaded" >&2
  exit 1
fi
TASK="${1:?task_gid required}"
NAME="${2:?section name required}"
SECS_JSON=$(curl -fsS \
  -H "Authorization: Bearer $ASANA_TOKEN" \
  "https://tracker.example.net/api/1.0/projects/$ASANA_PROJECT_GID/sections?opt_fields=gid,name")
SECT_GID=$(python3 -c "
import json, sys
data = json.loads(sys.stdin.read())
name = sys.argv[1]
for s in data.get('data', []):
    if s.get('name') == name:
        print(s.get('gid')); break
else:
    sys.exit('section not found: ' + name)
" "$NAME" <<<"$SECS_JSON")
curl -fsS -X POST \
  -H "Authorization: Bearer $ASANA_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"data\":{\"task\":\"$TASK\"}}" \
  "https://tracker.example.net/api/1.0/sections/$SECT_GID/addTask" > /dev/null
echo "moved $TASK -> $NAME ($SECT_GID)"
