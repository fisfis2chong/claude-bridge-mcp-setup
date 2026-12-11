"""Server-side tools exposed through the merged phone-mcp connector (OWNER-answered; never touch the phone)."""
import os, sys, re, json, time, collections, threading, asyncio, importlib.util, urllib.request, urllib.parse
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.expanduser('~/github-mcp'))
os.environ.setdefault('CLAUDE_USAGE_MCP_TOKEN', 'unused')
import logging
for _n in ('httpx','httpcore','mcp'): logging.getLogger(_n).setLevel(logging.WARNING)
import dsclient

def _envfile(f):
    d = {}
    try:
        for l in open(os.path.expanduser('$SECRETS_DIR/' + f)):
            m = re.match(r'^([A-Za-z_0-9]+)=(.*)$', l.strip())
            if m: d[m[1]] = m[2].strip('"\'')
    except Exception: pass
    return d
def AL(): return json.load(open(os.path.join(HERE, 'allowlist.json')))   # re-read each call: edits apply live

class RateLimited(Exception): pass
_hits = collections.defaultdict(list); _lock = threading.Lock()
def _rate(key, limit, per=60):
    now = time.time()
    with _lock:
        h = [t for t in _hits[key] if now - t < per]
        if len(h) >= limit: raise RateLimited(f'rate limit: {key} max {limit}/{per}s')
        h.append(now); _hits[key] = h

# ---- output scrubbing: never return secrets ----
_SECRET = re.compile(r'(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}|sk-[A-Za-z0-9_-]{20,}|'
                     r'(?i:(access_token|api[_-]?key|secret|password|local_key|token)["\']?\s*[:=]\s*["\']?)[^\s"\',}]{8,})')
def scrub(s): return _SECRET.sub('[redacted]', s) if isinstance(s, str) else s

# ================= Claude usage =================
_spec = importlib.util.spec_from_file_location('claude_usage_server', os.path.expanduser('~/claude-usage-mcp/server.py'))
_cu = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(_cu)
_uc = {'t': 0, 'v': None}
def _usage(a):
    # cache 90s (and keep last good value on upstream 429) so chat/voice spamming cannot get the OAuth token rate-limited
    if time.time() - _uc['t'] < 90 and _uc['v']: return _uc['v']
    r = _cu.get_claude_usage()
    if 'error' in r and _uc['v']: return _uc['v']
    v = json.dumps(r, ensure_ascii=False)
    if 'error' not in r: _uc.update(t=time.time(), v=v)
    return v

# ================= Home Assistant =================
HA = 'http://127.0.0.1:8123'
def _ha(method, path, body=None):
    tok = open(os.path.expanduser('$SECRETS_DIR/<secret-file>')).read().strip()
    r = urllib.request.Request(HA + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                               headers={'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json'})
    with urllib.request.urlopen(r, timeout=20) as x: return json.loads(x.read() or 'null')
_DROP = {'access_token', 'entity_picture', 'entity_picture_local'}
def _clean_state(e):
    a = {k: v for k, v in e.get('attributes', {}).items() if k not in _DROP}
    return {'entity_id': e['entity_id'], 'state': e['state'], 'name': a.get('friendly_name'), 'attributes': a, 'last_changed': e.get('last_changed')}
def _ha_search(a):
    q = (a.get('query') or '').lower().strip(); dom = (a.get('domain') or '').lower()
    out = []
    for e in _ha('GET', '/api/states'):
        n = e['attributes'].get('friendly_name', '')
        if dom and not e['entity_id'].startswith(dom + '.'): continue
        if q in (e['entity_id'] + ' ' + n).lower(): out.append({'entity_id': e['entity_id'], 'name': n, 'state': e['state']})
    return json.dumps({'count': len(out), 'results': out[:40]}, ensure_ascii=False)
def _ha_get(a):
    eid = a.get('entity_id', '')
    if not re.fullmatch(r'[a-z_]+\.[a-z0-9_]+', eid): raise ValueError('bad entity_id')
    return json.dumps(_clean_state(_ha('GET', '/api/states/' + eid)), ensure_ascii=False, default=str)
