"""User config (TOML, hand-edited) and UI state (JSON, written by the app)."""
from __future__ import annotations

import json
import os
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "crypto-ticker"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "crypto-ticker"
CONFIG_FILE = CONFIG_DIR / "config.toml"
STATE_FILE = STATE_DIR / "state.json"


def runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/crypto-ticker-{os.getuid()}"
    return Path(base) / "crypto-ticker"


# Symbol -> CoinGecko id, used for the REST fallback. Extend via [coingecko_ids] in config.
DEFAULT_COINGECKO_IDS = {
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "SOL": "solana",
    "BNB": "binancecoin",
    "XRP": "ripple",
    "DOGE": "dogecoin",
    "ADA": "cardano",
}

DEFAULT_CONFIG_TEXT = """\
# Crypto Ticker 設定檔。修改後重新啟動程式生效：
#   systemctl --user restart crypto-ticker
# 倉位、通知、幣種與外觀也可以在「控制後台」修改（卡片右鍵 →「開啟控制後台…」），
# 後台存的值放在 settings.json，會覆蓋這裡的同名設定。

# 要追蹤的幣種（Binance 上以 USDT 計價的交易對）
symbols = ["BTC", "ETH"]

# 小工具外觀
opacity = 0.88        # 0.3 ~ 1.0
font_size = 11        # pt

# USDT/TWD 匯率更新間隔（秒）
fx_refresh_sec = 300

# Binance 斷線超過這個秒數，就改用 CoinGecko 輪詢
fallback_after_sec = 15

# 控制後台的本機網頁埠（只聽 127.0.0.1；固定不變，被占用時每 10 秒重試同一個埠）
web_port = 8765

# 不在內建清單的幣種，要在這裡補上 CoinGecko id 才有備援報價
[coingecko_ids]
# PEPE = "pepe"
"""


@dataclass
class Config:
    symbols: list[str] = field(default_factory=lambda: ["BTC", "ETH"])
    opacity: float = 0.88
    font_size: int = 11
    fx_refresh_sec: int = 300
    fallback_after_sec: int = 15
    web_port: int = 8765
    coingecko_ids: dict[str, str] = field(default_factory=dict)

    def gecko_id(self, symbol: str) -> str | None:
        return self.coingecko_ids.get(symbol) or DEFAULT_COINGECKO_IDS.get(symbol)


def load_config(path: Path = CONFIG_FILE) -> Config:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(DEFAULT_CONFIG_TEXT, encoding="utf-8")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"[config] {path} 讀取失敗，改用預設值：{exc}")
        data = {}

    cfg = Config()
    symbols = data.get("symbols")
    if isinstance(symbols, list):
        cleaned = [str(s).strip().upper() for s in symbols if str(s).strip()]
        if cleaned:
            cfg.symbols = list(dict.fromkeys(cleaned))
    if isinstance(data.get("opacity"), (int, float)):
        cfg.opacity = min(1.0, max(0.3, float(data["opacity"])))
    if isinstance(data.get("font_size"), int):
        cfg.font_size = min(32, max(7, data["font_size"]))
    if isinstance(data.get("fx_refresh_sec"), int):
        cfg.fx_refresh_sec = max(60, data["fx_refresh_sec"])
    if isinstance(data.get("fallback_after_sec"), int):
        cfg.fallback_after_sec = max(5, data["fallback_after_sec"])
    if isinstance(data.get("web_port"), int) and 1024 <= data["web_port"] <= 65000:
        cfg.web_port = data["web_port"]
    ids = data.get("coingecko_ids")
    if isinstance(ids, dict):
        cfg.coingecko_ids = {str(k).upper(): str(v) for k, v in ids.items()}
    return cfg


@dataclass
class UIState:
    x: int | None = None
    y: int | None = None
    currency: str = "USDT"  # "USDT" or "TWD"
    always_on_top: bool = True
    visible: bool = True
    chart_window_open: bool = False           # the separate K-line window (F)
    chart_window_geom: list | None = None     # [x, y, w, h]
    chart_window_on_top: bool = False


def load_state(path: Path = STATE_FILE) -> UIState:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return UIState()
    st = UIState()
    if isinstance(raw.get("x"), int) and isinstance(raw.get("y"), int):
        st.x, st.y = raw["x"], raw["y"]
    if raw.get("currency") in ("USDT", "TWD"):
        st.currency = raw["currency"]
    if isinstance(raw.get("always_on_top"), bool):
        st.always_on_top = raw["always_on_top"]
    if isinstance(raw.get("visible"), bool):
        st.visible = raw["visible"]
    for key in ("chart_window_open", "chart_window_on_top"):
        if isinstance(raw.get(key), bool):
            setattr(st, key, raw[key])
    geom = raw.get("chart_window_geom")
    if (isinstance(geom, list) and len(geom) == 4 and all(isinstance(v, int) and not isinstance(v, bool) for v in geom)
            and geom[2] > 0 and geom[3] > 0):
        st.chart_window_geom = geom
    return st


def save_state(state: UIState, path: Path = STATE_FILE) -> None:
    atomic_write(path, json.dumps(asdict(state), ensure_ascii=False, indent=2))


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
