import pytest

from crypto_ticker.alerts import AlertEngine, position_pnl
from crypto_ticker.settings import SettingsStore


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def env(qapp, tmp_path):
    settings = SettingsStore(tmp_path / "settings.json")
    clock = Clock()
    engine = AlertEngine(settings, clock=clock)
    fired = []
    engine.fired.connect(lambda k, t, b: fired.append((k, t, b)))
    return settings, engine, clock, fired


def test_pnl_long_short_and_leverage():
    long = {"side": "long", "entry": 100.0, "qty": 2.0, "leverage": 10}
    r = position_pnl(long, 110.0)
    assert r["pnl"] == pytest.approx(20.0)
    assert r["move_pct"] == pytest.approx(10.0)
    assert r["margin"] == pytest.approx(20.0)
    assert r["roe"] == pytest.approx(100.0)

    short = {"side": "short", "entry": 100.0, "qty": 2.0, "leverage": 1}
    r = position_pnl(short, 110.0)
    assert r["pnl"] == pytest.approx(-20.0)
    assert r["move_pct"] == pytest.approx(10.0)   # price went up
    assert r["pnl_pct"] == pytest.approx(-10.0)
    assert r["roe"] == pytest.approx(-10.0)


def test_price_alert_fires_once_and_disables(env):
    settings, engine, _, fired = env
    a = settings.upsert("price_alerts", {"symbol": "BTC", "op": "above", "price": 100})
    engine.on_quote("BTC", 99, 0, "binance")
    assert fired == []
    engine.on_quote("ETH", 200, 0, "binance")  # other symbol
    assert fired == []
    engine.on_quote("BTC", 101, 0, "binance")
    engine.on_quote("BTC", 102, 0, "binance")
    assert [k for k, *_ in fired] == ["price"]
    assert settings.get()["price_alerts"][0]["enabled"] is False
    assert settings.get()["price_alerts"][0]["id"] == a["id"]
    # persisted to disk
    assert SettingsStore(settings.path).get()["price_alerts"][0]["enabled"] is False


def test_price_alert_below(env):
    settings, engine, _, fired = env
    settings.upsert("price_alerts", {"symbol": "ETH", "op": "below", "price": 50})
    engine.on_quote("ETH", 51, 0, "coingecko")
    engine.on_quote("ETH", 50, 0, "coingecko")
    assert len(fired) == 1


def test_pnl_tp_sl_with_rearm(env):
    settings, engine, clock, fired = env
    settings.set_section("fast_move", {"enabled": False})
    settings.upsert("positions", {"id": "p1", "symbol": "BTC", "side": "short", "entry": 100, "qty": 1,
                                  "leverage": 10, "tp_pct": 50, "sl_pct": 30})
    engine.on_quote("BTC", 96, 0, "binance")   # roe +40
    assert fired == []
    engine.on_quote("BTC", 95, 0, "binance")   # roe +50 -> tp
    engine.on_quote("BTC", 94, 0, "binance")
    assert [k for k, *_ in fired] == ["tp"]
    engine.on_quote("BTC", 103, 0, "binance")  # roe -30 -> sl
    assert [k for k, *_ in fired] == ["tp", "sl"]
    # tp clears, but comes back too soon: no refire
    clock.t += 60
    engine.on_quote("BTC", 95, 0, "binance")
    assert [k for k, *_ in fired] == ["tp", "sl"]
    # out of tp continuously for the re-arm time, then back in: refires
    clock.t += 10
    engine.on_quote("BTC", 99, 0, "binance")
    clock.t += AlertEngine.PNL_REARM_SEC + 1
    engine.on_quote("BTC", 99, 0, "binance")
    engine.on_quote("BTC", 95, 0, "binance")
    assert [k for k, *_ in fired] == ["tp", "sl", "tp"]


