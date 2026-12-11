"""Entry point: wires PriceFeed -> PriceStore -> TickerWidget / tray icon."""
from __future__ import annotations

import os
import signal
import sys
import time


def _prefer_xwayland() -> None:
    # On GNOME Wayland, clients may not position themselves or stay on top.
    # Running through XWayland keeps both working. Respect an explicit override.
    if os.environ.get("XDG_SESSION_TYPE") == "wayland" and "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "xcb"


def _make_icon():
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap

    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor("#f7931a"))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawEllipse(2, 2, 60, 60)
    p.setPen(QColor("white"))
    f = QFont()
    f.setBold(True)
    f.setPixelSize(40)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "₿")
    p.end()
    return QIcon(pm)


def connect_pipeline(feed, store, engine) -> None:
    """Signal wiring between feed, store and alert engine (also exercised by tests)."""
    feed.quote.connect(store.on_quote)
    feed.fx.connect(store.on_fx)
    feed.status.connect(store.on_status)
    # Alerts see only quotes the store accepted (a late fallback after live resumed is dropped).
    store.accepted.connect(engine.on_quote)
    feed.kline.connect(engine.on_kline)
    feed.kline_history.connect(engine.on_kline_history)


def connect_tw_pipeline(tw_feed, store, engine) -> None:
    """Signal wiring for Taiwan stocks (also exercised by tests)."""
    tw_feed.quote.connect(store.on_tw_quote)
    tw_feed.quote.connect(engine.on_tw_quote)
    tw_feed.history.connect(engine.on_tw_history)
    tw_feed.unknown.connect(store.on_tw_unknown)
    store.tw_volume_view = engine.tw_volume_view


def connect_chart_pipeline(store, tw_feed, hub) -> None:
    """Live prices move the last chart bar (also exercised by tests)."""
    store.accepted.connect(hub.on_crypto_tick)
    tw_feed.tick.connect(hub.on_tw_tick)


def restart_windows(popen=None) -> None:
    """os.execv on Windows starts a child and exits (and mangles paths with spaces): start a
    detached copy instead (our lock is already released). The login launcher (.pyw) only put
    src on *its own* sys.path, so pass it to the new process explicitly."""
    import subprocess

    from . import platforms
    from .autostart import default_src

    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    env = {**os.environ, "PYTHONPATH": str(default_src()), "PYTHONDONTWRITEBYTECODE": "1"}
    (popen or subprocess.Popen)([platforms.gui_python(), "-m", "market_ticker", *sys.argv[1:]], creationflags=flags,
                                close_fds=True, env=env)


