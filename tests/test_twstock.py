import time
import datetime as dt

import pytest

from crypto_ticker import twstock as tw
from crypto_ticker.alerts import AlertEngine
from crypto_ticker.settings import SettingsStore, ValidationError, validate_tw, validate_tw_position

TZ = tw.TZ


def at(h, m, day=10):  # 2026-12-10 is a Thursday
    return dt.datetime(2026, 12, day, h, m, tzinfo=TZ).timestamp()


# ---- parsing -------------------------------------------------------------------------
def test_parse_mis_skips_missing_and_falls_back():
    data = {"msgArray": [
        {"c": "2330", "n": "台積電", "ex": "tse", "z": "2110.0000", "y": "2115.0000", "v": "23789",
         "tlong": "1796884200000", "d": "20261210"},
        {"c": None, "z": "-"},  # the prefix that does not exist
        {"c": "8069", "n": "元太", "ex": "otc", "z": "-", "y": "135.0000", "v": "10", "b": "137.0_136.5_"},
        {"c": "0050", "n": "元大台灣50", "ex": "tse", "z": "-", "y": "90.45", "v": "1", "d": "20261210"},
    ]}
    rows = {r["code"]: r for r in tw.parse_mis(data, {"0050": ("20261210", 91.0)})}
    assert set(rows) == {"2330", "8069", "0050"}
    assert rows["2330"]["price"] == 2110 and rows["2330"]["market"] == "tse" and rows["2330"]["ts"] == 1796884200
    assert rows["8069"]["price"] == 137.0 and rows["8069"]["market"] == "otc"  # no trade yet: best bid
    assert rows["8069"]["traded"] is False and rows["2330"]["traded"] is True
    assert rows["0050"]["price"] == 91.0 and rows["0050"]["traded"] is True  # earlier trade this session


def test_parse_history_units():
    twse = {"stat": "OK", "data": [["115/12/09", "30,235,682", "x"], ["bad", "1"]]}
    assert tw.parse_twse_day(twse) == [("20261209", 30235.682)]
    assert tw.parse_twse_day({"stat": "很抱歉"}) == []
    tpex = {"tables": [{"data": [["115/12/08", "7,936", "x"]]}]}
    assert tw.parse_tpex_day(tpex) == [("20261208", 7936.0)]


# ---- money -----------------------------------------------------------------------------
def test_long_pnl_with_fee_discount_and_tax():
    pos = {"symbol": "2330", "side": "long", "entry": 2000, "qty": 1000, "leverage": 1}
    r = tw.tw_position_pnl(pos, 2110, discount=0.28, fee_min=20)
    # buy fee floor(2,000,000*0.001425*0.28)=798; sell fee 841; tax floor(2,110,000*0.003)=6330
    assert r["gross"] == 110000 and r["costs"] == 798 + 841 + 6330
    assert r["pnl"] == 110000 - 7969
    assert r["roe"] == pytest.approx(r["pnl"] / 2_000_000 * 100)


def test_short_etf_min_fee_and_leverage():
    pos = {"symbol": "0050", "side": "short", "entry": 100, "qty": 100, "leverage": 2}
    r = tw.tw_position_pnl(pos, 90, discount=0.28, fee_min=20)
    # open 10,000: fee min 20, ETF tax floor(10)=10; close 9,000: fee min 20
    assert r["gross"] == 1000 and r["costs"] == 50 and r["pnl"] == 950
    assert r["margin"] == 5000 and r["roe"] == pytest.approx(19.0)


def test_tw_tax_rate():
    assert tw.tax_rate("0050") == tw.TAX_ETF and tw.tax_rate("00631L") == tw.TAX_ETF
    assert tw.tax_rate("2330") == tw.TAX_STOCK
    assert tw.tax_rate("00679B", "20261210") == 0.0          # bond ETF exempt
    assert tw.tax_rate("00679B", "20270101") == tw.TAX_ETF   # exemption ended


# ---- clock -----------------------------------------------------------------------------
def test_session_and_projection():
    assert not tw.in_session(tw.now_tw(at(8, 59)))
    assert tw.in_session(tw.now_tw(at(9, 0))) and tw.in_session(tw.now_tw(at(13, 29)))
    assert not tw.in_session(tw.now_tw(at(13, 30)))
    assert not tw.in_session(tw.now_tw(at(10, 0, day=12)))  # Saturday
    assert tw.projected_volume(100, tw.now_tw(at(8, 30))) is None
    assert tw.projected_volume(100, tw.now_tw(at(11, 15))) == pytest.approx(200)  # half the session
    assert tw.projected_volume(100, tw.now_tw(at(14, 0))) == pytest.approx(100)
    assert tw.poll_interval(tw.now_tw(at(10, 0))) == tw.POLL_OPEN_SEC
    assert tw.poll_interval(tw.now_tw(at(20, 0))) == tw.POLL_CLOSED_SEC


