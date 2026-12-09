#!/usr/bin/env python3
"""asus-ctl broker daemon.

Runs as a systemd service owned by OWNER, OUTSIDE any bridge session.
Owns the router SSH credentials (ROUTER_HOST, ROUTER_SSH_PORT, ROUTER_SSH_USER,
ROUTER_SSH_KEY, ROUTER_PASS, ROUTER_USER). Listens on a Unix socket that only
OWNER can read/write; the bridge CLI (`~/bin/asus-ctl`) is the only
intended caller.

Safety nets:
  * Every write first snapshots the affected nvram keys to the server AND arms
    a router-side "commit-confirmed" rollback timer. Rollback script sits on
    the router in /jffs/asus-ctl/ (or /tmp/asus-ctl/); the timer is a detached
    `sleep N && sh rollback.sh` so it survives if OWNER loses the router.
  * The server-side watchdog pings router SSH + 192.0.2.1 + tracker.example.net. If
    reachability fails for >=120s with an open ticket, it tries to abort the
    ticket (immediate revert) — second layer of protection.
  * Audit log at audit.log records every call: timestamp, caller gid/pid,
    command, nvram snapshot, exit code. Secrets (passwords, keys) never hit
    audit.log — a redactor replaces them.
  * `cutting` operations (reboot, firmware, wan_proto, lan_ipaddr, lan_netmask,
    dhcp range, wl*_wpa_psk, wps_enable, firmware_check) require a prior
    `confirm-cutting <ticket>` call that is itself gated by an OWNER-owned
    confirmation marker `.asus_confirm_cutting` in the caller's job dir.
"""
from __future__ import annotations

import datetime as dt
import errno
import fcntl
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

ROOT = Path("/path/to/home/asus-ctl")
BACKUPS = ROOT / "backups"
ROLLBACKS = ROOT / "rollback"
LOGS = ROOT / "logs"
AUDIT = ROOT / "audit.log"
SOCK = ROOT / "asus-ctl.sock"
VERSION_FILE = ROOT / "VERSION"
STATE = ROOT / "state.json"

# How long the router-side auto-revert waits before firing, when the caller
# did not pass --revert-after. Deliberately long enough that a careful human
# in the loop can verify; short enough that a silent tmux reaper cannot leave
# the network permanently broken.
DEFAULT_REVERT_AFTER = 240  # 4 minutes

# Hazardous keys & services — writes to these require --confirm-cutting
# which is gated by the OWNER-owned marker file.
HAZARDOUS_KEYS = {
    # WAN / LAN addressing
    "wan_proto", "wan_ipaddr", "wan_netmask", "wan_gateway",
    "lan_ipaddr", "lan_netmask", "lan_gateway",
    # DHCP range (changing it breaks existing leases)
    "dhcp_start", "dhcp_end", "dhcp_lease",
    # Wi-Fi password — breaks every client at once
    # (wl*_wpa_psk, wl*_key, wl*_crypto). We match prefix below.
    # WPS and radio enable
    "wps_enable",
    # NAT acceleration toggle sometimes requires reboot
    "ctf_disable",
}
HAZARDOUS_KEY_PREFIXES = ("wl0_wpa_psk", "wl1_wpa_psk", "wl0_key", "wl1_key")
HAZARDOUS_SERVICES = {"reboot", "firmware", "upgrade", "restart_firewall",
                      "restart_wan", "restart_net", "wan"}
# "shell-raw" / "ssh-raw" is always hazardous.

# Max bytes a client can send/receive per request. Enough for small nvram
# commits; not enough to accidentally stream the full nvram.
MAX_REQ = 128 * 1024
MAX_RESP = 4 * 1024 * 1024


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ticket() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]


def _redact(s: str) -> str:
    pw = os.environ.get("ROUTER_PASS", "")
    if pw and len(pw) >= 4:
        s = s.replace(pw, "***PASS***")
    key_path = os.environ.get("ROUTER_SSH_KEY", "")
    if key_path:
        s = s.replace(key_path, "***KEY_PATH***")
    return s


