"""CI smoke test: start the real app headless and check it comes up.

  python scripts/smoke_start.py
      From source, with this OS's native folders (CI runners only: it uses the real config
      folders of whoever runs it, so do not run it on a machine with the app installed).
  python scripts/smoke_start.py --exe-file build/app-exe.txt
      The packaged app built by scripts/build_app.py, in throwaway folders: it must start,
      answer --version, and stop when another copy is run with --quit (what the Windows
      uninstaller does).

Exit 0 on success, 1 otherwise. Prints the app's output either way.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIMIT = 90


def _abort_for_stacks(p) -> None:
    if p.poll() is None and os.name != "nt":
        import signal
        p.send_signal(signal.SIGABRT)   # faulthandler: print where it is stuck
        time.sleep(2)


def _stop(p) -> None:
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(20)
        except subprocess.TimeoutExpired:
            p.kill()


def from_source() -> int:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUNBUFFERED": "1",
           "QT_QPA_PLATFORM": "offscreen"}
    p = subprocess.Popen([sys.executable, "-X", "faulthandler", "-m", "market_ticker"], env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         encoding="utf-8", errors="replace")
    out, up = [], threading.Event()

    def read():
        for line in p.stdout:
            out.append(line)
            if "control panel on" in line:
                up.set()

    threading.Thread(target=read, daemon=True).start()
    ok = up.wait(LIMIT) and p.poll() is None
    time.sleep(3 if ok else 0)            # let the feeds start: a crash right after startup counts
    ok = ok and p.poll() is None
    if not ok:
        _abort_for_stacks(p)
    _stop(p)
    print("".join(out))
    print("SMOKE", "OK" if ok else "FAILED")
    return 0 if ok else 1


def packaged(exe: Path) -> int:
    # Short base on Unix: the IPC socket path must stay under ~104 bytes (macOS).
    tmp = Path(tempfile.mkdtemp(prefix="mt-smoke-", dir=None if os.name == "nt" else "/tmp"))
    # Every folder the app could use points into tmp (the runtime folder also scopes the
    # Windows pipe name), so this copy can never see or stop an installed one.
    for d in ("h", "t", "AD", "LAD"):
        (tmp / d).mkdir()
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "XDG_CONFIG_HOME": str(tmp / "c"),
           "XDG_STATE_HOME": str(tmp / "s"), "XDG_RUNTIME_DIR": str(tmp / "r"),
           "HOME": str(tmp / "h"), "USERPROFILE": str(tmp / "h"), "TMPDIR": str(tmp / "t"),
           "TEMP": str(tmp / "t"), "TMP": str(tmp / "t"), "APPDATA": str(tmp / "AD"),
           "LOCALAPPDATA": str(tmp / "LAD")}
    env.pop("MARKET_TICKER_CONSOLE", None)
    (tmp / "r").mkdir(mode=0o700)
    import socket
    with socket.socket() as so:         # a free port: never touch an installed copy's 8765
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    (tmp / "c" / "market-ticker").mkdir(parents=True)
    (tmp / "c" / "market-ticker" / "config.toml").write_text(f"web_port = {port}\n", encoding="utf-8")
    log = tmp / "s" / "market-ticker" / "market-ticker.log"   # a packaged app logs here
    checks = []

    v = subprocess.run([str(exe), "--version"], env=env, capture_output=True, text=True, timeout=120)
    from_log = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
    sys.path.insert(0, str(ROOT / "src"))
    from market_ticker import __version__
    checks.append(("--version", v.returncode == 0 and __version__ in (v.stdout + from_log)))

    p = subprocess.Popen([str(exe)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    end, up = time.monotonic() + LIMIT, False
    while time.monotonic() < end and p.poll() is None and not up:
        time.sleep(0.5)
        up = log.exists() and "control panel on" in log.read_text(encoding="utf-8", errors="replace")
    checks.append(("starts", up))
    time.sleep(3 if up else 0)
    checks.append(("keeps running", p.poll() is None))
    if up:   # the control panel page is bundled data (importlib.resources): it must be served
        import urllib.request
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as r:
                checks.append(("control panel page", r.status == 200 and b"<html" in r.read().lower()))
        except OSError as exc:
            print("control panel page:", exc)
            checks.append(("control panel page", False))
    if up:
        q = subprocess.run([str(exe), "--quit"], env=env, capture_output=True, text=True, timeout=60)
        try:
            p.wait(20)
        except subprocess.TimeoutExpired:
            pass
        checks.append(("--quit stops it", q.returncode == 0 and p.poll() is not None))
    else:
        _abort_for_stacks(p)
    _stop(p)
    print(log.read_text(encoding="utf-8", errors="replace") if log.exists() else "(no log)")
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)
    for name, ok in checks:
        print(f"  {'ok ' if ok else 'BAD'} {name}")
    ok = all(ok for _, ok in checks)
    print("SMOKE", "OK" if ok else "FAILED")
    return 0 if ok else 1


def main() -> int:
    if "--exe-file" in sys.argv:
        exe = Path(Path(sys.argv[sys.argv.index("--exe-file") + 1]).read_text(encoding="utf-8").strip())
        return packaged(exe)
    return from_source()


if __name__ == "__main__":
    sys.exit(main())