def _ha_door(a):
    doors = AL()['ha_doors']; eid = a.get('entity_id'); act = a.get('action')
    if eid not in doors: raise ValueError('entity not on the door allowlist: ' + ', '.join(doors))
    if act not in ('lock', 'unlock'): raise ValueError('action must be lock or unlock')
    _ha('POST', f'/api/services/lock/{act}', {'entity_id': eid}); time.sleep(2)
    return json.dumps({'done': act, 'door': doors[eid], 'state_now': _ha('GET', '/api/states/' + eid)['state']})
def _ha_gate(a):
    eid = AL()['ha_gate_button']
    _ha('POST', '/api/services/button/press', {'entity_id': eid})
    return json.dumps({'done': 'gate open pulse sent (momentary)'})
def _ha_valve(a):
    eid = AL().get('ha_valve'); act = a.get('action')
    if not eid: raise ValueError('hot-water valve is not configured')
    if act not in ('open', 'close'): raise ValueError('action must be open or close')
    dom = eid.split('.')[0]
    svc = {'valve': f'valve/{act}_valve', 'switch': 'switch/turn_on' if act == 'open' else 'switch/turn_off'}[dom]
    _ha('POST', '/api/services/' + svc, {'entity_id': eid}); time.sleep(2)
    return json.dumps({'done': act, 'state_now': _ha('GET', '/api/states/' + eid)['state']})
def _ha_car(a):
    sc = AL()['ha_car_scripts']; act = a.get('action')
    if act not in sc: raise ValueError('action must be one of: ' + ', '.join(sc))
    _ha('POST', '/api/services/script/turn_on', {'entity_id': sc[act]})
    return json.dumps({'done': 'car action started: ' + act})


def _lights_list(a):
    q = (a.get('query') or '').lower()
    out = []
    for e in _ha('GET', '/api/states'):
        d = e['entity_id'].split('.')[0]
        if d not in ('light', 'scene'): continue
        n = e['attributes'].get('friendly_name', '')
        if q and q not in (e['entity_id'] + ' ' + n).lower(): continue
        if d == 'light':
            at = e['attributes']; row = {'id': e['entity_id'], 'name': n, 'state': e['state'], 'group': 'entity_id' in at}
            if e['state'] == 'on' and at.get('brightness') is not None: row['brightness_pct'] = round(at['brightness'] * 100 / 255)
            row['dimmable'] = any(m in (at.get('supported_color_modes') or []) for m in ('brightness', 'color_temp', 'hs', 'xy', 'rgb', 'rgbw', 'rgbww'))
        else: row = {'id': e['entity_id'], 'name': n, 'scene': True}
        out.append(row)
    return json.dumps({'count': len(out), 'lights_and_scenes': out}, ensure_ascii=False)
def _light(a):
    eid = a.get('entity_id', ''); act = a.get('action')
    if not re.fullmatch(r'light\.[a-z0-9_]+', eid): raise ValueError('entity_id must be a light.* entity')
    if act not in ('on', 'off', 'toggle'): raise ValueError('action must be on, off or toggle')
    body = {'entity_id': eid}
    if a.get('brightness_pct') is not None:
        b = int(a['brightness_pct']);
        if not 1 <= b <= 100: raise ValueError('brightness_pct 1-100')
        body['brightness_pct'] = b; act = 'on'
    _ha('POST', f'/api/services/light/turn_{act}' if act != 'toggle' else '/api/services/light/toggle', body); time.sleep(1.5)
    st = _ha('GET', '/api/states/' + eid)
    return json.dumps({'done': True, 'light': st['attributes'].get('friendly_name'), 'state_now': st['state'], 'brightness': st['attributes'].get('brightness')})
def _scene(a):
    eid = a.get('entity_id', '')
    if not re.fullmatch(r'scene\.[a-z0-9_]+', eid): raise ValueError('entity_id must be a scene.* entity')
    _ha('POST', '/api/services/scene/turn_on', {'entity_id': eid}); return json.dumps({'done': 'scene activated', 'scene': eid})

