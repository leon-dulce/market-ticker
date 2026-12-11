"""Local web admin: a small HTTP server on 127.0.0.1 serving the control panel and a JSON API.

Security model (single-user desktop):
- binds to 127.0.0.1 only;
- every /api request needs the secret token (X-Token header), stored 0600 in the
  state dir; the panel gets it from the URL the app opens (?k=...);
- the Host header must be 127.0.0.1/localhost:<port> (blocks DNS rebinding);
- writes require Content-Type: application/json (forces a CORS preflight, which we never grant).

Runs on its own thread. State shown on the page is published by the GUI thread into
WebBridge; requests that must touch Qt objects are forwarded as queued signals.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from .config import STATE_DIR
from .settings import SettingsStore, ValidationError

TOKEN_FILE = STATE_DIR / "web_token"
MAX_BODY = 64 * 1024


def load_token(path: Path = TOKEN_FILE) -> str:
    try:
        tok = path.read_text(encoding="utf-8").strip()
        if len(tok) >= 20:
            return tok
    except OSError:
        pass
    tok = secrets.token_urlsafe(24)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(tok)
    return tok


class WebBridge(QObject):
    """Shared between the GUI thread and the HTTP thread."""

    settings_changed = Signal(str)   # section name that changed
    currency_requested = Signal(str)
    test_notify_requested = Signal()
    restart_requested = Signal()

    def __init__(self, settings: SettingsStore, token: str, parent=None, autostart=None):
        super().__init__(parent)
        self.settings = settings
        self.token = token
        self.autostart = autostart            # autostart.Autostart, or None (switch hidden)
        self._autostart_lock = threading.Lock()
        self._lock = threading.Lock()
        self._live: dict = {}

    def autostart_state(self) -> dict:
        a = self.autostart
        if a is None:
            return {"available": False}
        with self._autostart_lock:
            try:
                enabled = a.is_enabled()
            except Exception as exc:  # e.g. systemctl missing
                return {"available": False, "error": str(exc)}
        state = {"available": True, "enabled": enabled, "platform": a.plat, "method": a.describe()}
        reason = a.unavailable_reason() if hasattr(a, "unavailable_reason") else None
        if reason:
            state["reason"] = reason
        return state

    def set_autostart(self, enabled: bool) -> dict:
        with self._autostart_lock:
            (self.autostart.enable if enabled else self.autostart.disable)()
        return self.autostart_state()

    def publish(self, live: dict) -> None:
        with self._lock:
            self._live = live

    def live(self) -> dict:
        with self._lock:
            return self._live


SECTIONS = {"general", "volume", "fast_move", "tw", "chart"}
LISTS = {"positions", "price_alerts", "tw_positions", "tw_price_alerts"}


class Handler(BaseHTTPRequestHandler):
    server_version = "market-ticker"
    bridge: WebBridge  # set on the subclass made by AdminServer

    def log_message(self, fmt, *args):  # keep the journal quiet
        pass

    # ---- plumbing ------------------------------------------------------------
    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, status: int, msg: str) -> None:
        self._json(status, {"error": msg})

    def _host_ok(self) -> bool:
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _token_ok(self) -> bool:
        return hmac.compare_digest(self.headers.get("X-Token", ""), self.bridge.token)

    def _body(self):
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            raise ValidationError("Content-Type 必須是 application/json")
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY:
            raise ValidationError("請求內容太大")
        try:
            return json.loads(self.rfile.read(n) or b"null")
        except ValueError:
            raise ValidationError("JSON 格式錯誤") from None

    def _guard(self, api: bool) -> bool:
        if not self._host_ok():
            self._error(HTTPStatus.FORBIDDEN, "bad host")
            return False
        if api and not self._token_ok():
            self._error(HTTPStatus.UNAUTHORIZED, "token 錯誤或已失效，請從小卡片右鍵「開啟控制後台」重新開啟")
            return False
        return True

    def _route(self) -> tuple[str, str | None]:
        """/api/<name>[/<id>] -> (name, id); anything else -> ("", None)."""
        parts = self.path.split("?", 1)[0].strip("/").split("/")
        if parts[0] != "api" or not 2 <= len(parts) <= 3 or not all(parts):
            return "", None
        return parts[1], (parts[2] if len(parts) == 3 else None)

    # ---- methods ---------------------------------------------------------------
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            if not self._guard(api=False):
                return
            html = resources.files("market_ticker").joinpath("admin.html").read_bytes()
            self._send(HTTPStatus.OK, html, "text/html; charset=utf-8")
            return
        if path == "/favicon.ico":
            self._send(HTTPStatus.NO_CONTENT, b"", "image/x-icon")
            return
        if not path.startswith("/api/"):
            self._error(HTTPStatus.NOT_FOUND, "not found")
            return
        if not self._guard(api=True):
            return
        name, _ = self._route()
        if name == "state":
            self._json(HTTPStatus.OK, {"settings": self.bridge.settings.get(), "live": self.bridge.live()})
        elif name == "autostart":
            self._json(HTTPStatus.OK, self.bridge.autostart_state())
        else:
            self._error(HTTPStatus.NOT_FOUND, "not found")

    def do_POST(self):
        self._write("POST")

    def do_PUT(self):
        self._write("PUT")

    def do_DELETE(self):
        self._write("DELETE")

    def _write(self, method: str) -> None:
        if not self.path.startswith("/api/"):
            self._error(HTTPStatus.NOT_FOUND, "not found")
            return
        if not self._guard(api=True):
            return
        name, item_id = self._route()
        b = self.bridge
        try:
            if method == "PUT" and name in SECTIONS and item_id is None:
                value = b.settings.set_section(name, self._body())
                b.settings_changed.emit(name)
                self._json(HTTPStatus.OK, value)
            elif method == "POST" and name in LISTS and item_id is None:
                value = b.settings.upsert(name, self._body())
                b.settings_changed.emit(name)
                self._json(HTTPStatus.OK, value)
            elif method == "DELETE" and name in LISTS and item_id:
                if not b.settings.delete(name, item_id):
                    self._error(HTTPStatus.NOT_FOUND, "找不到這筆資料")
                    return
                b.settings_changed.emit(name)
                self._json(HTTPStatus.OK, {"ok": True})
            elif method == "POST" and name == "currency" and item_id is None:
                body = self._body()
                cur = body.get("currency") if isinstance(body, dict) else None
                if cur not in ("USDT", "TWD"):
                    raise ValidationError("currency 必須是 USDT 或 TWD")
                b.currency_requested.emit(cur)
                self._json(HTTPStatus.OK, {"ok": True})
            elif method == "POST" and name == "test_notify" and item_id is None:
                self._body()
                b.test_notify_requested.emit()
                self._json(HTTPStatus.OK, {"ok": True})
            elif method == "PUT" and name == "autostart" and item_id is None:
                body = self._body()
                enabled = body.get("enabled") if isinstance(body, dict) else None
                if not isinstance(enabled, bool):
                    raise ValidationError("enabled 必須是 true/false")
                if b.autostart is None:
                    self._error(HTTPStatus.NOT_FOUND, "這個平台不支援開機自動啟動")
                    return
                try:
                    self._json(HTTPStatus.OK, b.set_autostart(enabled))
                except RuntimeError as exc:
                    self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"設定失敗：{exc}")
            elif method == "POST" and name == "restart" and item_id is None:
                self._body()
                self._json(HTTPStatus.OK, {"ok": True})
                b.restart_requested.emit()
            else:
                self._error(HTTPStatus.NOT_FOUND, "not found")
        except ValidationError as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
        except OSError as exc:
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"存檔失敗：{exc}")


class AdminServer:
    def __init__(self, bridge: WebBridge, port: int, tries: int = 1):
        # tries=1: the panel URL is bookmarked, so by default never move to another port.
        handler = type("BoundHandler", (Handler,), {"bridge": bridge})
        last_exc: OSError | None = None
        self.httpd: ThreadingHTTPServer | None = None
        for p in range(port, port + tries):
            try:
                self.httpd = ThreadingHTTPServer(("127.0.0.1", p), handler)
                break
            except OSError as exc:
                last_exc = exc
        if self.httpd is None:
            raise OSError(f"web admin: no free port in {port}-{port + tries - 1}: {last_exc}")
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/?k={bridge.token}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="crypto-web", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
