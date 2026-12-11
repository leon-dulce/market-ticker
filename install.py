#!/usr/bin/env python3
"""Market Ticker installer for Linux, macOS and Windows (only the standard library is needed).

    python3 install.py              # Linux / macOS
    py install.py                   # Windows
    ... --no-gui                    # text mode
    ... --uninstall                 # remove (settings and data are kept)

It detects the OS, creates .venv next to this file, installs requirements.txt, then hands
over to the Qt wizard (market_ticker.installer), which sets up start-at-login and the
OS-specific extras (GNOME top bar on Linux).
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

MIN_PYTHON = (3, 11)   # tomllib
PREFIX = Path(__file__).resolve().parent
VENV = PREFIX / ".venv"
WINDOWS = sys.platform.startswith("win")


def venv_python() -> Path:
    return VENV / ("Scripts/python.exe" if WINDOWS else "bin/python")


def say(msg: str) -> None:
    print(f"==> {msg}", flush=True)


def run(cmd, **kw) -> int:
    return subprocess.run([str(c) for c in cmd], **kw).returncode


def has_pip(python) -> bool:
    return run([python, "-m", "pip", "--version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0


def ensure_venv() -> Path:
    py = venv_python()
    if py.exists() and run([py, "-c", "import sys"]) == 0:
        return py
    say(f"建立 Python 環境：{VENV}")
    if run([sys.executable, "-m", "venv", VENV]) != 0 or not py.exists():
        # Debian/Ubuntu without python3-venv: no ensurepip. Make a pip-less venv and install into
        # it with the system pip (pip --python), as the old install.sh did.
        shutil.rmtree(VENV, ignore_errors=True)
        if run([sys.executable, "-m", "venv", "--without-pip", VENV]) != 0:
            sys.exit("無法建立 venv。Ubuntu 請先 sudo apt install python3-venv（或 python3-pip）。")
    return py


def install_requirements(py: Path) -> None:
    say("安裝套件（第一次約需一兩分鐘）")
    req = PREFIX / "requirements.txt"
    if has_pip(py):
        cmd = [py, "-m", "pip", "install", "-q", "-r", req]
    elif has_pip(sys.executable):
        cmd = [sys.executable, "-m", "pip", "--python", py, "install", "-q", "-r", req]
    else:
        sys.exit("找不到 pip。Ubuntu 請先 sudo apt install python3-pip。")
    if run(cmd) != 0:
        sys.exit("套件安裝失敗（請確認網路連線後再試一次）。")


def main() -> int:
    if sys.version_info < MIN_PYTHON:
        sys.exit(f"需要 Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} 以上（目前 {sys.version.split()[0]}）。"
                 "macOS / Windows 請從 https://www.python.org/downloads/ 安裝。")
    args = sys.argv[1:]
    env = {**os.environ, "PYTHONPATH": str(PREFIX / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
    if "--uninstall" in args:
        # Uninstalling needs no Qt: use the venv if it is there, otherwise this Python.
        py = venv_python() if venv_python().exists() else Path(sys.executable)
    else:
        py = ensure_venv()
        install_requirements(py)
    say("開啟安裝程式" if "--no-gui" not in args and "--uninstall" not in args else "執行安裝步驟")
    return run([py, "-m", "market_ticker.installer", *args], env=env)


if __name__ == "__main__":
    sys.exit(main())
