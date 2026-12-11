"""Taiwan stocks: TWSE MIS live quotes, TWSE/TPEx daily volume history, fee-aware P&L.

Data sources (free, no key):
- live:    https://mis.twse.com.tw/stock/api/getStockInfo.jsp  (listed "tse_" and OTC "otc_"; we
           ask for both prefixes and keep whichever exists). Unofficial; polled every 5 s in
           market hours, 60 s otherwise. Volume "v" is cumulative lots (張).
- history: TWSE STOCK_DAY (listed, shares) and TPEx tradingStock (OTC, thousand shares),
           one request per stock per month; both normalised to lots.
"""
from __future__ import annotations

import datetime as dt
import math
import threading
import time
import urllib.parse
from zoneinfo import ZoneInfo

from PySide6.QtCore import QThread, Signal

from .feed import http_json

TZ = ZoneInfo("Asia/Taipei")
MIS_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
TWSE_DAY = "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY"
TPEX_DAY = "https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock"

OPEN_MIN = 9 * 60          # 09:00
CLOSE_MIN = 13 * 60 + 30   # 13:30
SESSION_MIN = CLOSE_MIN - OPEN_MIN
POLL_OPEN_SEC = 5
POLL_CLOSED_SEC = 60
HISTORY_RETRY_SEC = 1800
OFFICIAL_GAP_SEC = 2.5     # TWSE/TPEx block clients that fire too many requests at once

FEE_RATE = 0.001425
TAX_STOCK = 0.003
TAX_ETF = 0.001
# Bond ETFs (00xxxB) are exempt from securities transaction tax through this date.
BOND_ETF_TAX_FREE_UNTIL = "20261231"


class RequestLimiter:
    """Minimum gap between request starts, shared by every worker that calls one host family.

    A caller is released only when, under the lock, the last actual release is at least `gap`
    ago; after any wait (early, late or interrupted) it checks again. So a late wake-up can
    never let two requests out back to back.
    """

    def __init__(self, gap: float, clock=time.monotonic):
        self.gap = gap
        self.clock = clock
        self._lock = threading.Lock()
        self._last = -1e18  # time of the last actual release

    def wait(self, stop: threading.Event) -> bool:
        """Block until a request may start; False (and no request should be sent) when stopping."""
        while not stop.is_set():
            with self._lock:
                remaining = self._last + self.gap - self.clock()
                if remaining <= 0:
                    self._last = self.clock()
                    return True
            stop.wait(remaining)
        return False


# TWSE STOCK_DAY and TPEx tradingStock (used by TwFeed volume history and the charts).
OFFICIAL_LIMITER = RequestLimiter(OFFICIAL_GAP_SEC)


# ---- market clock ------------------------------------------------------------------
def now_tw(ts: float | None = None) -> dt.datetime:
    return dt.datetime.fromtimestamp(ts if ts is not None else time.time(), TZ)


def in_session(t: dt.datetime) -> bool:
    """Weekday 09:00-13:30 (holidays are detected from the quote date instead)."""
    m = t.hour * 60 + t.minute
    return t.weekday() < 5 and OPEN_MIN <= m < CLOSE_MIN


def session_elapsed_min(t: dt.datetime) -> float:
    m = t.hour * 60 + t.minute + t.second / 60
    return min(max(m - OPEN_MIN, 0.0), SESSION_MIN)


def poll_interval(t: dt.datetime) -> int:
    m = t.hour * 60 + t.minute
    busy = t.weekday() < 5 and OPEN_MIN - 5 <= m <= CLOSE_MIN + 5
    return POLL_OPEN_SEC if busy else POLL_CLOSED_SEC


# ---- parsing -----------------------------------------------------------------------
def _f(v) -> float | None:
    try:
        x = float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def parse_mis(data: dict, last_price: dict[str, tuple[str, float]]) -> list[dict]:
    """MIS response -> [{code, name, market, price, prev_close, volume, ts, date, traded}].

    traded=False means no trade price is known yet (best bid / previous close shown instead);
    such prices are for display only and must not trigger alerts.
    """
    out = []
    for m in (data or {}).get("msgArray") or []:
        code = m.get("c")
        if not code:
            continue  # the prefix (tse/otc) that does not exist comes back empty
        prev = _f(m.get("y"))
        price = _f(m.get("z"))  # "-" when no trade in this snapshot
        traded = price is not None and price > 0
        day = str(m.get("d") or "")
        earlier = last_price.get(code)
        if not traded and earlier and day and earlier[0] == day:
            price, traded = earlier[1], True  # earlier trade of the same session (never yesterday's)
        if not traded:
            bid = _f(str(m.get("b") or "").split("_")[0])
            price = bid if bid and bid > 0 else prev
        if price is None or prev is None or prev <= 0:
            continue
        ts = _f(m.get("tlong"))
        out.append({
            "code": code,
            "name": str(m.get("n") or code),
            "market": "otc" if m.get("ex") == "otc" else "tse",
            "price": price,
            "prev_close": prev,
            "volume": _f(m.get("v")) or 0.0,
            "ts": ts / 1000 if ts else time.time(),
            "date": str(m.get("d") or ""),
            "traded": traded,
            # day open/high/low ("-" before the first trade -> 0)
            "open": _f(m.get("o")) or 0.0,
            "high": _f(m.get("h")) or 0.0,
            "low": _f(m.get("l")) or 0.0,
        })
    return out


