"""The separate K-line window (F): one chart tile per tracked symbol."""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (QFrame, QGridLayout, QHBoxLayout, QLabel, QMenu, QScrollArea, QVBoxLayout,
                               QWidget)

from .charts import TIMEFRAME_LABELS, TIMEFRAMES
from .chartview import ChartView

TEXT = "#f2f2f2"
MUTED = "#9a9a9a"
TILE_MIN_W = 250
TILE_CHART_H = 110


def tf_links(current: str) -> str:
    parts = []
    for tf in TIMEFRAMES:
        if tf == current:
            parts.append(f"<span style='color:{TEXT}; font-weight:600'>{tf}</span>")
        else:
            parts.append(f"<a href='{tf}' style='color:{MUTED}; text-decoration:none'>{tf}</a>")
    return "&nbsp;&nbsp;".join(parts)


class _Tile(QFrame):
    def __init__(self, key: str, label: str):
        super().__init__()
        self.key = key
        self.setObjectName("tile")
        self.setStyleSheet("#tile { background: rgba(255,255,255,0.04); border-radius: 8px; }")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(2)
        top = QHBoxLayout()
        self.name = QLabel(label)
        self.name.setStyleSheet(f"color:{TEXT}; font-weight:600;")
        self.quote = QLabel("—")
        self.quote.setTextFormat(Qt.TextFormat.RichText)
        self.quote.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(self.name)
        top.addStretch(1)
        top.addWidget(self.quote)
        lay.addLayout(top)
        self.view = ChartView("candle", TILE_MIN_W - 20, TILE_CHART_H, volume=True, grid=True, last_line=True,
                              levels=True)
        lay.addWidget(self.view)


