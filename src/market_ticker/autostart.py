"""Start at login, per OS. Used by the installer and by the admin page's switch.

- Linux:   systemd user service (~/.config/systemd/user/market-ticker.service)
- macOS:   LaunchAgent (~/Library/LaunchAgents/com.market-ticker.app.plist)
- Windows: HKCU\\...\\CurrentVersion\\Run value starting a small .pyw launcher with pythonw.exe

The entry always points at what is running now: the packaged app's executable (PyInstaller
build), or the interpreter and source tree (install.py, a manual venv).

"Disable" only removes the login entry and never stops a running app (the admin page calls it
from inside that app); "remove" (uninstall) also stops it.
"""
from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

from . import platforms

SERVICE = "market-ticker.service"
LABEL = "com.market-ticker.app"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "market-ticker"

UNIT_TEMPLATE = """[Unit]
Description=Market Ticker desktop widget
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=simple
ExecStart={python} -m market_ticker
Environment=PYTHONPATH={src}
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
"""

LAUNCHER_PYW = """# Started at login by market-ticker (Windows). Generated; safe to delete with the app.
import sys
sys.path.insert(0, {src!r})
from market_ticker.main import main
raise SystemExit(main())
"""


def _run(cmd: list[str]):
    try:
        return subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError as exc:  # e.g. no systemctl: report, do not crash the caller
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


def default_src() -> Path:
    return Path(__file__).resolve().parents[1]   # .../src


class _WinRegistry:
    """HKCU Run key via winreg (imported only on Windows)."""

    def get(self) -> str | None:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
                return winreg.QueryValueEx(k, RUN_VALUE)[0]
        except FileNotFoundError:
            return None

    def set(self, value: str) -> None:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.SetValueEx(k, RUN_VALUE, 0, winreg.REG_SZ, value)

    def delete(self) -> None:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, RUN_VALUE)
        except FileNotFoundError:
            pass


