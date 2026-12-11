"""Live ADB tools for OWNER's <NAME> phone, exposed through the merged phone-mcp gateway (PROJ-N, ADB round).

Link: the fixed always-on endpoint (PROJ-N, 192.0.2.1:5555 over Tailscale) is tried first; if the
device is already attached over wireless debugging (mDNS) that serial is used. Emulators and the car
head unit are never targeted. Every call re-checks the link and reconnects once if it dropped.
"""
import os, re, io, json, time, base64, threading, subprocess, collections

HERE = os.path.dirname(os.path.abspath(__file__))
import sys
sys.path.append(os.path.join(HERE, 'vendor'))   # Pillow, for screenshot downscale
ADB = os.path.expanduser('~/bin/adb')
PHONE_MODEL = '25102PCBEG'
ENDPOINT = '192.0.2.1:5555'
CAP_DIR = os.path.join(HERE, 'adb-capture')
FILE_DIR = os.path.join(HERE, 'adb-files')
MAX_OUT = 4000
_conn_lock = threading.Lock()
_logcat = {'p': None, 'file': None, 'started': 0, 'pid': None, 'pkg': None, 'tag': None}
_logcat_lock = threading.Lock()
SYSTEM_PREFIXES = ('android', 'com.android.', 'com.<NAME>.', 'com.<NAME>.', 'com.google.android.gms', 'com.google.android.gsf')


def _run(args, timeout=20):
    try:
        p = subprocess.run([ADB, *args], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'adb timed out after {timeout}s: {" ".join(args[:3])}')
    return p.returncode, p.stdout, p.stderr.decode('utf-8', 'replace')


def _devices():
    _, out, _ = _run(['devices', '-l'], 10)
    res = []
    for line in out.decode('utf-8', 'replace').splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            res.append({'serial': parts[0], 'state': parts[1], 'info': ' '.join(parts[2:])})
    return res


def _is_phone(d):
    return d['state'] == 'device' and ('model:' + PHONE_MODEL) in d['info'] and not d['serial'].startswith('emulator-')


def _phone_serial():
    """Return the phone's adb serial, reconnecting to the fixed endpoint if it is not attached."""
    ph = [d for d in _devices() if _is_phone(d)]
    if ph:
        return ph[0]['serial']
    with _conn_lock:
        ph = [d for d in _devices() if _is_phone(d)]
        if ph:
            return ph[0]['serial']
        _run(['disconnect', ENDPOINT], 8)
        _, out, err = _run(['connect', ENDPOINT], 10)
        time.sleep(1)
        ph = [d for d in _devices() if _is_phone(d)]
        if ph:
            return ph[0]['serial']
    raise RuntimeError('phone not reachable over ADB: fixed endpoint ' + ENDPOINT + ' did not answer and no '
                       'wireless-debug device is attached. Phone may be off, asleep, or off Tailscale; retry in a minute.')


def _adb(args, timeout=20, serial=None):
    s = serial or _phone_serial()
    rc, out, err = _run(['-s', s, *args], timeout)
    return rc, out, err


def _text(b):
    return b.decode('utf-8', 'replace')


def _cap(s, n=MAX_OUT):
    s = s.strip()
    return s if len(s) <= n else s[:n] + f'\n...[truncated {len(s) - n} chars]'


def _grep(text, pattern, tail):
    lines = text.splitlines()
    if pattern:
        try:
            rx = re.compile(pattern, re.I)
        except re.error as e:
            raise ValueError('bad grep pattern: ' + str(e))
        lines = [l for l in lines if rx.search(l)]
    if tail:
        lines = lines[-tail:]
    return '\n'.join(lines)


def _link_label(serial):
    return 'fixed endpoint ' + ENDPOINT if serial == ENDPOINT else 'wireless-debug device ' + serial[:24]


