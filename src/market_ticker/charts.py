"""Small K-line charts: data fetching (ChartFeed), live merging (ChartHub) and pure helpers.

A bar is a tuple (t, open, high, low, close, volume): t is the bar's start in epoch seconds.
Volume units only matter within one series (crypto: base asset; Taiwan: lots 張).

Sources per timeframe
- crypto: Binance /api/v3/klines for every timeframe; live ticks move the last bar between fetches.
- Taiwan intraday (1D = 5-minute, 1W = 60-minute bars): Yahoo chart API (unofficial; usually has
  no bars for today's session yet) merged with minute bars the app builds itself from the 5 s
  TWSE MIS polls. After a restart, today's own data only starts at the restart.
- Taiwan daily (1M = daily, 1Y = weekly from daily): TWSE STOCK_DAY / TPEx tradingStock, one
  request per month; finished months are cached for the session. Today's bar comes from the
  MIS day open/high/low.
"""
from __future__ import annotations

import datetime as dt
import math
import threading
import time
import urllib.error
import urllib.parse

from PySide6.QtCore import QObject, QThread, Signal

from .feed import BINANCE_KLINES, http_json
from .twstock import OFFICIAL_LIMITER, TPEX_DAY, TWSE_DAY, TZ, _f, _roc_date, month_status

TIMEFRAMES = ("1D", "1W", "1M", "1Y")
TIMEFRAME_LABELS = {"1D": "1 日", "1W": "1 週", "1M": "1 月", "1Y": "1 年"}
CHART_STYLES = ("off", "line", "candle", "area", "expand")
CHART_STYLE_LABELS = {"off": "關閉", "line": "A 每列走勢線", "candle": "B 每列迷你 K 棒",
                      "expand": "C 點選展開大圖", "area": "E 每列面積走勢"}
RETIRED_STYLES = {"hover": "expand"}  # D (hover popup) was removed; saved settings fall back to C
COLOR_MODES = ("market", "green_up", "red_up")
COLOR_MODE_LABELS = {"market": "依市場", "green_up": "全部綠漲紅跌", "red_up": "全部紅漲綠跌"}

# crypto timeframe -> (Binance interval, bar count, bar seconds)
CRYPTO_TF = {"1D": ("30m", 48, 1800), "1W": ("4h", 42, 14400), "1M": ("1d", 30, 86400),
             "1Y": ("1w", 52, 604800)}
WEEK_OFFSET = 4 * 86400  # Binance weeks start Monday 00:00 UTC; the epoch was a Thursday

YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/"
# Taiwan intraday timeframe -> (Yahoo interval, Yahoo range, bucket seconds, trading days shown)
TW_INTRADAY = {"1D": ("5m", "5d", 300, 1), "1W": ("60m", "7d", 3600, 5)}
TW_DAILY_MONTHS = {"1M": 2, "1Y": 13}
TW_1M_BARS = 22
TW_1Y_WEEKS = 52
MINUTE_DAYS_KEPT = 5
SESSION_SLOTS_5M = 270 // 5 + 1   # 09:00-13:25 bars plus the 13:30 closing print

# refresh periods (seconds) for data already shown; failures retry sooner than a full period
REFRESH = {"crypto_intraday": 120, "crypto_daily": 600, "tw_intraday": 600, "tw_daily": 1800}
RETRY_SEC = {"crypto": 60, "tw": 300}
CURRENT_MONTH_TTL = 1800
SESSION_OPEN_MIN = 9 * 60


