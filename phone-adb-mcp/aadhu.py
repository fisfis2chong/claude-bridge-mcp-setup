"""aadhu — drive the Android Auto Desktop Head Unit (DHU) emulator on the OWNER.

OWNER's real phone runs Android Auto against a DHU in the `aa-dhu` Docker container
(~/aa-dhu: Xvfb :99 + DHU 2.0 + x11vnc + noVNC on :6080). The phone side needs the
AA "head unit server" running (AA settings → ⋮ → Start head unit server; developer
mode is already on). Transport: `adb forward tcp:5277 tcp:5277` to the phone.

Car coordinates are the DHU's 1280x720 window; the window sits at (0,40) on the
Xvfb screen, so screen_y = car_y + 40.
"""
from __future__ import annotations

import os
import re
import subprocess
import time

import phoneinstall as pi

HOME = os.path.expanduser("~")
OUT = f"{HOME}/aa-dhu/out"
FIFO = f"{OUT}/dhu.in"
LOG = f"{OUT}/dhu.log"
CONTAINER = "aa-dhu"
WIN_X, WIN_Y, CAR_W, CAR_H = 0, 40, 1280, 720
SUDO_PW = f"{HOME}/$SECRETS_DIR/<secret-file>"


def _sudo(args, timeout=60):
    try:
        pw = open(SUDO_PW).read()
        r = subprocess.run(["sudo", "-S", *args], input=pw, capture_output=True, text=True, timeout=timeout)
        out = (r.stdout or "") + "\n".join(l for l in (r.stderr or "").splitlines() if not l.startswith("[sudo]"))
        return r.returncode, out.strip()
    except subprocess.TimeoutExpired:
        return 124, "timeout"


def _dexec(cmd, timeout=40):
    return _sudo(["docker", "exec", "-e", "DISPLAY=:99", CONTAINER, "bash", "-c", cmd], timeout=timeout)


def container_running() -> bool:
    rc, out = _sudo(["docker", "inspect", "-f", "{{.State.Running}}", CONTAINER])
    return rc == 0 and out.strip().endswith("true")


def hus_listening(p: pi.Phone) -> bool:
    out = p.sh("netstat -tln 2>/dev/null | grep ':5277 ' || ss -tln 2>/dev/null | grep ':5277 '")
    return "5277" in out


def start_hus(p: pi.Phone, log=lambda m: None) -> bool:
    """Open AA settings → ⋮ → 'Start head unit server' via UI taps (dev mode must be on)."""
    log("starting the AA head unit server on the phone (AA settings → ⋮ → Start head unit server)")
    p.sh("input keyevent KEYCODE_WAKEUP")
    p.sh("am start -a android.intent.action.APPLICATION_PREFERENCES -p com.google.android.projection.gearhead")
    time.sleep(2)
    p.tap((1140, 240))      # ⋮ More options
    time.sleep(1.5)
    p.tap((895, 697))       # 'Start head unit server' (3rd item)
    ok = False
    for _ in range(10):     # the server can take several seconds to bind :5277
        time.sleep(2)
        if hus_listening(p):
            ok = True
            break
    p.sh("input keyevent KEYCODE_HOME")
    return ok


def connected_recently() -> bool:
    try:
        tail = open(LOG, errors="ignore").read()[-4000:]
    except OSError:
        return False
    i_conn = tail.rfind("Verify returned: ok")
    i_bad = max(tail.rfind("DHU exited"), tail.rfind("Failed to read from transport"), tail.rfind("starting DHU"))
    return i_conn != -1 and i_conn > i_bad


def status(serial=None) -> dict:
    serial = pi.find_serial(serial)
    res = {"container_running": container_running(), "phone_connected": bool(serial),
           "viewer": "http://192.0.2.1:6080/vnc.html (password in $SECRETS_DIR/<secret-file>)"}
    if serial:
        p = pi.Phone(serial)
        _, fw = pi.run([pi.ADB, "-s", serial, "forward", "--list"])
        res["adb_forward_5277"] = "tcp:5277" in fw
        res["head_unit_server_on_phone"] = hus_listening(p)
    res["dhu_session_up"] = res["container_running"] and connected_recently()
    return res


