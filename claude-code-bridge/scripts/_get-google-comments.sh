#!/usr/bin/env bash
set -euo pipefail
ROOT="/path/to/home/claude-code-bridge"
set -a; source "$ROOT/bridge.env"; set +a
curl -fsS \
  -H "Authorization: Bearer $ASANA_TOKEN" \
  "https://tracker.example.net/api/1.0/tasks/<ID>/stories?opt_fields=gid,created_at,text,type&limit=100" \
  | python3 -c "
import json, sys
data = json.loads(sys.stdin.read())
for s in data.get('data', []):
    if s.get('type') != 'comment':
        continue
    t = (s.get('text') or '').strip()
    if 'google' in t.lower() or 'api key' in t.lower() or 'places' in t.lower() or 'secrets' in t.lower():
        print('---', s.get('gid'), s.get('created_at'), '---')
        print(t[:800])
        print()
"