def main() -> int:
    _prefer_xwayland()

    from PySide6.QtCore import QLockFile, QTimer, QUrl
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtNetwork import QLocalServer, QLocalSocket
    from PySide6.QtWidgets import QApplication, QSystemTrayIcon

    from .alerts import AlertEngine, Notifier
    from .charts import ChartFeed, ChartHub
    from .chartwin import ChartWindow
    from .config import save_state
    from .config import load_config, load_state
    from .feed import PriceFeed
    from .settings import SettingsStore
    from .store import PriceStore
    from .twstock import TwFeed
    from .web import AdminServer, WebBridge, load_token
    from .widget import TickerWidget

    app = QApplication(sys.argv)
    app.setApplicationName("market-ticker")
    app.setQuitOnLastWindowClosed(False)

    # Single instance: an exclusive lock file owns the instance for its whole
    # lifetime; a second launch just asks the owner to show its card.
    from .config import runtime_dir

    runtime_dir().mkdir(parents=True, exist_ok=True)
    # Absolute path in the same dir as the lock, so lock and socket always share a scope.
    from . import platforms

    server_name = platforms.ipc_name(runtime_dir())  # socket path on Unix, pipe name on Windows
    lock = QLockFile(str(runtime_dir() / "instance.lock"))
    lock.setStaleLockTime(0)  # stale = owner PID gone, not age-based
    if not lock.tryLock(0):
        probe = QLocalSocket()
        for _ in range(10):  # the owner may still be starting its server
            probe.connectToServer(server_name)
            if probe.waitForConnected(300):
                probe.write(b"show")
                probe.flush()
                probe.waitForBytesWritten(300)
                break
            time.sleep(0.2)
        print("market-ticker is already running.")
        return 0
    QLocalServer.removeServer(server_name)  # safe: we hold the lock, so any socket is stale
    server = QLocalServer()
    if not server.listen(server_name):
        print(f"[main] cannot listen on {server_name}: {server.errorString()}; continuing without show-IPC")

    from .config import MigrationError, legacy_lock_path, migrate_legacy_dirs

    # The pre-rename app (crypto-ticker) uses its own lock: hold it too, so the old and new
    # versions never run together and the old one cannot change settings while we copy them.
    class _NoLock:  # off Linux there was never an old app
        def unlock(self):
            pass

    old_path = legacy_lock_path()
    legacy_lock = _NoLock()
    if old_path is not None:
        old_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_lock = QLockFile(str(old_path))
        legacy_lock.setStaleLockTime(0)
    if old_path is not None and not legacy_lock.tryLock(0):
        print("[main] the old crypto-ticker is still running; close it first "
              "(systemctl --user disable --now crypto-ticker, or quit it from its menu)")
        server.close()
        lock.unlock()
        return 1
    # Before anything reads or creates config/state: bring over settings saved under the old name.
    try:
        for moved in migrate_legacy_dirs():
            print(f"[main] migrated {moved}")
    except MigrationError as exc:
        print(f"[main] cannot copy the old crypto-ticker settings ({exc}); not starting, so nothing "
              "is created that would block a retry. Fix the cause and start again.")
        server.close()
        legacy_lock.unlock()
        lock.unlock()
        return 1
    cfg = load_config()
    state = load_state()
    settings = SettingsStore()
    toml_symbols = list(cfg.symbols)

    def appearance() -> tuple[float, int]:
        g = settings.section("general")
        return (g["opacity"] if g["opacity"] is not None else cfg.opacity,
                g["font_size"] if g["font_size"] is not None else cfg.font_size)

    def wanted_symbols() -> list[str]:
        return settings.section("general")["symbols"] or toml_symbols

    cfg.symbols = wanted_symbols()
    store = PriceStore(cfg.symbols)
    store.set_currency(state.currency)
    store.set_positions(settings.section("positions"))
    store.set_tw(settings.section("tw"))
    store.set_tw_positions(settings.section("tw_positions"))
    chart_feed = ChartFeed()
    charts = ChartHub(chart_feed)
    widget = TickerWidget(store, state, *appearance(), charts=charts, chart_cfg=settings.section("chart"))

    feed = PriceFeed(cfg, settings.section("volume")["interval"])
    engine = AlertEngine(settings)
    connect_pipeline(feed, store, engine)
    tw_feed = TwFeed(settings.section("tw")["symbols"])
    connect_tw_pipeline(tw_feed, store, engine)
    connect_chart_pipeline(store, tw_feed, charts)

    icon = _make_icon()
    app.setWindowIcon(icon)
    tray = None
    if QSystemTrayIcon.isSystemTrayAvailable():
        tray = QSystemTrayIcon(icon)
        tray.setToolTip("Market Ticker")
        from .widget import quote_lines

        # On macOS / Windows the tray is the quick view (no GNOME top bar): prices + P&L on top,
        # rebuilt whenever the menu opens; the tooltip follows the live quotes.
        tray_menu = widget.build_tray_menu()
        tray.setContextMenu(tray_menu)

        def refresh_tooltip(*_):
            tray.setToolTip("\n".join(["Market Ticker", *quote_lines(store)[:12]]))

        tip_timer = QTimer(interval=2000)
        tip_timer.timeout.connect(refresh_tooltip)
        tip_timer.start()
        refresh_tooltip()
        tray.activated.connect(
            lambda reason: widget.toggle_visible()
            if reason == QSystemTrayIcon.ActivationReason.Trigger else None
        )
        tray.show()

    notifier = Notifier(tray)
    engine.fired.connect(notifier.notify)

    # ---- web admin -------------------------------------------------------
    # Fixed port (config.toml web_port) so the bookmarked URL never changes. If it is taken,
    # keep retrying the same port instead of moving to another one.
    from .autostart import Autostart

    bridge = WebBridge(settings, load_token(), autostart=Autostart())
    web = {"admin": None, "warned": False}
    web_retry = QTimer(singleShot=True, interval=10_000)

    def start_admin():
        if web["admin"] is not None or shutting_down:
            return
        try:
            srv = AdminServer(bridge, cfg.web_port)  # default: fixed port, no fallback
        except OSError as exc:
            print(f"[web] port {cfg.web_port} unavailable ({exc}); retrying in 10 s")
            if not web["warned"]:
                web["warned"] = True
                notifier.notify("error", f"控制後台埠 {cfg.web_port} 被占用",
                                "會每 10 秒重試同一個埠；可用 ss -ltnp | grep "
                                f"{cfg.web_port} 查是誰占用，或在 config.toml 改 web_port")
            web_retry.start()
            return
        srv.start()
        web["admin"] = srv
        print(f"[web] control panel on http://127.0.0.1:{srv.port}/")

    web_retry.timeout.connect(start_admin)

    def open_admin():
        if web["admin"] is not None:
            QDesktopServices.openUrl(QUrl(web["admin"].url))
        else:
            notifier.notify("error", "控制後台尚未啟動",
                            f"埠 {cfg.web_port} 被占用，程式會持續重試；詳見 journalctl --user -u market-ticker")

    widget.admin_requested.connect(open_admin)

    def publish_live():
        snap = store.snapshot()
        snap["alerts_log"] = list(engine.log)
        snap["symbols_active"] = list(store.symbols)
        snap["restart_needed"] = wanted_symbols() != list(store.symbols)
        snap["notifier"] = "notify-send" if notifier.binary else "tray"
        snap["preferred_currency"] = store.currency
        bridge.publish(snap)

    def on_settings_changed(section: str):
        if section == "positions":
            store.set_positions(settings.section("positions"))
            engine.reset_positions_state()
        elif section == "volume":
            feed.set_kline_interval(settings.section("volume")["interval"])
        elif section == "general":
            widget.apply_appearance(*appearance())
        elif section == "tw":
            tw = settings.section("tw")
            store.set_tw(tw)
            tw_feed.set_symbols(tw["symbols"])
            charts.forget_tw(tw["symbols"])
        elif section == "tw_positions":
            store.set_tw_positions(settings.section("tw_positions"))
            engine.reset_positions_state()
        elif section == "chart":
            widget.apply_chart(settings.section("chart"))
            if chart_win["w"] is not None:
                chart_win["w"].apply_chart(settings.section("chart"))
        publish_live()

    def on_card_chart_change(change: dict):
        try:
            settings.set_section("chart", {**settings.section("chart"), **change})
        except Exception as exc:  # ValidationError / OSError: keep the old settings
            print(f"[charts] cannot save chart settings: {exc}")
            return
        on_settings_changed("chart")

    widget.chart_change_requested.connect(on_card_chart_change)

    # ---- F: separate K-line window -----------------------------------------------------
    chart_win = {"w": None}

    def save_chart_window_state():
        w = chart_win["w"]
        if w is not None:
            state.chart_window_geom = w.geometry_list()
            state.chart_window_on_top = w.on_top
        save_state(state)

    def on_chart_window_closed():
        if shutting_down:
            return
        state.chart_window_open = False
        save_chart_window_state()

    def open_chart_window():
        if chart_win["w"] is None:
            from .widget import chart_colors
            w = ChartWindow(store, charts, settings.section("chart"), chart_colors, state.chart_window_on_top)
            w.setWindowIcon(icon)
            if state.chart_window_geom:
                w.setGeometry(*state.chart_window_geom)
            w.chart_change_requested.connect(on_card_chart_change)
            w.closed.connect(on_chart_window_closed)
            w.state_changed.connect(save_chart_window_state)
            chart_win["w"] = w
        w = chart_win["w"]
        w.show()
        w.raise_()
        w.activateWindow()
        state.chart_window_open = True
        save_chart_window_state()

    widget.chart_window_requested.connect(open_chart_window)
    bridge.settings_changed.connect(on_settings_changed)
    bridge.currency_requested.connect(widget.set_currency)
    bridge.test_notify_requested.connect(engine.test)
    live_timer = QTimer()
    live_timer.timeout.connect(publish_live)
    live_timer.start(1000)
    publish_live()

    def show_widget():
        if not widget.isVisible():
            widget.toggle_visible()
        widget.raise_()

    def on_new_connection():
        sock = server.nextPendingConnection()
        if sock:
            def on_ready(s=sock):
                # "quit" comes from the uninstaller (same user only: socket in a 0700 dir / pipe);
                # anything else (a second launch says "show") brings the card up.
                if b"quit" in bytes(s.readAll()):
                    QTimer.singleShot(0, shutdown)
                else:
                    show_widget()

            sock.readyRead.connect(on_ready)
            sock.disconnected.connect(sock.deleteLater)

    server.newConnection.connect(on_new_connection)

    shutting_down = False
    restart = False

    def shutdown():
        nonlocal shutting_down
        if shutting_down:
            return
        shutting_down = True
        live_timer.stop()
        web_retry.stop()
        if web["admin"] is not None:
            web["admin"].stop()
            web["admin"] = None
        widget.hide()
        if chart_win["w"] is not None:
            save_chart_window_state()       # keeps chart_window_open as it was: reopen next start
            chart_win["w"].hide()
        if tray is not None:
            tray.hide()
        tw_ok = tw_feed.stop()
        chart_ok = chart_feed.stop()
        if not feed.stop() or not tw_ok or not chart_ok:
            # Worker still blocked in network I/O; exit anyway rather than hang the session.
            server.close()
            lock.unlock()
            os._exit(1)
        server.close()
        legacy_lock.unlock()
        lock.unlock()
        app.quit()

    widget.quit_requested.connect(shutdown)
    start_admin()  # after shutting_down exists: start_admin reads it

    def request_restart():
        nonlocal restart
        restart = True
        shutdown()

    bridge.restart_requested.connect(request_restart)

    # Let SIGTERM (systemctl stop) / SIGINT reach Python while Qt's loop runs.
    # The handler only queues shutdown: a signal that lands before app.exec()
    # then runs once the loop starts, instead of an app.quit() that exec() ignores.
    signal.signal(signal.SIGTERM, lambda *_: QTimer.singleShot(0, shutdown))
    signal.signal(signal.SIGINT, lambda *_: QTimer.singleShot(0, shutdown))
    tick = QTimer()
    tick.timeout.connect(lambda: None)
    tick.start(500)

    # Without a tray there is no way to bring a hidden card back, so always show it.
    if state.visible or tray is None:
        widget.show()
    if state.chart_window_open:
        open_chart_window()  # it was open when the app last exited
    feed.start()
    tw_feed.start()
    chart_feed.start()
    code = app.exec()
    if restart:
        print("[main] restarting")
        if sys.stdout is not None:       # pythonw (Windows login start) has no stdout
            sys.stdout.flush()
        if platforms.current() == "windows":
            restart_windows()
            return 0
        # Same PID, so a systemd service stays "active"; env (PYTHONPATH, QT_QPA_PLATFORM) is kept.
        os.execv(sys.executable, [sys.executable, "-m", "market_ticker", *sys.argv[1:]])
    return code
