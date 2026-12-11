"""Price feed: Binance WebSocket (live) + CoinGecko REST (fallback) + USDT/TWD rate.

Runs its own asyncio loop on a QThread and reports through Qt signals, which are
delivered to the GUI thread via queued connections.
"""
from __future__ import annotations

import asyncio
import json
import random
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import websockets
from PySide6.QtCore import QThread, Signal

from .config import Config

BINANCE_WS = "wss://stream.binance.com:9443/stream?streams="
COINGECKO_PRICE = "https://api.coingecko.com/api/v3/simple/price"
MAX_USDTTWD = "https://max-api.maicoin.com/api/v2/tickers/usdttwd"
BINANCE_KLINES = "https://api.binance.com/api/v3/klines"
USER_AGENT = "crypto-ticker/0.1"

GECKO_POLL_SEC = 30
HTTP_TIMEOUT = 6.0


def http_json(url: str, timeout: float = HTTP_TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_mini_ticker(msg: dict) -> tuple[str, float, float] | None:
    """Binance combined-stream miniTicker -> (symbol, last, 24h change %)."""
    data = msg.get("data", msg)
    pair = str(data.get("s", ""))
    if not pair.endswith("USDT"):
        return None
    try:
        last = float(data["c"])
        open_ = float(data["o"])
    except (KeyError, TypeError, ValueError):
        return None
    change = (last - open_) / open_ * 100 if open_ else 0.0
    return pair[: -len("USDT")], last, change


def parse_kline(msg: dict) -> tuple[str, str, int, float, float, float, bool] | None:
    """Binance kline event -> (symbol, interval, open_time_ms, open, close, base volume, closed)."""
    data = msg.get("data", msg)
    if data.get("e") != "kline":
        return None
    k = data.get("k") or {}
    pair = str(k.get("s") or data.get("s") or "")
    if not pair.endswith("USDT"):
        return None
    try:
        return (pair[: -len("USDT")], str(k["i"]), int(k["t"]), float(k["o"]), float(k["c"]),
                float(k["v"]), bool(k["x"]))
    except (KeyError, TypeError, ValueError):
        return None


def closed_bars(rows: list, now_ms: int) -> list[tuple[int, float]]:
    """REST /klines rows -> [(open_time_ms, base volume)] for bars that have closed."""
    out = []
    for r in rows:
        try:
            if int(r[6]) < now_ms:
                out.append((int(r[0]), float(r[5])))
        except (IndexError, TypeError, ValueError):
            continue
    return out


def usd_to_usdt(price_usd: float, change_usd: float, tether_usd: float, tether_change: float) -> tuple[float, float]:
    """Re-base a CoinGecko USD quote (and its 24h %) onto USDT."""
    price = price_usd / tether_usd
    change = ((1 + change_usd / 100) / (1 + tether_change / 100) - 1) * 100
    return price, change


class PriceFeed(QThread):
    quote = Signal(str, float, float, str)  # symbol, price (USDT), 24h change %, source
    fx = Signal(float, str)                 # USDT->TWD rate, source
    status = Signal(str)                    # "connecting" | "live" | "fallback" | "offline"
    kline = Signal(str, str, object, float, float, float, bool)  # see parse_kline
    kline_history = Signal(str, str, list)  # symbol, interval, [(open_time_ms, volume)]

    def __init__(self, cfg: Config, kline_interval: str = "5m", parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._interval = kline_interval
        self._reconnect: asyncio.Event | None = None
        # Thread-safe stop request; survives a stop() that arrives before run() set up its loop.
        self._stop_requested = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._started = 0.0
        self._last_ws_msg = 0.0
        self._last_seen: dict[str, float] = {}  # symbol -> monotonic time of last live tick
        self._status = ""

    # ---- thread entry -------------------------------------------------
    def run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._stop = asyncio.Event()
        self._reconnect = asyncio.Event()
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="crypto-io")
        # Also route the loop's own blocking work (websockets' DNS getaddrinfo) here,
        # so the join below covers it and stop() only reports True once it is done.
        loop.set_default_executor(self._executor)
        self._started = time.monotonic()
        self._loop = loop  # publish last: stop() only schedules on a fully set-up loop
        if self._stop_requested.is_set():
            self._stop.set()
        try:
            loop.run_until_complete(self._main())
        finally:
            # Join HTTP and DNS workers so nothing outlives the thread.
            self._executor.shutdown(wait=True, cancel_futures=True)
            loop.close()

    def stop(self, timeout_ms: int = 15000) -> bool:
        """Request shutdown and wait; returns True once the thread has fully finished."""
        self._stop_requested.set()
        loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._stop.set)
            except RuntimeError:  # loop already closed
                pass
        finished = self.wait(timeout_ms)
        if not finished:
            print("[feed] worker did not stop in time")
        return finished

    def set_kline_interval(self, interval: str) -> None:
        """Switch the kline stream (thread-safe); reconnects the WebSocket."""
        if interval == self._interval:
            return
        self._interval = interval
        loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._reconnect.set)
            except RuntimeError:
                pass

    async def _main(self) -> None:
        tasks = [
            asyncio.create_task(self._binance_loop()),
            asyncio.create_task(self._fallback_loop()),
            asyncio.create_task(self._fx_loop()),
        ]
        await self._stop.wait()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _set_status(self, s: str) -> None:
        if s != self._status:
            self._status = s
            self.status.emit(s)

    async def _sleep(self, sec: float) -> bool:
        """Sleep unless stopping; returns False when asked to stop."""
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=sec)
            return False
        except asyncio.TimeoutError:
            return True

    async def _blocking(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn, *args)

    # ---- Binance WebSocket ----------------------------------------------
    def _stream_url(self, interval: str) -> str:
        streams = []
        for s in self.cfg.symbols:
            streams += [f"{s.lower()}usdt@miniTicker", f"{s.lower()}usdt@kline_{interval}"]
        return BINANCE_WS + "/".join(streams)

    def _handle_ws_message(self, raw, interval: str) -> None:
        msg = json.loads(raw)
        parsed = parse_mini_ticker(msg)
        if parsed:
            now = time.monotonic()
            self._last_ws_msg = now
            self._last_seen[parsed[0]] = now
            self._set_status("live")
            self.quote.emit(*parsed, "binance")
            return
        k = parse_kline(msg)
        if k and k[1] == interval:
            self.kline.emit(*k)

    async def _read_ws(self, ws, interval: str) -> None:
        async for raw in ws:
            self._handle_ws_message(raw, interval)

    async def _binance_loop(self) -> None:
        backoff = 1.0
        self._set_status("connecting")
        while not self._stop.is_set():
            interval = self._interval
            self._reconnect.clear()
            switched = False
            try:
                async with websockets.connect(
                    self._stream_url(interval), ping_interval=20, ping_timeout=20, open_timeout=15, close_timeout=1
                ) as ws:
                    backoff = 1.0
                    # Fill volume history (and any gap left by a disconnect) for this interval.
                    seed = asyncio.create_task(self._seed_klines(interval))
                    reader = asyncio.create_task(self._read_ws(ws, interval))
                    switch = asyncio.create_task(self._reconnect.wait())
                    try:
                        done, _ = await asyncio.wait({reader, switch}, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for t in (reader, switch, seed):
                            t.cancel()
                        await asyncio.gather(reader, switch, seed, return_exceptions=True)
                    if switch in done:
                        switched = True
                    else:
                        reader.result()  # re-raise the reader's error, if any
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # network errors, handshake failures, bad JSON
                print(f"[binance] disconnected: {exc!r}; retry in {backoff:.0f}s")
            if switched:
                print(f"[binance] kline interval -> {self._interval}; reconnecting")
                continue
            if not await self._sleep(backoff + random.uniform(0, 1)):
                return
            backoff = min(backoff * 2, 60.0)

    async def _seed_klines(self, interval: str) -> None:
        for sym in self.cfg.symbols:
            if self._stop.is_set() or interval != self._interval:
                return
            bars = await self._blocking(self._fetch_klines, sym, interval)
            if bars and interval == self._interval:
                self.kline_history.emit(sym, interval, bars)

    def _fetch_klines(self, symbol: str, interval: str) -> list[tuple[int, float]]:
        if self._stop_requested.is_set():
            return []
        q = urllib.parse.urlencode({"symbol": f"{symbol}USDT", "interval": interval, "limit": 100})
        # Bars count as closed only if they closed before we asked: the response may be a
        # snapshot taken before a bar closed even if it arrives after.
        asked_ms = int(time.time() * 1000)
        try:
            rows = http_json(f"{BINANCE_KLINES}?{q}")
        except Exception as exc:
            print(f"[binance/klines] {symbol} {exc!r}")
            return []
        return closed_bars(rows if isinstance(rows, list) else [], asked_ms)

    # ---- CoinGecko fallback -------------------------------------------
    def _stale_symbols(self) -> list[str]:
        """Symbols with no live tick within fallback_after_sec (whole stream or a single pair)."""
        now = time.monotonic()
        limit = self.cfg.fallback_after_sec
        return [s for s in self.cfg.symbols if now - self._last_seen.get(s, self._started) > limit]

    async def _fallback_loop(self) -> None:
        while not self._stop.is_set():
            stale = self._stale_symbols()
            if stale:
                ok = await self._blocking(self._poll_gecko, stale)
                # Status describes the stream as a whole: only leave "live" if it is fully silent.
                if time.monotonic() - (self._last_ws_msg or self._started) > self.cfg.fallback_after_sec:
                    self._set_status("fallback" if ok else "offline")
                wait = GECKO_POLL_SEC
            else:
                wait = 2
            if not await self._sleep(wait):
                return

    def _poll_gecko(self, symbols: list[str]) -> bool:
        if self._stop_requested.is_set():
            return False
        ids = {self.cfg.gecko_id(s): s for s in symbols if self.cfg.gecko_id(s)}
        if not ids:
            return False
        q = urllib.parse.urlencode({
            "ids": ",".join([*ids, "tether"]),
            "vs_currencies": "usd",
            "include_24hr_change": "true",
        })
        try:
            data = http_json(f"{COINGECKO_PRICE}?{q}")
        except Exception as exc:
            print(f"[coingecko] {exc!r}")
            return False
        tether = data.get("tether") or {}
        tether_usd = tether.get("usd")
        if not isinstance(tether_usd, (int, float)) or tether_usd <= 0:
            print("[coingecko] missing tether/usd; cannot convert to USDT")
            return False
        tether_change = float(tether.get("usd_24h_change") or 0.0)
        got = False
        for gid, sym in ids.items():
            row = data.get(gid) or {}
            if isinstance(row.get("usd"), (int, float)):
                price, change = usd_to_usdt(
                    float(row["usd"]), float(row.get("usd_24h_change") or 0.0), float(tether_usd), tether_change
                )
                self.quote.emit(sym, price, change, "coingecko")
                got = True
        return got

    # ---- USDT/TWD -------------------------------------------------------
    async def _fx_loop(self) -> None:
        while not self._stop.is_set():
            ok = await self._blocking(self._poll_fx)
            if not await self._sleep(self.cfg.fx_refresh_sec if ok else 30):
                return

    def _poll_fx(self) -> bool:
        if self._stop_requested.is_set():
            return False
        try:
            rate = float(http_json(MAX_USDTTWD)["last"])
            if rate > 0:
                self.fx.emit(rate, "max")
                return True
        except Exception as exc:
            print(f"[fx/max] {exc!r}")
        if self._stop_requested.is_set():
            return False
        try:
            rate = float(http_json(f"{COINGECKO_PRICE}?ids=tether&vs_currencies=twd")["tether"]["twd"])
            if rate > 0:
                self.fx.emit(rate, "coingecko")
                return True
        except Exception as exc:
            print(f"[fx/coingecko] {exc!r}")
        return False