def start(serial=None, pause_media=True, log=lambda m: None) -> dict:
    serial = pi.find_serial(serial, log)
    if not serial:
        return {"ok": False, "meaning": pi.CODE_MEANING[pi.NOT_CONNECTED]}
    p = pi.Phone(serial)
    if not hus_listening(p) and not start_hus(p, log):
        return {"ok": False, "meaning": "head unit server not listening on the phone; open Android Auto "
                "settings → ⋮ → Start head unit server (developer mode must be on)"}
    pi.run([pi.ADB, "-s", serial, "forward", "tcp:5277", "tcp:5277"])
    if container_running():
        _dexec("pkill -f desktop-head-unit || true")   # entrypoint loop restarts it fresh
    else:
        rc, out = _sudo(["docker", "start", CONTAINER])
        if rc != 0:
            return {"ok": False, "meaning": f"docker start failed: {out[-300:]}"}
    for _ in range(30):
        time.sleep(1)
        if connected_recently():
            break
    up = connected_recently()
    if up and pause_media:
        time.sleep(3)
        p.sh("input keyevent KEYCODE_MEDIA_PAUSE")   # AA 'start music automatically'
    return {"ok": up, "serial": serial, **({} if up else {"meaning": "DHU did not connect; see ~/aa-dhu/out/dhu.log"})}


def stop() -> dict:
    rc, out = _sudo(["docker", "stop", CONTAINER])
    return {"ok": rc == 0, "output": out[-200:]}


def screenshot(path: str | None = None) -> str:
    """Capture the car screen (1280x720 PNG). Returns the host path."""
    import glob
    for old in sorted(glob.glob(f"{OUT}/car-*.png"))[:-20]:   # keep the 20 newest
        try:
            os.remove(old)
        except OSError:
            pass
    name = os.path.basename(path) if path else f"car-{int(time.time()*1000)}.png"
    _dexec(f"import -window root -crop {CAR_W}x{CAR_H}+{WIN_X}+{WIN_Y} +repage /out/{name}")
    host = f"{OUT}/{name}"
    if path and os.path.abspath(path) != host:
        import shutil
        shutil.copy(host, path)
        os.remove(host)
        return path
    return host


def tap(x: int, y: int) -> None:
    _dexec(f"xdotool mousemove {int(x)+WIN_X} {int(y)+WIN_Y} click 1")


def swipe(x1: int, y1: int, x2: int, y2: int, steps: int = 6) -> None:
    pts = " ".join(f"mousemove {int(x1+(x2-x1)*i/steps)+WIN_X} {int(y1+(y2-y1)*i/steps)+WIN_Y}"
                   for i in range(1, steps + 1))
    _dexec(f"xdotool mousemove {int(x1)+WIN_X} {int(y1)+WIN_Y} mousedown 1 {pts} mouseup 1")


def console(cmd: str) -> str:
    """Send a DHU console command (e.g. 'keycode home', 'day', 'night', 'restrict all')."""
    if not re.fullmatch(r"[A-Za-z0-9 _*#+-]{1,60}", cmd):
        raise ValueError("unsupported characters in DHU command")
    with open(FIFO, "w") as f:
        f.write(cmd + "\n")
    time.sleep(0.5)
    return open(LOG, errors="ignore").read()[-600:]


GEARHEAD = "com.google.android.projection.gearhead"
AAKILL_ACTIVITY = "com.OWNERsaar.aakill/.KillActivity"


def _gearhead_pids(p: pi.Phone) -> list[str]:
    return [x for x in p.sh(f"pidof {GEARHEAD} {GEARHEAD}:projection 2>/dev/null").split() if x.isdigit()]


def kill_android_auto(method: str = "adb", serial=None) -> dict:
    """Force-stop Android Auto. method='adb' runs `am force-stop` over ADB (always works
    while ADB is up); method='app' launches the Kill AA app (com.OWNERsaar.aakill), which
    kills AA through Shizuku on the phone itself, so this tests the path OWNER uses in the car.
    Killing AA also kills its head-unit server; run start() afterwards to reconnect the DHU."""
    serial = pi.find_serial(serial)
    if not serial:
        return {"ok": False, "meaning": pi.CODE_MEANING[pi.NOT_CONNECTED]}
    p = pi.Phone(serial)
    before = _gearhead_pids(p)
    if method == "app":
        if not p.is_installed("com.OWNERsaar.aakill"):
            return {"ok": False, "meaning": "Kill AA app not installed (jobs/aa-kill/dist/aa-kill-*.apk)"}
        p.adb("logcat", "-c")
        p.sh(f"am start -n {AAKILL_ACTIVITY}")
        time.sleep(4)
        _, lc = p.adb("logcat", "-d", "-s", "AAKill", timeout=20)
        app_log = lc.strip().splitlines()[-6:]
    else:
        p.sh(f"am force-stop {GEARHEAD}")
        time.sleep(1.5)
        app_log = []
    after = _gearhead_pids(p)
    killed = bool(before) and not (set(before) & set(after))
    return {"ok": killed or not before, "method": method, "pids_before": before, "pids_after": after,
            "killed": killed, "app_log": app_log,
            "note": "AA restarts by itself on the next car/DHU connection; DHU needs aa_start"}
