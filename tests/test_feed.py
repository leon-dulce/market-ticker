import json
from crypto_ticker.feed import parse_mini_ticker


def test_parse_combined_stream():
    msg = {"stream": "btcusdt@miniTicker", "data": {"s": "BTCUSDT", "c": "110", "o": "100"}}
    assert parse_mini_ticker(msg) == ("BTC", 110.0, 10.0)


def test_parse_raw_payload_and_negative_change():
    sym, last, ch = parse_mini_ticker({"s": "ETHUSDT", "c": "90", "o": "100"})
    assert (sym, last) == ("ETH", 90.0)
    assert abs(ch + 10.0) < 1e-9


def test_parse_rejects_bad_input():
    assert parse_mini_ticker({"data": {"s": "BTCBUSD", "c": "1", "o": "1"}}) is None
    assert parse_mini_ticker({"data": {"s": "BTCUSDT", "c": "x", "o": "1"}}) is None
    assert parse_mini_ticker({"data": {"s": "BTCUSDT"}}) is None


def test_parse_zero_open():
    assert parse_mini_ticker({"s": "BTCUSDT", "c": "5", "o": "0"}) == ("BTC", 5.0, 0.0)


def test_usd_to_usdt_rebases_price_and_change():
    from crypto_ticker.feed import usd_to_usdt
    price, change = usd_to_usdt(100.0, 10.0, 0.98, 0.0)
    assert abs(price - 102.0408) < 1e-3
    assert abs(change - 10.0) < 1e-9
    _, change = usd_to_usdt(100.0, 0.0, 1.0, 1.0)  # tether +1% -> coin -0.99% in USDT
    assert abs(change - (1 / 1.01 - 1) * 100) < 1e-9


def test_stop_before_loop_setup_is_not_lost(qapp):
    import time
    from crypto_ticker.config import Config
    from crypto_ticker.feed import PriceFeed

    class SlowStart(PriceFeed):
        def run(self):
            time.sleep(0.05)  # stop() arrives before the loop exists
            super().run()

        async def _main(self):  # no network: just wait for the stop event
            await self._stop.wait()

    f = SlowStart(Config())
    f.start()
    t = time.monotonic()
    assert f.stop(3000) is True
    assert time.monotonic() - t < 3
    assert not f.isRunning()


def test_stale_symbols_per_pair(qapp):
    import time
    from crypto_ticker.config import Config
    from crypto_ticker.feed import PriceFeed

    f = PriceFeed(Config(symbols=["BTC", "ETH"], fallback_after_sec=15))
    now = time.monotonic()
    f._started = now - 100
    f._last_seen = {"BTC": now}  # ETH silent while BTC keeps ticking
    assert f._stale_symbols() == ["ETH"]


def test_poll_gecko_emits_usdt_not_usd(qapp, monkeypatch):
    from crypto_ticker import feed as feed_mod
    from crypto_ticker.config import Config

    monkeypatch.setattr(feed_mod, "http_json", lambda url, timeout=0: {
        "bitcoin": {"usd": 100.0, "usd_24h_change": 10.0},
        "tether": {"usd": 0.98, "usd_24h_change": 0.0},
    })
    f = feed_mod.PriceFeed(Config(symbols=["BTC"]))
    got = []
    f.quote.connect(lambda *a: got.append(a))
    assert f._poll_gecko(["BTC"]) is True
    (sym, price, change, source), = got
    assert (sym, source) == ("BTC", "coingecko")
    assert abs(price - 100 / 0.98) < 1e-9 and abs(change - 10.0) < 1e-9


def test_fallback_loop_polls_only_stale_symbols(qapp):
    import asyncio
    import time
    from crypto_ticker.config import Config
    from crypto_ticker.feed import PriceFeed

    f = PriceFeed(Config(symbols=["BTC", "ETH"], fallback_after_sec=15))
    polled = []

    async def scenario():
        f._stop = asyncio.Event()
        now = time.monotonic()
        f._started = now - 100
        f._last_ws_msg = now          # stream alive (BTC ticking)...
        f._last_seen = {"BTC": now}   # ...but ETH silent

        async def fake_blocking(fn, *args):
            polled.append(args)
            f._stop.set()             # one iteration is enough
            return True

        f._blocking = fake_blocking
        await asyncio.wait_for(f._fallback_loop(), 5)

    asyncio.run(scenario())
    assert polled == [(["ETH"],)]
    assert f._status == ""            # stream is live, so status must not flip to fallback