def test_editing_position_rearms_its_alerts(env):
    settings, engine, _, fired = env
    pos = settings.upsert("positions", {"id": "p1", "symbol": "BTC", "side": "long", "entry": 100, "qty": 1,
                                        "leverage": 1, "tp_pct": 5})
    engine.on_quote("BTC", 106, 0, "binance")
    assert len(fired) == 1
    settings.upsert("positions", {**pos, "tp_pct": 4})
    engine.reset_positions_state()
    engine.on_quote("BTC", 106, 0, "binance")
    assert len(fired) == 2


def test_fast_move_up_and_cooldown(env):
    settings, engine, clock, fired = env
    settings.set_section("fast_move", {"enabled": True, "window_min": 5, "pct": 2, "cooldown_min": 10})
    for price in (100, 100.5, 101, 101.5):
        engine.on_quote("BTC", price, 0, "binance")
        clock.t += 30
    assert fired == []
    engine.on_quote("BTC", 102.1, 0, "binance")
    assert len(fired) == 1 and "急漲" in fired[0][1]
    clock.t += 30
    engine.on_quote("BTC", 99, 0, "binance")   # big drop but in cooldown
    assert len(fired) == 1


def test_fast_move_window_expires(env):
    settings, engine, clock, fired = env
    settings.set_section("fast_move", {"enabled": True, "window_min": 1, "pct": 2, "cooldown_min": 0})
    engine.on_quote("BTC", 100, 0, "binance")
    clock.t += 120  # old low falls out of the window
    engine.on_quote("BTC", 101.5, 0, "binance")
    clock.t += 5
    engine.on_quote("BTC", 102.5, 0, "binance")  # only +0.99% within window
    assert fired == []
    clock.t += 5
    engine.on_quote("BTC", 99.0, 0, "binance")   # -3.4% from 102.5
    assert len(fired) == 1 and "急跌" in fired[0][1]


def test_fast_move_ignores_fallback_quotes(env):
    settings, engine, clock, fired = env
    engine.on_quote("BTC", 100, 0, "binance")
    clock.t += 10
    engine.on_quote("BTC", 110, 0, "coingecko")
    clock.t += 10
    engine.on_quote("BTC", 110, 0, "binance")
    assert fired == []


def test_fast_move_disabled(env):
    settings, engine, clock, fired = env
    settings.set_section("fast_move", {"enabled": False, "window_min": 5, "pct": 1, "cooldown_min": 0})
    engine.on_quote("BTC", 100, 0, "binance")
    clock.t += 5
    engine.on_quote("BTC", 120, 0, "binance")
    assert fired == []


MIN = 60_000


def test_volume_spike_needs_history_then_fires_once_per_bar(env):
    settings, engine, clock, fired = env
    settings.set_section("volume", {"enabled": True, "interval": "1m", "lookback": 5, "multiplier": 3,
                                    "cooldown_min": 0})
    engine.on_kline("BTC", "1m", 0, 100, 101, 1000, False)  # no history yet
    assert fired == []
    engine.on_kline_history("BTC", "1m", [(i * MIN, 10.0) for i in range(5)])
    t = 5 * MIN
    engine.on_kline("BTC", "1m", t, 100, 101, 30, False)   # exactly X times: not "more than"
    assert fired == []
    engine.on_kline("BTC", "1m", t, 100, 101, 31, False)
    assert len(fired) == 1 and "3.1 倍" in fired[0][1]
    engine.on_kline("BTC", "1m", t, 100, 101, 60, True)   # same bar closes: no second alert
    assert len(fired) == 1
    # the spike bar is now history; avg = (10*4 + 60)/5 = 20
    engine.on_kline("BTC", "1m", t + MIN, 100, 99, 59, False)
    assert len(fired) == 1
    engine.on_kline("BTC", "1m", t + MIN, 100, 99, 61, False)
    assert len(fired) == 2 and "▼" in fired[1][2]