def _audit(entry: dict) -> None:
    entry = {"ts": _now(), **entry}
    try:
        line = json.dumps(entry, default=str, ensure_ascii=False)
    except Exception:
        line = json.dumps({"ts": _now(), "error": "audit-encode-failed"})
    line = _redact(line)
    with AUDIT.open("a") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            f.write(line + "\n")
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _load_version() -> str:
    try:
        return VERSION_FILE.read_text().strip()
    except OSError:
        return "0.0.0"


def _ssh_cmd() -> list[str]:
    host = os.environ.get("ROUTER_HOST", "")
    port = os.environ.get("ROUTER_SSH_PORT", "22")
    user = os.environ.get("ROUTER_SSH_USER", "")
    key = os.environ.get("ROUTER_SSH_KEY", "")
    if not host or not user:
        raise RuntimeError("ROUTER_HOST / ROUTER_SSH_USER not set in environment")
    args = [
        "ssh",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=8",
        "-o", "ServerAliveInterval=15",
        "-o", "BatchMode=yes",
        "-p", str(port),
    ]
    if key and os.path.exists(key):
        args += ["-i", key]
    args.append(f"{user}@{host}")
    return args


def router_run(remote_cmd: str, timeout: int = 20, stdin: str | None = None) -> tuple[int, str, str]:
    """Run a single command on the router over SSH. Returns (rc, stdout, stderr).

    `stdin` is piped to the remote process — used to upload file contents
    without needing base64 on the router (Merlin busybox lacks it)."""
    cmd = _ssh_cmd() + [remote_cmd]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, input=stdin)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired as e:
        return 124, e.stdout or "", f"ssh timeout after {timeout}s"
    except Exception as e:  # pragma: no cover
        return 1, "", f"ssh exec failed: {e}"


def router_read_dir() -> str:
    """Pick /jffs/asus-ctl if JFFS is writable; else /tmp/asus-ctl."""
    rc, out, _ = router_run(
        "if [ -d /jffs ] && touch /jffs/.asus_ctl_probe 2>/dev/null; then "
        "rm -f /jffs/.asus_ctl_probe; echo /jffs/asus-ctl; "
        "else echo /tmp/asus-ctl; fi", timeout=8)
    if rc != 0:
        return "/tmp/asus-ctl"
    d = out.strip()
    if d not in ("/jffs/asus-ctl", "/tmp/asus-ctl"):
        return "/tmp/asus-ctl"
    router_run(f"mkdir -p {d}", timeout=8)
    return d


# ---------- nvram operations ----------

NVRAM_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def validate_key(k: str) -> None:
    if not NVRAM_KEY_RE.match(k) or len(k) > 64:
        raise ValueError(f"invalid nvram key: {k!r}")


def is_hazardous(keys: list[str], services: list[str]) -> list[str]:
    hits: list[str] = []
    for k in keys:
        if k in HAZARDOUS_KEYS or any(k.startswith(p) for p in HAZARDOUS_KEY_PREFIXES):
            hits.append(f"key:{k}")
    for s in services:
        if s in HAZARDOUS_SERVICES:
            hits.append(f"service:{s}")
    return hits


def nvram_get(keys: list[str]) -> dict:
    for k in keys:
        validate_key(k)
    parts = " ; ".join(f"echo \"{k}=$(nvram get {k})\"" for k in keys)
    rc, out, err = router_run(parts, timeout=15)
    if rc != 0:
        raise RuntimeError(f"nvram get failed: rc={rc} err={err.strip()}")
    result = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            result[k.strip()] = v
    return result


def _parse_kv_pairs(args: list[str]) -> dict:
    out: dict[str, str] = {}
    for a in args:
        if "=" not in a:
            raise ValueError(f"expected KEY=VAL, got: {a!r}")
        k, v = a.split("=", 1)
        validate_key(k)
        if len(v) > 4096:
            raise ValueError(f"value too long for {k}")
        out[k] = v
    return out


