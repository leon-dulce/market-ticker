import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from market_ticker import installer as ins


class FakeGnome:
    """Records commands; keeps gsettings lists like the real tool."""

    def __init__(self, enabled=None, disabled=None, codes=None):
        self.calls = []
        self.lists = {"enabled-extensions": list(enabled or []), "disabled-extensions": list(disabled or [])}
        self.codes = codes or {}

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        key = " ".join(cmd)
        out = ""
        if cmd[:2] == ["gsettings", "get"]:
            v = self.lists[cmd[3]]
            out = repr(v) if v else "@as []"
        elif cmd[:2] == ["gsettings", "set"]:
            import ast
            self.lists[cmd[3]] = ast.literal_eval(cmd[4])
        code = next((c for k, c in self.codes.items() if key.startswith(k)), 0)
        return SimpleNamespace(returncode=code, stdout=out, stderr="err")


def env(tmp_path, plat="linux", run=None, desktop="ubuntu:GNOME", tools=("gsettings", "systemctl")):
    prefix = tmp_path / "proj"
    ext = prefix / "gnome-extension" / ins.EXT_UUID
    ext.mkdir(parents=True)
    for n in ("metadata.json", "extension.js", "stylesheet.css"):
        (ext / n).write_text(n)
    return ins.Env(plat=plat, home=tmp_path / "home",
                   env={"XDG_CURRENT_DESKTOP": desktop, "XDG_RUNTIME_DIR": str(tmp_path / "run")},
                   prefix=prefix, python="/v/python", run=run or FakeGnome(),
                   which=lambda name: f"/usr/bin/{name}" if name in tools else None)


def titles(steps):
    return [t for t, _ in steps]


def test_linux_full_install_steps(tmp_path):
    run = FakeGnome(enabled=["other@x", ins.LEGACY_UUID], disabled=[ins.EXT_UUID],
                    codes={"systemctl --user is-active": 3, "pgrep": 1})
    e = env(tmp_path, run=run)
    (e.home / ".local/bin").mkdir(parents=True)
    (e.home / ".local/bin/crypto-ticker").write_text("old")
    assert ins.run_steps(ins.install_steps(e, ins.Options()), log=lambda m: None)
    launcher = (e.home / ".local/bin/market-ticker").read_text()
    assert f'PYTHONPATH="{e.src}"' in launcher and 'exec "/v/python" -m market_ticker' in launcher
    assert not (e.home / ".local/bin/crypto-ticker").exists()
    assert (e.home / ".local/share/gnome-shell/extensions" / ins.EXT_UUID / "extension.js").exists()
    assert run.lists["enabled-extensions"] == ["other@x", ins.EXT_UUID]        # old one gone, new one in
    assert run.lists["disabled-extensions"] == []
    cmds = [" ".join(c) for c in run.calls]
    stop_old = cmds.index("systemctl --user disable --now crypto-ticker.service")
    assert stop_old < cmds.index("systemctl --user enable market-ticker.service") < cmds.index(
        "systemctl --user restart market-ticker.service")


def test_linux_install_stops_if_old_app_still_runs(tmp_path):
    for codes, msg in (({"systemctl --user is-active": 0}, "停不下來"),
                       ({"systemctl --user is-active": 3, "pgrep": 0}, "手動啟動")):
        run = FakeGnome(codes=codes)
        e = env(tmp_path / msg, run=run)
        logs = []
        assert not ins.run_steps(ins.install_steps(e, ins.Options()), log=logs.append)
        assert any(msg in l for l in logs)
        assert not any(c[:3] == ["systemctl", "--user", "enable"] for c in run.calls)   # nothing switched


def test_options_and_non_gnome(tmp_path):
    e = env(tmp_path, desktop="KDE", tools=("systemctl",))
    t = titles(ins.install_steps(e, ins.Options(autostart=False, launcher=False, start_now=False)))
    assert t == ["移除舊版 crypto-ticker", "取消開機自動啟動"]
    assert "沒有偵測到 GNOME" in "\n".join(ins.describe(e))


@pytest.mark.parametrize("plat", ["macos", "windows"])
def test_other_platforms_skip_linux_steps(tmp_path, plat):
    e = env(tmp_path, plat=plat)
    t = titles(ins.install_steps(e, ins.Options()))
    assert t == ["設定開機自動啟動", "啟動 market-ticker"]
    assert titles(ins.uninstall_steps(e)) == ["停止並移除開機自動啟動"]
    assert ("選單列" if plat == "macos" else "工作列") in "\n".join(ins.describe(e))


