"""CI check of the built installers on a throwaway runner (run after scripts/build_app.py).

Windows: silent install with "start at login" -> the app starts from its install folder ->
         install again over the running copy (the upgrade must stop it first) -> uninstall
         (must stop it and remove the login entry and the files).
macOS:   the disk image mounts, holds the app and an Applications link, the app's ad-hoc
         signature verifies, it is a menu-bar app (LSUIElement), and a copy answers --version.

Uses the runner user's real folders and login entry: never run it on your own machine.
Exit 0 when every check passes.
"""
from __future__ import annotations

import os
import plistlib
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "build" / "out"
NAME = "Market Ticker"
checks: list[tuple[str, bool]] = []


def check(name: str, ok: bool) -> bool:
    checks.append((name, bool(ok)))
    print(f"  {'ok ' if ok else 'BAD'} {name}", flush=True)
    return bool(ok)


def wait_for(cond, limit: float) -> bool:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.5)
    return cond()


# ---- Windows ----------------------------------------------------------------------------
def run_value() -> str | None:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
            return winreg.QueryValueEx(k, "market-ticker")[0]
    except FileNotFoundError:
        return None


def windows() -> None:
    setups = list(OUT.glob("*Windows-Setup.exe"))
    if not check("installer was built", len(setups) == 1):
        return
    setup = setups[0]
    # resolve(): the long path, so /DIR and the registry value are spelled the same way
    target = Path(tempfile.mkdtemp(prefix="mt-inst-")).resolve() / NAME
    try:
        _windows(setup, target)
    finally:
        for name in ("install.log", "upgrade.log"):
            p = target.parent / name
            if p.exists():
                print(f"---- {name} (tail)")
                print("\n".join(p.read_text(encoding="utf-8", errors="replace").splitlines()[-15:]))
        log = Path(os.environ["LOCALAPPDATA"]) / "market-ticker" / "state" / "market-ticker.log"
        if log.exists():
            print("---- app log (tail)")
            print("\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]))


def _windows(setup: Path, target: Path) -> None:
    exe = target / f"{NAME}.exe"
    log = Path(os.environ["LOCALAPPDATA"]) / "market-ticker" / "state" / "market-ticker.log"
    os.environ["QT_QPA_PLATFORM"] = "offscreen"          # inherited by the app and by --quit
    # /NORESTARTAPPLICATIONS: Inno must not restart what it closed, or a "starts again" check
    # below could pass on a copy it started.
    silent = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/NORESTARTAPPLICATIONS",
              f"/DIR={target}", "/TASKS=autostart"]

    r = subprocess.run([str(setup), *silent, f"/LOG={target.parent / 'install.log'}"], timeout=300)
    check("install exits 0", r.returncode == 0)
    if not check("app installed", exe.exists()):
        return
    check("start-at-login entry points at the app", run_value() == f'"{exe}"')

    def started() -> bool:
        return log.exists() and log.read_text(encoding="utf-8", errors="replace").count("control panel on") > seen

    seen = log.read_text(encoding="utf-8", errors="replace").count("control panel on") if log.exists() else 0
    app = subprocess.Popen([str(exe)])
    check("installed app starts", wait_for(started, 90))
    time.sleep(2)
    # Must still run, or "the upgrade stopped it" below would pass for an app that crashed.
    if not check("app is running before the upgrade", app.poll() is None):
        return

    r = subprocess.run([str(setup), *silent, f"/LOG={target.parent / 'upgrade.log'}"], timeout=300)
    check("upgrade over a running copy exits 0", r.returncode == 0)
    check("upgrade stopped the running copy", wait_for(lambda: app.poll() is not None, 30))

    seen = log.read_text(encoding="utf-8", errors="replace").count("control panel on")
    app = subprocess.Popen([str(exe)])
    check("app starts again after the upgrade", wait_for(started, 90))
    time.sleep(2)
    if not check("app is running before the uninstall", app.poll() is None):
        return
    uninstallers = list(target.glob("unins*.exe"))
    if not check("uninstaller present", len(uninstallers) == 1):
        app.kill()
        return
    uninstaller = uninstallers[0]
    # The uninstaller re-launches itself from a temp copy and returns at once: wait for its effect.
    subprocess.run([str(uninstaller), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"], timeout=300)
    check("uninstall stopped the app", wait_for(lambda: app.poll() is not None, 60))
    check("uninstall removed the files", wait_for(lambda: not exe.exists(), 60))
    check("uninstall removed the login entry", wait_for(lambda: run_value() is None, 30))
    if app.poll() is None:
        app.kill()


# ---- macOS ------------------------------------------------------------------------------
def macos() -> None:
    dmg = next(OUT.glob("*macOS*.dmg"))
    mnt = Path(tempfile.mkdtemp(prefix="mt-dmg-"))
    r = subprocess.run(["hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", str(mnt), str(dmg)],
                       capture_output=True, text=True)
    if not check("disk image mounts", r.returncode == 0):
        print(r.stdout, r.stderr)
        return
    try:
        app = mnt / f"{NAME}.app"
        check("disk image holds the app", app.is_dir())
        check("disk image has the Applications link", (mnt / "Applications").is_symlink())
        v = subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], capture_output=True, text=True)
        check("app signature verifies (ad hoc)", v.returncode == 0) or print(v.stderr)
        info = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
        check("menu-bar app (no Dock icon)", info.get("LSUIElement") is True)
        from_src = ROOT / "src"
        sys.path.insert(0, str(from_src))
        from market_ticker import __version__
        check("bundle version", info.get("CFBundleShortVersionString") == __version__)
        apps = Path(tempfile.mkdtemp(prefix="mt-apps-"))
        subprocess.run(["ditto", str(app), str(apps / app.name)], check=True)
        exe = apps / app.name / "Contents" / "MacOS" / NAME
        env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "MARKET_TICKER_CONSOLE": "1"}
        out = subprocess.run([str(exe), "--version"], capture_output=True, text=True, env=env, timeout=120)
        check("copied app answers --version", out.returncode == 0 and __version__ in out.stdout)
    finally:
        subprocess.run(["hdiutil", "detach", "-force", str(mnt)], capture_output=True)


def main() -> int:
    if sys.platform.startswith("win"):
        # build_app.py records whether the wizard got its Traditional Chinese text
        check("installer has Traditional Chinese text",
              (ROOT / "build" / "zh-tw.txt").read_text(encoding="utf-8").strip() == "yes")
        windows()
    elif sys.platform == "darwin":
        macos()
    else:
        print("nothing to check on this OS")
        return 0
    ok = bool(checks) and all(ok for _, ok in checks)
    print("INSTALLER", "OK" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