def test_default_executor_joined_on_stop(qapp):
    """Blocking work on the loop's default executor (e.g. DNS) must finish before stop() is True."""
    import asyncio
    import threading
    import time
    from crypto_ticker.config import Config
    from crypto_ticker.feed import PriceFeed

    done = threading.Event()

    def slow_dns():
        time.sleep(0.5)
        done.set()

    class F(PriceFeed):
        async def _main(self):
            asyncio.get_running_loop().run_in_executor(None, slow_dns)
            await self._stop.wait()

    f = F(Config())
    f.start()
    time.sleep(0.1)
    assert f.stop(5000) is True
    assert done.is_set()


def test_parse_kline_and_closed_bars():
    from crypto_ticker.feed import closed_bars, parse_kline
    msg = {"stream": "btcusdt@kline_5m", "data": {"e": "kline", "s": "BTCUSDT", "k": {
        "t": 1700000000000, "s": "BTCUSDT", "i": "5m", "o": "100", "c": "101.5", "v": "12.5", "x": False}}}
    assert parse_kline(msg) == ("BTC", "5m", 1700000000000, 100.0, 101.5, 12.5, False)
    assert parse_kline({"data": {"e": "24hrMiniTicker", "s": "BTCUSDT"}}) is None
    assert parse_kline({"data": {"e": "kline", "k": {"s": "BTCUSDT", "i": "5m"}}}) is None
    rows = [[0, "1", "1", "1", "1", "5.0", 59_999], [60_000, "1", "1", "1", "1", "7.0", 119_999], ["bad"]]
    assert closed_bars(rows, now_ms=100_000) == [(0, 5.0)]


def test_ws_message_routing(qapp):
    from crypto_ticker.config import Config
    from crypto_ticker.feed import PriceFeed
    feed = PriceFeed(Config(symbols=["BTC"]), "1m")
    quotes, klines = [], []
    feed.quote.connect(lambda *a: quotes.append(a))
    feed.kline.connect(lambda *a: klines.append(a))
    feed._handle_ws_message(json.dumps({"data": {"s": "BTCUSDT", "c": "2", "o": "1"}}), "1m")
    k = {"e": "kline", "s": "BTCUSDT", "k": {"t": 1, "s": "BTCUSDT", "o": "1", "c": "2", "v": "3", "x": True}}
    feed._handle_ws_message(json.dumps({"data": {**k, "k": {**k["k"], "i": "1m"}}}), "1m")
    feed._handle_ws_message(json.dumps({"data": {**k, "k": {**k["k"], "i": "5m"}}}), "1m")  # stale interval
    assert quotes == [("BTC", 2.0, 100.0, "binance")]
    assert klines == [("BTC", "1m", 1, 1.0, 2.0, 3.0, True)]
    assert "btcusdt@kline_1m" in feed._stream_url("1m") and "btcusdt@miniTicker" in feed._stream_url("1m")


def test_fetch_klines_uses_request_start_as_cutoff(qapp, monkeypatch):
    import crypto_ticker.feed as feed_mod
    from crypto_ticker.config import Config
    from crypto_ticker.feed import PriceFeed
    clock = {"t": 100.0}
    monkeypatch.setattr(feed_mod.time, "time", lambda: clock["t"])

    def slow_http(url):
        clock["t"] = 200.0  # response arrives after the bar closed at 150 s
        return [[0, "1", "1", "1", "1", "5", 99_999], [100_000, "1", "1", "1", "1", "1", 149_999]]
    monkeypatch.setattr(feed_mod, "http_json", slow_http)
    feed = PriceFeed(Config(symbols=["BTC"]), "1m")
    assert feed._fetch_klines("BTC", "1m") == [(0, 5.0)]