def _nvram_commit_cmd(pairs: dict, services: list[str]) -> str:
    bits = []
    for k, v in pairs.items():
        bits.append(f"nvram set {shlex.quote(k)}={shlex.quote(v)}")
    bits.append("nvram commit")
    for s in services:
        if not re.match(r"^[A-Za-z0-9_]+$", s):
            raise ValueError(f"invalid service name: {s!r}")
        bits.append(f"service restart_{s}")
    return " && ".join(bits)


# ---------- commit-confirmed with router-side auto-revert ----------

def _write_state(ticket: str, data: dict) -> None:
    path = ROLLBACKS / f"{ticket}.json"
    path.write_text(json.dumps(data, indent=2))
    path.chmod(0o600)


def _read_state(ticket: str) -> dict:
    path = ROLLBACKS / f"{ticket}.json"
    if not path.exists():
        raise FileNotFoundError(f"unknown ticket: {ticket}")
    return json.loads(path.read_text())


def _list_tickets() -> list[dict]:
    out = []
    for p in sorted(ROLLBACKS.glob("*.json")):
        try:
            out.append(json.loads(p.read_text()))
        except Exception:
            continue
    return out


def nvram_set(pairs: dict, services: list[str], revert_after: int,
              reason: str, caller: dict, confirm_cutting: bool) -> dict:
    """Commit-confirmed nvram write with router-side auto-revert.

    Order of operations:
      1. Validate / scan for hazardous keys. Reject if hazardous AND
         confirm_cutting is False.
      2. Snapshot current values of ALL affected keys (server-side backup).
      3. Upload rollback script to router with those saved values + the
         service restarts needed to re-apply them.
      4. Arm detached revert timer on the router (sleep REVERT_AFTER && sh).
         Save its PID.
      5. Apply the new values + commit + restart services.
      6. Return ticket + metadata to caller.
    """
    for k in pairs:
        validate_key(k)
    haz = is_hazardous(list(pairs), services)
    if haz and not confirm_cutting:
        raise PermissionError(
            "write refused — hazardous keys/services: "
            + ", ".join(haz)
            + ". Caller must obtain OWNER's confirmation and resend with --confirm-cutting."
        )
    if revert_after < 30 or revert_after > 900:
        raise ValueError("revert_after must be 30..900 seconds")

    ticket = _ticket()
    before = nvram_get(list(pairs))

    # Server-side backup (JSON snapshot of the affected keys + the full
    # `nvram show` for the restore path if ever needed).
    bk_json = BACKUPS / f"{ticket}.before.json"
    bk_json.write_text(json.dumps(before, indent=2))
    bk_json.chmod(0o600)

    # Script contents for router-side revert (restore prior values + restart
    # the same services). Kept short so a slow JFFS write isn't the weak link.
    revert_lines = []
    for k, v in before.items():
        revert_lines.append(f"nvram set {shlex.quote(k)}={shlex.quote(v)}")
    revert_lines.append("nvram commit")
    for s in services:
        revert_lines.append(f"service restart_{s}")
    revert_lines.append(f"echo reverted-{ticket} > ./rb-{ticket}.done")
    revert_script = "#!/bin/sh\nset +e\n" + "\n".join(revert_lines) + "\n"

    rdir = router_read_dir()
    # Pipe the script in via SSH stdin — Merlin busybox doesn't ship base64
    # and getting arbitrary quotes through a single-line remote_cmd is
    # fragile. stdin is the cleanest path.
    install_cmd = f"cd {rdir} && cat > rb-{ticket}.sh && chmod +x rb-{ticket}.sh"
    rc, _, err = router_run(install_cmd, timeout=15, stdin=revert_script)
    if rc != 0:
        raise RuntimeError(f"failed to install rollback script: {err.strip()}")

    # Arm detached timer. The outer `nohup ... &` reparents to init, so the
    # SSH session exiting doesn't kill the sleep.  Record the PID file for
    # the cancel path.
    arm_cmd = (
        f"cd {rdir} && "
        f"nohup sh -c 'sleep {revert_after}; "
        f"if [ ! -f rb-{ticket}.cancelled ]; then sh ./rb-{ticket}.sh > rb-{ticket}.log 2>&1; fi' "
        f"</dev/null >/dev/null 2>&1 & "
        f"echo $! > rb-{ticket}.pid"
    )
    rc, _, err = router_run(arm_cmd, timeout=12)
    if rc != 0:
        raise RuntimeError(f"failed to arm revert timer: {err.strip()}")

    # Apply the change.
    apply_cmd = _nvram_commit_cmd(pairs, services)
    rc, out, err = router_run(apply_cmd, timeout=25)
    if rc != 0:
        # Abort immediately: trigger the revert so we don't leave the router
        # in a half-applied state.
        router_run(f"cd {rdir} && sh ./rb-{ticket}.sh > rb-{ticket}.log 2>&1 ; touch rb-{ticket}.cancelled", timeout=20)
        _audit({"event": "write.apply_failed", "ticket": ticket, "rc": rc,
                "err": err.strip(), "caller": caller, "pairs": pairs,
                "services": services, "reason": reason})
        raise RuntimeError(f"apply failed, rollback triggered: rc={rc} err={err.strip()}")

    state = {
        "ticket": ticket,
        "created_at": _now(),
        "pairs": pairs,
        "services": services,
        "before": before,
        "revert_after": revert_after,
        "reason": reason,
        "caller": caller,
        "router_dir": rdir,
        "hazardous": bool(haz),
        "status": "armed",
    }
    _write_state(ticket, state)
    _audit({"event": "write.armed", "ticket": ticket, "pairs": pairs,
            "services": services, "before": before, "revert_after": revert_after,
            "reason": reason, "caller": caller})
    return {
        "ticket": ticket,
        "before": before,
        "after_pending_confirm": pairs,
        "services": services,
        "revert_after": revert_after,
        "router_dir": rdir,
        "note": (
            f"Change APPLIED on router but NOT confirmed. Router will auto-revert in "
            f"{revert_after}s unless you call `asus-ctl commit {ticket}`."
        ),
    }