# ---- settings --------------------------------------------------------------------------
def test_validate_tw():
    v = validate_tw({"symbols": "2330, 0050 00631l 2330.TW,8069.TWO", "fee_discount": 0.28})
    assert v["symbols"] == ["2330", "0050", "00631L", "8069"] and v["fee_discount"] == 0.28
    for bad in ({"symbols": ["AAPL"]}, {"fee_discount": 0}, {"vol_days": 2}, {"vol_multiplier": 1}):
        with pytest.raises(ValidationError):
            validate_tw(bad)
    with pytest.raises(ValidationError):
        validate_tw_position({"symbol": "2330", "side": "long", "entry": 100, "qty": 1.5})


# ---- engine ----------------------------------------------------------------------------
class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def env(qapp, tmp_path):
    settings = SettingsStore(tmp_path / "settings.json")
    settings.set_section("tw", {"symbols": ["2330"], "fee_discount": 1.0, "fee_min": 20, "vol_enabled": True,
                                "vol_days": 5, "vol_multiplier": 2.0, "vol_start_min": 30})
    clock = Clock(at(10, 0))
    engine = AlertEngine(settings, clock=clock)
    fired = []
    engine.fired.connect(lambda k, t, b: fired.append((k, t, b)))
    return settings, engine, clock, fired


def quote(engine, price, volume=0.0, ts=None, state="open", prev=100.0):
    engine.on_tw_quote("2330", "台積電", price, prev, volume, ts or engine.clock(), state)


def test_tw_price_alert_uses_its_own_list(env):
    settings, engine, clock, fired = env
    settings.upsert("tw_price_alerts", {"symbol": "2330", "op": "above", "price": 105})
    settings.upsert("price_alerts", {"symbol": "BTC", "op": "above", "price": 1})
    quote(engine, 106)
    quote(engine, 107)
    assert [k for k, *_ in fired] == ["price"] and "2330 台積電" in fired[0][1] and "元" in fired[0][1]
    assert settings.get()["tw_price_alerts"][0]["enabled"] is False
    assert settings.get()["price_alerts"][0]["enabled"] is True


def test_tw_tp_uses_net_pnl(env):
    settings, engine, clock, fired = env
    settings.set_section("fast_move", {"enabled": False})
    settings.upsert("tw_positions", {"symbol": "2330", "side": "long", "entry": 100, "qty": 1000, "tp_pct": 5})
    quote(engine, 105)   # gross +5% but fees+tax make net < 5%
    assert fired == []
    quote(engine, 106)
    assert [k for k, *_ in fired] == ["tp"]


def test_tw_volume_projection(env):
    settings, engine, clock, fired = env
    settings.set_section("fast_move", {"enabled": False})
    engine.on_tw_history("2330", "20261210", [(f"202612{d:02d}", 1000.0) for d in range(1, 10)])
    t = at(9, 20)
    quote(engine, 100, volume=5000, ts=t)  # before vol_start_min
    assert fired == []
    t = at(11, 15)  # half session: 1100 -> projected 2200 = 2.2x of 1000
    quote(engine, 100, volume=1000, ts=t)  # projected 2000: not > 2x
    assert fired == []
    quote(engine, 100, volume=1100, ts=t)
    assert [k for k, *_ in fired] == ["volume"] and "2.2 倍" in fired[0][1]
    quote(engine, 100, volume=3000, ts=at(12, 0))  # once per day
    assert len(fired) == 1
    quote(engine, 100, volume=9999, ts=at(11, 15, day=11), state="open")  # next day, history not refreshed
    assert len(fired) == 1
    engine.on_tw_history("2330", "20261211", [(f"202612{d:02d}", 1000.0) for d in range(1, 11)])
    quote(engine, 100, volume=9999, ts=at(11, 15, day=11), state="open")
    assert len(fired) == 2


def test_tw_volume_needs_n_days_and_open(env):
    settings, engine, clock, fired = env
    settings.set_section("fast_move", {"enabled": False})
    engine.on_tw_history("2330", "20261210", [("20261208", 1000.0), ("20261209", 1000.0)])
    quote(engine, 100, volume=99999, ts=at(12, 0))
    assert fired == []
    engine.on_tw_history("2330", "20261210", [(f"202612{d:02d}", 1000.0) for d in range(1, 10)])
    quote(engine, 100, volume=99999, ts=at(14, 0), state="closed")
    assert fired == []


def test_tw_fast_move_only_in_session(env):
    settings, engine, clock, fired = env
    settings.set_section("fast_move", {"enabled": True, "window_min": 5, "pct": 2, "cooldown_min": 0})
    quote(engine, 100, state="closed")
    clock.t += 10
    quote(engine, 110, state="closed")
    assert fired == []
    quote(engine, 100)
    clock.t += 10
    quote(engine, 103)
    assert [k for k, *_ in fired] == ["fast"] and "急漲" in fired[0][1]