# ================= <NAME> vacuum (PROJ-N) =================
VAC = 'entity.example'
def _vac_rooms_by_map():
    return _ha('GET', '/api/states/' + VAC)['attributes'].get('rooms') or {}
def _vac_active_map(att):
    sel = att.get('selected_map')
    if sel and sel in (att.get('rooms') or {}): return sel
    return AL().get('vacuum_default_map', 'Map 2')   # robot asleep -> selected_map unknown; use the home's main map
def _vac_list(a):
    st = _ha('GET', '/api/states/' + VAC); att = st['attributes']; am = _vac_active_map(att)
    rooms = [{'id': r['id'], 'name': r['name']} for r in (att.get('rooms') or {}).get(am, [])]
    return json.dumps({'vacuum': 'L40s Pro Ultra', 'state': st['state'], 'battery_pct': _ha('GET', '/api/states/entity.example')['state'], 'map': am, 'rooms': rooms}, ensure_ascii=False)
def _vac_clean(a):
    names = a.get('rooms')
    if isinstance(names, str): names = [names]
    if not names or not isinstance(names, list) or len(names) > 6: raise ValueError('rooms: list of 1-6 room names (see vacuum_list_rooms)')
    att = _ha('GET', '/api/states/' + VAC)['attributes']; am = _vac_active_map(att)
    byname = {}
    for r in (att.get('rooms') or {}).get(am, []): byname.setdefault(r['name'].strip().lower(), r['id'])
    ids = []
    for n in names:
        k = str(n).strip().lower()
        if k not in byname: raise ValueError(f'unknown room {n!r}; available: ' + ', '.join(sorted(byname)))
        ids.append(byname[k])
    rep = int(a.get('repeats') or 1)
    if not 1 <= rep <= 3: raise ValueError('repeats 1-3')
    DEF = {'mode': 'sweeping_and_mopping', 'suction': 'turbo', 'mop_humidity': 19, 'route': 'standard'}
    a = {**DEF, **{k: v for k, v in a.items() if v is not None}}
    used = {}
    for key, ent, dom in (('mode', 'cleaning_mode', 'select'), ('suction', 'suction_level', 'select'), ('route', 'cleaning_route', 'select'), ('mop_humidity', 'wetness_level', 'number')):
        if a.get(key) is None: continue
        v = a[key]; eid = f'{dom}.l40s_pro_ultra_{ent}'
        if dom == 'number':
            v = int(v)
            if not 1 <= v <= 32: raise ValueError('mop_humidity 1-32')
            _ha('POST', '/api/services/number/set_value', {'entity_id': eid, 'value': v})
        else:
            opts = _ha('GET', '/api/states/' + eid)['attributes'].get('options') or []
            if v not in opts: raise ValueError(f'{key} must be one of: ' + ', '.join(opts))
            _ha('POST', '/api/services/select/select_option', {'entity_id': eid, 'option': v})
        used[key] = v
    if used: time.sleep(2)
    _ha('POST', '/api/services/dreame_vacuum/vacuum_clean_segment', {'entity_id': VAC, 'segments': ids, 'repeats': rep}); time.sleep(4)
    return json.dumps({'started': names, 'segment_ids': ids, 'map': am, 'settings_set': used, 'state_now': _ha('GET', '/api/states/' + VAC)['state']}, ensure_ascii=False)
def _vac_stop(a):
    act = a.get('action')
    if act not in ('stop', 'pause', 'return_to_dock'): raise ValueError('action must be stop, pause or return_to_dock')
    _ha('POST', '/api/services/vacuum/' + {'stop': 'stop', 'pause': 'pause', 'return_to_dock': 'return_to_base'}[act], {'entity_id': VAC}); time.sleep(2)
    return json.dumps({'done': act, 'state_now': _ha('GET', '/api/states/' + VAC)['state']})

