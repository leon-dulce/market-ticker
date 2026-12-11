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
    """QLocalServer name: a socket path on Unix, a plain pipe name on Windows."""
    if (plat or current()) == "windows":
        return f"{APP}-{_user_tag()}"
    return str(run_dir / "ipc.sock")


def gui_python(executable: str | None = None, plat: str | None = None) -> str:
    """Interpreter for starting the app without a console window (pythonw.exe on Windows)."""
    exe = Path(executable or sys.executable)
    if (plat or current()) == "windows" and exe.name.lower() == "python.exe":
        w = exe.with_name("pythonw.exe")
        if w.exists():
            return str(w)
    return str(exe)
