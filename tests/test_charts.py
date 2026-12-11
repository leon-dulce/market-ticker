import datetime as dt

import pytest

from market_ticker import charts as ch
from market_ticker.settings import ValidationError, validate_chart
from market_ticker.twstock import TZ, parse_mis


def ts(day, h, m, s=0):  # December 2026, Taipei
    return dt.datetime(2026, 12, day, h, m, s, tzinfo=TZ).timestamp()


# ---- parsing -------------------------------------------------------------------------
def test_parse_binance_bars():
    rows = [[1765000000000, "1", "2", "0.5", "1.5", "10", 0], ["bad"]]
    assert ch.parse_binance_bars(rows) == [(1765000000, 1.0, 2.0, 0.5, 1.5, 10.0)]
    assert ch.parse_binance_bars({"code": -1121}) == []


def test_parse_yahoo_drops_empty_slots_and_converts_lots():
    data = {"chart": {"result": [{"timestamp": [100, 200, 300],
                                  "indicators": {"quote": [{"open": [10, None, 11], "high": [12, 1, 13],
                                                            "low": [9, 1, 10], "close": [11, 1, 12],
                                                            "volume": [5000, 1, None]}]}}]}}
    assert ch.parse_yahoo(data) == [(100, 10.0, 12.0, 9.0, 11.0, 5.0), (300, 11.0, 13.0, 10.0, 12.0, 0.0)]
    # Yahoo during the session: meta only, no timestamps yet
    assert ch.parse_yahoo({"chart": {"result": [{"meta": {}, "indicators": {"quote": [{}]}}]}}) == []


def test_parse_twse_and_tpex_ohlc():
    twse = {"stat": "OK", "data": [
        ["115/12/01", "40,249,937", "x", "2,270.00", "2,335.00", "2,270.00", "2,280.00", "0", "1", ""],
        ["115/12/02", "0", "0", "--", "--", "--", "--", "0", "0", ""]]}
    bars = ch.parse_twse_ohlc(twse)
    assert bars == [(int(ts(1, 0, 0)), 2270.0, 2335.0, 2270.0, 2280.0, pytest.approx(40249.937))]
    assert ch.parse_twse_ohlc({"stat": "很抱歉，沒有符合條件的資料!"}) is None
    tpex = {"tables": [{"data": [["115/12/01", "8,977", "x", "618.00", "618.00", "584.00", "618.00", "56", "1"]]}]}
    assert ch.parse_tpex_ohlc(tpex) == [(int(ts(1, 0, 0)), 618.0, 618.0, 584.0, 618.0, 8977.0)]
    assert ch.parse_tpex_ohlc({"tables": [{"data": []}]}) is None


def test_parse_mis_day_ohlc():
    data = {"msgArray": [{"c": "2330", "n": "台積電", "ex": "tse", "z": "2120", "y": "2110", "v": "100",
                          "o": "2115", "h": "2130", "l": "2100", "tlong": "1796950800000", "d": "20261211"},
                         {"c": "0050", "n": "x", "z": "-", "y": "90", "o": "-", "h": "-", "l": "-"}]}
    rows = {r["code"]: r for r in parse_mis(data, {})}
    assert (rows["2330"]["open"], rows["2330"]["high"], rows["2330"]["low"]) == (2115, 2130, 2100)
    assert rows["0050"]["open"] == 0.0


# ---- live updates --------------------------------------------------------------------
def test_apply_tick_updates_and_rolls_bars():
    bars = [(1800, 10.0, 11.0, 9.0, 10.5, 3.0)]
    bars = ch.apply_tick(bars, 1900, 12.0, 1800)
    assert bars == [(1800, 10.0, 12.0, 9.0, 12.0, 3.0)]
    bars = ch.apply_tick(bars, 3700, 8.0, 1800, limit=1)
    assert bars == [(3600, 8.0, 8.0, 8.0, 8.0, 0.0)]
    assert ch.apply_tick(bars, 100, 99.0, 1800) == bars       # older tick ignored
    assert ch.apply_tick([], 100, 1.0, 1800) == []            # nothing fetched yet


def test_weekly_crypto_bucket_starts_monday():
    monday = int(dt.datetime(2026, 12, 7, tzinfo=dt.timezone.utc).timestamp())
    assert ch.bucket_start(monday + 3 * 86400, 604800, ch.WEEK_OFFSET) == monday