def _vac_dry(a):
    act = a.get('action')
    if act not in ('start', 'stop'): raise ValueError('action must be start or stop')
    sb = lambda: _ha('GET', '/api/states/entity.example')['state']
    before = sb(); drying = (before == 'drying')
    if (act == 'start') == drying:
        return json.dumps({'done': 'already ' + ('drying' if drying else 'not drying'), 'base_status': before})
    _ha('POST', '/api/services/button/press', {'entity_id': 'entity.example'}); time.sleep(6)
    now = sb()
    return json.dumps({'requested': act, 'base_status': now, 'drying_left_min': _ha('GET', '/api/states/entity.example')['state'], 'ok': (now == 'drying') == (act == 'start')})
def _vac_dock(a):
    g = lambda e: _ha('GET', '/api/states/entity.example' + e)['state']
    keys = ['clean_water_tank_status', 'dirty_water_tank_status', 'detergent_status', 'dust_bag_status', 'low_water_warning', 'self_wash_base_status', 'drainage_status', 'error', 'drying_left']
    return json.dumps({k: g(k) for k in keys}, ensure_ascii=False)

# ================= Files (FileBrowser) =================
FB = 'http://127.0.0.1:8091'; _fb = {'tok': None, 'exp': 0}
_BLOCK = re.compile(r'(\$SECRETS_DIR|\.ssh|\.env|credentials|id_rsa|\.pem|\.key$|passwd|shadow)', re.I)
def _fbreq(method, path, body=None):
    if _fb['exp'] < time.time():
        e = _envfile('filebrowser.env')
        r = urllib.request.Request(FB + '/api/login', method='POST', data=json.dumps({'username': e['FB_USER'], 'password': e['FB_PASS']}).encode(), headers={'Content-Type': 'application/json'})
        _fb['tok'] = urllib.request.urlopen(r, timeout=15).read().decode().strip('"'); _fb['exp'] = time.time() + 1500
    r = urllib.request.Request(FB + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers={'X-Auth': _fb['tok'], 'Content-Type': 'application/json'})
    with urllib.request.urlopen(r, timeout=30) as x: return json.loads(x.read() or 'null')
def _fbpath(p):
    p = '/' + (p or '').strip('/')
    if '..' in p or _BLOCK.search(p): raise ValueError('path not allowed')
    return p
def _files_list(a):
    d = _fbreq('GET', '/api/resources' + urllib.parse.quote(_fbpath(a.get('path'))))
    items = [{'name': i['name'], 'dir': i['isDir'], 'size': i.get('size'), 'modified': i.get('modified')} for i in (d.get('items') or []) if not _BLOCK.search(i['name'])]
    return json.dumps({'path': d.get('path'), 'count': len(items), 'items': items[:100]}, ensure_ascii=False)
def _files_search(a):
    q = (a.get('query') or '').strip()
    if len(q) < 2: raise ValueError('query too short')
    _fbreq('GET', '/api/resources/')
    r = urllib.request.Request(FB + '/api/search/?query=' + urllib.parse.quote(q), headers={'X-Auth': _fb['tok']})
    out = []
    with urllib.request.urlopen(r, timeout=30) as x:
        for l in x.read().decode().splitlines():
            try: j = json.loads(l)
            except Exception: continue
            if not _BLOCK.search(j.get('path', '')): out.append(j)
            if len(out) >= 40: break
    return json.dumps({'count': len(out), 'results': out}, ensure_ascii=False)
def _files_share(a):
    p = _fbpath(a.get('path')); hrs = int(a.get('expires_hours') or 24)
    hrs = max(1, min(hrs, 168))
    _fbreq('GET', '/api/resources' + urllib.parse.quote(p))   # must exist
    s = _fbreq('POST', '/api/share' + urllib.parse.quote(p), {'expires': str(hrs), 'unit': 'hours'})
    return json.dumps({'url': 'https://app.example.com/share/' + s['hash'], 'expires_in_hours': hrs, 'path': p})

