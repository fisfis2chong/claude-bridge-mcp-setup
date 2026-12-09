#!/usr/bin/env python3
"""mcp-backup sync: snapshot -> select files -> secret-scan -> commit (encrypted via git filter) -> push.
Run by bridge-backup.timer every 60s. Safe to run by hand:  ~/.mcp-backup/sync.py [--no-push] [-m "why"]"""
import os, sys, re, json, glob, fnmatch, subprocess, time, fcntl, datetime
HOME = os.path.expanduser("~")
GD = os.path.join(HOME, ".mcp-backup.git")
BK = os.path.join(HOME, ".mcp-backup")
OFF = os.path.join(HOME, ".mcp-backup-offsite")   # staging repo force-pushed to the public encrypted mirror
REMOTE = "https://github.com/OWNER/nas-config-backup-enc.git"
G = ["git", f"--git-dir={GD}", f"--work-tree={HOME}"]
LOG = os.path.join(BK, "sync.log")

INCLUDE = [  # paths relative to HOME; dirs are walked recursively
 "claude-code-bridge", "phone-mcp-proxy", "phone-adb-mcp", "tasker-mcp", "github-mcp",
 "google-flights-mcp/server.py", "asus-ctl/server.py", "asus-ctl/asus-ctl.service", "asus-ctl/VERSION",
 "bin", ".config/systemd/user", ".claude/settings.json", ".claude/host.example.net.json", ".claude/CLAUDE.md",
 ".claude/skills", ".claude/projects/-home-OWNER-admin/memory", ".mcp-backup", ".gitattributes", "README.md",
]
EXCL_DIRS = {".venv", "venv", "__pycache__", ".ruff_cache", ".pytest_cache", ".mypy_cache", "node_modules", ".git", "work", "jobs", "lib", "synced", ".trash", "backups", "logs", "rollback", "default.target.wants", "timers.target.wants", "graphify-out"}
EXCL_GLOBS = ["*.pyc", "*.log", "*.sock", "*.pid", "*.apk", "*.so", "*.lock", "*.heartbeat", "audit.log", "state.json", "bridge.env",
  "dedup_dismissed.json", "lat-*.txt", "restart.trigger", "*.bak*", "sync.log", "*.pass", "*.key", "*.env", ".env"]
EXCL_REL = ["github-mcp/bin", ".mcp-backup/sync.log", ".mcp-backup/skipped.txt", ".mcp-backup/.lock", ".mcp-backup/keydrop.state", ".mcp-backup/keydrop.url.txt", ".mcp-backup/tokdrop.state", ".mcp-backup/tokdrop.url.txt", ".mcp-backup/.last_pushed"]
KEEP_ENV = {"bridge.env.example"}

def log(m):
    open(LOG, "a").write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {m}\n")

def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, cwd=HOME, **kw)

def gitc(*a, **kw): return run(G + list(a), **kw)

# ---------- snapshots (generated files) ----------
SENS = re.compile(r"token|key|secret|pass|auth|cookie|bearer", re.I)
def redact(o):
    if isinstance(o, dict):
        return {k: ("<REDACTED>" if SENS.search(k) and isinstance(v, str) else redact(v)) for k, v in o.items()}
    if isinstance(o, list):
        return [redact(x) for x in o]
    return o