def test_minute_book_volume_deltas_and_new_day():
    mb = ch.MinuteBook()
    mb.add("2330", 100, 1000, ts(11, 9, 0, 5))
    mb.add("2330", 101, 1010, ts(11, 9, 0, 40))
    mb.add("2330", 99, 1030, ts(11, 9, 1, 5))
    s = mb.series("2330")
    assert s[0][1:] == (100, 101, 100, 101, 10)  # first poll has no previous total -> 0, then +10
    assert s[1][1:] == (99, 99, 99, 99, 20)
    mb.add("2330", 50, 5, ts(14, 9, 0, 5))      # next trading day: cumulative restarts
    assert mb.series("2330")[-1][5] == 0
    assert mb.has_date("2330", "20261214") and not mb.has_date("2330", "20261212")


def test_merge_intraday_remote_wins_own_fills_today():
    remote = [(int(ts(10, 13, 0)), 10, 11, 9, 10, 5), (int(ts(10, 13, 30)), 10, 10, 10, 10.5, 0)]
    own = [(int(ts(10, 13, 5)), 50, 50, 50, 50, 1),          # same hour as remote -> ignored
           (int(ts(11, 9, 1)), 20, 21, 19, 20, 2), (int(ts(11, 9, 40)), 20, 22, 20, 21, 3)]
    week = ch.merge_intraday(remote, own, 3600, 5)
    assert week[0] == (int(ts(10, 13, 0)), 10, 11, 9, 10.5, 5)   # 13:30 closing bar folded in
    assert week[1] == (int(ts(11, 9, 0)), 20, 22, 19, 21, 5)
    day = ch.merge_intraday(remote, own, 300, 1)
    assert {ch.tw_date(b[0]) for b in day} == {"20261211"}


def test_weekly_aggregation():
    daily = [(int(ts(7, 0, 0)), 10, 12, 9, 11, 1), (int(ts(9, 0, 0)), 11, 15, 10, 14, 2),
             (int(ts(14, 0, 0)), 14, 14, 13, 13, 4)]
    w = ch.weekly(daily)
    assert w == [(int(ts(7, 0, 0)), 10, 15, 9, 14, 3), (int(ts(14, 0, 0)), 14, 14, 13, 13, 4)]


# ---- hub ----------------------------------------------------------------------------
class FakeFeed:
    def __init__(self):
        from PySide6.QtCore import QObject, Signal

        class S(QObject):
            bars = Signal(str, str, list)
        self.sig = S()
        self.bars = self.sig.bars
        self.wanted = None

    def set_wanted(self, pairs):
        self.wanted = pairs


def test_hub_view_ticks_and_tw_series(qapp):
    feed = FakeFeed()
    now = [ts(11, 9, 31)]
    hub = ch.ChartHub(feed, clock=lambda: now[0])
    hub.set_view(["c:BTC", "tw:2330"], "1D")
    assert feed.wanted == [("c:BTC", "1D"), ("tw:2330", "1D")]
    seen = []
    hub.updated.connect(seen.append)

    t0 = ch.bucket_start(now[0], 1800)
    feed.bars.emit("c:BTC", "1D", [(t0, 1.0, 2.0, 1.0, 1.5, 1.0)])
    hub.on_crypto_tick("BTC", 3.0, 0.0, "binance")
    assert hub.series("c:BTC")[-1][2] == 3.0 and seen[-1] == "c:BTC"
    assert hub.loading("tw:2330") and not hub.loading("c:BTC")

    hub.on_tw_tick("2330", 2115, 2130, 2100, 2120, 100, ts(11, 9, 30, 5), "open")
    hub.on_tw_tick("2330", 2115, 2130, 2100, 2125, 110, ts(11, 9, 30, 40), "indicative")  # ignored
    s = hub.series("tw:2330", "1D")
    assert len(s) == 1 and s[0][4] == 2120
    # 1M: daily history plus today's bar from the MIS day OHLC
    feed.bars.emit("tw:2330", "1M", [(int(ts(10, 0, 0)), 1, 2, 1, 2, 9)])
    m = hub.series("tw:2330", "1M")
    assert m[-1] == (int(ts(11, 0, 0)), 2115, 2130, 2100, 2120, 100)
    # an after-hours snapshot with no session bars today does not create a fake bar
    hub.on_tw_tick("2317", 1, 1, 1, 100, 5, ts(12, 8, 0), "closed")
    assert hub.series("tw:2317", "1D") == []
    hub.forget_tw(["2317"])
    assert "2330" not in hub.tw_today and hub.series("tw:2330", "1D") == []


