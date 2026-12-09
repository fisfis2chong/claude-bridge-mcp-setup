#!/usr/bin/env python3
"""One-time key hand-over page for the config-backup encryption key.
GET /k/<token>        -> interstitial (link-preview bots cannot burn the link: only the POST reveals)
POST /k/<token>/show  -> shows the key ONCE (copy / download), then the link is dead (410)
Expires after TTL. The key is read from $SECRETS_DIR/<secret-file> at reveal time; nothing is logged.
usage: keypage.py PORT [TTL_HOURS]   (token is generated at first start and written to ~/.mcp-backup/keydrop.url.txt, mode 600)"""
import os, sys, json, time, hmac, hashlib, secrets, html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
HOME = os.path.expanduser("~")
STATE = os.path.join(HOME, ".mcp-backup", "keydrop.state")
KEYFILE = os.path.join(HOME, "$SECRETS_DIR", "backup-crypt.key")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8801
TTL = float(sys.argv[2]) if len(sys.argv) > 2 else 48

def load():
    try: return json.load(open(STATE))
    except Exception: return None
def save(s):
    fd = os.open(STATE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600); os.write(fd, json.dumps(s).encode()); os.close(fd)
def h(t): return hashlib.sha256(t.encode()).hexdigest()

st = load()
if not st:
    tok = secrets.token_urlsafe(32)
    st = {"hash": h(tok), "exp": time.time() + TTL * 3600, "used": False}
    save(st)
    fd = os.open(os.path.join(HOME, ".mcp-backup", "keydrop.url.txt"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, (tok + "\n").encode()); os.close(fd)

TSTATE = os.path.join(HOME, ".mcp-backup", "tokdrop.state")
def tload():
    try: return json.load(open(TSTATE))
    except Exception: return None
def tsave(x):
    fd = os.open(TSTATE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600); os.write(fd, json.dumps(x).encode()); os.close(fd)
if not tload():
    ttok = secrets.token_urlsafe(32)
    tsave({"hash": h(ttok), "exp": time.time() + 72 * 3600, "used": False})
    fd = os.open(os.path.join(HOME, ".mcp-backup", "tokdrop.url.txt"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, (ttok + "\n").encode()); os.close(fd)
def tok_save(token):
    import urllib.request
    req = urllib.request.Request("https://api.github.com/user", headers={"Authorization": "Bearer " + token, "User-Agent": "backup-setup"})
    try: login = json.load(urllib.request.urlopen(req, timeout=20)).get("login", "")
    except Exception: return False, "GitHub rejected the token. Nothing saved; the link stays valid, paste a fresh token."
    if login.lower() != "OWNER": return False, "Token belongs to a different account. Nothing saved."
    path = os.path.join(HOME, "$SECRETS_DIR", "github.env")
    lines = [l for l in open(path).read().splitlines() if not l.startswith("GITHUB_BACKUP_TOKEN=")]
    lines.append("GITHUB_BACKUP_TOKEN=" + token)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600); os.write(fd, ("\n".join(lines) + "\n").encode()); os.close(fd)
    os.replace(path + ".tmp", path)
    return True, "ok"

CSS = "body{font-family:system-ui,sans-serif;max-width:34rem;margin:2rem auto;padding:0 16px;background:#111;color:#eee}button,a.b{font-size:1.1rem;padding:.7rem 1.2rem;border:0;border-radius:8px;background:#2f81f7;color:#fff;margin:.3rem .3rem .3rem 0;text-decoration:none;display:inline-block}textarea{width:100%;height:5rem;font-family:monospace;background:#222;color:#0f0;border:1px solid #444;padding:.5rem}"
def page(body, code=200):
    return code, f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><meta name=robots content=noindex><title>One-time key</title><style>{CSS}</style>{body}"

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, body):
        b = body.encode(); self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer"); self.send_header("X-Robots-Tag", "noindex")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def _auth(self, path):
        s = load() or st
        parts = path.strip("/").split("/")
        if len(parts) < 2 or parts[0] != "k" or not hmac.compare_digest(h(parts[1]), s["hash"]): return None, page("<h2>Not found</h2>", 404)
        if s["used"]: return None, page("<h2>Already used</h2><p>This one-time link has been consumed.</p>", 410)
        if time.time() > s["exp"]: return None, page("<h2>Expired</h2>", 410)
        return (s, parts), None
    def _tauth(self, path):
        t = tload(); parts = path.strip("/").split("/")
        if not t or len(parts) < 2 or not hmac.compare_digest(h(parts[1]), t["hash"]): return None, page("<h2>Not found</h2>", 404)
        if t["used"]: return None, page("<h2>Already used</h2><p>This one-time link is disabled.</p>", 410)
        if time.time() > t["exp"]: return None, page("<h2>Expired</h2>", 410)
        return (t, parts), None
    def do_GET(self):
        if self.path.startswith("/t/"):
            ok, err = self._tauth(self.path.split("?")[0])
            if err: return self._send(*err)
            return self._send(*page("<h2>GitHub token hand-over</h2><p>Paste the fine-grained token for OWNER. It is checked against GitHub, saved to the server, and this page then disables itself.</p>"
                f"<form method=post action='/t/{ok[1][1]}/save'><input type=password name=token placeholder='github_pat_...' autocomplete=off required style='width:100%;padding:.7rem;font-size:1rem'><br><br><button>Save token</button></form>"))
        ok, err = self._auth(self.path.split("?")[0])
        if err: return self._send(*err)
        self._send(*page("<h2>Backup encryption key</h2><p>Opening this reveals the key <b>once</b>. Save it to Google Password Manager right away; the link then dies.</p>"
                         f"<form method=post action='/k/{ok[1][1]}/show'><button>Reveal key (one time)</button></form>"))
    def do_POST(self):
        if self.path.startswith("/t/"):
            ok, err = self._tauth(self.path.split("?")[0])
            if err: return self._send(*err)
            n = int(self.headers.get("Content-Length", 0) or 0)
            from urllib.parse import parse_qs
            tk = parse_qs(self.rfile.read(min(n, 4096)).decode()).get("token", [""])[0].strip()
            good, msg = tok_save(tk)
            if not good: return self._send(*page("<h3>" + html.escape(msg) + "</h3>", 400))
            t = ok[0]; t["used"] = True; tsave(t)
            return self._send(*page("<h3>SAVED. Token validated against GitHub and stored. This page is now disabled.</h3>"))
        ok, err = self._auth(self.path.split("?")[0])
        if err or not self.path.rstrip("/").endswith("/show"): return self._send(*(err or page("<h2>Not found</h2>", 404)))
        s = ok[0]; s["used"] = True; save(s)
        try: key = open(KEYFILE).read().strip()
        except Exception: return self._send(*page("<h2>Key unavailable</h2>", 500))
        k = html.escape(key)
        self._send(*page(f"<h2>Key (shown once)</h2><textarea id=k readonly onclick=this.select()>{k}</textarea>"
            "<button onclick=\"navigator.clipboard.writeText(document.getElementById('k').value).then(()=>this.textContent='Copied')\">Copy</button>"
            "<button onclick=\"var a=document.createElement('a');a.href=URL.createObjectURL(new Blob([document.getElementById('k').value+'\\n']));a.download='nas-config-backup-key.txt';a.click()\">Download</button>"
            "<p>Store it in Google Password Manager (entry: <b>nas-config-backup key</b>). This page will not show it again.</p>"))

ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
