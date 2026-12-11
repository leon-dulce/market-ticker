"""The packaged app (PyInstaller, B stage): sys.frozen, sys.executable is the app itself."""
import plistlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from market_ticker import platforms
from market_ticker.autostart import Autostart

EXE_WIN = r"C:\Users\u\AppData\Local\Programs\Market Ticker\Market Ticker.exe"
EXE_MAC = "/Applications/Market Ticker.app/Contents/MacOS/Market Ticker"


class Reg:
    value = None

    def get(self):
        return self.value

    def set(self, v):
        self.value = v

    def delete(self):
        self.value = None


def packaged(plat, tmp_path, exe, **kw):
    env = {"APPDATA": str(tmp_path / "AD"), "LOCALAPPDATA": str(tmp_path / "LAD"),
           "XDG_RUNTIME_DIR": str(tmp_path / "run")}
    return Autostart(plat, tmp_path, env, kw.pop("run", lambda cmd: SimpleNamespace(returncode=0)),
                     exe, Path("/nonexistent/src"), frozen=True, **kw)


# ---- platforms -----------------------------------------------------------------------
def test_app_command(tmp_path, monkeypatch):
    assert platforms.app_command(EXE_WIN, "windows", frozen=True) == [EXE_WIN]
    assert platforms.app_command("/v/bin/python", "linux", frozen=False) == [
        str(Path("/v/bin/python")), "-m", "market_ticker"]
    py = tmp_path / "python.exe"
    py.write_text("")
    (tmp_path / "pythonw.exe").write_text("")
    assert platforms.app_command(str(py), "windows", frozen=False)[0] == str(tmp_path / "pythonw.exe")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert platforms.is_frozen() and platforms.app_command("/x/app") == ["/x/app"]


@pytest.mark.parametrize("exe,blocked", [
    (EXE_MAC, False),
    ("/Users/u/Applications/Market Ticker.app/Contents/MacOS/Market Ticker", False),
    ("/Volumes/Market Ticker/Market Ticker.app/Contents/MacOS/Market Ticker", True),          # in the dmg
    ("/private/var/folders/x/AppTranslocation/ABC/d/Market Ticker.app/Contents/MacOS/Market Ticker", True),
])
def test_macos_unmovable_reason(exe, blocked):
    assert bool(platforms.macos_unmovable_reason(exe)) is blocked


# ---- autostart -----------------------------------------------------------------------
def test_windows_packaged_autostart(tmp_path):
    reg, started = Reg(), []
    a = packaged("windows", tmp_path, EXE_WIN, registry=reg, popen=lambda cmd, **kw: started.append((cmd, kw)))
    a.enable()
    assert reg.value == f'"{EXE_WIN}"'                 # the value the Inno Setup installer writes
    assert not a.launcher_path.exists()                # no .pyw launcher for a packaged app
    a.start_now()
    cmd, kw = started[0]
    assert cmd == [EXE_WIN] and "PYTHONPATH" not in kw["env"]
    assert a.unavailable_reason() is None


def test_macos_packaged_autostart(tmp_path):
    a = packaged("macos", tmp_path, EXE_MAC)
    a.enable()
    plist = plistlib.loads(a.plist_path.read_bytes())
    assert plist["ProgramArguments"] == [EXE_MAC]
    assert "PYTHONPATH" not in plist["EnvironmentVariables"]


def test_macos_from_disk_image_cannot_enable(tmp_path):
    a = packaged("macos", tmp_path, "/Volumes/Market Ticker/Market Ticker.app/Contents/MacOS/Market Ticker")
    assert a.unavailable_reason()
    with pytest.raises(RuntimeError, match="應用程式"):
        a.enable()
    assert not a.plist_path.exists()


def test_source_install_is_unchanged(tmp_path):
    a = Autostart("macos", tmp_path, {}, None, "/Volumes/x/python", Path("/src"), frozen=False)
    assert a.unavailable_reason() is None              # only the packaged app is location-bound
    assert a.command() == ["/Volumes/x/python", "-m", "market_ticker"]


def test_admin_shows_why_autostart_is_unavailable(qapp, tmp_path):
    from market_ticker.web import WebBridge
    a = packaged("macos", tmp_path, "/Volumes/M/Market Ticker.app/Contents/MacOS/Market Ticker")
    state = WebBridge(SimpleNamespace(), "t" * 24, autostart=a).autostart_state()
    assert state["available"] and not state["enabled"] and "應用程式" in state["reason"]