def test_validate_chart():
    assert validate_chart({}) == {"style": "expand", "timeframe": "1D", "colors": "market", "window_tf": "1D"}
    assert validate_chart({"style": "candle", "timeframe": "1Y", "colors": "red_up"})["timeframe"] == "1Y"
    for bad in ({"style": "x"}, {"timeframe": "5Y"}, {"colors": "blue"}, []):
        with pytest.raises(ValidationError):
            validate_chart(bad)


# ---- feed scheduling (no network) -------------------------------------------------------
def test_chart_feed_picks_due_pairs_and_drops_unwanted(monkeypatch):
    feed = ch.ChartFeed()
    feed.set_wanted([("c:BTC", "1D"), ("c:ETH", "1D")])
    pair, _ = feed._next()
    assert pair == ("c:BTC", "1D")
    import time
    feed._due[("c:BTC", "1D")] = time.monotonic() + 100
    feed._due[("c:OLD", "1D")] = 0
    pair, _ = feed._next()
    assert pair == ("c:ETH", "1D") and ("c:OLD", "1D") not in feed._due


def test_tw_daily_caches_finished_months(monkeypatch):
    feed = ch.ChartFeed()
    calls = []

    def fake(url):
        calls.append(url)
        return {"stat": "OK", "data": [["115/11/03", "1000", "x", "1", "2", "1", "2", "0", "1"]]}

    monkeypatch.setattr(ch, "http_json", fake)
    ok, bars = feed._tw_daily("2330", 13)
    assert ok and len(calls) == 13 and bars
    calls.clear()
    ok, _ = feed._tw_daily("2330", 13)
    assert ok and calls == []           # all cached (current month within its TTL)
    feed._months = {k: (v[0] - ch.CURRENT_MONTH_TTL - 1, v[1]) for k, v in feed._months.items()}
    feed._tw_daily("2330", 13)
    assert len(calls) == 1              # only the current month is refetched


def test_tw_daily_detects_otc(monkeypatch):
    feed = ch.ChartFeed()
    urls = []

    def fake(url):
        urls.append(url)
        if "twse" in url:
            return {"stat": "很抱歉，沒有符合條件的資料!", "total": 0}
        return {"stat": "ok", "tables": [{"data": [["115/12/01", "8", "x", "1", "2", "1", "2", "0", "1"]]}]}

    monkeypatch.setattr(ch, "http_json", fake)
    ok, bars = feed._tw_daily("6488", 2)
    assert ok and bars
    assert sum("twse" in u for u in urls) == 1     # after detecting OTC, older months skip TWSE
    assert feed._tw_market["6488"] == "otc"


def test_chart_pipeline_wiring(qapp, tmp_path):
    from market_ticker.main import connect_chart_pipeline
    from market_ticker.store import PriceStore
    from market_ticker.twstock import TwFeed

    store = PriceStore(["BTC"], snapshot_path=tmp_path / "prices.json")
    tw = TwFeed([])
    hub = ch.ChartHub(None)
    hub.raw[("c:BTC", "1D")] = [(ch.bucket_start(hub.clock(), 1800), 1, 1, 1, 1, 0)]
    connect_chart_pipeline(store, tw, hub)
    store.on_quote("BTC", 5.0, 0.0, "binance")
    assert hub.series("c:BTC")[-1][4] == 5.0
    tw.tick.emit("2330", 1, 2, 1, 2, 10, ts(11, 9, 30), "open")
    assert hub.series("tw:2330", "1D")


def test_minute_book_new_day_with_larger_total_starts_from_zero():
    # Guards the date check itself: without it, 1500 - 1000 would count as the first minute's volume.
    mb = ch.MinuteBook()
    mb.add("2330", 100, 1000, ts(11, 13, 29))
    mb.add("2330", 100, 1500, ts(14, 9, 0, 5))
    assert mb.series("2330")[-1][5] == 0


