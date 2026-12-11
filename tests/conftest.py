import os
import sys
from pathlib import Path

import pytest


def pytest_configure(config):
    # macOS limits a Unix socket path to 104 bytes and pytest's default temp dir sits deep in
    # /var/folders/..., so tests that start the app (its IPC socket lives under tmp_path) would
    # fail to listen. Use a short, fresh base dir there unless one was given.
    if sys.platform == "darwin" and not config.option.basetemp:
        import tempfile
        config.option.basetemp = tempfile.mkdtemp(prefix="mt-", dir="/tmp")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


@pytest.fixture(scope="session")
def qapp():
    # A full QApplication (offscreen) so widget tests can share the session-wide instance.
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def no_official_throttle(monkeypatch):
    """Tests never wait out the shared TWSE/TPEx request gap (no real requests are made)."""
    from market_ticker import twstock
    monkeypatch.setattr(twstock.OFFICIAL_LIMITER, "gap", 0)
    monkeypatch.setattr(twstock.OFFICIAL_LIMITER, "_last", -1e18)