class ChartWindow(QWidget):
    """Resizable window with one K-line tile per tracked symbol; its own timeframe."""
    chart_change_requested = Signal(dict)   # {"window_tf": ...}
    closed = Signal()                       # the user closed it (not app shutdown)
    state_changed = Signal()                # geometry / on-top changed: persist UI state

    def __init__(self, store, charts, chart_cfg: dict, colors_fn, on_top: bool = False):
        super().__init__(None, Qt.WindowType.Window)
        self.store = store
        self.charts = charts
        self.chart_cfg = dict(chart_cfg)
        self.colors_fn = colors_fn            # (key, mode) -> (up, down)
        self.on_top = on_top
        self.tiles: dict[str, _Tile] = {}
        self._cols = 0
        self.setWindowTitle("K 線")
        self.setMinimumSize(280, 220)
        self.resize(560, 420)
        self.setStyleSheet(f"ChartWindow, QScrollArea, #grid {{ background:#181a1e; }} QLabel {{ color:{TEXT}; }}")
        self._apply_flags()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(6)
        self.header = QLabel()
        self.header.setTextFormat(Qt.TextFormat.RichText)
        self.header.linkActivated.connect(lambda tf: self.chart_change_requested.emit({"window_tf": tf}))
        outer.addWidget(self.header)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.grid_host = QWidget()
        self.grid_host.setObjectName("grid")
        self.grid = QGridLayout(self.grid_host)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(8)
        self.scroll.setWidget(self.grid_host)
        outer.addWidget(self.scroll, 1)

        # Quotes turn grey when they stop updating; nothing else re-evaluates that (same 10 s as the card).
        self._stale_timer = QTimer(self, interval=10_000)
        self._stale_timer.timeout.connect(lambda: [self._refresh_quote(k) for k in self.tiles])
        self._save_timer = QTimer(self, singleShot=True, interval=500)
        self._save_timer.timeout.connect(self.state_changed.emit)
        store.changed.connect(self._on_store_changed)
        charts.updated.connect(self._refresh_chart)
        self._rebuild()

    # ---- content -------------------------------------------------------------------
    def keys(self) -> list[str]:
        return [f"c:{s}" for s in self.store.symbols] + [f"tw:{c}" for c in self.store.tw_symbols]

    def _rebuild(self) -> None:
        while self.grid.count():
            item = self.grid.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        self.tiles = {}
        for key in self.keys():
            self.tiles[key] = _Tile(key, key.split(":", 1)[1])
        self._cols = 0
        self._layout_tiles()
        self._refresh_all()
        self._sync_view()

    def _layout_tiles(self) -> None:
        width = max(self.scroll.viewport().width(), TILE_MIN_W)
        cols = max(1, width // TILE_MIN_W)
        if cols == self._cols:
            return
        self._cols = cols
        while self.grid.count():          # detach (not delete) before re-placing
            self.grid.takeAt(0)
        for r in range(self.grid.rowCount()):
            self.grid.setRowStretch(r, 0)
        for i, tile in enumerate(self.tiles.values()):
            self.grid.addWidget(tile, i // cols, i % cols)
        self.grid.setRowStretch(len(self.tiles) // cols + 1, 1)

    def _sync_view(self) -> None:
        if self.isVisible():
            self.charts.set_view(list(self.tiles), self.chart_cfg["window_tf"], owner="window")
        else:
            self.charts.clear_view("window")
        self.header.setText(f"<span style='color:{MUTED}'>週期 {TIMEFRAME_LABELS[self.chart_cfg['window_tf']]}</span>"
                            f"&nbsp;&nbsp;&nbsp;{tf_links(self.chart_cfg['window_tf'])}")

    def apply_chart(self, cfg: dict) -> None:
        self.chart_cfg = {**self.chart_cfg, **cfg}
        self._sync_view()
        self._refresh_all()

    def _on_store_changed(self, symbol: str) -> None:
        if list(self.tiles) != self.keys():
            self._rebuild()
            return
        if symbol.startswith("tw:"):
            self._refresh_quote(symbol)
        elif symbol:
            self._refresh_quote(f"c:{symbol}")
        else:
            for key in self.tiles:
                self._refresh_quote(key)

    def _refresh_all(self) -> None:
        for key in self.tiles:
            self._refresh_quote(key)
            self._refresh_chart(key)

    def _refresh_quote(self, key: str) -> None:
        tile = self.tiles.get(key)
        if tile is None:
            return
        up, down = self.colors_fn(key, self.chart_cfg.get("colors", "market"))
        if key.startswith("tw:"):
            shown = self.store.tw_display(key[3:])
            if not shown:
                return
            name, price, change_text, change, stale = shown
            tile.name.setText(f"{key[3:]} {name[:4]}")
        else:
            shown = self.store.display(key[2:])
            if not shown:
                return
            price, change_text, change, stale = shown
        color = MUTED if stale else up if change > 0 else down if change < 0 else MUTED
        tile.quote.setText(f"<span style='color:{MUTED if stale else TEXT}'>{price}</span>"
                           f"&nbsp;&nbsp;<span style='color:{color}'>{change_text}</span>")

    def _refresh_chart(self, key: str) -> None:
        tile = self.tiles.get(key)
        if tile is None or not self.isVisible():
            return
        tf = self.chart_cfg["window_tf"]
        up, down = self.colors_fn(key, self.chart_cfg.get("colors", "market"))
        bars = self.charts.series(key, tf)
        msg = "載入中…" if self.charts.loading(key, tf) else "沒有資料"
        tile.view.set_data(bars, up, down, msg, slots=self.charts.slots(key, tf, bars),
                           positions=self.charts.positions(key, tf, bars))

    # ---- window ----------------------------------------------------------------------
    def _apply_flags(self) -> None:
        flags = Qt.WindowType.Window
        if self.on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)

    def set_on_top(self, on: bool) -> None:
        self.on_top = on
        geom = self.geometry()
        visible = self.isVisible()
        self._apply_flags()
        self.setGeometry(geom)
        if visible:
            self.show()
        self.state_changed.emit()

    def contextMenuEvent(self, e) -> None:
        self.build_menu().exec(e.globalPos())

    def build_menu(self) -> QMenu:
        m = QMenu(self)
        top = QAction("永遠在最上層", m, checkable=True, checked=self.on_top)
        top.triggered.connect(self.set_on_top)
        m.addAction(top)
        m.addSeparator()
        for tf in TIMEFRAMES:
            a = QAction(f"週期 {TIMEFRAME_LABELS[tf]}", m, checkable=True, checked=self.chart_cfg["window_tf"] == tf)
            a.triggered.connect(lambda _=False, tf=tf: self.chart_change_requested.emit({"window_tf": tf}))
            m.addAction(a)
        m.addSeparator()
        m.addAction("關閉", self.close)
        return m

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self._sync_view()
        self._refresh_all()
        self._stale_timer.start()

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self._stale_timer.stop()
        self.charts.clear_view("window")

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._layout_tiles()
        self._save_timer.start()

    def moveEvent(self, e) -> None:
        super().moveEvent(e)
        self._save_timer.start()

    def closeEvent(self, e) -> None:
        super().closeEvent(e)
        self.closed.emit()

    def geometry_list(self) -> list[int]:
        g = self.geometry()
        return [g.x(), g.y(), g.width(), g.height()]