def _roc_date(s: str) -> str | None:
    """'115/12/10' -> '20261210'."""
    try:
        y, m, d = (int(x) for x in str(s).strip().split("/"))
        return f"{y + 1911:04d}{m:02d}{d:02d}"
    except ValueError:
        return None


def parse_twse_day(data: dict) -> list[tuple[str, float]]:
    """TWSE STOCK_DAY -> [(YYYYMMDD, lots)]; column 1 is shares."""
    if (data or {}).get("stat") != "OK":
        return []
    out = []
    for row in data.get("data") or []:
        date, shares = _roc_date(row[0]) if row else None, _f(row[1]) if len(row) > 1 else None
        if date and shares is not None:
            out.append((date, shares / 1000))
    return out


def month_status(data, market: str) -> str:
    """Classify a TWSE/TPEx monthly reply: "ok", "empty" (valid, no trading days) or "error"."""
    if not isinstance(data, dict):
        return "error"
    if market == "otc":
        tables = data.get("tables")
        if str(data.get("stat", "")).lower() != "ok" or not isinstance(tables, list):
            return "error"
        rows = [r for t in tables if isinstance(t, dict) for r in t.get("data") or []]
        return "ok" if rows else "empty"
    stat = str(data.get("stat", ""))
    if stat == "OK":
        return "ok" if data.get("data") else "empty"
    return "empty" if "沒有符合條件" in stat else "error"


def parse_tpex_day(data: dict) -> list[tuple[str, float]]:
    """TPEx tradingStock -> [(YYYYMMDD, lots)]; column 1 is thousand shares (= lots)."""
    out = []
    for table in (data or {}).get("tables") or []:
        for row in table.get("data") or []:
            date, lots = _roc_date(row[0]) if row else None, _f(row[1]) if len(row) > 1 else None
            if date and lots is not None:
                out.append((date, lots))
    return out


# ---- P&L with fees and tax ---------------------------------------------------------
def tax_rate(code: str, day: str | None = None) -> float:
    """Seller's securities transaction tax. day = YYYYMMDD (default: today in Taipei)."""
    if code.startswith("00"):
        if code.endswith("B") and (day or now_tw().strftime("%Y%m%d")) <= BOND_ETF_TAX_FREE_UNTIL:
            return 0.0
        return TAX_ETF
    return TAX_STOCK


def broker_fee(amount: float, discount: float, fee_min: float) -> float:
    if amount <= 0:
        return 0.0
    return max(float(fee_min), math.floor(amount * FEE_RATE * discount))


def tw_position_pnl(pos: dict, price: float, discount: float = 1.0, fee_min: float = 20) -> dict:
    """Net unrealised P&L in TWD if the position were closed at `price`.

    long  (現股/融資): pay buy fee at entry; sell fee + securities tax at `price`.
    short (融券):      sell fee + tax at entry; buy-back fee at `price`.
    roe is relative to own capital (entry cost / leverage).
    """
    entry, qty, lev = pos["entry"], pos["qty"], pos.get("leverage") or 1
    tax = tax_rate(pos["symbol"])
    open_amt, close_amt = entry * qty, price * qty
    if pos["side"] == "long":
        gross = close_amt - open_amt
        costs = (broker_fee(open_amt, discount, fee_min) + broker_fee(close_amt, discount, fee_min)
                 + math.floor(close_amt * tax))
    else:
        gross = open_amt - close_amt
        costs = (broker_fee(open_amt, discount, fee_min) + math.floor(open_amt * tax)
                 + broker_fee(close_amt, discount, fee_min))
    pnl = gross - costs
    margin = open_amt / lev
    return {
        "pnl": pnl,
        "gross": gross,
        "costs": costs,
        "move_pct": (price - entry) / entry * 100,
        "pnl_pct": pnl / open_amt * 100 if open_amt else 0.0,
        "roe": pnl / margin * 100 if margin else 0.0,
        "margin": margin,
        "notional": close_amt,
    }


def projected_volume(volume: float, t: dt.datetime) -> float | None:
    """Linear full-day projection of cumulative volume; None before the open."""
    elapsed = session_elapsed_min(t)
    return volume * SESSION_MIN / elapsed if elapsed > 0 else None


