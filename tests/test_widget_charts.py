import pytest
from market_ticker import charts as ch
from market_ticker.config import UIState
from market_ticker.store import PriceStore
from market_ticker.widget import TickerWidget, chart_colors, UP, DOWN


def make(qapp, tmp_path, monkeypatch, style):
    monkeypatch.setattr("market_ticker.widget.save_state", lambda *_: None)
    store = PriceStore(["BTC", "ETH"], snapshot_path=tmp_path / "p.json")
    store.set_tw({"symbols": ["2330"], "fee_discount": 1.0, "fee_min": 20, "vol_days": 5})
    hub = ch.ChartHub(None)
    t = ch.bucket_start(hub.clock(), 1800)
    hub.raw[("c:BTC", "1D")] = [(t - 1800 * i, 10 + i, 12 + i, 9 + i, 11 + i, 1 + i) for i in range(5, 0, -1)]
    w = TickerWidget(store, UIState(), 0.9, 11, charts=hub, chart_cfg={"style": style, "timeframe": "1D",
                                                                     "colors": "market"})
    return w, hub, store


def test_each_style_builds_and_paints(qapp, tmp_path, monkeypatch):
    for style in ch.CHART_STYLES:
        w, hub, store = make(qapp, tmp_path, monkeypatch, style)
        w.show()
        qapp.processEvents()
        w.grab()  # forces a paint of every chart view
        expected = {"off": set(), "expand": set()}.get(style, {"c:BTC", "c:ETH", "tw:2330"})
        assert set(w.chart_views) == expected, style
        assert set(hub.keys) == expected
        w.close()


def test_expand_toggle_and_timeframe_request(qapp, tmp_path, monkeypatch):
    w, hub, store = make(qapp, tmp_path, monkeypatch, "expand")
    w.toggle_expanded("c:BTC")
    assert set(w.chart_views) == {"c:BTC"} and hub.keys == ["c:BTC"]
    asked = []
    w.chart_change_requested.connect(asked.append)
    w._on_tf_link("1Y")
    assert asked == [{"timeframe": "1Y"}]
    w.apply_chart({"style": "expand", "timeframe": "1Y", "colors": "market"})
    assert hub.tf == "1Y" and w.expanded == "c:BTC"
    w.toggle_expanded("c:BTC")
    assert w.chart_views == {} and hub.keys == []
    w.apply_chart({"style": "line", "timeframe": "1Y", "colors": "market"})
    assert set(w.chart_views) == {"c:BTC", "c:ETH", "tw:2330"}


def test_click_row_hit_test(qapp, tmp_path, monkeypatch):
    w, hub, store = make(qapp, tmp_path, monkeypatch, "expand")
    w.show()
    qapp.processEvents()
    eth_row = next(r for r, k in w._row_key.items() if k == "c:ETH")
    y = w.grid.cellRect(eth_row, 0).center().y()
    w._click_y = y
    w._on_single_click()
    assert w.expanded == "c:ETH"
    w.close()


def test_chart_colors():
    assert chart_colors("c:BTC", "market") == (UP, DOWN)
    assert chart_colors("tw:2330", "market") == (DOWN, UP)
    assert chart_colors("tw:2330", "green_up") == (UP, DOWN)
    assert chart_colors("c:BTC", "red_up") == (DOWN, UP)


def test_day_axis_draws_noon_bar_at_noon(qapp):
    from PySide6.QtGui import QColor, QImage
    from market_ticker.chartview import ChartView

    view = ChartView("candle", 550, 60)
    view.resize(550, 60)
    bar = (0, 10.0, 12.0, 9.0, 11.0, 1.0)
    view.set_data([bar], "#00ff00", "#ff0000", slots=55, positions=[36])
    img = QImage(550, 60, QImage.Format.Format_ARGB32)
    img.fill(0)
    view.render(img)
    xs = [x for x in range(550) for y in range(60) if (c := QColor(img.pixel(x, y))).green() > 200 and c.red() < 80 and c.blue() < 80]
    assert xs and min(xs) > 550 * 36 / 55 - 5   # not squeezed to the left edge


