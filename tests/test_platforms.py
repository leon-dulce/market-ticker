import plistlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from market_ticker import platforms
from market_ticker.autostart import LABEL, SERVICE, Autostart

HOME = Path("/home/u")
SRC = str(Path("/opt/mt/src"))   # OS-native spelling (backslashes on Windows)


@pytest.mark.parametrize("plat,cfg,state", [
    ("linux", "/home/u/.config/market-ticker", "/home/u/.local/state/market-ticker"),
    ("macos", "/home/u/Library/Application Support/market-ticker",
     "/home/u/Library/Application Support/market-ticker/state"),
    ("windows", "/AD/market-ticker", "/LAD/market-ticker/state"),
])
def test_native_dirs(plat, cfg, state):
    env = {"APPDATA": "/AD", "LOCALAPPDATA": "/LAD"}
    assert platforms.config_dir(plat, env, HOME) == Path(cfg)
    assert platforms.state_dir(plat, env, HOME) == Path(state)


def test_xdg_overrides_everywhere():
    env = {"XDG_CONFIG_HOME": "/x/c", "XDG_STATE_HOME": "/x/s", "XDG_RUNTIME_DIR": "/x/r"}
    for plat in ("linux", "macos", "windows"):
        assert platforms.config_dir(plat, env, HOME) == Path("/x/c/market-ticker")
        assert platforms.state_dir(plat, env, HOME) == Path("/x/s/market-ticker")
        assert platforms.runtime_dir(plat, env, HOME) == Path("/x/r/market-ticker")


def test_runtime_dir_without_xdg(monkeypatch):
    assert platforms.runtime_dir("windows", {"LOCALAPPDATA": "/LAD"}, HOME) == Path("/LAD/market-ticker/run")
    monkeypatch.setattr(platforms, "_user_tag", lambda: "501")
    assert platforms.runtime_dir("linux", {}, HOME) == Path("/tmp/market-ticker-501/market-ticker")
    assert platforms.runtime_dir("macos", {}, HOME).name == "market-ticker"


def test_user_tag_without_getuid(monkeypatch):
    monkeypatch.delattr(platforms.os, "getuid", raising=False)
    monkeypatch.setenv("USERNAME", "Leon Chen")
    assert platforms._user_tag() == "Leon_Chen"


def test_ipc_name_and_gui_python(tmp_path):
    assert platforms.ipc_name(Path("/r"), "linux") == str(Path("/r") / "ipc.sock")
    assert "/" not in platforms.ipc_name(Path("/r"), "windows") and "\\" not in platforms.ipc_name(Path("/r"), "windows")
    exe = tmp_path / "python.exe"
    exe.write_text("")
    assert platforms.gui_python(str(exe), "windows") == str(exe)          # no pythonw next to it
    (tmp_path / "pythonw.exe").write_text("")
    assert platforms.gui_python(str(exe), "windows") == str(tmp_path / "pythonw.exe")
    assert platforms.gui_python(str(exe), "linux") == str(exe)


# ---- autostart ----------------------------------------------------------------------
class Runner:
    def __init__(self, codes=None):
        self.calls, self.codes = [], codes or {}

    def __call__(self, cmd):
        self.calls.append(cmd)
        return SimpleNamespace(returncode=self.codes.get(" ".join(cmd), 0), stdout="", stderr="boom")


class Reg:
    def __init__(self):
        self.value = None

    def get(self):
        return self.value

    def set(self, v):
        self.value = v

    def delete(self):
        self.value = None


def make(plat, tmp_path, **kw):
    # XDG_RUNTIME_DIR keeps remove()'s "quit a running app" probe inside tmp_path.
    return Autostart(plat, tmp_path, {"APPDATA": str(tmp_path / "AD"), "LOCALAPPDATA": str(tmp_path / "LAD"),
                                      "XDG_RUNTIME_DIR": str(tmp_path / "run")},
                     kw.pop("run", Runner()), "/opt/mt/.venv/bin/python", Path("/opt/mt/src"), **kw)


