"""phoneinstall — unattended APK install on OWNER's <NAME> (<NAME>) over wireless ADB.

Shared by the `~/bin/phone-install` CLI and the `phone-adb` MCP server.

Background (diagnosed 2026-11-25; memory: reference_miui_adb_install_blocked):
  * A NEW package shows <NAME>'s "Install this app via USB?" dialog: left button
    = Install, right = "Deny (10…1)". At 0 it auto-denies. We tap Install.
  * UPDATES of an installed package never show the dialog.
  * securitycenter's private flag `security_adb_install_enable` can silently
    reset to false: every new install is then cancelled instantly with the
    notification "Didn't allow installing … via USB". We re-run Settings →
    Developer options → "Install via USB" OFF→ON (<NAME> server verifies the
    signed-in Mi account, no password) and retry once.
  * A package that was ever DENIED is remembered ("Blocked installation of …
    via USB") and auto-rejected forever. Not fixable over ADB.

Phone-side scratch lives in /data/local/tmp (bridge rule: no junk on /sdcard).
All phone-mutating work serialises on ~/claude-code-bridge/adb.lock.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import subprocess
import time

ADB = os.path.expanduser("~/bin/adb")
AAPT2 = os.path.expanduser("~/opt/android-sdk/build-tools/34.0.0/aapt2")
PHONE_CONNECT = os.path.expanduser("~/bin/phone-connect.sh")
LOCK = os.path.expanduser("~/claude-code-bridge/adb.lock")
MODEL = "25102PCBEG"
SCRATCH = "/data/local/tmp/phone-install.xml"
FALLBACK_INSTALL_XY = (344, 2377)   # left button on this phone (1200x2608)
FALLBACK_SWITCH_XY = (1044, 1828)   # Install-via-USB switch in Developer options

# Exit codes (CLI) / `code` field (MCP)
OK, FAILED, NOT_CONNECTED, LOCKED, DENIED_BEFORE, REVERIFY_FAILED = 0, 1, 2, 3, 4, 5
CODE_MEANING = {
    OK: "ok",
    FAILED: "install failed (see output)",
    NOT_CONNECTED: "phone not connected (wireless debugging off / phone offline)",
    LOCKED: "phone is locked — a NEW package's confirm dialog can't be approved; unlock and retry",
    DENIED_BEFORE: "<NAME> remembers a past DENY for this package and always rejects it; "
                   "rebuild under a new applicationId or install from the phone UI",
    REVERIFY_FAILED: "re-verification of 'Install via USB' failed (<NAME> server / network / UI changed)",
}


def run(args, timeout=30):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "timeout"


@contextlib.contextmanager
def adb_lock(log=lambda m: None):
    f = open(LOCK, "a")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("waiting for adb.lock …")
            fcntl.flock(f, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(f, fcntl.LOCK_UN)
        f.close()


def find_serial(explicit=None, log=lambda m: None):
    if explicit:
        return explicit
    for attempt in (1, 2):
        _, out = run([ADB, "devices", "-l"])
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device" and f"model:{MODEL}" in line:
                return parts[0]
        if attempt == 1:
            log("phone not in `adb devices`; running phone-connect.sh")
            run([PHONE_CONNECT], timeout=60)
    return None


def package_name(apk):
    rc, out = run([AAPT2, "dump", "packagename", apk])
    lines = out.strip().splitlines()
    return lines[-1].strip() if rc == 0 and lines else None


class Phone:
    def __init__(self, serial):
        self.s = serial

    def adb(self, *a, timeout=30):
        return run([ADB, "-s", self.s, *a], timeout=timeout)

    def sh(self, cmd, timeout=20):
        return self.adb("shell", cmd, timeout=timeout)[1]

    def top(self):
        return self.sh("dumpsys activity activities | grep -m1 topResumedActivity").strip()

    def dump(self):
        out = self.sh(f"uiautomator dump {SCRATCH} >/dev/null 2>&1; cat {SCRATCH}; rm -f {SCRATCH}")
        return out if "<hierarchy" in out else ""

    @staticmethod
    def find(xml, text):
        for m in re.finditer(r"<node [^>]*>", xml):
            n = m.group(0)
            t = re.search(r'text="([^"]*)"', n)
            b = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', n)
            if t and b and t.group(1) == text:
                x1, y1, x2, y2 = map(int, b.groups())
                return (x1 + x2) // 2, (y1 + y2) // 2
        return None

    def tap(self, xy):
        self.sh(f"input tap {xy[0]} {xy[1]}")

    def is_installed(self, pkg):
        return bool(pkg) and f"package:{pkg}" in self.sh(f"pm list packages {pkg}").split()

    def keyguard_locked(self):
        return "isKeyguardShowing=true" in self.sh("dumpsys window | grep -m1 isKeyguardShowing")

    def ensure_awake(self):
        self.sh("input keyevent KEYCODE_WAKEUP")
        time.sleep(0.5)
        return not self.keyguard_locked()

    def securitycenter_notes(self):
        return self.sh("dumpsys notification --noredact | grep -A40 'pkg=com.<NAME>.securitycenter' "
                       "| grep -E 'android.title=|android.text='")


def reverify(p, log=lambda m: None):
    """Settings → Developer options → Install via USB: OFF → ON (Mi server check)."""
    log("re-verifying 'Install via USB' (Developer options OFF→ON)")
    p.sh("am start -a android.settings.APPLICATION_DEVELOPMENT_SETTINGS")
    time.sleep(2)
    sw = None
    for _ in range(10):
        xml = p.dump()
        if 'text="Allow installing apps via USB"' in xml:
            row = p.find(xml, "Allow installing apps via USB")
            for x1, y1, x2, y2 in (tuple(map(int, b)) for b in re.findall(
                    r'checkable="true" checked="(?:true|false)"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml)):
                if row and y1 - 120 <= row[1] <= y2 + 120 and x1 > 800:
                    sw = ((x1 + x2) // 2, (y1 + y2) // 2)
                    break
            break
        p.sh("input swipe 600 2000 600 900 300")
        time.sleep(1)
    if not sw:
        log("could not locate the switch; using fallback coordinates")
        sw = FALLBACK_SWITCH_XY
    p.adb("logcat", "-c")
    p.tap(sw); time.sleep(2)   # OFF
    p.tap(sw); time.sleep(6)   # ON → AdbInstallVerifyActivity → <NAME> server
    _, lc = p.adb("logcat", "-d", "-s", "AdbInstallActivity", timeout=20)
    p.sh("input keyevent KEYCODE_HOME")
    if '"status":"0"' in lc:
        log("verification OK (<NAME> server status 0)")
        return True
    log("verification did not confirm: " + " | ".join(lc.strip().splitlines()[-3:]))
    return False


def _attempt(p, apk, new_pkg, log):
    proc = subprocess.Popen([ADB, "-s", p.s, "install", "-r", "--no-incremental", apk],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    seen = tapped = False
    deadline = time.time() + 120
    while proc.poll() is None and time.time() < deadline:
        if new_pkg and not tapped and "AdbInstallActivity" in p.top():
            seen = True
            time.sleep(0.6)
            xy = p.find(p.dump(), "Install") or FALLBACK_INSTALL_XY
            p.tap(xy)
            tapped = True
            log(f"confirm dialog up → tapped Install at {xy}")
        time.sleep(0.3)
    if proc.poll() is None:
        proc.kill()
    out = proc.stdout.read() if proc.stdout else ""
    return "Success" in out, out.strip(), seen


def install(apk, serial=None, force_reverify=False, log=lambda m: None) -> dict:
    """Install/update `apk`. Returns {code, meaning, ok, package, serial, mode, output, log}."""
    lines: list[str] = []

    def L(m):
        lines.append(m)
        log(m)

    def done(code, **kw):
        return {"code": code, "ok": code == OK, "meaning": CODE_MEANING[code], "log": lines, **kw}

    if not os.path.isfile(apk):
        L(f"no such file: {apk}")
        return done(FAILED, output="")
    serial = find_serial(serial, L)
    if not serial:
        return done(NOT_CONNECTED, output="")
    pkg = package_name(apk)
    with adb_lock(L):
        p = Phone(serial)
        installed = p.is_installed(pkg)
        mode = "update" if installed else "new"
        L(f"serial={serial} pkg={pkg} mode={mode}")
        base = {"package": pkg, "serial": serial, "mode": mode}
        if force_reverify and not reverify(p, L):
            return done(REVERIFY_FAILED, output="", **base)
        if not installed and not p.ensure_awake():
            return done(LOCKED, output="", **base)
        out = ""
        for round_ in (1, 2):
            ok, out, seen = _attempt(p, apk, not installed, L)
            if ok:
                L("installed OK")
                return done(OK, output=out, **base)
            if "USER_RESTRICTED" not in out or seen:
                return done(FAILED, output=out, **base)
            note = p.securitycenter_notes()
            if "Blocked installation of" in note:
                return done(DENIED_BEFORE, output=out, **base)
            if round_ == 1:
                L("instant cancel ('Didn't allow installing … via USB'): ADB-install flag was reset")
                if not reverify(p, L):
                    return done(REVERIFY_FAILED, output=out, **base)
                if not p.ensure_awake():
                    return done(LOCKED, output=out, **base)
        return done(FAILED, output=out, **base)


def reverify_only(serial=None, log=lambda m: None) -> dict:
    lines: list[str] = []

    def L(m):
        lines.append(m)
        log(m)
    serial = find_serial(serial, L)
    if not serial:
        return {"code": NOT_CONNECTED, "ok": False, "meaning": CODE_MEANING[NOT_CONNECTED], "log": lines}
    with adb_lock(L):
        p = Phone(serial)
        if not p.ensure_awake():
            return {"code": LOCKED, "ok": False, "meaning": CODE_MEANING[LOCKED], "log": lines}
        ok = reverify(p, L)
    code = OK if ok else REVERIFY_FAILED
    return {"code": code, "ok": ok, "meaning": CODE_MEANING[code], "serial": serial, "log": lines}


def uninstall(package, serial=None, log=lambda m: None) -> dict:
    serial = find_serial(serial, log)
    if not serial:
        return {"ok": False, "meaning": CODE_MEANING[NOT_CONNECTED]}
    with adb_lock(log):
        p = Phone(serial)
        if not p.is_installed(package):
            return {"ok": False, "package": package, "meaning": "not installed"}
        rc, out = p.adb("uninstall", package, timeout=60)
    return {"ok": "Success" in out, "package": package, "output": out.strip()}


def status(serial=None) -> dict:
    serial = find_serial(serial)
    if not serial:
        return {"connected": False, "meaning": CODE_MEANING[NOT_CONNECTED]}
    p = Phone(serial)
    wake = p.sh("dumpsys power 2>/dev/null | grep -m1 mWakefulness=").strip().split("=")[-1]
    return {
        "connected": True,
        "serial": serial,
        "model": p.sh("getprop ro.product.model").strip(),
        "<NAME>": p.sh("getprop ro.mi.os.version.incremental").strip(),
        "android": p.sh("getprop ro.build.version.release").strip(),
        "screen": wake,
        "keyguard_locked": p.keyguard_locked(),
        "foreground": p.top().split(" u0 ")[-1].split(" ")[0] if " u0 " in p.top() else None,
        "persist.security.adbinstall": p.sh("getprop persist.security.adbinstall").strip(),
        "persist.security.adbinput": p.sh("getprop persist.security.adbinput").strip(),
        "note": "the real gate is securitycenter's private security_adb_install_enable flag, "
                "unreadable from shell; install() detects a reset and re-verifies automatically",
    }


def package_info(package, serial=None) -> dict:
    serial = find_serial(serial)
    if not serial:
        return {"ok": False, "meaning": CODE_MEANING[NOT_CONNECTED]}
    p = Phone(serial)
    if not p.is_installed(package):
        return {"ok": True, "package": package, "installed": False}
    d = p.sh(f"dumpsys package {package}")
    g = lambda k: (re.search(rf"{k}=(\S+)", d) or [None, None])[1]
    return {
        "ok": True, "package": package, "installed": True,
        "versionName": g("versionName"), "versionCode": g("versionCode"),
        "targetSdk": g("targetSdk"), "lastUpdateTime": (re.search(r"lastUpdateTime=([^\n]+)", d) or [None, None])[1],
        "installer": g("installerPackageName"),
    }