def test_tw_month_network_failure_is_not_cached(monkeypatch):
    feed = ch.ChartFeed()
    calls = []

    def flaky(url):
        calls.append(url)
        if len(calls) == 1:
            raise OSError("network down")
        return {"stat": "OK", "data": [["115/11/03", "1000", "x", "1", "2", "1", "2", "0", "1"]]}

    monkeypatch.setattr(ch, "http_json", flaky)
    month = dt.date(2026, 11, 1)
    assert feed._month("2330", month, current=False) is None
    assert ("2330", "202611") not in feed._months
    assert feed._month("2330", month, current=False)   # retried, now cached
    assert len(calls) == 2


def test_tw_month_bad_status_is_not_cached(monkeypatch):
    feed = ch.ChartFeed()
    feed._tw_market["2330"] = "tse"
    replies = iter([{"stat": "TEMPORARY ERROR"},
                    {"stat": "OK", "data": [["115/11/03", "1000", "x", "1", "2", "1", "2", "0", "1"]]}])
    monkeypatch.setattr(ch, "http_json", lambda url: next(replies))
    month = dt.date(2026, 11, 1)
    assert feed._month("2330", month, current=False) is None
    assert feed._month("2330", month, current=False)


def test_tw_daily_stops_when_no_longer_wanted(monkeypatch):
    feed = ch.ChartFeed()
    calls = []
    monkeypatch.setattr(ch, "http_json", lambda url: calls.append(url) or {"stat": "OK", "data": []})
    wanted = iter([True, True, False])
    ok, _ = feed._tw_daily("2330", 13, lambda: next(wanted, False))
    assert not ok and len(calls) == 2


def test_month_request_skipped_when_stopping(monkeypatch):
    feed = ch.ChartFeed()
    calls = []
    monkeypatch.setattr(ch, "http_json", lambda url: calls.append(url) or {})
    feed._stop.set()
    assert feed._month("2330", dt.date(2026, 11, 1), current=False) is None and calls == []


def test_official_daily_row_beats_stale_mis_snapshot(qapp):
    hub = ch.ChartHub(None)
    hub.on_tw_tick("2330", 100, 105, 99, 101, 100, ts(11, 10, 0), "open")
    final = (int(ts(11, 0, 0)), 100, 110, 98, 109, 999)
    hub.on_bars("tw:2330", "1M", [(int(ts(10, 0, 0)), 1, 2, 1, 2, 9), final])
    assert hub.series("tw:2330", "1M")[-1] == final


def test_day_axis_positions_follow_time(qapp):
    hub = ch.ChartHub(None)
    hub.on_tw_tick("2330", 1, 1, 1, 100, 10, ts(11, 12, 0, 5), "open")
    bars = hub.series("tw:2330", "1D")
    assert hub.positions("tw:2330", "1D", bars) == [36]       # 12:00 = slot 36 of 55
    assert ch.session_slot(ts(11, 9, 0)) == 0 and ch.session_slot(ts(11, 13, 30)) == 54
    assert hub.positions("c:BTC", "1D", []) is None


def test_set_wanted_refetches_newly_shown_pair():
    feed = ch.ChartFeed()
    import time as _t
    feed.set_wanted([("tw:2330", "1Y")])
    feed._due[("tw:2330", "1Y")] = _t.monotonic() + 300   # an aborted fetch's retry delay
    feed.set_wanted([("c:BTC", "1D")])
    feed.set_wanted([("tw:2330", "1Y")])
    assert ("tw:2330", "1Y") not in feed._due



def test_cancelled_fetch_does_not_delay_reshown_chart(monkeypatch):
    # run(): a job cancelled because the chart was hidden must not set a retry delay, or
    # re-showing the same chart right away would wait RETRY_SEC for its first fetch.
    feed = ch.ChartFeed()
    pair = ("tw:2330", "1Y")
    feed.set_wanted([pair])

    def fetch(key, tf):
        feed.set_wanted([("c:BTC", "1D")])   # switched away: the job cancels itself ...
        feed.set_wanted([pair])              # ... and back before run() records the result
        return None, []

    monkeypatch.setattr(feed, "_fetch", fetch)
    steps = iter([(pair, 0)])
    monkeypatch.setattr(feed, "_next", lambda: next(steps, (None, 0)))
    monkeypatch.setattr(feed._wake, "wait", lambda sec: feed._stop.set())
    feed.run()
    assert pair not in feed._due