# ---- main: restart, command line, log file, first-run question ------------------------
def test_restart_windows_packaged(monkeypatch):
    from market_ticker import main as m
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", EXE_WIN)
    monkeypatch.setattr(sys, "argv", [EXE_WIN])
    monkeypatch.delenv("PYTHONPATH", raising=False)
    seen = {}
    m.restart_windows(popen=lambda cmd, **kw: seen.update(cmd=cmd, **kw))
    assert seen["cmd"] == [EXE_WIN] and "PYTHONPATH" not in seen["env"]


@pytest.mark.parametrize("frozen", [True, False])
def test_restart_in_place(monkeypatch, frozen):
    from market_ticker import main as m
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(sys, "executable", "/x/exe")
    monkeypatch.setattr(sys, "argv", ["whatever", "--flag"])
    calls = []
    monkeypatch.setattr(m.os, "execv", lambda path, argv: calls.append((path, argv)))
    m.restart_in_place()
    want = ["/x/exe", "--flag"] if frozen else ["/x/exe", "-m", "market_ticker", "--flag"]
    assert calls == [("/x/exe", want)]


def test_command_line_version_and_quit(monkeypatch, capsys):
    from market_ticker import __version__, autostart, main as m
    monkeypatch.setattr(sys, "argv", ["app", "--version"])
    assert m.main() == 0 and __version__ in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["app", "--quit"])
    monkeypatch.setattr(autostart.Autostart, "quit_running", lambda self: "已關閉執行中的 market-ticker")
    assert m.main() == 0 and "已關閉" in capsys.readouterr().out

    def stuck(self):
        raise RuntimeError("沒有在時限內結束")
    monkeypatch.setattr(autostart.Autostart, "quit_running", stuck)
    assert m.main() == 1


def test_packaged_app_logs_to_file(monkeypatch, tmp_path):
    from market_ticker import main as m
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.delenv("MARKET_TICKER_CONSOLE", raising=False)
    monkeypatch.setattr(sys, "stdout", None)           # Windows windowed app: no console
    monkeypatch.setattr(sys, "stderr", None)
    m._log_to_file_when_packaged()
    assert sys.stdout is None                          # from source: untouched
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    m._log_to_file_when_packaged()
    try:
        print("hello from the app")
    finally:
        f = sys.stdout
        sys.stdout = sys.stderr = None
        f.close()
    assert "hello from the app" in (tmp_path / "market-ticker" / "market-ticker.log").read_text(encoding="utf-8")


class FakeBox:
    """Stands in for QMessageBox: records what was asked, answers when told to."""
    instances = []

    def __init__(self, parent):
        self.text, self.buttons, self.opened, self._cb = "", None, False, None
        FakeBox.instances.append(self)
        self.finished = SimpleNamespace(connect=lambda cb: setattr(self, "_cb", cb))

    def setWindowTitle(self, t):
        pass

    def setText(self, t):
        self.text = t

    def setStandardButtons(self, b):
        self.buttons = b

    def open(self):
        self.opened = True

    def answer(self, button):
        self._clicked = button
        self._cb(0)

    def clickedButton(self):
        return self._clicked

    def standardButton(self, b):
        return b


class FakeAuto:
    def __init__(self, reason=None, enabled=False):
        self.reason, self.enabled, self.enable_calls = reason, enabled, 0

    def is_enabled(self):
        return self.enabled

    def unavailable_reason(self):
        return self.reason

    def enable(self):
        self.enable_calls += 1
        self.enabled = True


def test_login_item_question_is_asked_once(qapp, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QMessageBox

    from market_ticker import main as m
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    FakeBox.instances.clear()
    a = FakeAuto()
    m.ask_login_item_once(None, a, FakeBox)
    box = FakeBox.instances[-1]
    assert box.opened and "自動啟動" in box.text
    box.answer(QMessageBox.StandardButton.Yes)
    assert a.enable_calls == 1
    a.enabled = False                                  # even if later turned off in the admin page...
    m.ask_login_item_once(None, a, FakeBox)
    assert len(FakeBox.instances) == 1                 # ...it is not asked again


def test_login_item_question_no_and_disk_image(qapp, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QMessageBox

    from market_ticker import main as m
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    FakeBox.instances.clear()
    blocked = FakeAuto(reason="請先把 Market Ticker 拖到「應用程式」資料夾")
    m.ask_login_item_once(None, blocked, FakeBox)
    assert "應用程式" in FakeBox.instances[-1].text and blocked.enable_calls == 0
    m.ask_login_item_once(None, blocked, FakeBox)
    assert len(FakeBox.instances) == 2                 # not remembered: ask again once moved
    a = FakeAuto()
    m.ask_login_item_once(None, a, FakeBox)
    FakeBox.instances[-1].answer(QMessageBox.StandardButton.No)
    assert a.enable_calls == 0
    m.ask_login_item_once(None, a, FakeBox)
    assert len(FakeBox.instances) == 3                 # "No" is remembered too