# ---------------- adb_status ----------------
def adb_status(a):
    serial = _phone_serial()
    _, m, _ = _adb(['shell', 'getprop', 'ro.product.model'], 10, serial)
    _, v, _ = _adb(['shell', 'getprop', 'ro.build.version.release'], 10, serial)
    _, pw, _ = _adb(['shell', 'dumpsys', 'power'], 10, serial)
    wake = re.search(r'mWakefulness=(\w+)', _text(pw))
    _, fw, _ = _adb(['shell', 'dumpsys', 'window', 'windows'], 15, serial)
    focus = re.search(r'mCurrentFocus=.*?\s(\S+/\S+)\}', _text(fw))
    others = [d['serial'] for d in _devices() if d['serial'] != serial and d['state'] == 'device']
    return json.dumps({
        'link': 'connected', 'via': _link_label(serial), 'model': _text(m).strip(),
        'android': _text(v).strip(), 'screen': (wake.group(1) if wake else 'unknown'),
        'front_app': (focus.group(1) if focus else 'unknown'),
        'ignored_devices': others, 'note': 'emulators and the car head unit are never targeted',
    }, ensure_ascii=False)


# ---------------- adb_shell ----------------
def adb_shell(a):
    cmd = (a.get('command') or '').strip()
    if not cmd:
        raise ValueError('command is required')
    if len(cmd) > 1000:
        raise ValueError('command too long (max 1000 chars)')
    t = max(1, min(int(a.get('timeout_s') or 20), 45))
    rc, out, err = _adb(['shell', cmd], t + 5)
    text = _text(out) + (('\n[stderr] ' + err.strip()) if err.strip() else '')
    body = _grep(text, a.get('grep'), int(a.get('tail') or 200))
    return json.dumps({'exit_code': rc, 'output': _cap(body)}, ensure_ascii=False)


# ---------------- adb_logcat ----------------
def _logcat_running():
    p = _logcat['p']
    return p is not None and p.poll() is None


def _logcat_stop():
    p = _logcat['p']
    if p is not None and p.poll() is None:
        p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
    _logcat['p'] = None


def adb_logcat(a):
    action = a.get('action') or 'dump'
    with _logcat_lock:
        if action == 'start':
            pkg = (a.get('package') or '').strip()
            tag = (a.get('tag') or '').strip()
            if pkg and not re.fullmatch(r'[A-Za-z0-9_.]{1,200}', pkg):
                raise ValueError('bad package name')
            if tag and not re.fullmatch(r'[A-Za-z0-9_.\-]{1,64}', tag):
                raise ValueError('bad tag')
            _logcat_stop()
            serial = _phone_serial()
            pid = None
            if pkg:
                _, o, _ = _adb(['shell', 'pidof', '-s', pkg], 10, serial)
                pid = _text(o).strip() or None
            args = ['-s', serial, 'logcat', '-v', 'time', '-T', '1']
            if pid:
                args += ['--pid=' + pid]
            if tag:
                args += [tag + ':V', '*:S']
            os.makedirs(CAP_DIR, exist_ok=True)
            path = os.path.join(CAP_DIR, 'logcat.log')
            f = open(path, 'w')
            _logcat.update(p=subprocess.Popen([ADB, *args], stdout=f, stderr=subprocess.DEVNULL),
                           file=path, started=time.time(), pid=pid, pkg=pkg or None, tag=tag or None)
            return json.dumps({'capturing': True, 'package': pkg or None, 'pid': pid, 'tag': tag or None,
                               'auto_stop_after_s': 900, 'note': 'if the app restarts, start again to refresh the pid'})
        if action == 'stop':
            n = 0
            path = _logcat.get('file')
            was = _logcat_running()
            _logcat_stop()
            if path and os.path.exists(path):
                n = sum(1 for _ in open(path, errors='replace'))
            return json.dumps({'capturing': False, 'was_running': was, 'lines_captured': n})
        if action != 'dump':
            raise ValueError('action must be start, dump or stop')
        if _logcat_running() and time.time() - _logcat['started'] > 900:
            _logcat_stop()
        path = _logcat.get('file')
        if not path or not os.path.exists(path):
            return json.dumps({'capturing': False, 'output': 'no capture yet; call with action=start first'})
        lines = int(a.get('lines') or 50)
        lines = max(1, min(lines, 300))
        size = os.path.getsize(path)
        with open(path, 'rb') as f:
            f.seek(max(0, size - 2_000_000))
            raw = _text(f.read())
        body = _grep(raw, a.get('grep'), lines)
        return json.dumps({'capturing': _logcat_running(), 'package': _logcat['pkg'], 'pid': _logcat['pid'],
                           'output': _cap(body)}, ensure_ascii=False)