# ================= Meuhedet (existing service, read-only subset) =================
def _meuh_url(): return f"http://127.0.0.1:8790/s/{_envfile('meuhedet.env')['MEUHEDET_MCP_TOKEN']}/mcp"
def _meuh_call(name):
    def f(a):
        if name not in AL()['meuhedet']: raise ValueError('not allowed')
        t, err = dsclient.call_tool(_meuh_url(), name, a)
        if err: raise RuntimeError('meuhedet error')
        return t
    return f

# ================= GitHub (PROJ-N guarded) =================
def _gh_mod():
    """Load ONLY the guard helpers from PROJ-N's server.py (single source of truth for the rules), without importing its web app."""
    if 'ghsrv' in sys.modules: return sys.modules['ghsrv']
    import ast, types, httpx, guard
    src = open(os.path.expanduser('~/github-mcp/server.py')).read(); tree = ast.parse(src)
    want = {'envval', 'gh_token', 'repo_public', '_gh', 'guard_call'}
    body = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in want]
    body += [n for n in tree.body if isinstance(n, ast.Assign) and any(getattr(t, 'id', '') in ('SECRETS_ENV', '_vis', 'HOME') for t in n.targets)]
    m = types.ModuleType('ghsrv'); m.__dict__.update(time=time, httpx=httpx, guard=guard, os=os, json=json)
    exec(compile(ast.Module(body=sorted(body, key=lambda n: n.lineno), type_ignores=[]), 'ghsrv', 'exec'), m.__dict__)
    sys.modules['ghsrv'] = m; return m
def _gh_call(name):
    def f(a):
        al = AL()
        if name not in al['github_read'] and name not in al['github_write_guarded']: raise ValueError('not allowed')
        gh = _gh_mod()
        if name in al['github_write_guarded']:
            fnd = asyncio.run(gh.guard_call(name, a))
            if fnd: raise RuntimeError('BLOCKED by PROJ-N privacy guard: ' + '; '.join(fnd[:8]))
        t, err = dsclient.call_tool('http://127.0.0.1:8794/', name, a, {'Authorization': 'Bearer ' + gh.gh_token()})
        if err: raise RuntimeError(t[:300])
        return t
    return f

RB = ("IMPORTANT: this is a physical-world action. Before calling, say back to OWNER exactly what you are about to do and wait for his explicit OK in the conversation (a misheard voice command must never trigger it). ")
S = lambda props=None, req=None: {'type': 'object', 'properties': props or {}, **({'required': req} if req else {})}
TOOLS = {}
def add(name, fn, desc, schema, limit=30, action=False, timeout=60):
    TOOLS[name] = {'fn': fn, 'limit': limit, 'action': action, 'timeout': timeout,
                   'schema': {'name': name, 'description': desc + ' [served by OWNER]', 'inputSchema': schema}}