class Autostart:
    def __init__(self, plat: str | None = None, home: Path | None = None, env=None, run=None,
                 python: str | None = None, src: Path | None = None, registry=None, popen=None,
                 frozen: bool | None = None):
        self.plat = plat or platforms.current()
        self.home = home or Path.home()
        self.env = os.environ if env is None else env
        self.run = run or _run
        self.popen = popen or subprocess.Popen
        self.python = python or sys.executable          # the app's own executable when frozen
        self.frozen = platforms.is_frozen() if frozen is None else frozen
        self.src = Path(src or default_src())
        self.registry = registry or (_WinRegistry() if self.plat == "windows" else None)

    # ---- locations -----------------------------------------------------------------
    @property
    def unit_path(self) -> Path:
        base = Path(self.env.get("XDG_CONFIG_HOME") or self.home / ".config")
        return base / "systemd" / "user" / SERVICE

    @property
    def plist_path(self) -> Path:
        return self.home / "Library" / "LaunchAgents" / f"{LABEL}.plist"

    @property
    def launcher_path(self) -> Path:
        return platforms.state_dir(self.plat, self.env, self.home).parent / "market-ticker.pyw"

    def describe(self) -> str:
        return {"linux": f"systemd 使用者服務 {SERVICE}", "macos": f"LaunchAgent {self.plist_path}",
                "windows": "登錄機碼 HKCU\\…\\Run\\market-ticker"}[self.plat]

    # ---- content ---------------------------------------------------------------------
    def unit_text(self) -> str:
        return UNIT_TEMPLATE.format(python=self.python, src=self.src)

    def command(self) -> list[str]:
        """How login starts the app (on macOS a console-less python is not needed)."""
        if self.frozen:
            return [self.python]
        return [self.python, "-m", "market_ticker"]

    def _source_env(self) -> dict:
        return {} if self.frozen else {"PYTHONPATH": str(self.src), "PYTHONDONTWRITEBYTECODE": "1"}

    def plist_bytes(self) -> bytes:
        logs = platforms.state_dir(self.plat, self.env, self.home)
        return plistlib.dumps({
            "Label": LABEL,
            "ProgramArguments": self.command(),
            "EnvironmentVariables": {**self._source_env(), "PYTHONUNBUFFERED": "1"},
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},   # restart after a crash, not after "quit"
            "ProcessType": "Interactive",
            "StandardOutPath": str(logs / "market-ticker.log"),
            "StandardErrorPath": str(logs / "market-ticker.log"),
        })

    def run_value(self) -> str:
        if self.frozen:
            return f'"{self.python}"'      # same value the Windows installer writes
        return f'"{platforms.gui_python(self.python, self.plat)}" "{self.launcher_path}"'

    def unavailable_reason(self) -> str | None:
        """Why start-at-login cannot be turned on from where the app is running, if so."""
        if self.plat == "macos" and self.frozen:
            return platforms.macos_unmovable_reason(self.python)
        return None

    # ---- API -------------------------------------------------------------------------
    def is_enabled(self) -> bool:
        if self.plat == "linux":
            return self.unit_path.exists() and self.run(["systemctl", "--user", "is-enabled", SERVICE]).returncode == 0
        if self.plat == "macos":
            return self.plist_path.exists()
        return self.registry.get() is not None

    def enable(self) -> None:
        """Start at the next login (does not start or stop anything now)."""
        reason = self.unavailable_reason()
        if reason:
            raise RuntimeError(reason)
        if self.plat == "linux":
            self._write(self.unit_path, self.unit_text())
            self._check(["systemctl", "--user", "daemon-reload"])
            self._check(["systemctl", "--user", "enable", SERVICE])
        elif self.plat == "macos":
            platforms.state_dir(self.plat, self.env, self.home).mkdir(parents=True, exist_ok=True)
            self._write_bytes(self.plist_path, self.plist_bytes())
        else:
            if not self.frozen:
                self._write(self.launcher_path, LAUNCHER_PYW.format(src=str(self.src)))
            self.registry.set(self.run_value())

    def disable(self) -> None:
        """No start at login; a running app keeps running."""
        if self.plat == "linux":
            if self.unit_path.exists():
                self._check(["systemctl", "--user", "disable", SERVICE])
        elif self.plat == "macos":
            self.plist_path.unlink(missing_ok=True)
        else:
            self.registry.delete()

    def start_now(self) -> None:
        """(Re)start the app in the background the same way login would."""
        if self.plat == "linux":
            if not self.unit_path.exists():
                self._write(self.unit_path, self.unit_text())
                self._check(["systemctl", "--user", "daemon-reload"])
            self._check(["systemctl", "--user", "restart", SERVICE])
        elif self.plat == "macos" and self.plist_path.exists():
            domain = f"gui/{os.getuid()}"
            self.run(["launchctl", "bootout", f"{domain}/{LABEL}"])      # not loaded yet: harmless error
            self._check(["launchctl", "bootstrap", domain, str(self.plist_path)])
        else:
            env = {**self.env, **self._source_env()}
            flags = 0
            if self.plat == "windows":
                flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            self.popen(platforms.app_command(self.python, self.plat, self.frozen), env=env,
                       creationflags=flags, start_new_session=self.plat != "windows", close_fds=True)

    def ipc_target(self) -> str:
        return platforms.ipc_name(platforms.runtime_dir(self.plat, self.env, self.home), self.plat)

    def _ipc_send(self, data: bytes) -> bool:
        """Send to a running app's single-instance channel; False if none is listening."""
        if self.plat != platforms.current():
            return False  # simulated OS (tests): there is no such app to talk to
        target = self.ipc_target()
        try:
            if self.plat == "windows":
                # r+b = open existing only: never creates a file if no app is listening.
                with open(rf"\\.\pipe\{target}", "r+b", buffering=0) as pipe:
                    pipe.write(data)
            else:
                import socket
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(2)
                    s.connect(target)
                    s.sendall(data)
            return True
        except OSError:
            return False

    def quit_running(self, timeout: float = 15.0) -> str:
        """Ask a running app (started any way) to quit, and wait until it is gone."""
        import time
        if not self._ipc_send(b"quit"):
            return ""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            time.sleep(0.3)
            if not self._ipc_send(b""):
                return "已關閉執行中的 market-ticker"
        raise RuntimeError("執行中的 market-ticker 沒有在時限內結束，請從它的右鍵選單選「結束」後再試")

    def remove(self) -> str:
        """Uninstall: stop the background app and delete the login entry."""
        if self.plat == "linux":
            self.run(["systemctl", "--user", "disable", "--now", SERVICE])
            self.unit_path.unlink(missing_ok=True)
            self.run(["systemctl", "--user", "daemon-reload"])
        elif self.plat == "macos":
            self.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"])
            self.plist_path.unlink(missing_ok=True)
        else:
            self.registry.delete()
            self.launcher_path.unlink(missing_ok=True)
        # Covers Windows (no service manager) and an app started by hand on any OS.
        return self.quit_running()

    # ---- helpers -------------------------------------------------------------------------
    def _check(self, cmd: list[str]) -> None:
        r = self.run(cmd)
        if r.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd)} 失敗：{(r.stderr or r.stdout or '').strip()}")

    @staticmethod
    def _write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    @staticmethod
    def _write_bytes(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