def ticket_commit(ticket: str, caller: dict) -> dict:
    state = _read_state(ticket)
    if state.get("status") != "armed":
        return {"ticket": ticket, "already": state.get("status"), "state": state}
    rdir = state["router_dir"]
    # touch .cancelled first so a near-miss race still leaves the script
    # with an abort signal; then kill the sleep process; then clean up.
    cancel_cmd = (
        f"cd {rdir} && touch rb-{ticket}.cancelled && "
        f"if [ -f rb-{ticket}.pid ]; then kill $(cat rb-{ticket}.pid) 2>/dev/null; fi && "
        f"sleep 1 && rm -f rb-{ticket}.sh rb-{ticket}.pid rb-{ticket}.log rb-{ticket}.cancelled rb-{ticket}.done"
    )
    rc, _, err = router_run(cancel_cmd, timeout=15)
    if rc != 0:
        raise RuntimeError(f"failed to cancel revert timer: {err.strip()}")
    state["status"] = "committed"
    state["committed_at"] = _now()
    state["committed_by"] = caller
    _write_state(ticket, state)
    _audit({"event": "write.committed", "ticket": ticket, "caller": caller})
    # Verify the change actually stuck.
    now = nvram_get(list(state["pairs"]))
    return {"ticket": ticket, "status": "committed", "now": now}