add('get_claude_usage', _usage, "OWNER's Claude.ai plan usage/quota (Settings > Usage): current 5h session %, weekly All-models %, per-model weekly %, reset times. Percentages are USED; remaining = 100 - used. Read-only.", S(), 12)
add('ha_search_entities', _ha_search, 'Search Home Assistant entities by name/id substring (optional domain e.g. lock, switch, light). Read-only.', S({'query': {'type': 'string'}, 'domain': {'type': 'string'}}, ['query']), 20)
add('ha_get_state', _ha_get, 'Get the current state and attributes of one Home Assistant entity. Read-only.', S({'entity_id': {'type': 'string'}}, ['entity_id']), 30)
add('ha_list_lights', _lights_list, 'List ALL lights (including light groups) and scenes in the house with on/off state and brightness. Optional name filter.', S({'query': {'type': 'string'}}), 20)
add('ha_light', _light, 'Turn a light or light group on/off/toggle, optionally set brightness_pct (1-100). Use ha_list_lights for entity ids. Safe, reversible; just do it.', S({'entity_id': {'type': 'string'}, 'action': {'type': 'string', 'enum': ['on', 'off', 'toggle']}, 'brightness_pct': {'type': 'integer'}}, ['entity_id', 'action']), 40, False)
add('ha_scene', _scene, 'Activate a Home Assistant scene (entity id from ha_list_lights).', S({'entity_id': {'type': 'string'}}, ['entity_id']), 20, False)
add('ha_door', _ha_door, RB + 'Lock or unlock a door. entity_id must be entity.example or entity.example; action lock|unlock.', S({'entity_id': {'type': 'string', 'enum': ['entity.example', 'entity.example']}, 'action': {'type': 'string', 'enum': ['lock', 'unlock']}}, ['entity_id', 'action']), 6, True)
add('ha_open_gate', _ha_gate, RB + 'Open the gate (momentary pulse, like pressing the keypad button).', S(), 3, True)
add('ha_hot_water_valve', _ha_valve, RB + 'Open or close the hot-water shut-off valve.', S({'action': {'type': 'string', 'enum': ['open', 'close']}}, ['action']), 4, True)
add('ha_car_action', _ha_car, 'Car actions via Home Assistant (<NAME>): flash_lights, find_car, close_windows, start_charging, cool_down. Tell OWNER what you are doing. No lock/unlock here.', S({'action': {'type': 'string', 'enum': list(AL()['ha_car_scripts'])}}, ['action']), 6, True)
add('vacuum_list_rooms', _vac_list, "List the rooms of OWNER's robot vacuum (<NAME> L40s Pro Ultra) plus its state and battery. Read-only.", S(), 20)
add('vacuum_clean_rooms', _vac_clean, "Start the robot vacuum (<NAME> L40s Pro Ultra) cleaning specific rooms by name (e.g. [\"Kitchen\"]); names from vacuum_list_rooms; optional repeats 1-3. STANDING DEFAULT approved by OWNER: unless he asks otherwise it runs with vacuum+mop together (sweeping_and_mopping), suction max (turbo), mop_humidity 19 (1-32), route standard. When OWNER says e.g. 'clean the kitchen', just call it with rooms only: no confirmation needed. Override via mode, suction, mop_humidity, route.", S({'rooms': {'type': 'array', 'items': {'type': 'string'}}, 'repeats': {'type': 'integer'}, 'mode': {'type': 'string', 'enum': ['sweeping', 'mopping', 'sweeping_and_mopping', 'mopping_after_sweeping']}, 'suction': {'type': 'string', 'enum': ['quiet', 'standard', 'strong', 'turbo']}, 'mop_humidity': {'type': 'integer', 'description': 'mop wetness 1-32'}, 'route': {'type': 'string', 'enum': ['quick', 'standard']}}, ['rooms']), 4, True)
add('vacuum_stop', _vac_stop, 'Stop, pause or send the robot vacuum back to its dock (action: stop | pause | return_to_dock). Safe to call without asking.', S({'action': {'type': 'string', 'enum': ['stop', 'pause', 'return_to_dock']}}, ['action']), 10, True)
add('vacuum_dry_mop', _vac_dry, 'Start or stop mop-pad drying in the robot vacuum dock (action: start | stop). Idempotent, reports the dock state read back. Safe to call without asking.', S({'action': {'type': 'string', 'enum': ['start', 'stop']}}, ['action']), 10, True)
add('vacuum_dock_status', _vac_dock, 'Read-only status of the robot vacuum dock: clean water tank, dirty water tank, detergent, dust bag (installed / not_installed / errors), low-water warning, base state, drying minutes left, robot error.', S(), 20)
add('files_list',_files_list, 'List a folder on OWNER\'s file server (app.example.com). Read-only. path like "/" or "/Documents".', S({'path': {'type': 'string'}}), 20)
add('files_search', _files_search, 'Search the file server by file name. Read-only.', S({'query': {'type': 'string'}}, ['query']), 20)
add('files_create_share', _files_share, 'Create a public expiring share link for a file/folder on the file server (default 24h, max 168h). Tell OWNER the link goes to anyone who has it.', S({'path': {'type': 'string'}, 'expires_hours': {'type': 'integer'}}, ['path']), 6, True)
_MD = {'meuhedet_login_status': 'Is the saved Meuhedet web session logged in? (read-only)', 'meuhedet_list_prescriptions': "OWNER's recent prescriptions and medications (read-only)",
       'meuhedet_list_form17': 'Referrals and Form 17 commitments (read-only)', 'meuhedet_list_appointments': 'Upcoming Meuhedet appointments (read-only)',
       'meuhedet_list_lab_results': 'Lab test history (read-only)', 'meuhedet_list_doctor_requests': 'Requests to the family doctor (read-only)'}