def snapshots():
    d = os.path.join(BK, "snapshots"); os.makedirs(d, exist_ok=True)
    def w(name, text):
        p = os.path.join(d, name)
        if not os.path.exists(p) or open(p).read() != text: open(p, "w").write(text)
    try:
        c = json.load(open(os.path.join(HOME, ".claude.json")))
        w("claude-mcp-servers.json", json.dumps(redact({"user": c.get("mcpServers", {}),
            "projects": {k: v.get("mcpServers") for k, v in c.get("projects", {}).items() if v.get("mcpServers")}}), indent=1, sort_keys=True))
    except Exception as e: log(f"snapshot claude.json: {e}")
    w("crontab.txt", run(["crontab", "-l"]).stdout)
    xdg = {"XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}
    w("systemd-user-enabled.txt", run(["systemctl", "--user", "list-unit-files", "--state=enabled", "--no-legend", "--no-pager"], env={**os.environ, **xdg}).stdout)

# ---------- secret scan ----------
_vals = None
NONSECRET_KEY = re.compile(r"(^|_)(ID|ACCOUNT|ZONE|TUNNEL|EMAIL|USER|USERNAME|PHONE|URL|HOST|PORT|DOMAIN|NAME)(_|$)", re.I)
SECRET_KEY = re.compile(r"TOKEN|KEY|SECRET|PASS|PWD", re.I)
def secret_values():
    global _vals
    if _vals is not None: return _vals
    v = set()
    for p in glob.glob(os.path.join(HOME, "$SECRETS_DIR", "*")):
        if os.path.isdir(p) or p.endswith("backup-crypt.key"): continue
        try: txt = open(p, errors="ignore").read()
        except Exception: continue
        cands = [txt.strip()] if "\n" not in txt.strip() else []
        for line in txt.splitlines():
            m = re.match(r"\s*(?:export\s+)?([A-Za-z0-9_.-]+)\s*[=:]\s*(.+)$", line)
            if m:
                k = m.group(1)
                if NONSECRET_KEY.search(k) and not SECRET_KEY.search(k): continue
                cands.append(m.group(2).strip().strip("'\""))
        if p.endswith(".json"):
            for c in re.findall(r'"[^"]{10,}"', txt): cands.append(c.strip('"'))
        for c in cands:
            if len(c) >= 10 and (len(c) >= 20 or (re.search(r"\d", c) and re.search(r"[A-Za-z]", c))) and not c.startswith(("/", "http")) and " " not in c:
                v.add(c)
    _vals = v; return v
PAT = [re.compile(p) for p in [r"gh[pousr]_[A-Za-z0-9]{20,}", r"github_pat_[A-Za-z0-9_]{20,}", r"AKIA[0-9A-Z]{16}", r"xox[baprs]-[\w-]{10,}",
  r"sk-[A-Za-z0-9_-]{20,}", r"AIza[0-9A-Za-z_-]{35}", r"-----BEGIN [A-Z ]*PRIVATE KEY-----", r"\b\d/\d{10,}/\d{10,}:[0-9a-f]{32}\b",
  r"eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}"]]
def leaks(text):
    for p in PAT:
        if p.search(text): return "pattern:" + p.pattern[:20]
    for s in secret_values():
        if s in text: return "known-secret-value"
    return None

# ---------- file selection ----------
def excluded(rel, name):
    if rel in EXCL_REL or any(rel.startswith(x + "/") for x in EXCL_REL): return True
    if name in KEEP_ENV: return False
    return any(fnmatch.fnmatch(name, g) for g in EXCL_GLOBS)

def select():
    files, skipped = [], []
    nested = [d for d in INCLUDE if os.path.isdir(os.path.join(HOME, d, ".git"))]
    def consider(rel):
        full = os.path.join(HOME, rel)
        mirror = any(rel.startswith(n + "/") for n in nested)
        name = os.path.basename(rel)
        if excluded(rel, name) or not os.path.isfile(full) or os.path.islink(full): return
        try: sz = os.path.getsize(full)
        except OSError: return
        head = open(full, "rb").read(8192) if sz else b""
        if sz > 1_000_000 or (b"\0" in head and sz > 100_000): skipped.append((rel, "big/binary")); return
        if b"\0" not in head:
            text = open(full, errors="ignore").read()
            why = leaks(text)
            if why:
                red = text
                for sv in secret_values(): red = red.replace(sv, "{{SECRET-REDACTED}}")
                for pt in PAT: red = pt.sub("{{SECRET-REDACTED}}", red)
                if leaks(red): skipped.append((rel, "SECRET " + why)); return
                rp = os.path.join("." + "mcp-backup", "redacted", rel)
                os.makedirs(os.path.dirname(os.path.join(HOME, rp)), exist_ok=True)
                if not os.path.exists(os.path.join(HOME, rp)) or open(os.path.join(HOME, rp)).read() != red: open(os.path.join(HOME, rp), "w").write(red)
                skipped.append((rel, "redacted copy in .mcp-backup/redacted")); files.append(rp); return
        if mirror:  # nested git repo: outer git cannot track its files, so keep a plain copy under .mcp-backup/mirror/
            mp = os.path.join(".mcp-backup", "mirror", rel)
            os.makedirs(os.path.dirname(os.path.join(HOME, mp)), exist_ok=True)
            data = open(full, "rb").read()
            if not os.path.exists(os.path.join(HOME, mp)) or open(os.path.join(HOME, mp), "rb").read() != data:
                open(os.path.join(HOME, mp), "wb").write(data); os.chmod(os.path.join(HOME, mp), os.stat(full).st_mode & 0o777)
            files.append(mp); return
        files.append(rel)
    for inc in INCLUDE:
        if inc == ".mcp-backup": continue
        full = os.path.join(HOME, inc)
        if os.path.isfile(full): consider(inc)
        elif os.path.isdir(full):
            for root, dirs, fs in os.walk(full):
                dirs[:] = [d for d in dirs if d not in EXCL_DIRS]
                for f in fs: consider(os.path.relpath(os.path.join(root, f), HOME))
    for root, dirs, fs in os.walk(BK):
        dirs[:] = [d for d in dirs if d not in EXCL_DIRS]
        for f in fs:
            rel = os.path.relpath(os.path.join(root, f), HOME)
            if f != ".lock": consider(rel)
    return sorted(set(files)), skipped


def offsite():
    """Encrypt a full git bundle of the local repo and force-push it as ONE orphan commit (no paths/names/history visible)."""
    head = gitc("rev-parse", "HEAD").stdout.strip()
    stamp = os.path.join(BK, ".last_pushed")
    if os.path.exists(stamp) and open(stamp).read().strip() == head: return
    if time.time() - (os.path.getmtime(stamp) if os.path.exists(stamp) else 0) < 120 and os.path.exists(stamp): return  # debounce
    key = os.path.join(HOME, "$SECRETS_DIR/<secret-file>")
    os.makedirs(OFF, exist_ok=True)
    og = ["git", "-C", OFF]
    if not os.path.isdir(os.path.join(OFF, ".git")):
        run(og + ["init", "-q", "-b", "main"]); run(og + ["config", "user.name", "config-backup"]); run(og + ["config", "user.email", "user@example.com"])
        run(og + ["remote", "add", "origin", REMOTE])
    bundle = os.path.join(OFF, "backup.bundle")
    r = gitc("bundle", "create", bundle, "--all")
    if r.returncode: log("bundle failed: " + r.stderr[:200]); return
    r = run([sys.executable, os.path.join(BK, "bundlecrypt.py"), "enc", bundle, os.path.join(OFF, "backup.bundle.enc"), key])
    os.remove(bundle)
    if r.returncode: log("encrypt failed: " + r.stderr[-200:]); return
    for f in ("restore.sh", "RESTORE.md", "bundlecrypt.py"):
        data = open(os.path.join(BK, f), "rb").read()
        open(os.path.join(OFF, f), "wb").write(data)
    open(os.path.join(OFF, "README.md"), "w").write("# Encrypted configuration backup\n\nOne PROJ-N-GCM encrypted git bundle (`backup.bundle.enc`) plus the recovery tooling. Unreadable without the key. See RESTORE.md.\n")
    run(og + ["checkout", "-q", "--orphan", "tmp-push"]); run(og + ["add", "-A"])
    run(og + ["commit", "-q", "-m", "encrypted backup " + datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")])
    tok = None
    for l in open(os.path.join(HOME, "$SECRETS_DIR/<secret-file>")):
        if l.startswith("GITHUB_BACKUP_TOKEN="): tok = l.split("=", 1)[1].strip()
    helper = "!f(){ echo username=OWNER; echo password=" + tok + "; }; f"
    r = run(og + ["-c", f"credential.helper={helper}", "push", "-q", "--force", "origin", "tmp-push:main"])
    run(og + ["branch", "-q", "-M", "main"])
    if r.returncode == 0:
        open(stamp, "w").write(head); log(f"offsite push ok ({head[:8]})")
    else: log("offsite push failed: " + r.stderr.replace(tok, "***")[:300])

def main():
    args = sys.argv[1:]
    push = "--no-push" not in args
    msg = args[args.index("-m") + 1] if "-m" in args else None
    lk = open(os.path.join(BK, ".lock"), "w")
    try: fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError: return 0
    if not os.path.isdir(GD): print("repo not initialised"); return 1
    snapshots()
    files, skipped = select()
    for rel, why in skipped:
        if why.startswith("SECRET"): log(f"SKIPPED {rel}: {why}")
    open(os.path.join(BK, "skipped.txt"), "w").write("".join(f"{r}\t{w}\n" for r, w in skipped))
    tracked = set(gitc("ls-files").stdout.splitlines())
    gone = sorted(tracked - set(files))
    if gone:
        gitc("rm", "--cached", "-q", "--ignore-unmatch", "--", *gone)
    for i in range(0, len(files), 200):
        r = gitc("add", "-f", "--", *files[i:i+200])
        if r.returncode or "fatal" in r.stderr: log(f"git add failed: {r.stderr.strip()[:300]}"); return 1
    st = gitc("status", "--porcelain", "-uno").stdout.splitlines()
    if st:
        a = sum(1 for l in st if l[0] == "A"); m = sum(1 for l in st if l[0] == "M"); d = sum(1 for l in st if l[0] == "D")
        tops = sorted({l[3:].split("/")[0] for l in st})[:6]
        text = msg or f"auto: +{a} ~{m} -{d} [{', '.join(tops)}]"
        r = gitc("commit", "-q", "-m", text)
        log(f"commit: {text}" if r.returncode == 0 else f"commit failed: {r.stderr.strip()[:300]}")
    if push:
        try: offsite()
        except Exception as e: log(f"offsite error: {e}")
        if os.path.exists(os.path.join(BK, "public_enabled")):   # created only after the scrub rules were published for review
            r = run([sys.executable, os.path.join(BK, "sanitize.py"), "--push"])
            log("sanitized: " + (r.stdout.strip().splitlines() or ["?"])[-1][:200])
    return 0
sys.exit(main())