# ---- pure helpers ------------------------------------------------------------------
def parse_binance_bars(rows) -> list[tuple]:
    out = []
    for r in rows if isinstance(rows, list) else []:
        try:
            out.append((int(r[0]) // 1000, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])))
        except (IndexError, TypeError, ValueError):
            continue
    return out


def bucket_start(ts: float, sec: int, offset: int = 0) -> int:
    return int((ts - offset) // sec * sec + offset)


def apply_tick(bars: list[tuple], ts: float, price: float, sec: int, offset: int = 0,
               limit: int | None = None) -> list[tuple]:
    """Move the last bar with a live price; open a new bar when the tick is past its end."""
    if not bars or not (price > 0):
        return bars
    start = bucket_start(ts, sec, offset)
    t, o, h, l, c, v = bars[-1]
    if start == t:
        bars = bars[:-1] + [(t, o, max(h, price), min(l, price), price, v)]
    elif start > t:
        bars = bars + [(start, price, price, price, price, 0.0)]
        if limit and len(bars) > limit:
            bars = bars[-limit:]
    return bars


def parse_yahoo(data) -> list[tuple]:
    """Yahoo v8 chart -> bars with volume in lots (shares / 1000); empty slots dropped."""
    try:
        res = data["chart"]["result"][0]
        ts = res.get("timestamp") or []
        q = res["indicators"]["quote"][0]
    except (KeyError, IndexError, TypeError):
        return []
    out = []
    for i, t in enumerate(ts):
        try:
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
            v = q["volume"][i] or 0
        except (KeyError, IndexError, TypeError):
            continue
        if None in (o, h, l, c) or min(o, h, l, c) <= 0:
            continue
        out.append((int(t), float(o), float(h), float(l), float(c), float(v) / 1000))
    return out


def _date_ts(yyyymmdd: str) -> int:
    d = dt.datetime(int(yyyymmdd[:4]), int(yyyymmdd[4:6]), int(yyyymmdd[6:8]), tzinfo=TZ)
    return int(d.timestamp())


def _daily_rows(rows, vol_div: float) -> list[tuple]:
    """[date, volume, value, open, high, low, close, ...] -> daily bars; '--' rows skipped."""
    out = []
    for r in rows or []:
        if not r or len(r) < 7:
            continue
        d = _roc_date(r[0])
        o, h, l, c, v = _f(r[3]), _f(r[4]), _f(r[5]), _f(r[6]), _f(r[1])
        if d is None or None in (o, h, l, c) or min(o, h, l, c) <= 0:
            continue
        out.append((_date_ts(d), o, h, l, c, (v or 0) / vol_div))
    return out


def parse_twse_ohlc(data) -> list[tuple] | None:
    """TWSE STOCK_DAY -> daily bars (lots); None when TWSE has no such stock/month."""
    if (data or {}).get("stat") != "OK":
        return None
    return _daily_rows(data.get("data"), 1000)


def parse_tpex_ohlc(data) -> list[tuple] | None:
    """TPEx tradingStock -> daily bars (column 1 is already lots); None when empty."""
    rows = [r for t in (data or {}).get("tables") or [] for r in t.get("data") or []]
    return _daily_rows(rows, 1) if rows else None


def tw_date(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, TZ).strftime("%Y%m%d")


def rebucket(bars: list[tuple], sec: int) -> list[tuple]:
    """Merge bars into aligned buckets (e.g. Yahoo's 13:30 closing bar into the 13:00 hour)."""
    out: dict[int, tuple] = {}
    for b in sorted(bars):
        t = bucket_start(b[0], sec)
        if t in out:
            _, o, h, l, _c, v = out[t]
            out[t] = (t, o, max(h, b[2]), min(l, b[3]), b[4], v + b[5])
        else:
            out[t] = (t, *b[1:])
    return [out[k] for k in sorted(out)]


def merge_intraday(remote: list[tuple], own: list[tuple], sec: int, days: int) -> list[tuple]:
    """Remote bars win where both exist; own bars fill the rest (today, gaps). Last `days` dates."""
    by_t = {b[0]: b for b in rebucket(remote, sec)}
    for b in rebucket(own, sec):
        by_t.setdefault(b[0], b)
    bars = [by_t[k] for k in sorted(by_t)]
    dates = sorted({tw_date(b[0]) for b in bars})[-days:]
    keep = set(dates)
    return [b for b in bars if tw_date(b[0]) in keep]


def weekly(daily: list[tuple]) -> list[tuple]:
    """Daily bars -> weekly bars keyed by the Monday of each week."""
    out: dict[int, tuple] = {}
    for b in sorted(daily):
        d = dt.datetime.fromtimestamp(b[0], TZ).date()
        monday = d - dt.timedelta(days=d.weekday())
        t = int(dt.datetime(monday.year, monday.month, monday.day, tzinfo=TZ).timestamp())
        if t in out:
            _, o, h, l, _c, v = out[t]
            out[t] = (t, o, max(h, b[2]), min(l, b[3]), b[4], v + b[5])
        else:
            out[t] = (t, *b[1:])
    return [out[k] for k in sorted(out)]


class MinuteBook:
    """Minute bars per stock built from MIS polls (price + cumulative lots)."""

    def __init__(self):
        self.bars: dict[str, dict[int, list]] = {}
        self._cum: dict[str, tuple[str, float]] = {}   # code -> (date, last cumulative lots)

    def add(self, code: str, price: float, cum_lots: float, ts: float) -> None:
        if not (price > 0):
            return
        date = tw_date(ts)
        prev = self._cum.get(code)
        dv = cum_lots - prev[1] if prev and prev[0] == date and cum_lots >= prev[1] else 0.0
        self._cum[code] = (date, cum_lots)
        book = self.bars.setdefault(code, {})
        t = bucket_start(ts, 60)
        bar = book.get(t)
        if bar is None:
            book[t] = [price, price, price, price, dv]
        else:
            bar[1], bar[2], bar[3], bar[4] = max(bar[1], price), min(bar[2], price), price, bar[4] + dv
        if len(book) > 400 * MINUTE_DAYS_KEPT:
            keep = sorted({tw_date(k) for k in book})[-MINUTE_DAYS_KEPT:]
            for k in [k for k in book if tw_date(k) not in keep]:
                del book[k]

    def has_date(self, code: str, date: str) -> bool:
        return any(tw_date(t) == date for t in self.bars.get(code, {}))

    def series(self, code: str) -> list[tuple]:
        return [(t, *v) for t, v in sorted(self.bars.get(code, {}).items())]

    def drop(self, codes: set[str]) -> None:
        for c in list(self.bars):
            if c not in codes:
                del self.bars[c]
                self._cum.pop(c, None)


# ---- network feed ------------------------------------------------------------------
class ChartFeed(QThread):
    """Fetches bars for the (key, timeframe) pairs the card currently shows."""
    bars = Signal(str, str, list)   # key ("c:BTC" / "tw:2330"), timeframe, raw bars

    def __init__(self, parent=None):
        super().__init__(parent)
        self._lock = threading.Lock()
        self._wanted: list[tuple[str, str]] = []
        self._due: dict[tuple[str, str], float] = {}     # next fetch (monotonic)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._tw_market: dict[str, str] = {}            # code -> "tse" | "otc"
        self._months: dict[tuple[str, str], tuple[float, list]] = {}  # (code, YYYYMM) -> (fetched, bars)
        self.limiter = OFFICIAL_LIMITER  # shared with TwFeed's volume history (same hosts)

    def set_wanted(self, pairs: list[tuple[str, str]]) -> None:
        with self._lock:
            old = set(self._wanted)
            self._wanted = list(dict.fromkeys(pairs))
            for p in self._wanted:
                if p not in old:
                    self._due.pop(p, None)  # newly shown: fetch now, not after an old retry delay
        self._wake.set()

    def _is_wanted(self, pair: tuple[str, str]) -> bool:
        with self._lock:
            return pair in self._wanted

    def refresh_now(self, pair: tuple[str, str]) -> None:
        with self._lock:
            self._due.pop(pair, None)
        self._wake.set()

    def stop(self, timeout_ms: int = 15000) -> bool:
        self._stop.set()
        self._wake.set()
        ok = self.wait(timeout_ms)
        if not ok:
            print("[charts] worker did not stop in time")
        return ok

    def run(self) -> None:
        while not self._stop.is_set():
            pair, wait = self._next()
            if pair is None:
                self._wake.wait(wait)
                self._wake.clear()
                continue
            key, tf = pair
            ok, rows = self._fetch(key, tf)
            if self._stop.is_set():
                return
            if ok is None:
                continue  # cancelled because the card stopped showing it: no retry delay
            kind = "crypto" if key.startswith("c:") else "tw"
            if ok:
                daily = tf in ("1M", "1Y")
                period = REFRESH[f"{kind}_{'daily' if daily else 'intraday'}"]
                self.bars.emit(key, tf, rows)
            else:
                period = RETRY_SEC[kind]
            with self._lock:
                self._due[pair] = time.monotonic() + period

    def _next(self) -> tuple[tuple[str, str] | None, float]:
        now = time.monotonic()
        with self._lock:
            wanted = list(self._wanted)
            for k in [k for k in self._due if k not in wanted]:
                del self._due[k]
            pending = [(self._due.get(p, 0.0), p) for p in wanted]
        if not pending:
            return None, 3600
        due, pair = min(pending)
        if due > now:
            return None, min(due - now, 3600)
        return pair, 0

    def _fetch(self, key: str, tf: str) -> tuple[bool | None, list]:
        """(True, bars) | (False, []) on failure | (None, []) when cancelled as no longer shown."""
        try:
            if key.startswith("c:"):
                return True, self._crypto(key[2:], tf)
            if tf in TW_INTRADAY:
                return True, self._yahoo(key[3:], tf)
            return self._tw_daily(key[3:], TW_DAILY_MONTHS[tf], lambda: self._is_wanted((key, tf)))
        except Exception as exc:  # network / format errors: retry later
            print(f"[charts] {key} {tf}: {exc!r}")
            return False, []

    def _crypto(self, symbol: str, tf: str) -> list[tuple]:
        interval, limit, _ = CRYPTO_TF[tf]
        q = urllib.parse.urlencode({"symbol": f"{symbol}USDT", "interval": interval, "limit": limit})
        return parse_binance_bars(http_json(f"{BINANCE_KLINES}?{q}"))

    def _yahoo(self, code: str, tf: str) -> list[tuple]:
        interval, rng, _, _ = TW_INTRADAY[tf]
        suffixes = {"tse": [".TW"], "otc": [".TWO"]}.get(self._tw_market.get(code), [".TW", ".TWO"])
        for sfx in suffixes:
            if self._stop.is_set():
                return []
            q = urllib.parse.urlencode({"interval": interval, "range": rng})
            try:
                data = http_json(f"{YAHOO_CHART}{code}{sfx}?{q}")
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    continue
                raise
            self._tw_market.setdefault(code, "tse" if sfx == ".TW" else "otc")
            return parse_yahoo(data)
        return []

    def _month(self, code: str, month: dt.date, current: bool) -> list[tuple] | None:
        """Daily bars of one month; finished months are cached. None = network failure."""
        ym = month.strftime("%Y%m")
        hit = self._months.get((code, ym))
        if hit and (not current or time.monotonic() - hit[0] < CURRENT_MONTH_TTL):
            return hit[1]
        markets = [self._tw_market[code]] if code in self._tw_market else ["tse", "otc"]
        got: list[tuple] = []
        for market in markets:
            if not self.limiter.wait(self._stop):
                return None
            try:
                if market == "otc":
                    q = urllib.parse.urlencode({"code": code, "date": month.strftime("%Y/%m/01"), "response": "json"})
                    data = http_json(f"{TPEX_DAY}?{q}")
                else:
                    q = urllib.parse.urlencode({"date": month.strftime("%Y%m01"), "stockNo": code, "response": "json"})
                    data = http_json(f"{TWSE_DAY}?{q}")
            except Exception as exc:
                print(f"[charts] {code} {ym}: {exc!r}")
                return None
            status = month_status(data, market)
            if status == "error":
                # Not a confirmed answer: never cache it, retry later.
                print(f"[charts] {code} {ym} bad reply: {str(data)[:120]}")
                return None
            if status == "ok":
                got = (parse_tpex_ohlc if market == "otc" else parse_twse_ohlc)(data) or []
                if current:
                    self._tw_market.setdefault(code, market)
                break
            # "empty": no such stock on this market (or no trading days): try the other one
        self._months[(code, ym)] = (time.monotonic(), got)
        return got

    def _tw_daily(self, code: str, months: int, still_wanted=lambda: True) -> tuple[bool | None, list]:
        today = dt.datetime.now(TZ).date()
        first = today.replace(day=1)
        wanted = [first]
        for _ in range(months - 1):
            wanted.append((wanted[-1] - dt.timedelta(days=1)).replace(day=1))
        bars: list[tuple] = []
        # Current month first: it also tells us the market (listed or OTC) for the older months.
        for i, m in enumerate(wanted):
            if not still_wanted():
                return None, []  # the card moved on; don't spend 13 throttled requests on it
            got = self._month(code, m, current=(i == 0))
            if got is None:
                return False, []
            bars += got
        return True, sorted(set(bars))


# ---- GUI-thread hub ----------------------------------------------------------------
class ChartHub(QObject):
    """Holds fetched bars, applies live ticks, and composes the series the card draws."""
    updated = Signal(str)  # key

    def __init__(self, feed: ChartFeed | None = None, clock=time.time, parent=None):
        super().__init__(parent)
        self.feed = feed
        self.clock = clock
        self.raw: dict[tuple[str, str], list[tuple]] = {}
        self.minutes = MinuteBook()
        self.tw_today: dict[str, tuple] = {}     # code -> latest day bar from the MIS day OHLC
        self.keys: list[str] = []      # the card's view (also the default for series())
        self.tf = "1D"
        self.views: dict[str, tuple[list[str], str]] = {}  # owner ("card", "window") -> (keys, tf)
        if feed is not None:
            feed.bars.connect(self.on_bars)

    def set_view(self, keys: list[str], tf: str, owner: str = "card") -> None:
        """What one consumer shows; the feed fetches the union of every consumer's view."""
        if tf not in TIMEFRAMES:
            tf = "1D"
        keys = list(dict.fromkeys(keys))
        self.views[owner] = (keys, tf)
        if owner == "card":
            self.keys, self.tf = keys, tf
        self._push_wanted()

    def clear_view(self, owner: str) -> None:
        if self.views.pop(owner, None) is not None:
            self._push_wanted()

    def _push_wanted(self) -> None:
        if self.feed is not None:
            pairs = [(k, tf) for keys, tf in self.views.values() for k in keys]
            self.feed.set_wanted(list(dict.fromkeys(pairs)))

    def on_bars(self, key: str, tf: str, bars: list) -> None:
        self.raw[(key, tf)] = list(bars)
        self.updated.emit(key)

    def on_crypto_tick(self, symbol: str, price: float, _change: float = 0.0, _source: str = "") -> None:
        key = f"c:{symbol}"
        now = self.clock()
        touched = False
        for tf, (_, limit, sec) in CRYPTO_TF.items():
            bars = self.raw.get((key, tf))
            if bars:
                self.raw[(key, tf)] = apply_tick(bars, now, price, sec, WEEK_OFFSET if tf == "1Y" else 0, limit)
                touched = True
        if touched:
            self.updated.emit(key)

    def on_tw_tick(self, code: str, open_: float, high: float, low: float, price: float, lots: float,
                   ts: float, state: str) -> None:
        """Every traded MIS snapshot. Session ticks build minute bars; the day OHLC is today's bar."""
        if state == "indicative" or not (price > 0):
            return
        date = tw_date(ts)
        if state == "open" or (state == "closed" and self.minutes.has_date(code, date)):
            # "closed" with today's bars already present = the 13:30 closing auction print.
            self.minutes.add(code, price, lots, ts)
        if open_ > 0 and high > 0 and low > 0:
            self.tw_today[code] = (_date_ts(date), open_, high, low, price, lots)
        self.updated.emit(f"tw:{code}")

    def forget_tw(self, codes: list[str]) -> None:
        keep = set(codes)
        self.minutes.drop(keep)
        for c in [c for c in self.tw_today if c not in keep]:
            del self.tw_today[c]

    def series(self, key: str, tf: str | None = None) -> list[tuple]:
        tf = tf or self.tf
        raw = self.raw.get((key, tf), [])
        if key.startswith("c:"):
            return raw
        code = key[3:]
        if tf in TW_INTRADAY:
            _, _, sec, days = TW_INTRADAY[tf]
            return merge_intraday(raw, self.minutes.series(code), sec, days)
        daily = {b[0]: b for b in raw}
        today = self.tw_today.get(code)
        # Official daily rows only exist once a day has closed, so they win over the MIS
        # snapshot for the same date; MIS only adds the day the history does not have yet.
        if today and today[0] not in daily and (not daily or today[0] > max(daily)):
            daily[today[0]] = today
        bars = [daily[k] for k in sorted(daily)]
        if tf == "1M":
            return bars[-TW_1M_BARS:]
        return weekly(bars)[-TW_1Y_WEEKS:]

    def slots(self, key: str, tf: str, bars: list[tuple]) -> int:
        """Fixed x-axis for a Taiwan day chart: the whole 09:00-13:30 session (+ closing print)."""
        if key.startswith("tw:") and tf == "1D":
            return SESSION_SLOTS_5M
        return 0

    def positions(self, key: str, tf: str, bars: list[tuple]) -> list[int] | None:
        """Slot index of each bar on the fixed day axis (time-based, so gaps stay gaps)."""
        if not self.slots(key, tf, bars):
            return None
        return [session_slot(b[0]) for b in bars]

    def loading(self, key: str, tf: str | None = None) -> bool:
        return (key, tf or self.tf) not in self.raw


def session_slot(ts: float) -> int:
    """5-minute slot of a bar within the 09:00-13:30 Taipei session (0 .. SESSION_SLOTS_5M-1)."""
    t = dt.datetime.fromtimestamp(ts, TZ)
    minutes = t.hour * 60 + t.minute - SESSION_OPEN_MIN
    return min(max(minutes // 5, 0), SESSION_SLOTS_5M - 1)


def hi_lo(bars: list[tuple]) -> tuple[float, float] | None:
    if not bars:
        return None
    hi = max(b[2] for b in bars)
    lo = min(b[3] for b in bars)
    return (hi, lo) if math.isfinite(hi) and math.isfinite(lo) else None