def test_linux_autostart(tmp_path):
    run = Runner()
    a = make("linux", tmp_path, run=run)
    a.enable()
    unit = (tmp_path / ".config/systemd/user" / SERVICE).read_text()
    assert "ExecStart=/opt/mt/.venv/bin/python -m market_ticker" in unit
    assert f"Environment=PYTHONPATH={SRC}" in unit and "Restart=on-failure" in unit
    assert run.calls == [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", SERVICE]]
    assert a.is_enabled()
    run.calls.clear()
    a.disable()
    assert run.calls == [["systemctl", "--user", "disable", SERVICE]]     # no --now: keep running
    a.remove()
    assert ["systemctl", "--user", "disable", "--now", SERVICE] in run.calls
    assert not (tmp_path / ".config/systemd/user" / SERVICE).exists()


def test_linux_enable_failure_is_reported(tmp_path):
    a = make("linux", tmp_path, run=Runner({f"systemctl --user enable {SERVICE}": 1}))
    with pytest.raises(RuntimeError, match="enable"):
        a.enable()


def test_macos_autostart(tmp_path, monkeypatch):
    run = Runner()
    a = make("macos", tmp_path, run=run)
    assert not a.is_enabled()
    a.enable()
    data = plistlib.loads((tmp_path / "Library/LaunchAgents" / f"{LABEL}.plist").read_bytes())
    assert data["ProgramArguments"] == ["/opt/mt/.venv/bin/python", "-m", "market_ticker"]
    assert data["EnvironmentVariables"]["PYTHONPATH"] == SRC
    assert data["RunAtLoad"] is True and data["KeepAlive"] == {"SuccessfulExit": False}
    assert run.calls == []                                     # enable never starts or stops anything
    assert a.is_enabled()
    monkeypatch.setattr("os.getuid", lambda: 501, raising=False)
    a.start_now()
    assert run.calls[-1][:3] == ["launchctl", "bootstrap", "gui/501"]
    a.disable()
    assert not a.is_enabled()
    assert run.calls[-1][1] == "bootstrap"                     # disable did not boot out the running app


def test_windows_autostart(tmp_path):
    reg = Reg()
    started = []
    a = make("windows", tmp_path, registry=reg, popen=lambda *a, **k: started.append((a, k)))
    a.enable()
    launcher = tmp_path / "LAD" / "market-ticker" / "market-ticker.pyw"
    assert f"sys.path.insert(0, {SRC!r})" in launcher.read_text()
    assert reg.value == f'"{Path("/opt/mt/.venv/bin/python")}" "{launcher}"'   # native separators
    assert a.is_enabled()
    a.start_now()
    (cmd,), kw = started[0]
    assert cmd[1:] == ["-m", "market_ticker"] and kw["env"]["PYTHONPATH"] == SRC
    a.disable()
    assert reg.value is None and launcher.exists()
    a.remove()
    assert not launcher.exists()


def test_missing_systemctl_is_not_a_crash(tmp_path, monkeypatch):
    from market_ticker import autostart
    a = Autostart("linux", tmp_path, {}, None, "py", Path("/s"))
    (tmp_path / ".config/systemd/user").mkdir(parents=True)
    (tmp_path / ".config/systemd/user" / SERVICE).write_text("x")
    monkeypatch.setattr(autostart.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("systemctl")))
    assert a.is_enabled() is False


def test_windows_paths_never_need_getuid(monkeypatch):
    monkeypatch.delattr(platforms.os, "getuid", raising=False)
    monkeypatch.setenv("USERNAME", "u")
    env = {"APPDATA": "/AD", "LOCALAPPDATA": "/LAD", "USERNAME": "u"}
    assert platforms.runtime_dir("windows", env, HOME) == Path("/LAD/market-ticker/run")
    assert platforms.ipc_name(Path("/x"), "windows").startswith("market-ticker-u-")
    assert platforms.config_dir("windows", env, HOME) == Path("/AD/market-ticker")
    assert platforms.state_dir("windows", env, HOME) == Path("/LAD/market-ticker/state")


def test_windows_pipe_has_the_lock_scope():
    """Another runtime folder (another lock) must mean another pipe, or a test copy could
    talk to (and --quit) the user's real app."""
    a, b = Path("/LAD/market-ticker/run"), Path("/tmp/smoke/r/market-ticker")
    assert platforms.ipc_name(a, "windows") != platforms.ipc_name(b, "windows")
    assert platforms.ipc_name(a, "windows") == platforms.ipc_name(Path("/lad/MARKET-TICKER/run"), "windows")
    assert len(platforms.ipc_name(a, "windows")) < 100


@pytest.mark.skipif(not hasattr(__import__("socket"), "AF_UNIX"), reason="unix sockets")
def test_quit_running_asks_app_and_waits(tmp_path):
    import socket
    import threading
    a = make(platforms.current(), tmp_path)   # real IPC only happens for the OS we run on
    path = a.ipc_target()
    Path(path).parent.mkdir(parents=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(5)
    got = []

    def app():  # a fake app: quits (stops listening) when told to
        while True:
            conn, _ = srv.accept()
            data = conn.recv(16)
            conn.close()
            if data == b"quit":
                got.append(data)
                srv.close()
                Path(path).unlink()
                return

    threading.Thread(target=app, daemon=True).start()
    assert a.quit_running(timeout=5) == "已關閉執行中的 market-ticker"
    assert got == [b"quit"]
    assert a.quit_running(timeout=1) == ""            # nothing running: nothing to do


def test_simulated_os_never_touches_ipc(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    other = "windows" if platforms.current() != "windows" else "linux"
    a = make(other, tmp_path, registry=Reg())
    assert a._ipc_send(b"quit") is False and list(tmp_path.iterdir()) == []


def test_remove_reports_app_that_will_not_quit(tmp_path, monkeypatch):
    a = make("windows", tmp_path, registry=Reg())
    monkeypatch.setattr(a, "_ipc_send", lambda data: True)     # always answers, never exits
    with pytest.raises(RuntimeError, match="沒有在時限內結束"):
        a.quit_running(timeout=0.5)