def test_connect_tw_pipeline(qapp, tmp_path):
    from crypto_ticker.main import connect_tw_pipeline
    from crypto_ticker.store import PriceStore
    settings = SettingsStore(tmp_path / "s.json")
    settings.set_section("tw", {"symbols": ["2330", "9999"]})
    settings.upsert("tw_price_alerts", {"symbol": "2330", "op": "below", "price": 50})
    engine = AlertEngine(settings)
    store = PriceStore([], snapshot_path=tmp_path / "p.json")
    store.set_tw(settings.section("tw"))
    store.set_tw_positions([{"id": "a", "symbol": "2330", "side": "long", "entry": 100.0, "qty": 2000,
                             "leverage": 1.0, "tp_pct": None, "sl_pct": None, "note": ""}])
    feed = tw.TwFeed(["2330"])  # not started; signals emitted by hand
    connect_tw_pipeline(feed, store, engine)
    fired = []
    engine.fired.connect(lambda *a: fired.append(a))
    feed.history.emit("2330", "20261210", [("20261209", 10.0)])
    feed.quote.emit("2330", "台積電", 40.0, 50.0, 3.0, at(10, 0), "open")
    feed.unknown.emit(["9999"])
    assert [a[0] for a in fired] == ["price"]
    snap = store.tw_snapshot()
    assert snap["quotes"][0]["change"] == pytest.approx(-20.0) and snap["unknown"] == ["9999"]
    assert snap["positions"][0]["gross"] == -120000
    rows = store.tw_position_rows("2330")
    assert rows[0][0] == "多 2張 @ 100.00" and rows[0][2] < -120000


def test_indicative_price_does_not_alert(env):
    settings, engine, clock, fired = env
    settings.upsert("tw_price_alerts", {"symbol": "2330", "op": "below", "price": 95})
    quote(engine, 90, state="indicative")   # pre-open best bid
    assert fired == [] and settings.get()["tw_price_alerts"][0]["enabled"] is True
    quote(engine, 90)
    assert [k for k, *_ in fired] == ["price"]


def test_same_id_crypto_and_tw_positions_are_independent(env):
    settings, engine, clock, fired = env
    settings.set_section("fast_move", {"enabled": False})
    settings.upsert("positions", {"id": "same", "symbol": "BTC", "side": "long", "entry": 100, "qty": 1, "tp_pct": 5})
    settings.upsert("tw_positions", {"id": "same", "symbol": "2330", "side": "long", "entry": 100, "qty": 1000,
                                     "tp_pct": 5})
    engine.on_quote("BTC", 110, 0, "binance")
    quote(engine, 110)
    assert [k for k, *_ in fired] == ["tp", "tp"]


def test_feed_fetches_one_history_per_cycle(qapp, monkeypatch):
    feed = tw.TwFeed(["2330", "0050"])
    feed._market = {"2330": "tse", "0050": "tse"}
    calls = []
    monkeypatch.setattr(feed, "_fetch_history", lambda c, m, d: calls.append(c) or [("20261209", 1.0)])
    feed._fetch_one_history(["2330", "0050"])
    assert calls == ["2330"]
    feed._fetch_one_history(["2330", "0050"])
    assert calls == ["2330", "0050"]


def test_volume_average_excludes_today_row(env):
    settings, engine, clock, fired = env
    # a source that already lists today's (partial) volume must not count it as history
    engine.on_tw_history("2330", "20261210", [(f"202612{d:02d}", 1000.0) for d in range(5, 10)] + [("20261210", 1.0)])
    v = engine.tw_volume_view("2330", 1100, at(11, 15), 5)
    assert v["avg"] == pytest.approx(1000.0) and v["days"] == 5


def test_parse_mis_never_reuses_yesterdays_trade():
    # Overnight: yesterday's last trade must not make today's pre-open quote "traded".
    data = {"msgArray": [{"c": "2330", "n": "x", "ex": "tse", "z": "-", "y": "100", "b": "90_", "d": "20261211"}]}
    row = tw.parse_mis(data, {"2330": ("20261210", 100.0)})[0]
    assert row["traded"] is False and row["price"] == 90.0