def test_widget_passes_day_positions(qapp, tmp_path, monkeypatch):
    w, hub, store = make(qapp, tmp_path, monkeypatch, "line")
    import datetime as dt
    from market_ticker.twstock import TZ
    noon = dt.datetime(2026, 12, 11, 12, 0, 5, tzinfo=TZ).timestamp()
    hub.on_tw_tick("2330", 1, 1, 1, 100, 10, noon, "open")
    assert w.chart_views["tw:2330"].positions == [36]


# ---- F: separate window ----------------------------------------------------------------
def test_chart_window_tiles_view_and_timeframe(qapp, tmp_path, monkeypatch):
    from market_ticker.chartwin import ChartWindow
    from market_ticker.widget import chart_colors
    w, hub, store = make(qapp, tmp_path, monkeypatch, "off")
    win = ChartWindow(store, hub, {"style": "off", "timeframe": "1D", "colors": "market", "window_tf": "1W"},
                      chart_colors)
    assert "window" not in hub.views                  # nothing fetched while hidden
    win.show()
    qapp.processEvents()
    assert set(win.tiles) == {"c:BTC", "c:ETH", "tw:2330"}
    assert hub.views["window"] == (["c:BTC", "c:ETH", "tw:2330"], "1W")
    assert hub.keys == []                             # the card's own view is unaffected
    asked = []
    win.chart_change_requested.connect(asked.append)
    win.header.linkActivated.emit("1Y")
    assert asked == [{"window_tf": "1Y"}]
    win.apply_chart({"window_tf": "1Y"})
    assert hub.views["window"][1] == "1Y"
    store.set_tw({"symbols": [], "fee_discount": 1.0, "fee_min": 20, "vol_days": 5})
    assert set(win.tiles) == {"c:BTC", "c:ETH"}
    win.resize(900, 500)
    qapp.processEvents()
    assert win._cols >= 2
    win.grab()
    closed = []
    win.closed.connect(lambda: closed.append(1))
    win.close()
    assert closed == [1] and "window" not in hub.views


def test_hub_union_of_views():
    feed_wanted = []

    class F:
        def set_wanted(self, pairs):
            feed_wanted.append(pairs)

    class Bars:
        def connect(self, *_):
            pass

    f = F()
    f.bars = Bars()
    hub = ch.ChartHub(f)
    hub.set_view(["c:BTC"], "1D")
    hub.set_view(["c:BTC", "tw:2330"], "1Y", owner="window")
    assert feed_wanted[-1] == [("c:BTC", "1D"), ("c:BTC", "1Y"), ("tw:2330", "1Y")]
    hub.clear_view("window")
    assert feed_wanted[-1] == [("c:BTC", "1D")] and hub.tf == "1D"


def test_ui_state_window_fields(tmp_path):
    import json
    from market_ticker.config import load_state, save_state, UIState
    p = tmp_path / "state.json"
    st = UIState(chart_window_open=True, chart_window_geom=[1, 2, 300, 200], chart_window_on_top=True)
    save_state(st, p)
    back = load_state(p)
    assert back.chart_window_open and back.chart_window_geom == [1, 2, 300, 200] and back.chart_window_on_top
    p.write_text(json.dumps({"chart_window_geom": [1, 2, 0, 5], "chart_window_open": "yes"}))
    bad = load_state(p)
    assert bad.chart_window_geom is None and bad.chart_window_open is False


