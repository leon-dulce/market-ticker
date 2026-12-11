import http.client
import json
import os
import stat
import time

import pytest

from market_ticker.settings import SettingsStore
from market_ticker.web import AdminServer, WebBridge, load_token

TOKEN = "t" * 32


@pytest.fixture
def server(qapp, tmp_path):
    settings = SettingsStore(tmp_path / "settings.json")
    bridge = WebBridge(settings, TOKEN)
    bridge.publish({"coins": [], "status": "live"})
    events = []
    # Direct connections: the HTTP thread calls these synchronously (no event loop in tests).
    from PySide6.QtCore import Qt
    direct = Qt.ConnectionType.DirectConnection
    bridge.settings_changed.connect(lambda s: events.append(("changed", s)), direct)
    bridge.currency_requested.connect(lambda c: events.append(("currency", c)), direct)
    bridge.test_notify_requested.connect(lambda: events.append(("test",)), direct)
    bridge.restart_requested.connect(lambda: events.append(("restart",)), direct)
    srv = AdminServer(bridge, 18765, tries=50)
    srv.start()
    yield srv, settings, events
    srv.stop()


def req(srv, method, path, body=None, token=TOKEN, host=None, ctype="application/json"):
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    headers = {"Host": host or f"127.0.0.1:{srv.port}"}
    if token is not None:
        headers["X-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = ctype
    conn.request(method, path, body=data, headers=headers)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    try:
        return r.status, json.loads(raw)
    except ValueError:
        return r.status, raw


def test_binds_localhost_only(server):
    srv, *_ = server
    assert srv.httpd.server_address[0] == "127.0.0.1"
    assert srv.url.startswith(f"http://127.0.0.1:{srv.port}/?k=")


def test_page_served_and_host_checked(server):
    srv, *_ = server
    status, body = req(srv, "GET", "/", token=None)
    assert status == 200 and b"<title>" in body
    status, _ = req(srv, "GET", "/", token=None, host="evil.example:80")
    assert status == 403


def test_api_requires_token(server):
    srv, *_ = server
    assert req(srv, "GET", "/api/state", token=None)[0] == 401
    assert req(srv, "GET", "/api/state", token="wrong")[0] == 401
    status, body = req(srv, "GET", "/api/state")
    assert status == 200 and body["live"]["status"] == "live" and "positions" in body["settings"]
    # rebinding: right token, wrong host
    assert req(srv, "GET", "/api/state", host=f"attacker.example:{srv.port}")[0] == 403


def test_position_crud(server):
    srv, settings, events = server
    status, p = req(srv, "POST", "/api/positions", {"symbol": "BTC", "side": "long", "entry": 100, "qty": 1})
    assert status == 200 and p["id"]
    assert ("changed", "positions") in events
    status, err = req(srv, "POST", "/api/positions", {"symbol": "BTC", "side": "sideways", "entry": 1, "qty": 1})
    assert status == 400 and "方向" in err["error"]
    assert req(srv, "DELETE", f"/api/positions/{p['id']}")[0] == 200
    assert req(srv, "DELETE", f"/api/positions/{p['id']}")[0] == 404
    assert settings.get()["positions"] == []


def test_write_needs_json_content_type(server):
    srv, settings, _ = server
    status, _ = req(srv, "POST", "/api/positions", {"symbol": "BTC", "side": "long", "entry": 1, "qty": 1},
                    ctype="text/plain")
    assert status == 400
    assert settings.get()["positions"] == []


def test_sections_and_actions(server):
    srv, settings, events = server
    status, v = req(srv, "PUT", "/api/volume", {"enabled": True, "interval": "15m", "lookback": 10,
                                                "multiplier": 2.5, "cooldown_min": 5})
    assert status == 200 and settings.section("volume")["interval"] == "15m"
    assert req(srv, "PUT", "/api/volume", {"interval": "2h"})[0] == 400
    assert req(srv, "POST", "/api/currency", {"currency": "TWD"})[0] == 200
    assert req(srv, "POST", "/api/currency", {"currency": "JPY"})[0] == 400
    for bad in ([1], "TWD", 3, None):
        assert req(srv, "POST", "/api/currency", bad)[0] == 400
    assert req(srv, "POST", "/api/test_notify", {})[0] == 200
    assert req(srv, "POST", "/api/restart", {})[0] == 200
    # restart is emitted after the response is written (so the reply is not lost); wait for it
    deadline = time.monotonic() + 2
    while ("restart",) not in events and time.monotonic() < deadline:
        time.sleep(0.01)
    assert ("currency", "TWD") in events and ("test",) in events and ("restart",) in events
    assert req(srv, "PUT", "/api/positions", {})[0] == 404
    assert req(srv, "POST", "/api/positions/x/y", {})[0] == 404


def test_token_file_is_private_and_stable(tmp_path):
    path = tmp_path / "state" / "web_token"
    a = load_token(path)
    assert len(a) >= 20
    if os.name != "nt":   # Windows has no Unix modes; the per-user AppData folder's ACL keeps it private
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert load_token(path) == a


def test_save_failure_returns_500_and_keeps_state(server, monkeypatch):
    srv, settings, events = server
    import market_ticker.settings as mod

    def boom(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(mod, "atomic_write", boom)
    before = settings.section("volume")
    status, _ = req(srv, "PUT", "/api/volume", {**before, "interval": "15m"})
    assert status == 500
    assert settings.section("volume") == before
    assert not any(e == ("changed", "volume") for e in events)


def test_fixed_port_does_not_fall_back(qapp, tmp_path):
    import socket
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen()
    port = blocker.getsockname()[1]
    try:
        with pytest.raises(OSError):
            # default arguments, exactly as main() calls it
            AdminServer(WebBridge(SettingsStore(tmp_path / "s.json"), TOKEN), port)
    finally:
        blocker.close()


def test_tw_routes(server):
    srv, settings, events = server
    status, v = req(srv, "PUT", "/api/tw", {"symbols": "2330,0050", "fee_discount": 0.28})
    assert status == 200 and v["symbols"] == ["2330", "0050"] and ("changed", "tw") in events
    assert req(srv, "PUT", "/api/tw", {"symbols": "AAPL"})[0] == 400
    status, p = req(srv, "POST", "/api/tw_positions", {"symbol": "2330", "side": "long", "entry": 1000, "qty": 1000})
    assert status == 200 and ("changed", "tw_positions") in events
    assert req(srv, "POST", "/api/tw_price_alerts", {"symbol": "0050", "op": "below", "price": 80})[0] == 200
    assert req(srv, "DELETE", f"/api/tw_positions/{p['id']}")[0] == 200
    assert settings.get()["tw_positions"] == [] and len(settings.get()["tw_price_alerts"]) == 1


def test_chart_route(server):
    srv = server[0] if isinstance(server, tuple) else server
    status, v = req(srv, "PUT", "/api/chart", {"style": "candle", "timeframe": "1Y", "colors": "red_up",
                                               "window_tf": "1W"})
    assert status == 200 and v["style"] == "candle"
    assert req(srv, "PUT", "/api/chart", {"style": "hover"})[1]["style"] == "expand"   # retired D
    for bad in ([], {}, "x"):
        assert req(srv, "PUT", "/api/chart", {"style": bad})[0] == 400
    assert req(srv, "PUT", "/api/chart", {"window_tf": "5Y"})[0] == 400


def test_autostart_route(qapp, tmp_path):
    from market_ticker.settings import SettingsStore as S

    class Fake:
        plat = "macos"

        def __init__(self):
            self.on = False
            self.fail = False

        def is_enabled(self):
            return self.on

        def enable(self):
            if self.fail:
                raise RuntimeError("launchctl 失敗")
            self.on = True

        def disable(self):
            self.on = False

        def describe(self):
            return "LaunchAgent x"

    fake = Fake()
    bridge = WebBridge(S(tmp_path / "s.json"), TOKEN, autostart=fake)
    srv = AdminServer(bridge, 18766, tries=50)
    srv.start()
    try:
        status, v = req(srv, "GET", "/api/autostart")
        assert status == 200 and v == {"available": True, "enabled": False, "platform": "macos",
                                       "method": "LaunchAgent x"}
        assert req(srv, "PUT", "/api/autostart", {"enabled": True})[1]["enabled"] is True
        assert req(srv, "PUT", "/api/autostart", {"enabled": "yes"})[0] == 400
        fake.fail = True
        fake.on = False
        status, v = req(srv, "PUT", "/api/autostart", {"enabled": True})
        assert status == 500 and "launchctl" in v["error"]
        assert req(srv, "GET", "/api/autostart", token="bad")[0] == 401
    finally:
        srv.stop()
    none = WebBridge(S(tmp_path / "t.json"), TOKEN)
    assert none.autostart_state() == {"available": False}
