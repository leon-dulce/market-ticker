import pytest
import json
import time

from market_ticker.store import PriceStore, format_change, format_price


def test_format_price():
    assert format_price(98234.56, "USDT") == "98,234.6"
    assert format_price(214.7, "USDT") == "214.70"
    assert format_price(0.000123456, "USDT") == "0.0001235"
    assert format_price(3248000.4, "TWD") == "3,248,000"
    assert format_price(33.07, "TWD") == "33.07"


def test_format_change():
    assert format_change(2.314) == "▲ 2.31%"
    assert format_change(-0.851) == "▼ 0.85%"
    assert format_change(0) == "• 0.00%"


def test_twd_waits_for_rate(qapp, tmp_path):
    s = PriceStore(["BTC"], snapshot_path=tmp_path / "p.json")
    s.on_quote("BTC", 100.0, 1.0, "binance")
    s.set_currency("TWD")
    assert s.effective_currency() == "USDT"
    assert s.display("BTC")[0] == "100.00"
    s.on_fx(33.0, "max")
    assert s.effective_currency() == "TWD"
    assert s.display("BTC")[0] == "3,300"


def test_fallback_does_not_override_fresh_live(qapp, tmp_path):
    s = PriceStore(["BTC"], snapshot_path=tmp_path / "p.json")
    s.on_quote("BTC", 100.0, 1.0, "binance")
    s.on_quote("BTC", 90.0, -1.0, "coingecko")
    assert s.quotes["BTC"].price == 100.0
    s.quotes["BTC"].ts = time.time() - 60
    s.on_quote("BTC", 90.0, -1.0, "coingecko")
    assert s.quotes["BTC"].source == "coingecko"


def test_ignores_untracked_symbol_and_writes_snapshot(qapp, tmp_path):
    path = tmp_path / "p.json"
    s = PriceStore(["BTC"], snapshot_path=path)
    s.on_quote("DOGE", 1.0, 0.0, "binance")
    s.on_quote("BTC", 100.0, 2.0, "binance")
    s._flush()
    data = json.loads(path.read_text())
    assert [c["symbol"] for c in data["coins"]] == ["BTC"]
    assert data["coins"][0]["twd"] is None


def test_stale_quote_flagged(qapp, tmp_path):
    path = tmp_path / "p.json"
    s = PriceStore(["BTC", "ETH"], snapshot_path=path)
    s.on_quote("BTC", 100.0, 1.0, "binance")
    s.on_quote("ETH", 10.0, 1.0, "binance")
    s.quotes["ETH"].ts = time.time() - 3600
    assert s.display("BTC")[3] is False
    assert s.display("ETH")[3] is True
    s._flush()
    coins = {c["symbol"]: c for c in json.loads(path.read_text())["coins"]}
    assert coins["ETH"]["stale"] is True and coins["BTC"]["stale"] is False


def test_position_rows_and_snapshot(qapp, tmp_path):
    from market_ticker.store import PriceStore
    store = PriceStore(["BTC"], snapshot_path=tmp_path / "p.json")
    store.set_positions([
        {"id": "a", "symbol": "BTC", "side": "long", "entry": 100.0, "qty": 2.0, "leverage": 10.0,
         "tp_pct": None, "sl_pct": None, "note": ""},
        {"id": "b", "symbol": "BTC", "side": "short", "entry": 100.0, "qty": 1.0, "leverage": 1.0,
         "tp_pct": None, "sl_pct": None, "note": ""},
    ])
    assert store.position_rows("BTC")[0][1] == "—"
    store.on_quote("BTC", 110.0, 0.0, "binance")
    rows = store.position_rows("BTC")
    assert rows[0][0] == "多 10x 2 @ 100.00" and rows[0][1] == "+20.00 (+100.00%)" and rows[0][2] == 20.0
    assert rows[1][0] == "空 1 @ 100.00" and rows[1][1] == "-10.00 (-10.00%)"
    store.on_fx(30.0, "max")
    store.set_currency("TWD")
    assert store.position_rows("BTC")[0][1] == "+600.00 (+100.00%)"
    snap = store.snapshot()
    assert snap["positions"][0]["pnl"] == 20.0 and snap["positions"][0]["pnl_twd"] == 600.0
    assert snap["positions"][1]["roe"] == pytest.approx(-10.0)
