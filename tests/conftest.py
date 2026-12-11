import os
import sys
from pathlib import Path

import pytest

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