def test_poll_overnight_no_trade_does_not_alert_or_chart(qapp, tmp_path, monkeypatch):
    from crypto_ticker import charts as ch
    from crypto_ticker.main import connect_chart_pipeline, connect_tw_pipeline
    from crypto_ticker.store import PriceStore

    settings = SettingsStore(tmp_path / "s.json")
    engine = AlertEngine(settings)
    fired = []
    engine.fired.connect(lambda *a: fired.append(a))
    store = PriceStore([], snapshot_path=tmp_path / "p.json")
    feed = tw.TwFeed(["2330"])
    hub = ch.ChartHub(None)
    connect_tw_pipeline(feed, store, engine)
    connect_chart_pipeline(store, feed, hub)
    replies = iter([
        {"rtmessage": "OK", "msgArray": [{"c": "2330", "n": "x", "ex": "tse", "z": "100", "y": "99", "v": "5",
                                          "d": "20261210", "tlong": str(int(at(13, 30) * 1000))}]},
        {"rtmessage": "OK", "msgArray": [{"c": "2330", "n": "x", "ex": "tse", "z": "-", "y": "100", "b": "90_",
                                          "v": "0", "d": "20261211", "tlong": str(int(at(9, 1, 11) * 1000))}]},
    ])
    monkeypatch.setattr(tw, "http_json", lambda url: next(replies))
    clock = iter([dt.datetime(2026, 12, 10, 14, 0, tzinfo=TZ), dt.datetime(2026, 12, 11, 9, 1, tzinfo=TZ)])
    monkeypatch.setattr(tw, "now_tw", lambda ts=None: next(clock))
    feed._poll(["2330"])   # yesterday's close: 100
    settings.upsert("tw_price_alerts", {"symbol": "2330", "op": "above", "price": 95})  # added overnight
    fired.clear()
    feed._poll(["2330"])   # today 09:01, no trade yet
    assert fired == []
    assert settings.section("tw_price_alerts")[0]["enabled"] is True
    assert not hub.minutes.has_date("2330", "20261211")


def test_history_with_failed_current_month_is_not_marked_done(monkeypatch):
    feed = tw.TwFeed(["2330"])
    feed._market["2330"] = "tse"
    replies = iter([{"stat": "OK", "data": [["115/11/27", "1,000,000", "x"]]}, {"stat": "TEMPORARY ERROR"}])
    monkeypatch.setattr(tw, "http_json", lambda url: next(replies))
    monkeypatch.setattr(tw, "now_tw", lambda ts=None: dt.datetime(2026, 12, 11, 10, 0, tzinfo=TZ))
    got = []
    feed.history.connect(lambda *a: got.append(a))
    feed._fetch_one_history(["2330"])
    assert got == [] and "2330" not in feed._history_day and "2330" in feed._history_fail


def test_month_status():
    assert tw.month_status({"stat": "OK", "data": [["x"]]}, "tse") == "ok"
    assert tw.month_status({"stat": "很抱歉，沒有符合條件的資料!"}, "tse") == "empty"
    assert tw.month_status({"stat": "TEMPORARY ERROR"}, "tse") == "error"
    assert tw.month_status({"stat": "ok", "tables": [{"data": []}]}, "otc") == "empty"
    assert tw.month_status({"stat": "ok", "tables": [{"data": [["x"]]}]}, "otc") == "ok"
    assert tw.month_status({"error": 1}, "otc") == "error"
    assert tw.month_status(None, "tse") == "error"


def test_mis_gap_survives_repeated_wakeups(monkeypatch):
    import threading
    feed = tw.TwFeed(["2330"])
    starts = []

    def fake_poll(syms):
        starts.append(time.monotonic())
        if len(starts) == 1:
            feed.set_symbols(["2330", "2317"])           # wake during the normal wait
            threading.Timer(0.3, lambda: feed.set_symbols(["2330"])).start()  # and again during the gap
        else:
            feed._stop.set()

    monkeypatch.setattr(tw, "POLL_OPEN_SEC", 1.0)
    monkeypatch.setattr(feed, "_poll", fake_poll)
    monkeypatch.setattr(feed, "_fetch_one_history", lambda syms: None)
    feed.run()
    assert len(starts) == 2 and starts[1] - starts[0] >= 0.99


def test_official_limiter_spaces_concurrent_callers():
    import threading
    lim = tw.RequestLimiter(0.2)
    stop = threading.Event()
    starts = []
    ts_ = [threading.Thread(target=lambda: lim.wait(stop) and starts.append(time.monotonic())) for _ in range(3)]
    for t in ts_:
        t.start()
    for t in ts_:
        t.join()
    starts.sort()
    assert len(starts) == 3 and all(b - a >= 0.19 for a, b in zip(starts, starts[1:]))
    stop.set()
    assert lim.wait(stop) is False  # stopping: no slot, no request


def test_official_limiter_late_wakeup_keeps_gap():
    # Every wait oversleeps by 3 s (a suspended process): releases must still be >= gap apart.
    now = [0.0]

    class LateStop:
        def is_set(self):
            return False

        def wait(self, sec):
            now[0] += sec + 3.0

    lim = tw.RequestLimiter(2.5, clock=lambda: now[0])
    releases = []
    for _ in range(4):
        assert lim.wait(LateStop())
        releases.append(now[0])
    assert all(b - a >= 2.5 for a, b in zip(releases, releases[1:]))
