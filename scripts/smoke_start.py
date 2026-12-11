"""CI smoke test: start the real app headless with this OS's native folders and check it comes up.

Exit 0 when the app prints its control-panel line within the time limit (then it is stopped),
1 otherwise. Prints the app's output either way.
"""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIMIT = 60


def main() -> int:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUNBUFFERED": "1",
           "QT_QPA_PLATFORM": "offscreen"}
    p = subprocess.Popen([sys.executable, "-X", "faulthandler", "-m", "market_ticker"], env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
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
    if not ok and p.poll() is None and hasattr(__import__("signal"), "SIGABRT") and os.name != "nt":
        p.send_signal(__import__("signal").SIGABRT)   # faulthandler: print where it is stuck
        time.sleep(2)
    p.terminate()
    try:
        p.wait(20)
    except subprocess.TimeoutExpired:
        p.kill()
    print("".join(out))
    print("SMOKE", "OK" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