# ---- feed --------------------------------------------------------------------------
class TwFeed(QThread):
    quote = Signal(str, str, float, float, float, float, str)  # code, name, price, prev, lots, ts, state
    history = Signal(str, str, list)                            # code, for-date, [(YYYYMMDD, lots)] before it
    unknown = Signal(list)                                      # codes MIS did not recognise
    # traded snapshots only, for charts: code, day open, high, low, price, lots, ts, state
    tick = Signal(str, float, float, float, float, float, float, str)
    status = Signal(str)                                        # "ok" | "error" | "idle"

    def __init__(self, symbols: list[str], parent=None):
        super().__init__(parent)
        self._lock = threading.Lock()
        self._symbols = list(symbols)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._last_price: dict[str, tuple[str, float]] = {}  # code -> (trade date, last trade)
        self._market: dict[str, str] = {}
        self._history_day: dict[str, str] = {}      # code -> date history was fetched for
        self._history_fail: dict[str, float] = {}   # code -> monotonic time of last failure
        self._last_mis = -1e18                        # monotonic time of the last MIS request

    def set_symbols(self, symbols: list[str]) -> None:
        with self._lock:
            self._symbols = list(symbols)
        self._wake.set()

    def symbols(self) -> list[str]:
        with self._lock:
            return list(self._symbols)

    def stop(self, timeout_ms: int = 15000) -> bool:
        self._stop.set()
        self._wake.set()
        ok = self.wait(timeout_ms)
        if not ok:
            print("[tw] worker did not stop in time")
        return ok

    def _sleep(self, sec: float) -> bool:
        """Sleep until timeout, a symbol change, or stop. False when stopping."""
        self._wake.wait(sec)
        self._wake.clear()
        return not self._stop.is_set()

    def run(self) -> None:
        while not self._stop.is_set():
            syms = self.symbols()
            if syms:
                # Never hit MIS faster than POLL_OPEN_SEC, even when woken (repeatedly) by
                # symbol changes: recompute the remaining gap after every wake-up.
                while (gap := POLL_OPEN_SEC - (time.monotonic() - self._last_mis)) > 0:
                    if not self._sleep(gap):
                        return
                syms = self.symbols()
                self._last_mis = time.monotonic()
                self._poll(syms)
                self._fetch_one_history(syms)
            else:
                self.status.emit("idle")
            if not self._sleep(poll_interval(now_tw())):
                return

    def _poll(self, syms: list[str]) -> None:
        ex = "|".join(f"tse_{c}.tw|otc_{c}.tw" for c in syms)
        q = urllib.parse.urlencode({"ex_ch": ex, "json": 1, "delay": 0}, safe="|_.")
        try:
            data = http_json(f"{MIS_URL}?{q}")
        except Exception as exc:
            print(f"[tw/mis] {exc!r}")
            self.status.emit("error")
            return
        rows = parse_mis(data, self._last_price)
        t = now_tw()
        seen = set()
        for r in rows:
            seen.add(r["code"])
            if r["traded"] and r["date"]:
                self._last_price[r["code"]] = (r["date"], r["price"])
            self._market[r["code"]] = r["market"]
            if not r["traded"]:
                state = "indicative"
            else:
                state = "open" if in_session(t) and r["date"] == t.strftime("%Y%m%d") else "closed"
            self.quote.emit(r["code"], r["name"], r["price"], r["prev_close"], r["volume"], r["ts"], state)
            if r["traded"]:
                self.tick.emit(r["code"], r["open"], r["high"], r["low"], r["price"], r["volume"], r["ts"], state)
        missing = [c for c in syms if c not in seen]
        if missing and (data or {}).get("rtmessage") == "OK":
            self.unknown.emit(missing)
        self.status.emit("ok")

    def _fetch_one_history(self, syms: list[str]) -> None:
        """At most one stock per poll cycle, so history downloads never stall live quotes."""
        today = now_tw().strftime("%Y%m%d")
        for code in syms:
            if self._stop.is_set() or code not in self.symbols():
                return
            market = self._market.get(code)
            if market is None or self._history_day.get(code) == today:
                continue
            if time.monotonic() - self._history_fail.get(code, -1e18) < HISTORY_RETRY_SEC:
                continue
            rows = self._fetch_history(code, market, today)
            if rows:
                self._history_day[code] = today
                self.history.emit(code, today, rows)
            else:
                self._history_fail[code] = time.monotonic()
            return

    def _fetch_history(self, code: str, market: str, today: str) -> list[tuple[str, float]]:
        first = dt.date(int(today[:4]), int(today[4:6]), 1)
        prev = (first - dt.timedelta(days=1)).replace(day=1)
        rows: dict[str, float] = {}
        for month in (prev, first):
            # Shared with the charts' monthly requests to the same hosts.
            if not OFFICIAL_LIMITER.wait(self._stop):
                return []
            try:
                if market == "otc":
                    q = urllib.parse.urlencode({"code": code, "date": month.strftime("%Y/%m/01"), "response": "json"})
                    data = http_json(f"{TPEX_DAY}?{q}")
                    got = parse_tpex_day(data)
                else:
                    q = urllib.parse.urlencode({"date": month.strftime("%Y%m01"), "stockNo": code, "response": "json"})
                    data = http_json(f"{TWSE_DAY}?{q}")
                    got = parse_twse_day(data)
            except Exception as exc:
                print(f"[tw/history] {code} {month:%Y-%m} {exc!r}")
                return []
            if month_status(data, market) == "error":
                # A failed month must not be passed off as "history up to yesterday": retry later.
                print(f"[tw/history] {code} {month:%Y-%m} bad reply: {str(data)[:120]}")
                return []
            rows.update(got)
        return sorted((d, v) for d, v in rows.items() if d < today)[-40:]