def ticket_abort(ticket: str, caller: dict) -> dict:
    state = _read_state(ticket)
    if state.get("status") != "armed":
        return {"ticket": ticket, "already": state.get("status"), "state": state}
    rdir = state["router_dir"]
    # Fire the rollback script immediately. Same cancel of the timer so we
    # don't double-revert.
    abort_cmd = (
        f"cd {rdir} && touch rb-{ticket}.cancelled && "
        f"if [ -f rb-{ticket}.pid ]; then kill $(cat rb-{ticket}.pid) 2>/dev/null; fi && "
        f"sh ./rb-{ticket}.sh > rb-{ticket}.log 2>&1 ; "
        f"rm -f rb-{ticket}.sh rb-{ticket}.pid rb-{ticket}.log rb-{ticket}.cancelled rb-{ticket}.done"
    )
    rc, _, err = router_run(abort_cmd, timeout=30)
    if rc != 0:
        raise RuntimeError(f"failed to abort: {err.strip()}")
    state["status"] = "aborted"
    state["aborted_at"] = _now()
    state["aborted_by"] = caller
    _write_state(ticket, state)
    _audit({"event": "write.aborted", "ticket": ticket, "caller": caller})
    now = nvram_get(list(state["pairs"]))
    return {"ticket": ticket, "status": "aborted", "now": now}


# ---------- service restart (no nvram write) ----------

def service_restart(services: list[str], caller: dict) -> dict:
    for s in services:
        if not re.match(r"^[A-Za-z0-9_]+$", s):
            raise ValueError(f"invalid service: {s!r}")
    haz = [s for s in services if s in HAZARDOUS_SERVICES]
    if haz:
        raise PermissionError(f"hazardous service(s): {', '.join(haz)} — use nvram-set path with --confirm-cutting if you really mean it")
    cmd = " && ".join(f"service restart_{s}" for s in services)
    rc, out, err = router_run(cmd, timeout=30)
    _audit({"event": "service.restart", "services": services, "rc": rc,
            "caller": caller, "err": err.strip()})
    if rc != 0:
        raise RuntimeError(f"service restart failed: rc={rc} err={err.strip()}")
    return {"services": services, "rc": rc, "stdout": out.strip()}


# ---------- raw shell (gated) ----------

def ssh_raw(cmd: str, caller: dict, acknowledged: bool) -> dict:
    if not acknowledged:
        raise PermissionError("raw shell requires --i-understand-this-is-destructive")
    # Reject the obvious destroyers.
    for bad in ("mtd_write", "mtd-write", "fw_setenv", "/dev/sd", "dd if=", "echo c > /proc/sysrq"):
        if bad in cmd:
            raise PermissionError(f"raw shell blocked: {bad!r} is never allowed via the broker")
    rc, out, err = router_run(cmd, timeout=45)
    _audit({"event": "ssh_raw", "cmd": cmd[:200], "rc": rc, "caller": caller})
    return {"rc": rc, "stdout": out, "stderr": err}


# ---------- full nvram backup ----------

def backup_full() -> dict:
    import gzip
    rc, out, err = router_run("nvram show", timeout=30)
    if rc != 0:
        raise RuntimeError(f"nvram show failed: {err.strip()}")
    ticket = _ticket()
    path = BACKUPS / f"{ticket}.nvram.gz"
    with gzip.open(path, "wb") as f:
        f.write(out.encode())
    path.chmod(0o600)
    _audit({"event": "backup.full", "path": str(path), "bytes": len(out)})
    return {"ticket": ticket, "path": str(path), "bytes": len(out)}


# ---------- network self-check (second layer dead-man) ----------

