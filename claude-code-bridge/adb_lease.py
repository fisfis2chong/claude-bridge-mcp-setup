"""Phone ADB lease broker (PROJ-N, 0.9.14).

The watcher side is the only arbiter of phone ADB (over Tailscale). Jobs never take
long holds: every phone ADB call (hook, phone-adb MCP, phone-connect.sh) goes through
`acquire(job)`, which grants a short lease, queues other jobs FIFO, and expires a lease
whose holder has sent no ADB command for IDLE_SECONDS (a call still in flight, e.g. an
install, counts as activity). A job is never blocked by its own lease.
The car's ADB connection (and the local emulator) is excluded and never touched here.
"""
import fcntl, json, os, re, time

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(ROOT, "work", ".adb_lease.json")
LOCKF = os.path.join(ROOT, "work", ".adb_lease.lock")
IDLE_SECONDS = int(os.environ.get("BRIDGE_ADB_LEASE_IDLE", "120"))
QUEUE_TTL = 240  # a queued job that stopped re-asking for this long drops out

CAR_RE = re.compile(r"100\.92\.190\.119|192\.168\.68\.72|emulator-\d+|\blocalhost\b|127\.0\.0\.1")


def is_car_or_local(text: str) -> bool:
    return bool(CAR_RE.search(text or ""))


class _Lock:
    def __enter__(self):
        os.makedirs(os.path.dirname(LOCKF), exist_ok=True)
        self.f = open(LOCKF, "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def _load():
    try:
        return json.load(open(STATE))
    except Exception:
        return {"holder": None, "last": 0, "queue": []}


def _save(st):
    tmp = STATE + ".tmp"
    json.dump(st, open(tmp, "w"))
    os.replace(tmp, STATE)


def _inflight(job: str) -> bool:
    """True if the holder has an ADB / phone-adb tool call still running."""
    try:
        txt = open(os.path.join(ROOT, "work", job, "pending_tools.json")).read().lower()
    except Exception:
        return False
    return "adb" in txt or "phone-" in txt or "phone_" in txt


def _alive(job: str) -> bool:
    import subprocess
    try:
        n = open(os.path.join(ROOT, "work", job, "tmux_name")).read().strip()
    except Exception:
        return True  # unknown: do not drop
    return subprocess.run(["tmux", "has-session", "-t", n], capture_output=True).returncode == 0


def _expire(st, now):
    h = st.get("holder")
    if h and now - st.get("last", 0) > IDLE_SECONDS and not _inflight(h):
        st["holder"] = None
    st["queue"] = [q for q in st.get("queue", []) if now - q["ts"] < QUEUE_TTL and q["job"] != st.get("holder") and _alive(q["job"])]
    if st.get("holder") and not _alive(st["holder"]):
        st["holder"] = None


def acquire(job: str):
    """Returns (ok, holder, position). position is 0 when granted."""
    now = time.time()
    with _Lock():
        st = _load()
        _expire(st, now)
        h = st.get("holder")
        if h == job:
            st["last"] = now
            _save(st)
            return True, job, 0
        head = st["queue"][0]["job"] if st["queue"] else None
        if h is None and head in (None, job):
            st["holder"], st["last"] = job, now
            st["queue"] = [q for q in st["queue"] if q["job"] != job]
            _save(st)
            return True, job, 0
        for q in st["queue"]:
            if q["job"] == job:
                q["ts"] = now
                break
        else:
            st["queue"].append({"job": job, "ts": now})
        pos = [q["job"] for q in st["queue"]].index(job) + 1
        _save(st)
        return False, h or head, pos


def touch(job: str):
    with _Lock():
        st = _load()
        if st.get("holder") == job:
            st["last"] = time.time()
            _save(st)


def release(job: str):
    with _Lock():
        st = _load()
        if st.get("holder") == job:
            st["holder"] = None
        st["queue"] = [q for q in st["queue"] if q["job"] != job]
        _save(st)


def status():
    with _Lock():
        st = _load()
        _expire(st, time.time())
        return st


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    me = os.environ.get("BRIDGE_JIRA_ISSUE_KEY") or os.environ.get("BRIDGE_TASK_GID", "")
    if cmd == "status":
        print(json.dumps(status()))
    elif cmd == "acquire":
        ok, h, pos = acquire(me)
        print("granted" if ok else f"queued position {pos}, held by {h}; retry in ~20 s")
        sys.exit(0 if ok else 9)
    elif cmd == "release":
        release(me)