def test_chart_window_greys_out_stale_quotes(qapp, tmp_path, monkeypatch):
    import time as _t
    from market_ticker.chartwin import ChartWindow
    from market_ticker.widget import chart_colors
    w, hub, store = make(qapp, tmp_path, monkeypatch, "off")
    store.on_quote("BTC", 100.0, 1.0, "binance")
    win = ChartWindow(store, hub, {"colors": "market", "window_tf": "1D"}, chart_colors)
    win.show()
    qapp.processEvents()
    assert win._stale_timer.isActive()
    fresh = win.tiles["c:BTC"].quote.text()
    store.quotes["BTC"].ts = _t.time() - 1000         # stopped updating
    win._stale_timer.timeout.emit()
    stale = win.tiles["c:BTC"].quote.text()
    assert stale != fresh and "#9a9a9a" in stale.split("&nbsp;")[-1]
    win.hide()
    assert not win._stale_timer.isActive()
    win.close()


def test_chart_window_menu_actions(qapp, tmp_path, monkeypatch):
    from market_ticker.chartwin import ChartWindow
    from market_ticker.widget import chart_colors
    w, hub, store = make(qapp, tmp_path, monkeypatch, "off")
    win = ChartWindow(store, hub, {"colors": "market", "window_tf": "1D"}, chart_colors)
    win.show()
    qapp.processEvents()
    asked, saved, closed = [], [], []
    win.chart_change_requested.connect(asked.append)
    win.state_changed.connect(lambda: saved.append(1))
    win.closed.connect(lambda: closed.append(1))
    acts = {a.text(): a for a in win.build_menu().actions() if a.text()}
    acts["永遠在最上層"].trigger()
    assert win.on_top and saved and win.isVisible()
    acts["週期 1 年"].trigger()
    assert asked == [{"window_tf": "1Y"}]
    acts["關閉"].trigger()
    assert closed == [1] and not win.isVisible() and "window" not in hub.views


def test_retired_hover_style_falls_back_to_expand(tmp_path):
    import json
    from market_ticker.settings import SettingsStore, ValidationError, validate_chart
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"chart": {"style": "hover", "timeframe": "1M", "colors": "red_up", "window_tf": "1Y"}}))
    assert SettingsStore(p).section("chart") == {"style": "expand", "timeframe": "1M", "colors": "red_up",
                                                 "window_tf": "1Y"}
    assert "hover" not in ch.CHART_STYLES
    assert validate_chart({"style": "hover"})["style"] == "expand"

    # Non-string styles are rejected as before (not a crash on the dict lookup), on load and via the API.
    for bad in ([], {}, 1, None):
        with pytest.raises(ValidationError):
            validate_chart({"style": bad})
    p.write_text(json.dumps({"chart": {"style": [], "timeframe": "1M"}}))
    assert SettingsStore(p).section("chart")["style"] == "expand"


def test_quote_lines_and_tray_menu(qapp, tmp_path, monkeypatch):
    from market_ticker.widget import quote_lines
    w, hub, store = make(qapp, tmp_path, monkeypatch, "off")
    store.on_quote("BTC", 90000.0, 1.2, "binance")
    from market_ticker.settings import validate_position
    store.set_positions([validate_position({"symbol": "BTC", "side": "long", "entry": 80000, "qty": 0.5,
                                            "leverage": 1})])
    store.on_tw_quote("2330", "台積電", 2120, 2110, 100, 0, "open")
    lines = quote_lines(store)
    assert lines[0].startswith("BTC  90,000.0") and lines[1].startswith("    ")
    assert "ETH  —" in lines and any(l.startswith("2330 台積電  2,120") for l in lines)
    menu = w.build_tray_menu()
    texts = [a.text() for a in menu.actions()]
    assert texts[0] == lines[0] and not menu.actions()[0].isEnabled()
    assert "開啟控制後台…" in texts and "結束" in texts
    store.on_quote("BTC", 91000.0, 2.0, "binance")
    menu.aboutToShow.emit()                                      # refreshed when opened
    assert menu.actions()[0].text().startswith("BTC  91,000.0")
    assert sum(1 for a in menu.actions() if a.text() == "結束") == 1   # rebuilt, not appended
