"""App-managed settings edited from the web admin: positions, alerts, overrides.

Stored as JSON in ~/.config/market-ticker/settings.json. All access goes through
SettingsStore, which is shared by the GUI thread and the web server thread.
"""
from __future__ import annotations

import copy
import json
import re
import threading
import uuid
from pathlib import Path

from .config import CONFIG_DIR, atomic_write

SETTINGS_FILE = CONFIG_DIR / "settings.json"

KLINE_INTERVALS = ("1m", "3m", "5m", "15m", "30m", "1h")
INTERVAL_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000}
SYMBOL_RE = re.compile(r"^[A-Z0-9]{1,15}$")
TW_CODE_RE = re.compile(r"^[0-9]{4,6}[A-Z]?$")
MAX_POSITIONS = 50
MAX_PRICE_ALERTS = 100

DEFAULTS: dict = {
    # None = use the value from config.toml
    "general": {"symbols": None, "opacity": None, "font_size": None},
    "positions": [],
    "price_alerts": [],
    "volume": {"enabled": True, "interval": "5m", "lookback": 20, "multiplier": 3.0, "cooldown_min": 15},
    "fast_move": {"enabled": True, "window_min": 5, "pct": 2.0, "cooldown_min": 10},
    # Taiwan stocks. Positions/alerts use "symbol" for the stock code so they share code paths.
    "tw": {"symbols": [], "fee_discount": 1.0, "fee_min": 20, "vol_enabled": True, "vol_days": 5,
           "vol_multiplier": 2.0, "vol_start_min": 30},
    "tw_positions": [],
    "tw_price_alerts": [],
    # Small K-line charts on the card (see charts.py for the styles and timeframes).
    # window_tf: timeframe of the separate K-line window (F), independent of the card's.
    "chart": {"style": "expand", "timeframe": "1D", "colors": "market", "window_tf": "1D"},
}


class ValidationError(ValueError):
    pass


# ---- field helpers -----------------------------------------------------------
def _num(d: dict, key: str, lo: float, hi: float, *, integer: bool = False, default=None, allow_none=False):
    v = d.get(key, default)
    if v is None or v == "":
        if allow_none:
            return None
        raise ValidationError(f"{key} 必填")
    if isinstance(v, bool):
        raise ValidationError(f"{key} 必須是數字")
    if isinstance(v, str):
        try:
            v = float(v.replace(",", ""))
        except ValueError:
            raise ValidationError(f"{key} 必須是數字") from None
    if not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        raise ValidationError(f"{key} 必須是數字")
    if not lo <= v <= hi:
        raise ValidationError(f"{key} 必須介於 {lo:g} 與 {hi:g}")
    if integer:
        if int(v) != v:
            raise ValidationError(f"{key} 必須是整數")
        return int(v)
    return float(v)


def _bool(d: dict, key: str, default: bool) -> bool:
    v = d.get(key, default)
    if not isinstance(v, bool):
        raise ValidationError(f"{key} 必須是 true/false")
    return v


def _symbol(v) -> str:
    s = str(v or "").strip().upper()
    if s.endswith("USDT") and len(s) > 4:
        s = s[:-4]
    if not SYMBOL_RE.match(s):
        raise ValidationError(f"幣種代號不正確：{v!r}")
    return s


def _id(d: dict) -> str:
    v = d.get("id")
    if isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,40}", v):
        return v
    return uuid.uuid4().hex[:12]