for n, d in _MD.items(): add(n, _meuh_call(n), d, S(), 10)
_GHW = {'get_file_contents': ('Read a file/dir from a GitHub repo', {'owner': 'string', 'repo': 'string', 'path': 'string', 'ref': 'string'}), 'search_code': ('Search code on GitHub', {'query': 'string'}),
        'search_repositories': ('Search GitHub repos', {'query': 'string'}), 'search_issues': ('Search GitHub issues/PRs', {'query': 'string'}), 'list_issues': ('List issues in a repo', {'owner': 'string', 'repo': 'string'}),
        'issue_read': ('Read an issue', {'owner': 'string', 'repo': 'string', 'issue_number': 'integer', 'method': 'string'}), 'list_pull_requests': ('List PRs', {'owner': 'string', 'repo': 'string'}),
        'pull_request_read': ('Read a PR', {'owner': 'string', 'repo': 'string', 'pullNumber': 'integer', 'method': 'string'}), 'list_commits': ('List commits', {'owner': 'string', 'repo': 'string'}), 'list_branches': ('List branches', {'owner': 'string', 'repo': 'string'}),
        'issue_write': ('Create/update an issue (guarded)', {'method': 'string', 'owner': 'string', 'repo': 'string', 'title': 'string', 'body': 'string', 'issue_number': 'integer'}),
        'add_issue_comment': ('Comment on an issue/PR (guarded)', {'owner': 'string', 'repo': 'string', 'issue_number': 'integer', 'body': 'string'}),
        'create_pull_request': ('Open a PR (guarded: diff scanned if repo is public)', {'owner': 'string', 'repo': 'string', 'title': 'string', 'head': 'string', 'base': 'string', 'body': 'string'}),
        'create_branch': ('Create a branch (guarded)', {'owner': 'string', 'repo': 'string', 'branch': 'string', 'from_branch': 'string'}),
        'create_or_update_file': ('Create/update one file (guarded; scanned on public repos)', {'owner': 'string', 'repo': 'string', 'path': 'string', 'content': 'string', 'message': 'string', 'branch': 'string', 'sha': 'string'})}
for n, (d, props) in _GHW.items():
    w = n in AL()['github_write_guarded']
    add('github_' + n, (lambda nn: (lambda a: _gh_call(nn)(a)))(n), 'GitHub (account OWNER): ' + d + '. Privacy guard from PROJ-N applies to writes on public repos.', S({k: {'type': v} for k, v in props.items()}), 15 if w else 30, w)

import adb_tools
adb_tools.register(add, S)

def _enabled(n):
    try: only = json.load(open(os.path.join(HERE, 'enabled_tools.json')))   # staged rollout: only these server tools are exposed
    except Exception: only = None
    if only is not None and n not in only: return False
    if n == 'ha_hot_water_valve': return bool(AL().get('ha_valve'))
    return True
def listing(): return [t['schema'] for n, t in TOOLS.items() if _enabled(n)]
def summarize(name, args):
    s = {k: str(v)[:60] for k, v in args.items() if k not in ('content', 'body', 'password')}
    if 'content' in args or 'body' in args: s['_text_len'] = len(str(args.get('content', args.get('body', ''))))
    return s
def call(name, args):
    t = TOOLS.get(name)
    if not t or not _enabled(name): raise ValueError('unknown tool')
    _rate(name, t['limit'])
    if t['action']: _rate('ALL_ACTIONS', 15)
    # GitHub tool names are prefixed
    a = args
    return scrub(t['fn'](a))