def test_volume_cooldown_and_other_interval(env):
    settings, engine, clock, fired = env
    settings.set_section("volume", {"enabled": True, "interval": "1m", "lookback": 5, "multiplier": 2,
                                    "cooldown_min": 10})
    engine.on_kline_history("BTC", "1m", [(i * MIN, 10.0) for i in range(5)])
    engine.on_kline("BTC", "5m", 5 * MIN, 1, 1, 1000, False)  # wrong interval ignored
    assert fired == []
    engine.on_kline("BTC", "1m", 5 * MIN, 1, 1, 100, True)
    assert len(fired) == 1
    clock.t += 60
    engine.on_kline("BTC", "1m", 6 * MIN, 1, 1, 1000, False)  # within cooldown
    assert len(fired) == 1
    clock.t += 600
    engine.on_kline("BTC", "1m", 6 * MIN, 1, 1, 1000, False)
    assert len(fired) == 2


def test_volume_interval_switch_clears_history(env):
    settings, engine, clock, fired = env
    settings.set_section("volume", {"enabled": True, "interval": "1m", "lookback": 5, "multiplier": 2,
                                    "cooldown_min": 0})
    engine.on_kline_history("BTC", "1m", [(i * MIN, 10.0) for i in range(5)])
    settings.set_section("volume", {"enabled": True, "interval": "5m", "lookback": 5, "multiplier": 2,
                                    "cooldown_min": 0})
    engine.on_kline("BTC", "5m", 100 * MIN, 1, 1, 1000, False)
    assert fired == []  # 1m history must not be used for 5m bars


def test_volume_disabled(env):
    settings, engine, clock, fired = env
    settings.set_section("volume", {"enabled": False, "interval": "1m", "lookback": 5, "multiplier": 2,
                                    "cooldown_min": 0})
    engine.on_kline_history("BTC", "1m", [(i * MIN, 10.0) for i in range(5)])
    engine.on_kline("BTC", "1m", 5 * MIN, 1, 1, 1000, False)
    assert fired == []


def test_log_keeps_latest_first(env):
    _, engine, _, _ = env
    engine.test()
    engine.test()
    assert len(engine.log) == 2 and engine.log[0]["kind"] == "test"


def test_pnl_rearm_requires_continuous_clear(env):
    settings, engine, clock, fired = env
    settings.set_section("fast_move", {"enabled": False})
    settings.upsert("positions", {"id": "p", "symbol": "BTC", "side": "long", "entry": 100, "qty": 1,
                                  "leverage": 1, "tp_pct": 5})
    engine.on_quote("BTC", 106, 0, "binance")
    clock.t += AlertEngine.PNL_REARM_SEC + 1   # stayed in tp a long time
    engine.on_quote("BTC", 106, 0, "binance")
    engine.on_quote("BTC", 104, 0, "binance")   # leaves briefly
    clock.t += 1
    engine.on_quote("BTC", 106, 0, "binance")
    assert [k for k, *_ in fired] == ["tp"]
    # clear, re-enter before the re-arm time resets the clear timer
    engine.on_quote("BTC", 104, 0, "binance")
    clock.t += AlertEngine.PNL_REARM_SEC - 10
    engine.on_quote("BTC", 106, 0, "binance")
    engine.on_quote("BTC", 104, 0, "binance")
    clock.t += 20
    engine.on_quote("BTC", 104, 0, "binance")
    engine.on_quote("BTC", 106, 0, "binance")
    assert [k for k, *_ in fired] == ["tp"]


def test_volume_needs_full_lookback(env):
    settings, engine, clock, fired = env
    settings.set_section("volume", {"enabled": True, "interval": "1m", "lookback": 20, "multiplier": 3,
                                    "cooldown_min": 0})
    engine.on_kline_history("BTC", "1m", [(i * MIN, 10.0) for i in range(5)])
    engine.on_kline("BTC", "1m", 5 * MIN, 1, 1, 1000, False)
    assert fired == []
    engine.on_kline_history("BTC", "1m", [(i * MIN, 10.0) for i in range(20)])
    engine.on_kline("BTC", "1m", 20 * MIN, 1, 1, 31, False)
    assert len(fired) == 1


