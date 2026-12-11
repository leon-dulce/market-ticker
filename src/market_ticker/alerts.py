"""Position P&L maths and the alert engine (price / P&L / fast move / volume spike).

The engine runs on the GUI thread. It reads settings through SettingsStore and
reports alerts through the `fired` signal; a Notifier turns them into desktop
notifications.
"""
from __future__ import annotations

import shutil
import time
from collections import deque

from PySide6.QtCore import QObject, QProcess, Signal

from .settings import INTERVAL_MS, SettingsStore
from .twstock import now_tw, projected_volume, session_elapsed_min, tw_position_pnl


# ---- P&L -----------------------------------------------------------------------
def position_pnl(pos: dict, price: float) -> dict:
    """Unrealised P&L for a position at `price` (all amounts in USDT).

    move_pct: price change since entry (direction-agnostic, + = price went up)
    pnl_pct:  P&L relative to notional at entry (move_pct with the side's sign)
    roe:      P&L relative to margin (= pnl_pct x leverage)
    """
    entry, qty, lev = pos["entry"], pos["qty"], pos.get("leverage") or 1
    sign = 1 if pos["side"] == "long" else -1
    pnl = (price - entry) * qty * sign
    move_pct = (price - entry) / entry * 100
    pnl_pct = move_pct * sign
    margin = entry * qty / lev
    return {
        "pnl": pnl,
        "move_pct": move_pct,
        "pnl_pct": pnl_pct,
        "roe": pnl / margin * 100 if margin else 0.0,
        "margin": margin,
        "notional": price * qty,
    }


def fmt_qty(q: float) -> str:
    return f"{q:,.8f}".rstrip("0").rstrip(".")


