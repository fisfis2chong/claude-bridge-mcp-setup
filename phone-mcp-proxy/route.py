#!/usr/bin/env python3
"""route.py proxy|direct|status  -- flips the app.example.com CNAME between the OWNER proxy tunnel and the phone's own (old) tunnel.
'direct' is the one-step rollback. `watch` = auto-fallback loop (direct if proxy unhealthy, back when healthy; touch PINNED_DIRECT to stop auto-return)."""
import sys, os, time, json, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cf import api
Z = '<HEXID>'; REC = '<HEXID>'
OLD = 'host.example.net'
NEW = 'host.example.net'
HERE = os.path.dirname(os.path.abspath(__file__))
def cur(): return api('GET', f'/zones/{Z}/dns_records/{REC}')['result']['content']
def setto(c):
    r = api('PATCH', f'/zones/{Z}/dns_records/{REC}', {'content': c, 'proxied': True}); return r['success']
def healthy():
    try:
        d = json.load(urllib.request.urlopen('http://127.0.0.1:8797/_proxy_health', timeout=4))
        if not d.get('ok'): return False
        # tunnel up end-to-end: public hostname reaches proxy only if CNAME is NEW; check connector via local log instead
        return os.system('systemctl --user is-active --quiet bridge-svc-phone-mcp-cf.service') == 0
    except Exception: return False
if __name__ == '__main__':
    a = sys.argv[1]
    if a == 'proxy': print(setto(NEW))
    elif a == 'direct': print(setto(OLD))
    elif a == 'status': print('proxy' if cur() == NEW else 'direct' if cur() == OLD else cur())
    elif a == 'watch':
        bad = good = 0
        while True:
            if healthy(): good += 1; bad = 0
            else: bad += 1; good = 0
            try:
                c = cur()
                if bad >= 3 and c == NEW:
                    setto(OLD); print(time.ctime(), 'proxy down -> direct', flush=True)
                elif good >= 4 and c == OLD and not os.path.exists(os.path.join(HERE, 'PINNED_DIRECT')):
                    setto(NEW); print(time.ctime(), 'proxy healthy -> proxy', flush=True)
            except Exception as e: print('watch err', type(e).__name__, flush=True)
            time.sleep(15)
