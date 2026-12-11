"""Startup with old crypto-ticker data: run the real main() in a subprocess (it owns a QApplication)."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"


# Generous: a cold Qt start on a CI runner (macOS font scan) can take well over 20 s.
START_LIMIT = 60


def _dump_stacks(p):
    """App did not come up: make faulthandler print every thread's stack into its output."""
    import signal
    if hasattr(signal, "SIGABRT") and p.poll() is None and not sys.platform.startswith("win"):
        p.send_signal(signal.SIGABRT)
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            pass


def run_main(tmp_path, timeout=20):
    env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1", "QT_QPA_PLATFORM": "offscreen",
           "XDG_CONFIG_HOME": str(tmp_path / "cfg"), "XDG_STATE_HOME": str(tmp_path / "state"),
           "XDG_RUNTIME_DIR": str(tmp_path / "run"), "TMPDIR": str(tmp_path / "tmp")}
    (tmp_path / "run").mkdir(mode=0o700, exist_ok=True)
    (tmp_path / "tmp").mkdir(exist_ok=True)
    return subprocess.run([sys.executable, "-m", "market_ticker"], env=env, capture_output=True, text=True,
                          timeout=timeout)


def legacy(tmp_path):
    old_cfg = tmp_path / "cfg" / "crypto-ticker"
    old_cfg.mkdir(parents=True)
    (old_cfg / "settings.json").write_text('{"positions": []}')
    return old_cfg


@pytest.mark.skipif(sys.platform.startswith("win") or os.geteuid() == 0,
                    reason="chmod 000 does not block reads on Windows or for root")
def test_failed_migration_does_not_start_or_create_new_dirs(tmp_path):
    old_cfg = legacy(tmp_path)
    secret = old_cfg / "unreadable"
    secret.write_text("x")
    secret.chmod(0)
    try:
        r = run_main(tmp_path)
    finally:
        secret.chmod(0o600)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "cannot copy the old crypto-ticker settings" in r.stdout
    assert not (tmp_path / "cfg" / "market-ticker").exists()
    assert not (tmp_path / "state" / "market-ticker").exists()   # no fresh token that would block a retry


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the old app only ever ran on Linux")
def test_running_old_app_blocks_new_one(tmp_path):
    from PySide6.QtCore import QLockFile
    legacy(tmp_path)
    lock_dir = tmp_path / "run" / "crypto-ticker"
    lock_dir.mkdir(parents=True)
    (tmp_path / "run").chmod(0o700)
    old = QLockFile(str(lock_dir / "instance.lock"))
    assert old.tryLock(0)
    try:
        r = run_main(tmp_path)
    finally:
        old.unlock()
    assert r.returncode == 1, r.stdout + r.stderr
    assert "old crypto-ticker is still running" in r.stdout
    assert not (tmp_path / "cfg" / "market-ticker").exists()


def test_successful_migration_runs_before_settings_are_read(tmp_path):
    import json
    import signal
    old_cfg = tmp_path / "cfg" / "crypto-ticker"
    old_cfg.mkdir(parents=True)
    (old_cfg / "config.toml").write_text("web_port = 28931\n")
    (old_cfg / "settings.json").write_text(json.dumps({"positions": [
        {"id": "p1", "symbol": "BTC", "side": "long", "entry": 1.0, "qty": 1.0, "leverage": 1}]}))
    old_state = tmp_path / "state" / "crypto-ticker"
    old_state.mkdir(parents=True)
    (old_state / "web_token").write_text("legacy-token-0123456789abcdef")
    (tmp_path / "run").mkdir(mode=0o700)
    (tmp_path / "tmp").mkdir()
    env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1", "QT_QPA_PLATFORM": "offscreen",
           "XDG_CONFIG_HOME": str(tmp_path / "cfg"), "XDG_STATE_HOME": str(tmp_path / "state"),
           "XDG_RUNTIME_DIR": str(tmp_path / "run"), "TMPDIR": str(tmp_path / "tmp"), "PATH": "/usr/bin:/bin"}
    p = subprocess.Popen([sys.executable, "-u", "-X", "faulthandler", "-m", "market_ticker"], env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True)
    import threading
    out: list[str] = []
    ready = threading.Event()

    def reader():  # readline blocks; keep it off the test thread so the deadline holds
        for line in p.stdout:
            out.append(line)
            if "control panel" in line or "unavailable" in line:
                ready.set()

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        started = ready.wait(START_LIMIT)
        if not started:
            _dump_stacks(p)
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=20)
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(5)
    t.join(5)
    log = "".join(out)
    assert started, "app never reported its control panel:\n" + log
    assert "migrated" in log, log
    new_settings = json.loads((tmp_path / "cfg" / "market-ticker" / "settings.json").read_text())
    assert [x["id"] for x in new_settings["positions"]] == ["p1"]       # not replaced by defaults
    assert (tmp_path / "state" / "market-ticker" / "web_token").read_text() == "legacy-token-0123456789abcdef"
    assert (tmp_path / "run" / "market-ticker" / "instance.lock").exists() or p.returncode == 0


@pytest.mark.skipif(sys.platform.startswith("win"), reason="uses a unix socket path; Windows pipe is covered in CI")
def test_uninstall_quit_stops_a_running_app(tmp_path):
    import threading
    from market_ticker.autostart import Autostart
    cfg = tmp_path / "cfg" / "market-ticker"
    cfg.mkdir(parents=True)
    (cfg / "config.toml").write_text("web_port = 28961\n")
    (tmp_path / "run").mkdir(mode=0o700)
    (tmp_path / "tmp").mkdir()
    env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1", "QT_QPA_PLATFORM": "offscreen",
           "XDG_CONFIG_HOME": str(tmp_path / "cfg"), "XDG_STATE_HOME": str(tmp_path / "state"),
           "XDG_RUNTIME_DIR": str(tmp_path / "run"), "TMPDIR": str(tmp_path / "tmp"), "PATH": "/usr/bin:/bin"}
    p = subprocess.Popen([sys.executable, "-u", "-X", "faulthandler", "-m", "market_ticker"], env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True)
    up = threading.Event()
    out = []

    def reader():
        for line in p.stdout:
            out.append(line)
            if "control panel" in line:
                up.set()

    threading.Thread(target=reader, daemon=True).start()
    try:
        if not up.wait(START_LIMIT):
            _dump_stacks(p)
            time.sleep(1)
            raise AssertionError("app never reported its control panel:\n" + "".join(out))
        a = Autostart(home=tmp_path / "home", env={"XDG_RUNTIME_DIR": str(tmp_path / "run")})
        assert a.quit_running(timeout=15) == "已關閉執行中的 market-ticker"
        assert p.wait(10) == 0
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(5)