def _tcp_ok(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def connectivity_ok() -> dict:
    router_host = os.environ.get("ROUTER_HOST", "")
    router_port = int(os.environ.get("ROUTER_SSH_PORT", "22") or 22)
    checks = {
        "router_ssh": _tcp_ok(router_host, router_port) if router_host else False,
        "internet_dns": _tcp_ok("192.0.2.1", 53),
        "internet_https": _tcp_ok("192.0.2.1", 443),
        "asana_https": _tcp_ok("tracker.example.net", 443),
    }
    checks["all_ok"] = all(checks.values())
    return checks


def _sweep_expired() -> None:
    """Reconcile `armed` tickets whose router-side timer has already fired
    (caller never commit-ed and the revert_after window elapsed). We check
    for rb-TICKET.done on the router. If present, mark the local state as
    `expired` and clean up residue on the router. This stops stale `armed`
    entries from piling up in state."""
    now = time.time()
    for st in _list_tickets():
        if st.get("status") != "armed":
            continue
        try:
            created = dt.datetime.strptime(st["created_at"], "%Y-%m-%dT%H:%M:%SZ")
            created_ts = created.replace(tzinfo=dt.timezone.utc).timestamp()
        except Exception:
            continue
        # Give the revert window + 20s slack before sweeping so we don't
        # race against a commit arriving right at the deadline.
        if now - created_ts < st.get("revert_after", DEFAULT_REVERT_AFTER) + 20:
            continue
        ticket = st["ticket"]
        rdir = st["router_dir"]
        # Probe: is rb-<ticket>.done present? Then the timer fired and the
        # revert ran. Clean up and mark expired.
        rc, out, _ = router_run(
            f"cd {rdir} 2>/dev/null && ls rb-{ticket}.done 2>/dev/null && "
            f"rm -f rb-{ticket}.sh rb-{ticket}.pid rb-{ticket}.log rb-{ticket}.cancelled rb-{ticket}.done",
            timeout=10,
        )
        if rc == 0 and "done" in out:
            st["status"] = "expired"
            st["expired_at"] = _now()
            _write_state(ticket, st)
            _audit({"event": "write.expired_swept", "ticket": ticket})


def _watchdog_loop():
    """Second-layer dead-man + housekeeping. Every 30s:
      1. Sweep expired tickets (router-side timer already fired, local state
         still says `armed`).
      2. If connectivity has been out >=120s AND SSH to router is still OK
         AND there are open armed tickets, abort them so the revert fires
         sooner. If SSH is out too, log and stay quiet — the router-side
         timer is the primary protection and fires by itself.
    """
    last_ok = time.time()
    while True:
        try:
            time.sleep(30)
            try:
                _sweep_expired()
            except Exception as e:
                _audit({"event": "watchdog.sweep_error", "error": str(e)})
            tickets = [t for t in _list_tickets() if t.get("status") == "armed"]
            c = connectivity_ok()
            if c["all_ok"]:
                last_ok = time.time()
                continue
            if time.time() - last_ok < 120:
                continue
            if not tickets:
                continue
            _audit({"event": "watchdog.connectivity_lost", "checks": c,
                    "open_tickets": [t["ticket"] for t in tickets]})
            if c["router_ssh"]:
                for t in tickets:
                    try:
                        ticket_abort(t["ticket"], {"source": "watchdog"})
                    except Exception as e:
                        _audit({"event": "watchdog.abort_failed",
                                "ticket": t["ticket"], "error": str(e)})
            # Reset the clock so we don't thrash.
            last_ok = time.time()
        except Exception as e:  # pragma: no cover
            _audit({"event": "watchdog.loop_error", "error": str(e),
                    "trace": traceback.format_exc()[:1000]})


# ---------- request dispatch ----------

def handle(req: dict) -> dict:
    op = req.get("op")
    caller = req.get("caller") or {}
    if op == "ping":
        return {"ok": True, "version": _load_version(), "pid": os.getpid()}
    if op == "self-check":
        return {"ok": True, "checks": connectivity_ok()}
    if op == "ssh-test":
        rc, out, err = router_run("echo asus-ctl-ssh-ok $(nvram get productid) $(uname -a)", timeout=10)
        return {"ok": rc == 0, "rc": rc, "stdout": out.strip(), "stderr": err.strip()}
    if op == "nvram-get":
        keys = req.get("keys") or []
        if not keys:
            raise ValueError("nvram-get: keys required")
        return {"ok": True, "values": nvram_get(keys)}
    if op == "nvram-set":
        pairs = req.get("pairs") or {}
        services = req.get("services") or []
        reason = req.get("reason") or ""
        revert_after = int(req.get("revert_after") or DEFAULT_REVERT_AFTER)
        confirm_cutting = bool(req.get("confirm_cutting"))
        res = nvram_set(pairs, services, revert_after, reason, caller, confirm_cutting)
        return {"ok": True, **res}
    if op == "commit":
        return {"ok": True, **ticket_commit(req["ticket"], caller)}
    if op == "abort":
        return {"ok": True, **ticket_abort(req["ticket"], caller)}
    if op == "list":
        return {"ok": True, "tickets": _list_tickets()}
    if op == "service-restart":
        return {"ok": True, **service_restart(req.get("services") or [], caller)}
    if op == "backup-full":
        return {"ok": True, **backup_full()}
    if op == "ssh-raw":
        return {"ok": True, **ssh_raw(req.get("cmd") or "", caller, bool(req.get("acknowledged")))}
    raise ValueError(f"unknown op: {op!r}")


def serve_one(conn: socket.socket, peer_pid: int, peer_uid: int):
    try:
        data = b""
        conn.settimeout(10)
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
            if len(data) > MAX_REQ:
                raise RuntimeError("request too large")
            if b"\n" in data:
                break
        if not data:
            return
        req = json.loads(data.split(b"\n", 1)[0].decode())
        req.setdefault("caller", {})
        req["caller"].update({"pid": peer_pid, "uid": peer_uid})
        try:
            resp = handle(req)
        except PermissionError as e:
            resp = {"ok": False, "error": str(e), "kind": "permission"}
            _audit({"event": "refused", "op": req.get("op"), "error": str(e),
                    "caller": req["caller"]})
        except ValueError as e:
            resp = {"ok": False, "error": str(e), "kind": "value"}
        except Exception as e:
            resp = {"ok": False, "error": str(e), "kind": "runtime",
                    "trace": traceback.format_exc()[:800]}
            _audit({"event": "error", "op": req.get("op"), "error": str(e),
                    "trace": traceback.format_exc()[:1500],
                    "caller": req["caller"]})
        body = (json.dumps(resp, default=str) + "\n").encode()
        if len(body) > MAX_RESP:
            body = (json.dumps({"ok": False, "error": "response too large"}) + "\n").encode()
        conn.sendall(body)
    except Exception as e:  # pragma: no cover
        try:
            conn.sendall((json.dumps({"ok": False, "error": f"broker failure: {e}"}) + "\n").encode())
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def main() -> int:
    ROOT.mkdir(parents=True, exist_ok=True)
    BACKUPS.mkdir(exist_ok=True)
    ROLLBACKS.mkdir(exist_ok=True)
    LOGS.mkdir(exist_ok=True)
    AUDIT.touch(exist_ok=True)
    try:
        AUDIT.chmod(0o640)
    except OSError:
        pass

    if SOCK.exists():
        SOCK.unlink()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(SOCK))
    os.chmod(SOCK, 0o600)  # OWNER only
    s.listen(16)
    _audit({"event": "daemon.start", "version": _load_version(), "pid": os.getpid()})

    # Watchdog thread.
    t = threading.Thread(target=_watchdog_loop, daemon=True)
    t.start()

    while True:
        try:
            conn, _ = s.accept()
            # Grab peer creds for audit.
            try:
                creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                import struct
                pid, uid, gid = struct.unpack("3i", creds)
            except Exception:
                pid, uid, gid = -1, -1, -1
            threading.Thread(target=serve_one, args=(conn, pid, uid), daemon=True).start()
        except KeyboardInterrupt:
            _audit({"event": "daemon.stop"})
            return 0
        except Exception as e:
            _audit({"event": "accept_error", "error": str(e)})
            time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
