"""User config (TOML, hand-edited) and UI state (JSON, written by the app)."""
from __future__ import annotations

import json
import os
import shutil
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import platforms

# Linux: ~/.config / ~/.local/state (XDG); macOS: ~/Library/Application Support; Windows: %APPDATA%.
CONFIG_DIR = platforms.config_dir()
STATE_DIR = platforms.state_dir()
CONFIG_FILE = CONFIG_DIR / "config.toml"
STATE_FILE = STATE_DIR / "state.json"


# The app was called "crypto-ticker" before; its folders are copied over once (see migrate_legacy_dirs).
LEGACY_NAME = "crypto-ticker"


class MigrationError(RuntimeError):
    """Old settings exist but could not be copied: the app must not start with fresh defaults."""


def legacy_lock_path() -> Path | None:
    """Single-instance lock of the pre-rename app, exactly where crypto-ticker put it
    (its fallback without XDG_RUNTIME_DIR was /tmp/crypto-ticker-<uid>/crypto-ticker).
    None off Linux: crypto-ticker only ever ran there."""
    if platforms.current() != "linux":
        return None
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/{LEGACY_NAME}-{os.getuid()}"
    return Path(base) / LEGACY_NAME / "instance.lock"


def migrate_legacy_dirs(dirs: tuple[Path, ...] = (CONFIG_DIR, STATE_DIR)) -> list[str]:
    """Copy each old crypto-ticker folder to its new name if the new one does not exist yet.

    The old folders are kept. The copy goes to a temporary name first and is renamed into
    place, so an interrupted copy leaves no new folder. copytree keeps file modes (the 0600
    web token stays private). Raises MigrationError if any copy fails: starting anyway would
    create fresh default folders and the old data would never be copied afterwards.
    """
    done, failed = [], []
    for new in dirs:
        old = new.with_name(LEGACY_NAME)
        if new.exists() or not old.is_dir():
            continue
        tmp = new.with_name(f".{new.name}.migrating-{os.getpid()}")
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            shutil.copytree(old, tmp, symlinks=True)
            os.replace(tmp, new)
        except OSError as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            failed.append(f"{old} -> {new}: {exc}")
            continue
        done.append(f"{old} -> {new}")
    if failed:
        raise MigrationError("; ".join(failed))
    return done


def runtime_dir() -> Path:
    return platforms.runtime_dir()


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
# Market Ticker 設定檔。修改後重新啟動程式生效：
#   systemctl --user restart market-ticker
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


def _source_dir(new: Path) -> Path:
    """The folder the app will actually read: the new one once it exists (main never migrates
    over it), otherwise the legacy one that migration will copy into place."""
    return new if new.exists() else new.with_name(LEGACY_NAME)


def peek_web_port(config_dir: Path | None = None) -> int:
    """web_port the app will use, without creating anything (the installer must not create the
    new folders: their existence is what tells the app the old settings were already copied).
    Same fallback rules as load_config: a missing or unreadable file means the default."""
    d = _source_dir(config_dir or CONFIG_DIR)
    try:
        data = tomllib.loads((d / "config.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return Config().web_port
    port = data.get("web_port")
    if isinstance(port, int) and 1024 <= port <= 65000:
        return port
    return Config().web_port


def peek_token(state_dir: Path | None = None) -> str | None:
    """The admin token the app will use, or None if it does not exist yet (the app makes a new
    one at start). Reads only the folder the app will read; creates nothing."""
    d = _source_dir(state_dir or STATE_DIR)
    try:
        tok = (d / "web_token").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return tok if len(tok) >= 20 else None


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
