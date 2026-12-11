import json

import pytest

from crypto_ticker.settings import DEFAULTS, SettingsStore, ValidationError, validate_position


def test_defaults_when_missing(tmp_path):
    s = SettingsStore(tmp_path / "settings.json")
    assert s.get() == DEFAULTS
    assert not (tmp_path / "settings.json").exists()


def test_position_validation():
    p = validate_position({"symbol": "btcusdt", "side": "long", "entry": "95,000", "qty": 0.5, "leverage": 10})
    assert p["symbol"] == "BTC" and p["entry"] == 95000 and p["tp_pct"] is None and p["id"]
    for bad in (
        {"symbol": "BTC", "side": "up", "entry": 1, "qty": 1},
        {"symbol": "BTC", "side": "long", "entry": 0, "qty": 1},
        {"symbol": "BTC", "side": "long", "entry": 1, "qty": -1},
        {"symbol": "BTC", "side": "long", "entry": 1, "qty": 1, "leverage": 500},
        {"symbol": "B/TC", "side": "long", "entry": 1, "qty": 1},
        {"symbol": "BTC", "side": "long", "entry": "abc", "qty": 1},
        {"symbol": "BTC", "side": "long", "entry": True, "qty": 1},
        {"symbol": "BTC", "side": "long", "entry": float("nan"), "qty": 1},
    ):
        with pytest.raises(ValidationError):
            validate_position(bad)


def test_upsert_delete_and_persist(tmp_path):
    path = tmp_path / "settings.json"
    s = SettingsStore(path)
    a = s.upsert("positions", {"symbol": "ETH", "side": "short", "entry": 3000, "qty": 2})
    s.upsert("positions", {**a, "qty": 3})
    assert [p["qty"] for p in s.get()["positions"]] == [3]
    assert SettingsStore(path).get()["positions"][0]["qty"] == 3
    assert s.delete("positions", a["id"]) is True
    assert s.delete("positions", a["id"]) is False
    assert SettingsStore(path).get()["positions"] == []


def test_sections_validate(tmp_path):
    s = SettingsStore(tmp_path / "settings.json")
    with pytest.raises(ValidationError):
        s.set_section("volume", {"interval": "2m"})
    with pytest.raises(ValidationError):
        s.set_section("volume", {"lookback": 1})
    with pytest.raises(ValidationError):
        s.set_section("nope", {})
    g = s.set_section("general", {"symbols": "sol, btc  ETH,btc", "opacity": None, "font_size": 12})
    assert g == {"symbols": ["SOL", "BTC", "ETH"], "opacity": None, "font_size": 12}
    with pytest.raises(ValidationError):
        s.set_section("general", {"symbols": []})


def test_corrupt_file_and_bad_entries(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{not json", encoding="utf-8")
    assert SettingsStore(path).get() == DEFAULTS
    path.write_text(json.dumps({
        "positions": [{"symbol": "BTC", "side": "long", "entry": 1, "qty": 1, "id": "x"},
                      {"symbol": "BTC", "side": "bad"},
                      {"symbol": "ETH", "side": "long", "entry": 1, "qty": 1, "id": "x"}],
        "volume": {"interval": "7m"},
        "fast_move": {"pct": 5},
    }), encoding="utf-8")
    d = SettingsStore(path).get()
    assert len(d["positions"]) == 2
    assert d["positions"][0]["id"] != d["positions"][1]["id"]  # duplicate id replaced
    assert d["volume"] == DEFAULTS["volume"]
    assert d["fast_move"]["pct"] == 5 and d["fast_move"]["window_min"] == DEFAULTS["fast_move"]["window_min"]


def test_failed_save_keeps_previous_state(tmp_path, monkeypatch):
    import crypto_ticker.settings as mod
    s = SettingsStore(tmp_path / "settings.json")
    p = s.upsert("positions", {"symbol": "BTC", "side": "long", "entry": 1, "qty": 1})
    before = s.get()

    def boom(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(mod, "atomic_write", boom)
    with pytest.raises(OSError):
        s.set_section("volume", {**before["volume"], "interval": "15m"})
    with pytest.raises(OSError):
        s.upsert("positions", {**p, "qty": 5})
    with pytest.raises(OSError):
        s.upsert("positions", {"symbol": "ETH", "side": "long", "entry": 1, "qty": 1})
    with pytest.raises(OSError):
        s.delete("positions", p["id"])
    assert s.get() == before