# ---- engine --------------------------------------------------------------------
class AlertEngine(QObject):
    fired = Signal(str, str, str)  # kind, title, body

    LOG_SIZE = 50
    PNL_REARM_SEC = 600  # a P&L alert that cleared must stay cleared this long before refiring

    def __init__(self, settings: SettingsStore, parent=None, clock=time.time):
        super().__init__(parent)
        self.settings = settings
        self.clock = clock
        self.log: deque[dict] = deque(maxlen=self.LOG_SIZE)
        self._last_price: dict[str, float] = {}
        # fast move
        self._samples: dict[str, deque[tuple[float, float]]] = {}
        self._fast_last: dict[str, float] = {}
        # volume
        self._vol_hist: dict[str, deque[tuple[int, float]]] = {}  # symbol -> (open_time, volume) closed bars
        self._vol_interval = ""
        self._vol_alerted_bar: dict[str, int] = {}
        self._vol_last: dict[str, float] = {}
        # P&L: (position id, "tp"/"sl") -> time it fired; cleared once the condition is false
        self._pnl_fired: dict[tuple[str, str], float] = {}
        self._pnl_clear_since: dict[tuple[str, str], float] = {}
        self._pos_seen: dict[str, dict] = self._all_positions()
        # Taiwan stocks
        self._tw_hist: dict[str, tuple[str, list[tuple[str, float]]]] = {}
        self._tw_vol_day: dict[str, str] = {}

    def _all_positions(self) -> dict[str, dict]:
        doc = self.settings.get()
        return {**{("c", p["id"]): p for p in doc["positions"]},
                **{("tw", p["id"]): p for p in doc["tw_positions"]}}

    # ---- helpers ---------------------------------------------------------------
    def _emit(self, kind: str, title: str, body: str) -> None:
        self.log.appendleft({"ts": self.clock(), "kind": kind, "title": title, "body": body})
        self.fired.emit(kind, title, body)

    def test(self) -> None:
        self._emit("test", "Market Ticker 測試通知", "通知設定正常。")

    # ---- price ticks -----------------------------------------------------------
    def on_quote(self, symbol: str, price: float, _change: float, source: str) -> None:
        if price <= 0:
            return
        now = self.clock()
        prev = self._last_price.get(symbol)
        self._last_price[symbol] = price
        doc = self.settings.get()
        self._check_price_alerts(doc["price_alerts"], "price_alerts", symbol, symbol, price, "USDT")
        self._check_pnl(doc["positions"], "c", symbol, symbol, price, now, position_pnl, "USDT")
        # Fast-move detection only on live ticks: fallback quotes are 30 s apart and
        # a jump from a stale value back to live would look like a spike.
        if source == "binance":
            self._check_fast_move(doc["fast_move"], symbol, price, now)
        elif prev is not None:
            self._samples.pop(symbol, None)

    def _check_price_alerts(self, alerts: list[dict], list_key: str, symbol: str, label: str,
                            price: float, unit: str) -> None:
        for a in alerts:
            if not a["enabled"] or a["symbol"] != symbol:
                continue
            hit = price >= a["price"] if a["op"] == "above" else price <= a["price"]
            if hit:
                # One-shot: disable first so a slow notifier cannot double-fire.
                self.settings.disable_price_alert(a["id"], list_key)
                verb = "漲到" if a["op"] == "above" else "跌到"
                self._emit("price", f"{label} {verb} {a['price']:,.8g} {unit}",
                           f"目前價格 {price:,.8g} {unit}（此到價通知已自動停用，可在後台重新開啟）")

    def _check_pnl(self, positions: list[dict], ns: str, symbol: str, label: str, price: float, now: float,
                   pnl_fn, unit: str) -> None:
        """ns separates crypto ("c") and Taiwan ("tw") positions, whose ids may coincide."""
        for p in positions:
            if p["symbol"] != symbol:
                continue
            r = pnl_fn(p, price)
            side = "多" if p["side"] == "long" else "空"
            for kind, limit, hit in (
                ("tp", p.get("tp_pct"), p.get("tp_pct") is not None and r["roe"] >= p["tp_pct"]),
                ("sl", p.get("sl_pct"), p.get("sl_pct") is not None and r["roe"] <= -p["sl_pct"]),
            ):
                key = (ns, p["id"], kind)
                if not hit:
                    # Re-arm only after the condition stayed false continuously (avoids flapping at the line).
                    if key in self._pnl_fired:
                        since = self._pnl_clear_since.setdefault(key, now)
                        if now - since >= self.PNL_REARM_SEC:
                            del self._pnl_fired[key]
                            del self._pnl_clear_since[key]
                    continue
                if key in self._pnl_fired:
                    self._pnl_clear_since.pop(key, None)
                    continue
                self._pnl_fired[key] = now
                sign = "+" if kind == "tp" else "-"
                self._emit(kind, f"{label} {side}單達到{'停利' if kind == 'tp' else '停損'} {sign}{limit:g}%",
                           f"報酬率 {r['roe']:+.2f}%，損益 {r['pnl']:+,.2f} {unit}，"
                           f"現價 {price:,.8g}（均價 {p['entry']:,.8g}，{p['leverage']:g}x，數量 {fmt_qty(p['qty'])}）")

    def _check_fast_move(self, cfg: dict, symbol: str, price: float, now: float,
                         label: str | None = None, unit: str = "USDT") -> None:
        if not cfg["enabled"]:
            self._samples.pop(symbol, None)
            return
        window = cfg["window_min"] * 60
        dq = self._samples.setdefault(symbol, deque())
        if not dq or now - dq[-1][0] >= 1:
            dq.append((now, price))
        while dq and now - dq[0][0] > window:
            dq.popleft()
        if len(dq) < 2 or now - self._fast_last.get(symbol, -1e18) < cfg["cooldown_min"] * 60:
            return
        lo = min(p for _, p in dq)
        hi = max(p for _, p in dq)
        up = (price - lo) / lo * 100
        down = (hi - price) / hi * 100
        if up >= cfg["pct"] or down >= cfg["pct"]:
            rising = up >= down
            pct, ref = (up, lo) if rising else (down, hi)
            self._fast_last[symbol] = now
            dq.clear()
            dq.append((now, price))
            self._emit("fast", f"{label or symbol} {cfg['window_min']:g} 分鐘內{'急漲' if rising else '急跌'} {pct:.2f}%",
                       f"{ref:,.8g} → {price:,.8g} {unit}")

    # ---- Taiwan stocks ---------------------------------------------------------
    def on_tw_quote(self, code: str, name: str, price: float, prev_close: float, volume: float,
                    ts: float, state: str) -> None:
        if price <= 0 or state == "indicative":
            return  # no trade price yet (bid / previous close): display only
        now = self.clock()
        doc = self.settings.get()
        tw = doc["tw"]
        label = f"{code} {name}"
        self._check_price_alerts(doc["tw_price_alerts"], "tw_price_alerts", code, label, price, "元")

        def pnl(p, px):
            return tw_position_pnl(p, px, tw["fee_discount"], tw["fee_min"])
        self._check_pnl(doc["tw_positions"], "tw", code, label, price, now, pnl, "元")
        key = f"TW:{code}"
        if state == "open":
            self._check_fast_move(doc["fast_move"], key, price, now, label=label, unit="元")
            self._check_tw_volume(tw, code, label, volume, ts)
        else:
            self._samples.pop(key, None)  # no fast-move across the overnight gap

    def on_tw_history(self, code: str, for_date: str, days: list) -> None:
        """Daily volumes [(YYYYMMDD, lots)] fetched on `for_date` (all days before it)."""
        self._tw_hist[code] = (str(for_date), sorted((str(d), float(v)) for d, v in days))

    def tw_volume_view(self, code: str, volume: float, ts: float, n: int) -> dict:
        """avg of the last n full days, today's projection and ratio (None when not computable)."""
        t = now_tw(ts)
        today = t.strftime("%Y%m%d")
        for_date, hist = self._tw_hist.get(code) or ("", [])
        # Only history fetched today is complete up to yesterday; an older fetch lacks the
        # latest day(s), so "last N" would not be the most recent N days -- wait for a refresh.
        days = [v for d, v in hist if d < today][-n:] if for_date == today else []
        avg = sum(days) / len(days) if len(days) == n and n else None
        proj = projected_volume(volume, t)
        return {"avg": avg, "days": len(days), "projected": proj,
                "ratio": proj / avg if avg and proj is not None else None}

    def _check_tw_volume(self, tw: dict, code: str, label: str, volume: float, ts: float) -> None:
        if not tw["vol_enabled"]:
            return
        t = now_tw(ts)
        if session_elapsed_min(t) < max(tw["vol_start_min"], 1):
            return
        v = self.tw_volume_view(code, volume, ts, tw["vol_days"])
        today = t.strftime("%Y%m%d")
        if v["ratio"] is None or v["ratio"] <= tw["vol_multiplier"] or self._tw_vol_day.get(code) == today:
            return
        self._tw_vol_day[code] = today  # once per stock per day
        self._emit("volume", f"{label} 放量 {v['ratio']:.1f} 倍（推估全日量）",
                   f"目前累計 {volume:,.0f} 張，推估全日 {v['projected']:,.0f} 張，"
                   f"近 {tw['vol_days']} 日均量 {v['avg']:,.0f} 張")

    # ---- klines ----------------------------------------------------------------
    def on_kline_history(self, symbol: str, interval: str, bars: list) -> None:
        """Seed closed bars [(open_time_ms, volume), ...] from REST.

        REST only fills gaps: a bar already recorded (from a WebSocket close) keeps its value.
        """
        cfg = self.settings.section("volume")
        if interval != cfg["interval"]:
            return
        self._sync_interval(interval)
        dq = self._vol_hist.setdefault(symbol, deque(maxlen=99))
        merged = {int(t): float(v) for t, v in bars}
        merged.update(dq)
        dq.clear()
        dq.extend(sorted(merged.items())[-99:])

    def on_kline(self, symbol: str, interval: str, open_time: int, open_: float, close: float,
                 volume: float, closed: bool) -> None:
        cfg = self.settings.section("volume")
        if interval != cfg["interval"]:
            return
        self._sync_interval(interval)
        dq = self._vol_hist.setdefault(symbol, deque(maxlen=99))
        # Exactly the N bars right before this one; any gap (e.g. a close missed while
        # reconnecting and not yet back-filled by REST) means wait rather than guess.
        step = INTERVAL_MS.get(interval)
        known = dict(dq)
        wanted = [open_time - k * step for k in range(cfg["lookback"], 0, -1)] if step else []
        history = [known[t] for t in wanted if t in known]
        if cfg["enabled"] and wanted and len(history) == len(wanted):
            avg = sum(history) / len(history)
            now = self.clock()
            if (avg > 0 and volume > cfg["multiplier"] * avg
                    and self._vol_alerted_bar.get(symbol) != open_time
                    and now - self._vol_last.get(symbol, -1e18) >= cfg["cooldown_min"] * 60):
                self._vol_alerted_bar[symbol] = open_time
                self._vol_last[symbol] = now
                chg = (close - open_) / open_ * 100 if open_ else 0.0
                self._emit("volume", f"{symbol} 放量 {volume / avg:.1f} 倍（{interval}）",
                           f"本根成交量 {volume:,.4g}，前 {len(history)} 根平均 {avg:,.4g}；"
                           f"本根 {'▲' if chg >= 0 else '▼'}{abs(chg):.2f}%，現價 {close:,.8g}")
        if closed and (not dq or dq[-1][0] < open_time):
            dq.append((open_time, volume))

    def _sync_interval(self, interval: str) -> None:
        if interval != self._vol_interval:
            self._vol_interval = interval
            self._vol_hist.clear()
            self._vol_alerted_bar.clear()

    def reset_positions_state(self) -> None:
        """Positions were edited: forget fired P&L alerts for removed or changed positions."""
        current = self._all_positions()
        keep = {i for i, p in current.items() if self._pos_seen.get(i) == p}
        self._pnl_fired = {k: v for k, v in self._pnl_fired.items() if k[:2] in keep}
        self._pnl_clear_since = {k: v for k, v in self._pnl_clear_since.items() if k[:2] in keep}
        self._pos_seen = current


class Notifier(QObject):
    """Desktop notifications via notify-send (fallback: tray balloon)."""

    URGENT = {"price", "tp", "sl"}

    def __init__(self, tray=None, parent=None):
        super().__init__(parent)
        self.tray = tray
        self.binary = shutil.which("notify-send")

    def notify(self, kind: str, title: str, body: str) -> None:
        print(f"[alert] {kind}: {title} — {body}")
        if self.binary:
            urgency = "critical" if kind in self.URGENT else "normal"
            ok = QProcess.startDetached(self.binary, ["-a", "Market Ticker", "-u", urgency, "-i", "dialog-information",
                                                      title, body])
            ok = ok[0] if isinstance(ok, tuple) else ok
            if ok:
                return
        if self.tray is not None:
            self.tray.showMessage(title, body)