def test_uninstall_linux(tmp_path):
    run = FakeGnome(enabled=[ins.EXT_UUID])
    e = env(tmp_path, run=run)
    ins.write_launcher(e)
    ins.install_extension(e)
    assert ins.run_steps(ins.uninstall_steps(e), log=lambda m: None)
    assert not e.launcher_path().exists() and not e.ext_dir().exists()
    assert run.lists["enabled-extensions"] == []
    assert ["systemctl", "--user", "disable", "--now", "market-ticker.service"] in run.calls


def test_text_mode_runs_without_prompt(tmp_path, monkeypatch, capsys):
    e = env(tmp_path, run=FakeGnome(codes={"systemctl --user is-active": 3, "pgrep": 1}))
    monkeypatch.setattr(ins, "admin_url", lambda: "http://127.0.0.1:8765/?k=t")
    args = ins.parse_args(["--no-gui", "--yes", "--no-start"])
    assert ins.text_main(args, e) == 0
    out = capsys.readouterr().out
    assert "完成。控制後台：http://127.0.0.1:8765/?k=t" in out and "啟動 market-ticker" not in out


def test_wizard_runs_steps_and_shows_admin_url(qapp, tmp_path, monkeypatch):
    import time
    run = FakeGnome(codes={"systemctl --user is-active": 3, "pgrep": 1})
    e = env(tmp_path, run=run)
    monkeypatch.setattr(ins, "admin_url", lambda: "http://127.0.0.1:8765/?k=t")
    seen = {}

    def drive(wiz, progress):
        wiz.next()                                     # intro -> options
        from PySide6.QtWidgets import QCheckBox
        boxes = {cb.text(): cb for cb in wiz.currentPage().findChildren(QCheckBox)}
        boxes["安裝完成後立刻啟動"].setChecked(False)
        wiz.next()                                     # -> progress: runs the steps in a thread
        end = time.monotonic() + 10
        while progress.ok is None and time.monotonic() < end:
            qapp.processEvents()
            time.sleep(0.01)
        progress.worker.wait(5000)
        qapp.processEvents()
        seen["ok"] = progress.ok
        seen["log"] = progress.log.toPlainText()
        wiz.next()                                     # -> final page
        seen["url"] = wiz.currentPage().property("url")
        wiz.close()

    assert ins.gui_main(ins.parse_args([]), e, drive=drive) == 0
    assert seen["ok"] is True and seen["url"] == "http://127.0.0.1:8765/?k=t"
    assert "設定開機自動啟動" in seen["log"] and "啟動 market-ticker" not in seen["log"]
    assert ["systemctl", "--user", "restart", "market-ticker.service"] not in run.calls


def test_wizard_failure_blocks_finish(qapp, tmp_path, monkeypatch):
    import time
    e = env(tmp_path, run=FakeGnome(codes={"systemctl --user is-active": 0}))   # old app won't stop

    def drive(wiz, progress):
        wiz.next()
        wiz.next()
        end = time.monotonic() + 10
        while progress.ok is None and time.monotonic() < end:
            qapp.processEvents()
            time.sleep(0.01)
        progress.worker.wait(5000)
        qapp.processEvents()
        assert progress.ok is False and not progress.isComplete()
        assert "停不下來" in progress.log.toPlainText()
        wiz.close()

    assert ins.gui_main(ins.parse_args([]), e, drive=drive) == 1


def test_admin_url_is_read_only(tmp_path, monkeypatch):
    from market_ticker import config
    new_cfg, new_state = tmp_path / "cfg" / "market-ticker", tmp_path / "state" / "market-ticker"
    monkeypatch.setattr(config, "CONFIG_DIR", new_cfg)
    monkeypatch.setattr(config, "STATE_DIR", new_state)
    assert ins.admin_url() is None                                       # app never ran
    assert not new_cfg.exists() and not new_state.exists()               # nothing created
    old_cfg, old_state = new_cfg.with_name("crypto-ticker"), new_state.with_name("crypto-ticker")
    old_cfg.mkdir(parents=True)
    old_state.mkdir(parents=True)
    (old_cfg / "config.toml").write_text("web_port = 28841\n")
    (old_state / "web_token").write_text("legacy-token-0123456789abcdef")
    # Before the first start the URL is the one the migrated app will use.
    assert ins.admin_url() == "http://127.0.0.1:28841/?k=legacy-token-0123456789abcdef"
    assert not new_cfg.exists() and not new_state.exists()
    # ...so the app's first start still migrates.
    assert len(config.migrate_legacy_dirs((new_cfg, new_state))) == 2


