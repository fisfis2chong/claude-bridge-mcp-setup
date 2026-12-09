import sys, os, json, time, secrets, hashlib, base64, html, threading, asyncio
sys.path.insert(0, os.path.expanduser("~/github-mcp/lib"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from urllib.parse import urlencode, urlparse
import httpx
from fastapi import FastAPI, Request, Form
from fastapi.responses import JSONResponse, HTMLResponse, RedirectResponse, StreamingResponse, Response
import guard

HOME = os.path.expanduser("~")
BASE = "https://app.example.com"
UPSTREAM = "http://127.0.0.1:8794/"
STATE = f"{HOME}/github-mcp/state.json"
SECRETS_ENV = f"{HOME}/$SECRETS_DIR/<secret-file>"
PASS_ENV = f"{HOME}/$SECRETS_DIR/<secret-file>"
EXPECT_LOGIN = "OWNER"
ALLOWED_REDIRECTS = {"https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback"}
lock = threading.Lock()
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def load():
    try:
        return json.load(open(STATE))
    except Exception:
        return {"clients": {}, "codes": {}, "access": {}, "refresh": {}, "setup": {}, "fails": []}


def save(s):
    tmp = STATE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(s, f)
    os.replace(tmp, STATE)


def h(x):
    return hashlib.sha256(x.encode()).hexdigest()


def envval(path, key):
    try:
        for l in open(path):
            if l.startswith(key + "="):
                return l.split("=", 1)[1].strip()
    except Exception:
        pass
    return ""


def gh_token():
    return envval(SECRETS_ENV, "GITHUB_TOKEN")


def passphrase():
    return envval(PASS_ENV, "GHMCP_PASSPHRASE")


PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<meta name=robots content="noindex"><title>GitHub connector</title>
<style>body{{font:16px system-ui;max-width:480px;margin:2rem auto;padding:0 16px}}input,button{{font:inherit;width:100%;padding:.7rem;margin:.4rem 0;box-sizing:border-box}}</style>
{body}"""


def page(body, code=200):
    return HTMLResponse(PAGE.format(body=body), code, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


def rate_limited(s):
    now = time.time()
    s["fails"] = [t for t in s.get("fails", []) if now - t < 900]
    return len(s["fails"]) >= 8


# ---------------- one-time token setup page ----------------
@app.get("/setup/{sid}")
def setup_get(sid: str):
    with lock:
        s = load()
        e = s["setup"].get(h(sid))
        if not e or e["used"] or e["exp"] < time.time():
            return page("<h3>This link is no longer valid.</h3>", 410)
    return page("""<h3>Hand over the GitHub token</h3><p>Paste the fine-grained token for OWNER. It is saved
only on the server and this link then disables itself.</p>
<form method=post><input type=password name=token placeholder="github_pat_..." autocomplete=off required>
<button>Save token</button></form>""")


@app.post("/setup/{sid}")
async def setup_post(sid: str, token: str = Form(...)):
    token = token.strip()
    with lock:
        s = load()
        e = s["setup"].get(h(sid))
        if not e or e["used"] or e["exp"] < time.time():
            return page("<h3>This link is no longer valid.</h3>", 410)
        if rate_limited(s):
            return page("<h3>Too many attempts, wait.</h3>", 429)
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get("https://api.github.com/user", headers={"Authorization": f"Bearer {token}", "User-Agent": "gh-mcp-setup"})
    if r.status_code != 200:
        return page("<h3>INVALID TOKEN: GitHub rejected it. Nothing was saved. Go back and paste a fresh token.</h3>", 400)
    login = r.json().get("login", "")
    if login.lower() != EXPECT_LOGIN:
        return page(f"<h3>Token belongs to a different account ({html.escape(login)}). Expected {EXPECT_LOGIN}.</h3>", 400)
    with lock:
        s = load()
        e = s["setup"].get(h(sid))
        if not e or e["used"]:
            return page("<h3>This link is no longer valid.</h3>", 410)
        # replace GITHUB_TOKEN line, keep others
        lines = []
        try:
            lines = [l for l in open(SECRETS_ENV).read().splitlines() if not l.startswith("GITHUB_TOKEN=")]
        except Exception:
            pass
        lines.append("GITHUB_TOKEN=" + token)
        tmp = SECRETS_ENV + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, SECRETS_ENV)
        e["used"] = True  # disable itself
        save(s)
    scopes = r.headers.get("x-oauth-scopes", "")
    print(f"[setup] token stored for {login}; link disabled", flush=True)
    return page(f"<h3>SAVED: token validated against GitHub and stored for {html.escape(login)}.</h3><p>This page is now disabled. You can close it.</p>")


# ---------------- OAuth 2.1 (for the Claude connector) ----------------
@app.get("/.well-known/oauth-protected-resource{rest:path}")
def prm(rest: str = ""):
    return {"resource": BASE + "/mcp", "authorization_servers": [BASE], "bearer_methods_supported": ["header"]}


@app.get("/.well-known/oauth-authorization-server{rest:path}")
def asm(rest: str = ""):
    return {"issuer": BASE, "authorization_endpoint": BASE + "/authorize", "token_endpoint": BASE + "/token",
            "registration_endpoint": BASE + "/register", "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"]}


@app.post("/register")
async def register(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_client_metadata"}, 400)
    uris = body.get("redirect_uris") or []
    if not uris or any(u not in ALLOWED_REDIRECTS for u in uris):
        return JSONResponse({"error": "invalid_redirect_uri", "error_description": "redirect not allowed"}, 400)
    cid = secrets.token_urlsafe(24)
    with lock:
        s = load()
        s["clients"][cid] = {"redirect_uris": uris, "name": str(body.get("client_name", ""))[:80]}
        save(s)
    return JSONResponse({"client_id": cid, "redirect_uris": uris, "token_endpoint_auth_method": "none",
                         "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                         "client_name": body.get("client_name", "")}, 201)


def _auth_form(q, msg=""):
    hidden = "".join(f'<input type=hidden name="{html.escape(k)}" value="{html.escape(v)}">' for k, v in q.items())
    return page(f"""<h3>Authorize GitHub connector</h3><p>{html.escape(msg)}</p>
<form method=post action="/authorize">{hidden}<input type=password name=passphrase placeholder="Passphrase" required autocomplete=current-password>
<button>Authorize</button></form>""")


@app.get("/authorize")
def authorize_get(request: Request):
    q = dict(request.query_params)
    s = load()
    c = s["clients"].get(q.get("client_id", ""))
    if not c or q.get("redirect_uri") not in c["redirect_uris"] or q.get("response_type") != "code" \
            or q.get("code_challenge_method") != "S256" or not q.get("code_challenge"):
        return page("<h3>Invalid authorization request.</h3>", 400)
    keep = {k: q[k] for k in ("client_id", "redirect_uri", "response_type", "code_challenge", "code_challenge_method", "state", "scope", "resource") if k in q}
    return _auth_form(keep, "Enter your passphrase to allow Claude to use this server.")


@app.post("/authorize")
async def authorize_post(request: Request):
    f = dict((await request.form()).items())
    pw = f.pop("passphrase", "")
    with lock:
        s = load()
        c = s["clients"].get(f.get("client_id", ""))
        if not c or f.get("redirect_uri") not in c["redirect_uris"] or not f.get("code_challenge"):
            return page("<h3>Invalid authorization request.</h3>", 400)
        if rate_limited(s):
            return page("<h3>Too many attempts. Wait 15 minutes.</h3>", 429)
        if not passphrase() or not secrets.compare_digest(pw.encode(), passphrase().encode()):
            s["fails"].append(time.time())
            save(s)
            return _auth_form(f, "Wrong passphrase.")
        code = secrets.token_urlsafe(32)
        s["codes"][h(code)] = {"cid": f["client_id"], "ru": f["redirect_uri"], "ch": f["code_challenge"], "exp": time.time() + 600}
        save(s)
    p = {"code": code}
    if f.get("state"):
        p["state"] = f["state"]
    return RedirectResponse(f["redirect_uri"] + ("&" if "?" in f["redirect_uri"] else "?") + urlencode(p), 302)


def _issue(s, cid):
    at, rt = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    now = time.time()
    s["access"][h(at)] = {"cid": cid, "exp": now + 3600 * 8}
    s["refresh"][h(rt)] = {"cid": cid, "exp": now + 86400 * 90}
    return {"access_token": at, "token_type": "Bearer", "expires_in": 3600 * 8, "refresh_token": rt}


@app.post("/token")
async def token(request: Request):
    f = dict((await request.form()).items())
    gt = f.get("grant_type")
    with lock:
        s = load()
        now = time.time()
        for k in ("codes", "access", "refresh"):
            s[k] = {a: b for a, b in s[k].items() if b["exp"] > now}
        if gt == "authorization_code":
            e = s["codes"].pop(h(f.get("code", "")), None)
            v = f.get("code_verifier", "")
            chal = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
            if not e or e["cid"] != f.get("client_id") or e["ru"] != f.get("redirect_uri") or not secrets.compare_digest(chal, e["ch"]):
                save(s)
                return JSONResponse({"error": "invalid_grant"}, 400)
            out = _issue(s, e["cid"])
        elif gt == "refresh_token":
            e = s["refresh"].pop(h(f.get("refresh_token", "")), None)
            if not e or e["cid"] != f.get("client_id"):
                save(s)
                return JSONResponse({"error": "invalid_grant"}, 400)
            out = _issue(s, e["cid"])
        else:
            return JSONResponse({"error": "unsupported_grant_type"}, 400)
        save(s)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


# ---------------- guarded MCP proxy ----------------
_vis = {}


async def repo_public(c, owner, repo):
    """True=public, False=private, None=unknown(404 => not visible to token)."""
    key = f"{owner}/{repo}".lower()
    v = _vis.get(key)
    if v and v[1] > time.time():
        return v[0]
    r = await c.get(f"https://api.github.com/repos/{owner}/{repo}", headers=_gh())
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise RuntimeError(f"visibility lookup failed ({r.status_code})")
    pub = not r.json().get("private", True)
    _vis[key] = (pub, time.time() + 60)
    return pub


def _gh():
    return {"Authorization": f"Bearer {gh_token()}", "User-Agent": "gh-mcp-guard", "Accept": "application/vnd.github+json"}


async def guard_call(name, args):
    """Return list of findings (non-empty = refuse)."""
    if guard.is_readonly(name):
        return []
    async with httpx.AsyncClient(timeout=20) as c:
        owner, repo = args.get("owner"), args.get("repo")
        if name == "create_repository":
            if args.get("private") is True:
                return []
            return ["new repository would be public (set private=true)"] + guard.scan_obj(args)
        if not owner or not repo:
            return ["write tool without owner/repo cannot be checked"] if name not in ("add_comment_to_pending_review",) else []
        try:
            pub = await repo_public(c, owner, repo)
        except Exception as e:
            return [f"cannot determine repo visibility: {e}; refusing (fail closed)"]
        if pub is False or pub is None:
            return []
        out = guard.scan_obj(args)
        # PR-related: scan the actual diff that becomes public
        try:
            if name == "create_pull_request":
                base, head = args.get("base"), args.get("head")
                r = await c.get(f"https://api.github.com/repos/{owner}/{repo}/compare/{base}...{head}?per_page=100", headers=_gh())
                if r.status_code != 200:
                    out.append(f"cannot fetch diff to scan ({r.status_code})")
                else:
                    d = r.json()
                    out += guard.scan_patch_added_lines(d.get("files", []))
                    for cm in d.get("commits", []):
                        out += guard.scan_text(cm["commit"]["message"], "commit message")
                        out += guard.scan_text(cm["commit"]["author"].get("email", "") or "", "commit author email")
            elif name in ("merge_pull_request", "update_pull_request_branch", "request_copilot_review"):
                n = args.get("pullNumber")
                r = await c.get(f"https://api.github.com/repos/{owner}/{repo}/pulls/{n}/files?per_page=100", headers=_gh())
                if r.status_code != 200:
                    out.append(f"cannot fetch PR files to scan ({r.status_code})")
                else:
                    out += guard.scan_patch_added_lines(r.json())
        except Exception as e:
            out.append(f"diff scan error: {e}; refusing")
        return out


def block(rid, name, findings):
    msg = ("BLOCKED by privacy guard: '%s' on a PUBLIC repository was refused because it contains personal data:\n- " % name
           + "\n- ".join(findings[:15]) + "\nRemove/replace these and retry. Nothing was sent to GitHub.")
    return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": msg}], "isError": True}}


def unauthorized():
    return Response(status_code=401, headers={"WWW-Authenticate": f'Bearer resource_metadata="{BASE}/.well-known/oauth-protected-resource"'})


def authed(request):
    a = request.headers.get("authorization", "")
    if not a.lower().startswith("bearer "):
        return False
    e = load()["access"].get(h(a[7:].strip()))
    return bool(e and e["exp"] > time.time())


@app.api_route("/mcp", methods=["GET", "POST", "DELETE", "OPTIONS"])
async def mcp(request: Request):
    if request.method == "OPTIONS":
        return Response(status_code=204, headers={"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*", "Access-Control-Allow-Methods": "GET,POST,DELETE,OPTIONS"})
    if not authed(request):
        return unauthorized()
    if not gh_token():
        return JSONResponse({"error": "server has no GitHub token yet"}, 503)
    body = await request.body()
    if request.method == "POST":
        try:
            msg = json.loads(body)
        except Exception:
            return JSONResponse({"error": "bad json"}, 400)
        batch = msg if isinstance(msg, list) else [msg]
        for m in batch:
            if isinstance(m, dict) and m.get("method") == "tools/call":
                p = m.get("params") or {}
                try:
                    fnd = await guard_call(p.get("name", ""), p.get("arguments") or {})
                except Exception as e:
                    fnd = [f"guard error: {e}"]
                if fnd:
                    print(f"[guard] refused {p.get('name')}: {len(fnd)} finding(s)", flush=True)
                    resp = block(m.get("id"), p.get("name"), fnd)
                    return JSONResponse(resp if not isinstance(msg, list) else [resp])
    hdrs = {k: v for k, v in request.headers.items() if k.lower() in ("content-type", "accept", "mcp-session-id", "mcp-protocol-version", "last-event-id")}
    hdrs["Authorization"] = "Bearer " + gh_token()
    cl = httpx.AsyncClient(timeout=None)
    req = cl.build_request(request.method, UPSTREAM, content=body, headers=hdrs)
    r = await cl.send(req, stream=True)

    async def gen():
        try:
            async for chunk in r.aiter_raw():
                yield chunk
        finally:
            await r.aclose()
            await cl.aclose()
    keep = {k: v for k, v in r.headers.items() if k.lower() in ("content-type", "mcp-session-id", "cache-control")}
    return StreamingResponse(gen(), status_code=r.status_code, headers=keep)


@app.get("/healthz")
def healthz():
    return {"ok": True, "token": bool(gh_token())}


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "new-setup":
        sid = secrets.token_urlsafe(32)
        with lock:
            s = load()
            s["setup"][h(sid)] = {"exp": time.time() + 12 * 3600, "used": False}
            save(s)
        print(f"{BASE}/setup/{sid}")
    else:
        import uvicorn
        uvicorn.run(app, host="0.0.0.0", port=8793, log_level="warning")