# ---------------- adb_screencap ----------------
def adb_screencap(a):
    rc, png, err = _adb(['exec-out', 'screencap', '-p'], 25)
    if rc != 0 or not png.startswith(b'\x89PNG'):
        raise RuntimeError('screencap failed: ' + (err.strip() or 'no image data'))
    os.makedirs(CAP_DIR, exist_ok=True)
    stamp = time.strftime('%Y%m%d-%H%M%S')
    with open(os.path.join(CAP_DIR, f'screen-{stamp}.png'), 'wb') as f:
        f.write(png)
    shown = '?'
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(png)).convert('RGB')
        w = int(a.get('max_width') or 540)
        w = max(160, min(w, 1080))
        if im.width > w:
            im = im.resize((w, int(im.height * w / im.width)))
        buf = io.BytesIO(); im.save(buf, 'JPEG', quality=72)
        data, mime, shown = buf.getvalue(), 'image/jpeg', f'{im.width}x{im.height}'
    except ImportError:
        data, mime = png, 'image/png'
    if len(data) > 900_000:
        return json.dumps({'error': 'image too large to inline', 'bytes': len(data), 'max_width_hint': 'retry with max_width=360'})
    return {'_image': {'mime': mime, 'b64': base64.b64encode(data).decode()},
            'text': f'phone screenshot {shown} px, {len(data)//1024} KB (full-res PNG kept on server)'}


# ---------------- adb_install / adb_uninstall ----------------
def adb_install(a):
    p = os.path.realpath(os.path.expanduser(a.get('apk_path') or ''))
    home = os.path.realpath(os.path.expanduser('~'))
    if not p.startswith(home + os.sep) or not p.endswith('.apk') or not os.path.isfile(p):
        raise ValueError('apk_path must be an existing .apk file under the server home folder')
    r = subprocess.run([os.path.expanduser('~/bin/phone-install'), p], capture_output=True, text=True, timeout=230)
    msgs = {0: 'installed', 1: 'failed', 2: 'phone not connected', 3: 'phone locked: unlock it and retry',
            4: 'package was denied before (<NAME> remembers): needs a phone-side install', 5: 'install-permission re-verify failed'}
    out = _cap((r.stdout + r.stderr).strip(), 1500)
    return json.dumps({'code': r.returncode, 'result': msgs.get(r.returncode, 'unknown'), 'output': out}, ensure_ascii=False)


def adb_uninstall(a):
    pkg = (a.get('package') or '').strip()
    if not re.fullmatch(r'[A-Za-z0-9_.]{3,200}', pkg):
        raise ValueError('bad package name')
    if pkg.startswith(SYSTEM_PREFIXES):
        raise ValueError('refused: system package')
    if (a.get('confirm') or '').strip() != pkg:
        raise ValueError('uninstall needs confirm set to the exact package name; ask OWNER first')
    rc, out, err = _adb(['uninstall', pkg], 60)
    return json.dumps({'ok': 'Success' in _text(out), 'output': _cap(_text(out) + err, 500)})


# ---------------- adb_pull / adb_push ----------------
_REMOTE_OK = ('/sdcard/', '/storage/emulated/0/', '/data/local/tmp/')


def _remote_ok(p):
    return bool(p) and p.startswith(_REMOTE_OK) and '..' not in p