def test_admin_url_follows_the_folders_the_app_will_read(tmp_path, monkeypatch):
    """Once the new folders exist the app ignores the old ones, so the URL must too."""
    from market_ticker import config
    new_cfg, new_state = tmp_path / "cfg" / "market-ticker", tmp_path / "state" / "market-ticker"
    monkeypatch.setattr(config, "CONFIG_DIR", new_cfg)
    monkeypatch.setattr(config, "STATE_DIR", new_state)
    old_cfg, old_state = new_cfg.with_name("crypto-ticker"), new_state.with_name("crypto-ticker")
    old_cfg.mkdir(parents=True)
    old_state.mkdir(parents=True)
    (old_cfg / "config.toml").write_text("web_port = 28841\n")
    (old_state / "web_token").write_text("legacy-token-0123456789abcdef")
    new_cfg.mkdir(parents=True)
    new_state.mkdir(parents=True)
    # New folders exist but are empty: the app makes a new token and uses the default port.
    assert ins.admin_url() is None
    assert config.peek_web_port() == config.Config().web_port
    # Broken new config.toml: load_config falls back to the default, not to the old file.
    (new_cfg / "config.toml").write_text("web_port = = 1\n")
    (new_state / "web_token").write_text("new-token-0123456789abcdefgh")
    assert ins.admin_url() == f"http://127.0.0.1:{config.Config().web_port}/?k=new-token-0123456789abcdefgh"
    (new_cfg / "config.toml").write_text("web_port = 29001\n")
    assert ins.admin_url() == "http://127.0.0.1:29001/?k=new-token-0123456789abcdefgh"


def _drive_to_progress(qapp, wiz, progress):
    import time
    wiz.next()
    wiz.next()
    end = time.monotonic() + 10
    while progress.ok is None and time.monotonic() < end:
        qapp.processEvents()
        time.sleep(0.01)
    progress.worker.wait(5000)
    qapp.processEvents()


def test_wizard_honours_command_line_flags(qapp, tmp_path, monkeypatch):
    run = FakeGnome(codes={"systemctl --user is-active": 3, "pgrep": 1})
    e = env(tmp_path, run=run)
    monkeypatch.setattr(ins, "admin_url", lambda: None)

    def drive(wiz, progress):
        _drive_to_progress(qapp, wiz, progress)
        wiz.close()

    assert ins.gui_main(ins.parse_args(["--no-autostart", "--no-extension", "--no-start"]), e, drive=drive) == 0
    cmds = [" ".join(c) for c in run.calls]
    assert not any(c.startswith("systemctl --user enable") or "restart" in c for c in cmds)
    assert not e.ext_dir().exists()


def test_wizard_cannot_go_back_into_a_running_install(qapp, tmp_path, monkeypatch):
    import threading
    gate = threading.Event()
    e = env(tmp_path, run=FakeGnome(codes={"systemctl --user is-active": 3, "pgrep": 1}))
    calls = []
    monkeypatch.setattr(ins, "install_steps", lambda e, o: [("slow", lambda: (calls.append(1), gate.wait(5)))])
    monkeypatch.setattr(ins, "admin_url", lambda: None)

    def drive(wiz, progress):
        wiz.next()
        wiz.next()                                   # "安裝": commit page
        qapp.processEvents()
        from PySide6.QtWidgets import QWizard
        back = wiz.button(QWizard.WizardButton.BackButton)
        assert not (back.isVisible() and back.isEnabled())    # no "上一步" once installing
        progress.initializePage()                    # a re-entry never starts a second worker
        gate.set()
        progress.worker.wait(5000)
        qapp.processEvents()
        assert calls == [1]
        wiz.close()

    ins.gui_main(ins.parse_args([]), e, drive=drive)


def test_restart_windows_passes_src(monkeypatch):
    import sys as _sys
    from market_ticker import main as m
    from market_ticker.autostart import default_src
    seen = {}
    monkeypatch.setattr(_sys, "stdout", None)
    m.restart_windows(popen=lambda cmd, **kw: seen.update(cmd=cmd, **kw))
    assert seen["cmd"][1:3] == ["-m", "market_ticker"]
    assert seen["env"]["PYTHONPATH"] == str(default_src())