def _tw_code(v) -> str:
    s = str(v or "").strip().upper()
    for suffix in (".TW", ".TWO"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
    if not TW_CODE_RE.match(s):
        raise ValidationError(f"股票代號不正確：{v!r}（例如 2330、0050、00631L）")
    return s


# ---- validators (also used when loading the file) ------------------------------
def validate_position(d: dict) -> dict:
    if not isinstance(d, dict):
        raise ValidationError("倉位格式不正確")
    side = d.get("side")
    if side not in ("long", "short"):
        raise ValidationError("方向必須是 long（做多）或 short（做空）")
    note = str(d.get("note") or "")[:60]
    return {
        "id": _id(d),
        "symbol": _symbol(d.get("symbol")),
        "side": side,
        "entry": _num(d, "entry", 1e-12, 1e12),
        "qty": _num(d, "qty", 1e-12, 1e12),
        "leverage": _num(d, "leverage", 1, 200, default=1),
        "tp_pct": _num(d, "tp_pct", 0.01, 100000, allow_none=True),
        "sl_pct": _num(d, "sl_pct", 0.01, 100000, allow_none=True),
        "note": note,
    }


def validate_price_alert(d: dict) -> dict:
    if not isinstance(d, dict):
        raise ValidationError("到價通知格式不正確")
    op = d.get("op")
    if op not in ("above", "below"):
        raise ValidationError("條件必須是 above（漲到）或 below（跌到）")
    return {
        "id": _id(d),
        "symbol": _symbol(d.get("symbol")),
        "op": op,
        "price": _num(d, "price", 1e-12, 1e12),
        "enabled": _bool(d, "enabled", True),
    }


def validate_volume(d: dict) -> dict:
    if not isinstance(d, dict):
        raise ValidationError("放量設定格式不正確")
    interval = d.get("interval", "5m")
    if interval not in KLINE_INTERVALS:
        raise ValidationError(f"K 線週期必須是 {', '.join(KLINE_INTERVALS)} 之一")
    return {
        "enabled": _bool(d, "enabled", True),
        "interval": interval,
        "lookback": _num(d, "lookback", 3, 99, integer=True, default=20),
        "multiplier": _num(d, "multiplier", 1.1, 100, default=3.0),
        "cooldown_min": _num(d, "cooldown_min", 0, 1440, default=15),
    }


def validate_fast_move(d: dict) -> dict:
    if not isinstance(d, dict):
        raise ValidationError("急漲急跌設定格式不正確")
    return {
        "enabled": _bool(d, "enabled", True),
        "window_min": _num(d, "window_min", 1, 240, default=5),
        "pct": _num(d, "pct", 0.1, 100, default=2.0),
        "cooldown_min": _num(d, "cooldown_min", 0, 1440, default=10),
    }


def validate_general(d: dict) -> dict:
    if not isinstance(d, dict):
        raise ValidationError("一般設定格式不正確")
    symbols = d.get("symbols")
    if symbols is not None:
        if isinstance(symbols, str):
            symbols = re.split(r"[\s,]+", symbols)
        if not isinstance(symbols, list):
            raise ValidationError("幣種清單格式不正確")
        symbols = list(dict.fromkeys(_symbol(s) for s in symbols if str(s).strip()))
        if not symbols:
            raise ValidationError("至少要追蹤一個幣種")
        if len(symbols) > 20:
            raise ValidationError("最多追蹤 20 個幣種")
    return {
        "symbols": symbols,
        "opacity": _num(d, "opacity", 0.3, 1.0, allow_none=True),
        "font_size": _num(d, "font_size", 7, 32, integer=True, allow_none=True),
    }


def validate_tw(d: dict) -> dict:
    if not isinstance(d, dict):
        raise ValidationError("台股設定格式不正確")
    symbols = d.get("symbols", [])
    if isinstance(symbols, str):
        symbols = re.split(r"[\s,]+", symbols)
    if symbols is None:
        symbols = []
    if not isinstance(symbols, list):
        raise ValidationError("股票清單格式不正確")
    symbols = list(dict.fromkeys(_tw_code(s) for s in symbols if str(s).strip()))
    if len(symbols) > 30:
        raise ValidationError("最多追蹤 30 檔股票")
    return {
        "symbols": symbols,
        "fee_discount": _num(d, "fee_discount", 0.1, 1.0, default=1.0),
        "fee_min": _num(d, "fee_min", 0, 100, default=20),
        "vol_enabled": _bool(d, "vol_enabled", True),
        "vol_days": _num(d, "vol_days", 3, 20, integer=True, default=5),
        "vol_multiplier": _num(d, "vol_multiplier", 1.1, 50, default=2.0),
        "vol_start_min": _num(d, "vol_start_min", 0, 240, integer=True, default=30),
    }


def validate_tw_position(d: dict) -> dict:
    if not isinstance(d, dict):
        raise ValidationError("倉位格式不正確")
    side = d.get("side")
    if side not in ("long", "short"):
        raise ValidationError("方向必須是 long（現股／融資）或 short（融券）")
    return {
        "id": _id(d),
        "symbol": _tw_code(d.get("symbol")),
        "side": side,
        "entry": _num(d, "entry", 0.01, 1e7),
        "qty": _num(d, "qty", 1, 1e9, integer=True),
        "leverage": _num(d, "leverage", 1, 10, default=1),
        "tp_pct": _num(d, "tp_pct", 0.01, 100000, allow_none=True),
        "sl_pct": _num(d, "sl_pct", 0.01, 100000, allow_none=True),
        "note": str(d.get("note") or "")[:60],
    }


def validate_tw_price_alert(d: dict) -> dict:
    if not isinstance(d, dict):
        raise ValidationError("到價通知格式不正確")
    op = d.get("op")
    if op not in ("above", "below"):
        raise ValidationError("條件必須是 above（漲到）或 below（跌到）")
    return {
        "id": _id(d),
        "symbol": _tw_code(d.get("symbol")),
        "op": op,
        "price": _num(d, "price", 0.01, 1e7),
        "enabled": _bool(d, "enabled", True),
    }


def validate_chart(d: dict) -> dict:
    from .charts import CHART_STYLES, COLOR_MODES, RETIRED_STYLES, TIMEFRAMES

    if not isinstance(d, dict):
        raise ValidationError("K 線設定格式不正確")
    out = {}
    if isinstance(d.get("style"), str) and d["style"] in RETIRED_STYLES:  # keep the other chart settings
        d = {**d, "style": RETIRED_STYLES[d["style"]]}
    for key, allowed, default in (("style", CHART_STYLES, "expand"), ("timeframe", TIMEFRAMES, "1D"),
                                  ("colors", COLOR_MODES, "market"), ("window_tf", TIMEFRAMES, "1D")):
        v = d.get(key, default)
        if v not in allowed:
            raise ValidationError(f"{key} 必須是 {', '.join(allowed)} 之一")
        out[key] = v
    return out


SECTION_VALIDATORS = {"general": validate_general, "volume": validate_volume, "fast_move": validate_fast_move,
                      "tw": validate_tw, "chart": validate_chart}
LIST_VALIDATORS = {"positions": (validate_position, MAX_POSITIONS),
                   "price_alerts": (validate_price_alert, MAX_PRICE_ALERTS),
                   "tw_positions": (validate_tw_position, MAX_POSITIONS),
                   "tw_price_alerts": (validate_tw_price_alert, MAX_PRICE_ALERTS)}
ALERT_LISTS = ("price_alerts", "tw_price_alerts")


def normalize(raw) -> dict:
    """Coerce a loaded document into the schema, dropping invalid entries."""
    out = copy.deepcopy(DEFAULTS)
    if not isinstance(raw, dict):
        return out
    for key, fn in SECTION_VALIDATORS.items():
        if isinstance(raw.get(key), dict):
            try:
                out[key] = fn({**DEFAULTS[key], **raw[key]})
            except ValidationError as exc:
                print(f"[settings] {key} 無效，改用預設值：{exc}")
    for key, (fn, cap) in LIST_VALIDATORS.items():
        items = raw.get(key)
        if isinstance(items, list):
            seen = set()
            for item in items[:cap]:
                try:
                    v = fn(item)
                except ValidationError as exc:
                    print(f"[settings] 略過無效的 {key} 項目：{exc}")
                    continue
                if v["id"] in seen:
                    v["id"] = uuid.uuid4().hex[:12]
                seen.add(v["id"])
                out[key].append(v)
    return out


class SettingsStore:
    """Thread-safe settings document with atomic persistence."""

    def __init__(self, path: Path = SETTINGS_FILE):
        self.path = path
        self._lock = threading.RLock()
        self._data = self._load()

    def _load(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return copy.deepcopy(DEFAULTS)
        except (OSError, ValueError) as exc:
            print(f"[settings] {self.path} 讀取失敗，改用預設值：{exc}")
            return copy.deepcopy(DEFAULTS)
        return normalize(raw)

    def _save(self) -> None:
        atomic_write(self.path, json.dumps(self._data, ensure_ascii=False, indent=2))

    def get(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._data)

    def section(self, key: str):
        with self._lock:
            return copy.deepcopy(self._data[key])

    # ---- mutations (each validates, saves, and returns the stored value) ----
    def set_section(self, key: str, value: dict) -> dict:
        fn = SECTION_VALIDATORS.get(key)
        if fn is None:
            raise ValidationError(f"未知的設定區塊：{key}")
        v = fn(value)
        with self._lock:
            self._commit({**self._data, key: v})
        return copy.deepcopy(v)

    def upsert(self, key: str, item: dict) -> dict:
        fn, cap = LIST_VALIDATORS.get(key, (None, 0))
        if fn is None:
            raise ValidationError(f"未知的清單：{key}")
        v = fn(item)
        with self._lock:
            items = list(self._data[key])
            for i, old in enumerate(items):
                if old["id"] == v["id"]:
                    items[i] = v
                    break
            else:
                if len(items) >= cap:
                    raise ValidationError(f"最多 {cap} 筆")
                items.append(v)
            self._commit({**self._data, key: items})
        return copy.deepcopy(v)

    def delete(self, key: str, item_id: str) -> bool:
        if key not in LIST_VALIDATORS:
            raise ValidationError(f"未知的清單：{key}")
        with self._lock:
            items = self._data[key]
            keep = [x for x in items if x["id"] != item_id]
            if len(keep) == len(items):
                return False
            self._commit({**self._data, key: keep})
            return True

    def _commit(self, candidate: dict) -> None:
        """Write `candidate` to disk, and only then make it current (OSError leaves the old state)."""
        atomic_write(self.path, json.dumps(candidate, ensure_ascii=False, indent=2))
        self._data = candidate

    def disable_price_alert(self, item_id: str, key: str = "price_alerts") -> None:
        """Mark a fired alert disabled. Memory is updated even if the save fails, so the alert
        neither refires every tick nor gets swallowed; the disk catches up on the next save."""
        if key not in ALERT_LISTS:
            raise ValidationError(f"未知的通知清單：{key}")
        with self._lock:
            alerts = [dict(x) for x in self._data[key]]
            for x in alerts:
                if x["id"] == item_id and x["enabled"]:
                    x["enabled"] = False
                    break
            else:
                return
            self._data = {**self._data, key: alerts}
            try:
                self._save()
            except OSError as exc:
                print(f"[settings] 到價通知停用狀態存檔失敗（記憶體已停用）：{exc}")