def test_rest_history_does_not_overwrite_ws_close(env):
    settings, engine, clock, fired = env
    settings.set_section("volume", {"enabled": True, "interval": "1m", "lookback": 3, "multiplier": 3,
                                    "cooldown_min": 0})
    engine.on_kline_history("BTC", "1m", [(0, 100.0), (MIN, 100.0)])
    engine.on_kline("BTC", "1m", 2 * MIN, 1, 1, 100, True)       # WS close: final volume 100
    engine.on_kline_history("BTC", "1m", [(0, 100.0), (MIN, 100.0), (2 * MIN, 1.0)])  # late REST snapshot
    engine.on_kline("BTC", "1m", 3 * MIN, 1, 1, 250, False)      # 2.5x of 100: no alert
    assert fired == []


def test_disable_save_failure_still_notifies_once(env, monkeypatch):
    settings, engine, clock, fired = env
    settings.upsert("price_alerts", {"symbol": "BTC", "op": "below", "price": 95})
    import crypto_ticker.settings as mod

    def boom(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(mod, "atomic_write", boom)
    engine.on_quote("BTC", 90, 0, "binance")
    engine.on_quote("BTC", 89, 0, "binance")
    assert [k for k, *_ in fired] == ["price"]
    assert settings.get()["price_alerts"][0]["enabled"] is False


def test_stale_fallback_rejected_by_store_does_not_alert(qapp, tmp_path):
    from crypto_ticker.store import PriceStore
    settings = SettingsStore(tmp_path / "s.json")
    settings.set_section("fast_move", {"enabled": False})
    settings.upsert("price_alerts", {"symbol": "BTC", "op": "below", "price": 95})
    engine = AlertEngine(settings)
    store = PriceStore(["BTC"], snapshot_path=tmp_path / "p.json")
    from crypto_ticker.config import Config
    from crypto_ticker.feed import PriceFeed
    from crypto_ticker.main import connect_pipeline
    feed = PriceFeed(Config(symbols=["BTC"]), "1m")  # never started: signals emitted by hand
    connect_pipeline(feed, store, engine)  # the wiring main() uses
    fired = []
    engine.fired.connect(lambda *a: fired.append(a))
    feed.quote.emit("BTC", 100.0, 0.0, "binance")
    feed.quote.emit("BTC", 90.0, 0.0, "coingecko")   # late fallback after live resumed: dropped
    assert store.quotes["BTC"].price == 100
    assert fired == [] and settings.get()["price_alerts"][0]["enabled"] is True


def test_volume_waits_for_missing_recent_bar(env):
    settings, engine, clock, fired = env
    settings.set_section("volume", {"enabled": True, "interval": "1m", "lookback": 20, "multiplier": 3,
                                    "cooldown_min": 0})
    engine.on_kline_history("BTC", "1m", [(i * MIN, 10.0) for i in range(20)])  # bars 0..19
    # bar 20 closed during a disconnect and was missed; bar 21 arrives before REST back-fills
    engine.on_kline("BTC", "1m", 21 * MIN, 1, 1, 31, False)
    assert fired == []
    engine.on_kline_history("BTC", "1m", [(i * MIN, 10.0) for i in range(20)] + [(20 * MIN, 1000.0)])
    engine.on_kline("BTC", "1m", 21 * MIN, 1, 1, 31, False)   # avg (19*10+1000)/20 = 59.5
    assert fired == []
    engine.on_kline("BTC", "1m", 21 * MIN, 1, 1, 179, False)  # > 3 * 59.5
    assert len(fired) == 1


def test_volume_gap_in_middle_waits(env):
    settings, engine, clock, fired = env
    settings.set_section("volume", {"enabled": True, "interval": "1m", "lookback": 5, "multiplier": 2,
                                    "cooldown_min": 0})
    engine.on_kline_history("BTC", "1m", [(i * MIN, 10.0) for i in range(10) if i != 7])
    engine.on_kline("BTC", "1m", 10 * MIN, 1, 1, 1000, False)
    assert fired == []