def adb_pull(a):
    rp = (a.get('remote_path') or '').strip()
    if not _remote_ok(rp):
        raise ValueError('remote_path must start with /sdcard/, /storage/emulated/0/ or /data/local/tmp/')
    os.makedirs(FILE_DIR, exist_ok=True)
    name = re.sub(r'[^A-Za-z0-9._-]', '_', os.path.basename(rp))[:120] or 'pulled.bin'
    local = os.path.join(FILE_DIR, name)
    rc, out, err = _adb(['pull', rp, local], 120)
    if rc != 0 or not os.path.exists(local):
        raise RuntimeError('pull failed: ' + (err.strip() or _text(out).strip())[:300])
    size = os.path.getsize(local)
    res = {'saved_on_server': local, 'bytes': size}
    if size <= 3000:
        try:
            res['content'] = open(local, encoding='utf-8').read()
        except UnicodeDecodeError:
            res['content'] = '(binary, not inlined)'
    return json.dumps(res, ensure_ascii=False)


def adb_push(a):
    rp = (a.get('remote_path') or '').strip()
    content = a.get('content')
    if not _remote_ok(rp):
        raise ValueError('remote_path must start with /sdcard/, /storage/emulated/0/ or /data/local/tmp/')
    if not isinstance(content, str) or len(content.encode()) > 200_000:
        raise ValueError('content must be text, max 200 KB')
    os.makedirs(FILE_DIR, exist_ok=True)
    local = os.path.join(FILE_DIR, 'push-' + str(int(time.time())) + '.tmp')
    with open(local, 'w', encoding='utf-8') as f:
        f.write(content)
    try:
        rc, out, err = _adb(['push', local, rp], 120)
    finally:
        os.remove(local)
    if rc != 0:
        raise RuntimeError('push failed: ' + (err.strip() or _text(out).strip())[:300])
    return json.dumps({'ok': True, 'remote_path': rp, 'bytes': len(content.encode())})


# ---------------- registration ----------------
def register(add, S):
    add('adb_status', adb_status, "Live ADB link to OWNER's <NAME> phone: connected or not, model, Android version, screen on/off, front app. Reconnects automatically. Read-only.", S(), 20)
    add('adb_shell', adb_shell, 'Run a shell command on OWNER\'s phone over live ADB (arbitrary command). Optional grep (regex filter on lines) and tail (last N lines, default 200). Output truncated to ~4000 chars.',
        S({'command': {'type': 'string'}, 'timeout_s': {'type': 'integer'}, 'grep': {'type': 'string'}, 'tail': {'type': 'integer'}}, ['command']), 40, True, 60)
    add('adb_logcat', adb_logcat, 'Phone logcat. action=start begins capturing (optional package and tag filter; auto-stops after 15 min), action=dump returns the last N lines (optional grep), action=stop ends capture. Output small.',
        S({'action': {'type': 'string', 'enum': ['start', 'dump', 'stop']}, 'package': {'type': 'string'}, 'tag': {'type': 'string'}, 'lines': {'type': 'integer'}, 'grep': {'type': 'string'}}, ['action']), 30)
    add('adb_screencap', adb_screencap, "Screenshot of OWNER's phone screen over live ADB, returned as an inline image (JPEG, downscaled). Read-only.",
        S({'max_width': {'type': 'integer'}}), 15, False, 40)
    add('adb_install', adb_install, 'Install an APK on OWNER\'s phone (handles the <NAME> Install-via-USB dialog). apk_path must be an existing .apk under the server home folder. Takes up to a few minutes.',
        S({'apk_path': {'type': 'string'}}, ['apk_path']), 4, True, 230)
    add('adb_uninstall', adb_uninstall, 'Uninstall a user app from OWNER\'s phone. Needs confirm equal to the exact package name, and only after OWNER OKs it in chat. System packages are refused.',
        S({'package': {'type': 'string'}, 'confirm': {'type': 'string'}}, ['package', 'confirm']), 4, True, 70)
    add('adb_pull', adb_pull, 'Copy a file from the phone (under /sdcard/ or /data/local/tmp/) to the server. Small text files are returned inline. Read-only on the phone.',
        S({'remote_path': {'type': 'string'}}, ['remote_path']), 10, False, 130)
    add('adb_push', adb_push, 'Write a text file to the phone (under /sdcard/ or /data/local/tmp/) from the given content, max 200 KB. Creates or overwrites that file.',
        S({'remote_path': {'type': 'string'}, 'content': {'type': 'string'}}, ['remote_path', 'content']), 10, True, 130)
