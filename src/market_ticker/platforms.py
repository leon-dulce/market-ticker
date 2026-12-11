"""Per-OS locations and process details. Pure Python: importable before Qt and in tests.

Linux keeps the XDG layout the app always used. macOS and Windows use their native folders.
XDG_CONFIG_HOME / XDG_STATE_HOME / XDG_RUNTIME_DIR, when set, override on every OS (tests,
portable setups).
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

APP = "market-ticker"


def current() -> str:
    """"linux" | "macos" | "windows" (anything else is treated like Linux)."""
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("win"):
        return "windows"
    return "linux"


def _user_tag() -> str:
    """Per-user suffix for shared temp folders (no os.getuid on Windows)."""
    if hasattr(os, "getuid"):
        return str(os.getuid())
    name = os.environ.get("USERNAME") or os.environ.get("USER") or "user"
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def config_dir(plat: str | None = None, env=None, home: Path | None = None) -> Path:
    plat, env, home = plat or current(), os.environ if env is None else env, home or Path.home()
    if env.get("XDG_CONFIG_HOME"):
        return Path(env["XDG_CONFIG_HOME"]) / APP
    if plat == "macos":
        return home / "Library" / "Application Support" / APP
    if plat == "windows":
        return Path(env.get("APPDATA") or home / "AppData" / "Roaming") / APP
    return home / ".config" / APP


def state_dir(plat: str | None = None, env=None, home: Path | None = None) -> Path:
    plat, env, home = plat or current(), os.environ if env is None else env, home or Path.home()
    if env.get("XDG_STATE_HOME"):
        return Path(env["XDG_STATE_HOME"]) / APP
    if plat == "macos":
        return home / "Library" / "Application Support" / APP / "state"
    if plat == "windows":
        return Path(env.get("LOCALAPPDATA") or home / "AppData" / "Local") / APP / "state"
    return home / ".local" / "state" / APP


def runtime_dir(plat: str | None = None, env=None, home: Path | None = None) -> Path:
    """Lock file, IPC socket and the snapshot for the GNOME extension (Linux)."""
    plat, env, home = plat or current(), os.environ if env is None else env, home or Path.home()
    if env.get("XDG_RUNTIME_DIR"):
        return Path(env["XDG_RUNTIME_DIR"]) / APP
    if plat == "windows":
        return Path(env.get("LOCALAPPDATA") or home / "AppData" / "Local") / APP / "run"
    # Linux without a session runtime dir, and macOS (its temp dir is already per user).
    base = "/tmp" if plat == "linux" else tempfile.gettempdir()
    return Path(base) / f"{APP}-{_user_tag()}" / APP


def ipc_name(run_dir: Path, plat: str | None = None) -> str:
    """QLocalServer name: a socket path on Unix, a plain pipe name on Windows.

    Windows pipes are machine-wide names, not files: the name carries the user and a hash of
    the runtime folder, so the pipe has the same scope as the instance lock next to it (a copy
    run with other XDG folders, e.g. a test, never reaches the user's real app)."""
    if (plat or current()) == "windows":
        import hashlib
        scope = hashlib.sha256(str(run_dir).lower().encode("utf-8")).hexdigest()[:10]
        return f"{APP}-{_user_tag()}-{scope}"
    return str(run_dir / "ipc.sock")


def gui_python(executable: str | None = None, plat: str | None = None) -> str:
    """Interpreter for starting the app without a console window (pythonw.exe on Windows)."""
    exe = Path(executable or sys.executable)
    if (plat or current()) == "windows" and exe.name.lower() == "python.exe":
        w = exe.with_name("pythonw.exe")
        if w.exists():
            return str(w)
    return str(exe)


def is_frozen() -> bool:
    """True inside a packaged app (PyInstaller): sys.executable is the app itself, not Python."""
    return bool(getattr(sys, "frozen", False))


def app_command(executable: str | None = None, plat: str | None = None,
                frozen: bool | None = None) -> list[str]:
    """argv that starts the app without a console: the packaged executable itself, or
    `python -m market_ticker` (pythonw on Windows) when running from source."""
    exe = executable or sys.executable
    if is_frozen() if frozen is None else frozen:
        return [exe]
    return [gui_python(exe, plat), "-m", "market_ticker"]


def macos_unmovable_reason(executable: str | None = None) -> str | None:
    """A packaged macOS app run straight from the disk image or from Downloads (Gatekeeper
    "App Translocation") lives at a temporary path: a login item pointing there breaks."""
    exe = executable or sys.executable
    if "/AppTranslocation/" in exe or exe.startswith("/Volumes/"):
        return "請先把 Market Ticker 拖到「應用程式」資料夾，再從那裡打開，才能設定登入時自動啟動"
    return None
