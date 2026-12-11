"""Latest prices plus formatting and the JSON snapshot read by the GNOME extension."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from .alerts import fmt_qty, position_pnl
from .config import atomic_write, runtime_dir
from .twstock import tw_position_pnl

# A Taiwan quote not refreshed for this long is shown as stale (polled every 5-60 s).
TW_STALE_SEC = 180

# A coin with no update for this long is shown as stale (live ticks ~1 s, fallback every 30 s).
QUOTE_STALE_SEC = 90


@dataclass
class Quote:
    price: float   # in USDT
    change: float  # 24h %
    source: str
    ts: float

    def is_stale(self, now: float | None = None) -> bool:
        return (now or time.time()) - self.ts > QUOTE_STALE_SEC


def format_price(value: float, currency: str) -> str:
    if currency == "TWD":
        if value >= 1000:
            return f"{value:,.0f}"
        if value >= 1:
            return f"{value:,.2f}"
        return f"{value:.4g}"
    if value >= 1000:
        return f"{value:,.1f}"
    if value >= 1:
        return f"{value:,.2f}"
    return f"{value:.4g}"


def format_change(change: float) -> str:
    arrow = "▲" if change > 0 else "▼" if change < 0 else "•"
    return f"{arrow} {abs(change):.2f}%"


def format_tw_price(value: float) -> str:
    return f"{value:,.0f}" if value >= 1000 else f"{value:,.2f}"


def format_signed(value: float, currency: str) -> str:
    sign = "+" if value > 0 else "-" if value < 0 else ""
    return sign + format_price(abs(value), currency)


class PriceStore(QObject):
    changed = Signal(str)  # symbol ("" = fx / status / currency changed)
    accepted = Signal(str, float, float, str)  # quotes that passed the staleness filter (feeds alerts)

    def __init__(self, symbols: list[str], snapshot_path: Path | None = None, parent=None):
        super().__init__(parent)
        self.symbols = list(symbols)
        self.quotes: dict[str, Quote] = {}
        self.fx_rate: float | None = None
        self.fx_source = ""
        self.status = "connecting"
        self.currency = "USDT"
        self.positions: list[dict] = []
        # Taiwan stocks
        self.tw_symbols: list[str] = []
        self.tw_quotes: dict[str, dict] = {}
        self.tw_positions: list[dict] = []
        self.tw_fee_discount = 1.0
        self.tw_fee_min = 20.0
        self.tw_vol_days = 5
        self.tw_unknown: set[str] = set()
        self.tw_volume_view = None  # callable(code, volume, ts, n) -> dict, set by main
        self.snapshot_path = snapshot_path or runtime_dir() / "prices.json"
        self._dirty = True
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._flush)
        self._timer.start(1000)

    # ---- slots fed by PriceFeed ------------------------------------------
    def on_quote(self, symbol: str, price: float, change: float, source: str) -> None:
        if symbol not in self.symbols:
            return
        # Ignore stale fallback data once the live stream has a fresh value.
        cur = self.quotes.get(symbol)
        if source != "binance" and cur and cur.source == "binance" and time.time() - cur.ts < 10:
            return
        self.quotes[symbol] = Quote(price, change, source, time.time())
        self._dirty = True
        self.changed.emit(symbol)
        self.accepted.emit(symbol, price, change, source)

    def on_fx(self, rate: float, source: str) -> None:
        self.fx_rate, self.fx_source = rate, source
        self._dirty = True
        self.changed.emit("")

    def on_status(self, status: str) -> None:
        self.status = status
        self._dirty = True
        self.changed.emit("")

    def set_positions(self, positions: list[dict]) -> None:
        self.positions = [dict(p) for p in positions]
        self._dirty = True
        self.changed.emit("")

    # ---- Taiwan stocks -------------------------------------------------------
    def set_tw(self, cfg: dict) -> None:
        self.tw_symbols = list(cfg["symbols"])
        self.tw_fee_discount = cfg["fee_discount"]
        self.tw_fee_min = cfg["fee_min"]
        self.tw_vol_days = cfg["vol_days"]
        self.tw_unknown &= set(self.tw_symbols)
        self._dirty = True
        self.changed.emit("")

    def set_tw_positions(self, positions: list[dict]) -> None:
        self.tw_positions = [dict(p) for p in positions]
        self._dirty = True
        self.changed.emit("")

    def on_tw_quote(self, code: str, name: str, price: float, prev_close: float, volume: float,
                    ts: float, state: str) -> None:
        self.tw_quotes[code] = {"name": name, "price": price, "prev_close": prev_close, "volume": volume,
                                "ts": ts, "state": state, "received": time.time()}
        self.tw_unknown.discard(code)
        self._dirty = True
        self.changed.emit(f"tw:{code}")

    def on_tw_unknown(self, codes: list) -> None:
        self.tw_unknown |= set(codes) & set(self.tw_symbols)
        self._dirty = True
        self.changed.emit("")

    def tw_stale(self, q: dict) -> bool:
        return time.time() - q["received"] > TW_STALE_SEC

    def tw_display(self, code: str) -> tuple[str, str, str, float, bool] | None:
        """(name, price, change text, change %, stale) for the card."""
        q = self.tw_quotes.get(code)
        if not q:
            return None
        chg = (q["price"] - q["prev_close"]) / q["prev_close"] * 100
        return q["name"], format_tw_price(q["price"]), format_change(chg), chg, self.tw_stale(q)

    def tw_state(self) -> str:
        states = {q["state"] for c, q in self.tw_quotes.items() if c in self.tw_symbols}
        return "open" if "open" in states else "closed"

    def tw_position_view(self, pos: dict) -> dict:
        q = self.tw_quotes.get(pos["symbol"])
        view = {k: pos[k] for k in ("id", "symbol", "side", "entry", "qty", "leverage", "tp_pct", "sl_pct", "note")}
        view["name"] = q["name"] if q else ""
        if not q:
            view.update(price=None, stale=True)
            return view
        r = tw_position_pnl(pos, q["price"], self.tw_fee_discount, self.tw_fee_min)
        view.update(price=q["price"], stale=self.tw_stale(q), **r)
        return view

    def tw_position_rows(self, code: str) -> list[tuple[str, str, float | None, bool]]:
        rows = []
        for pos in self.tw_positions:
            if pos["symbol"] != code:
                continue
            v = self.tw_position_view(pos)
            side = "多" if pos["side"] == "long" else "空"
            lev = f" {pos['leverage']:g}x" if pos["leverage"] != 1 else ""
            lots = pos["qty"] / 1000
            qty = f"{lots:g}張" if pos["qty"] % 1000 == 0 else f"{pos['qty']:,}股"
            left = f"{side}{lev} {qty} @ {format_tw_price(pos['entry'])}"
            if v.get("price") is None:
                rows.append((left, "—", None, True))
                continue
            right = f"{format_signed(v['pnl'], 'TWD')} ({v['roe']:+.2f}%)"
            rows.append((left, right, v["pnl"], v["stale"]))
        return rows

    def tw_snapshot(self) -> dict:
        quotes = []
        for c in self.tw_symbols:
            q = self.tw_quotes.get(c)
            if not q:
                continue
            vol = (self.tw_volume_view(c, q["volume"], q["ts"], self.tw_vol_days)
                   if self.tw_volume_view else {})
            quotes.append({
                "code": c, "name": q["name"], "price": q["price"], "prev_close": q["prev_close"],
                "change": (q["price"] - q["prev_close"]) / q["prev_close"] * 100,
                "volume": q["volume"], "ts": q["ts"], "state": q["state"], "stale": self.tw_stale(q),
                "vol_avg": vol.get("avg"), "vol_projected": vol.get("projected"), "vol_ratio": vol.get("ratio"),
            })
        return {
            "symbols": list(self.tw_symbols),
            "state": self.tw_state(),
            "quotes": quotes,
            "unknown": sorted(self.tw_unknown),
            "positions": [self.tw_position_view(p) for p in self.tw_positions],
            "fee_discount": self.tw_fee_discount,
            "fee_min": self.tw_fee_min,
            "vol_days": self.tw_vol_days,
        }

    def set_currency(self, currency: str) -> None:
        self.currency = currency
        self._dirty = True
        self.changed.emit("")

    # ---- views -------------------------------------------------------------
    def effective_currency(self) -> str:
        """TWD needs a rate; show USDT until one has arrived."""
        return "TWD" if self.currency == "TWD" and self.fx_rate else "USDT"

    def display(self, symbol: str) -> tuple[str, str, float, bool] | None:
        q = self.quotes.get(symbol)
        if not q:
            return None
        cur = self.effective_currency()
        value = q.price * self.fx_rate if cur == "TWD" else q.price
        return format_price(value, cur), format_change(q.change), q.change, q.is_stale()

    def position_view(self, pos: dict) -> dict:
        """P&L for one position at the latest price; amounts in USDT and (if known) TWD."""
        q = self.quotes.get(pos["symbol"])
        view = {k: pos[k] for k in ("id", "symbol", "side", "entry", "qty", "leverage", "tp_pct", "sl_pct", "note")}
        if not q:
            view.update(price=None, stale=True)
            return view
        r = position_pnl(pos, q.price)
        view.update(price=q.price, stale=q.is_stale(), **r)
        view["pnl_twd"] = r["pnl"] * self.fx_rate if self.fx_rate else None
        return view

    def position_rows(self, symbol: str) -> list[tuple[str, str, float | None, bool]]:
        """Card lines for positions on `symbol`: (left text, right text, pnl, stale)."""
        cur = self.effective_currency()
        rate = self.fx_rate if cur == "TWD" else 1.0
        rows = []
        for pos in self.positions:
            if pos["symbol"] != symbol:
                continue
            v = self.position_view(pos)
            side = "多" if pos["side"] == "long" else "空"
            lev = f" {pos['leverage']:g}x" if pos["leverage"] != 1 else ""
            left = f"{side}{lev} {fmt_qty(pos['qty'])} @ {format_price(pos['entry'] * rate, cur)}"
            if v.get("price") is None:
                rows.append((left, "—", None, True))
                continue
            pct = v["roe"]
            right = f"{format_signed(v['pnl'] * rate, cur)} ({pct:+.2f}%)"
            rows.append((left, right, v["pnl"], v["stale"]))
        return rows

    def snapshot(self) -> dict:
        coins = []
        for s in self.symbols:
            q = self.quotes.get(s)
            if not q:
                continue
            coins.append({
                "symbol": s,
                "usdt": q.price,
                "twd": q.price * self.fx_rate if self.fx_rate else None,
                "change": q.change,
                "source": q.source,
                "ts": q.ts,
                "stale": q.is_stale(),
            })
        return {
            "updated": time.time(),
            "status": self.status,
            "currency": self.effective_currency(),
            "fx": {"rate": self.fx_rate, "source": self.fx_source},
            "coins": coins,
            "positions": [self.position_view(p) for p in self.positions],
            "tw": self.tw_snapshot(),
        }

    def _flush(self) -> None:
        # Rewrite at least every 5 s so readers can use "updated" as a heartbeat.
        if not self._dirty and time.time() - getattr(self, "_last_flush", 0) < 5:
            return
        try:
            atomic_write(self.snapshot_path, json.dumps(self.snapshot(), ensure_ascii=False))
            self._dirty = False
            self._last_flush = time.time()
        except OSError as exc:
            print(f"[store] snapshot write failed: {exc}")
