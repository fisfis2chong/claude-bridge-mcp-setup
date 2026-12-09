#!/usr/bin/env bash
# Queue a smoke-test Claude Code Bridge task by POSTing to Asana directly.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [ -z "${ASANA_TOKEN:-}" ]; then
  ASANA_TOKEN=$(grep '^ASANA_TOKEN=' "$ROOT/bridge.env" | cut -d= -f2-)
fi
if [ -z "${ASANA_PROJECT_GID:-}" ]; then
  ASANA_PROJECT_GID=$(grep '^ASANA_PROJECT_GID=' "$ROOT/bridge.env" | cut -d= -f2)
fi
: "${ASANA_PROJECT_GID:?set in bridge.env}"
: "${ASANA_TOKEN:?set in bridge.env}"
export ASANA_TOKEN ASANA_PROJECT_GID

NAME="${1:-smoke-test $(date +%Y-%m-%d\ %H:%M)}"
NOTES="${2:-cwd: /tmp
Ask me 'should I write a hello file (y/n)?' and wait for my answer. If y, write /tmp/claude-code-bridge-hello.txt with the text 'hello from bridge' and then say done. If n, say ok, skipping.}"
export NAME NOTES

python3 - <<'PY'
import json, os, urllib.request
TOKEN=os.environ["ASANA_TOKEN"]
PROJ=os.environ["ASANA_PROJECT_GID"]
NAME=os.environ["NAME"]
NOTES=os.environ["NOTES"]
H={"Authorization":f"Bearer {TOKEN}","Accept":"application/json"}

# find Queued section gid
req=urllib.request.Request(
  f"https://tracker.example.net/api/1.0/projects/{PROJ}/sections?opt_fields=gid,name",
  headers=H)
sections=json.loads(urllib.request.urlopen(req,timeout=20).read())["data"]
queued=next((s["gid"] for s in sections if s["name"]=="Queued"), None)
if not queued:
    raise SystemExit("Queued section not found")

# create task in that section
body=json.dumps({"data":{
  "projects":[PROJ],
  "memberships":[{"project":PROJ,"section":queued}],
  "name":NAME,
  "notes":NOTES,
}}).encode()
req=urllib.request.Request(
  "https://tracker.example.net/api/1.0/tasks",
  data=body,
  headers={**H,"Content-Type":"application/json"},
  method="POST")
resp=json.loads(urllib.request.urlopen(req,timeout=20).read())
task=resp["data"]
print(f"queued task gid={task['gid']} name={task['name']!r}")
print(f"url: https://tracker.example.net/0/{PROJ}/{task['gid']}")
PY
