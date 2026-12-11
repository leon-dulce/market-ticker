"""Frameless, draggable floating price card."""
from __future__ import annotations

import time

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QFont, QPainter, QPainterPath
from PySide6.QtWidgets import QApplication, QGridLayout, QLabel, QMenu, QWidget

from .charts import CHART_STYLE_LABELS, CHART_STYLES, COLOR_MODE_LABELS, TIMEFRAME_LABELS, TIMEFRAMES
from .chartview import ChartView
from .config import UIState, save_state
from .store import PriceStore

UP = "#3ddc84"
DOWN = "#ff5c5c"
FLAT = "#c8c8c8"
TEXT = "#f2f2f2"
MUTED = "#9a9a9a"
STATUS_COLOR = {"live": UP, "fallback": "#f5c542", "offline": DOWN, "connecting": MUTED}
# Taiwan stock convention: red = up, green = down.
TW_UP = DOWN
TW_DOWN = UP
STATUS_TEXT = {"live": "live", "fallback": "備援", "offline": "離線", "connecting": "連線中"}
DEFAULT_CHART = {"style": "off", "timeframe": "1D", "colors": "market"}
INLINE_W, INLINE_H = 70, 18      # A / B: one chart cell per row
AREA_H = 24                      # E: a strip under each row
EXPANDED_H = 120                 # C: chart + volume under the clicked row


def quote_lines(store: PriceStore) -> list[str]:
    """Plain-text prices and position P&L for the tray menu / tooltip (macOS menu bar and the
    Windows tray have no room for the GNOME top-bar text, so this is their quick view)."""
    lines = []
    for sym in store.symbols:
        shown = store.display(sym)
        if shown:
            price, change_text, _chg, stale = shown
            lines.append(f"{sym}  {price}  {change_text}" + ("（未更新）" if stale else ""))
        else:
            lines.append(f"{sym}  —")
        for left, right, _pnl, _stale in store.position_rows(sym):
            lines.append(f"    {left}  {right}")
    for code in store.tw_symbols:
        shown = store.tw_display(code)
        if shown:
            name, price, change_text, _chg, stale = shown
            lines.append(f"{code} {name[:4]}  {price}  {change_text}" + ("（未更新）" if stale else ""))
        else:
            lines.append(f"{code}  —")
        for left, right, _pnl, _stale in store.tw_position_rows(code):
            lines.append(f"    {left}  {right}")
    return lines


def chart_colors(key: str, mode: str) -> tuple[str, str]:
    """(up, down) colours: per-market convention unless one convention is forced."""
    if mode == "green_up":
        return UP, DOWN
    if mode == "red_up":
        return DOWN, UP
    return (TW_UP, TW_DOWN) if key.startswith("tw:") else (UP, DOWN)


class TickerWidget(QWidget):
    quit_requested = Signal()
    admin_requested = Signal()
    visibility_changed = Signal(bool)
    chart_change_requested = Signal(dict)  # partial chart settings chosen on the card
    chart_window_requested = Signal()      # open the separate K-line window (F)

    def __init__(self, store: PriceStore, state: UIState, opacity: float, font_size: int,
                 charts=None, chart_cfg: dict | None = None):
        super().__init__()
        self.store = store
        self.state = state
        self.bg_alpha = int(255 * opacity)
        self.font_size = font_size
        self.charts = charts
        self.chart_cfg = dict(chart_cfg or DEFAULT_CHART)
        self.expanded: str | None = None
        self.chart_views: dict[str, ChartView] = {}
        self._row_key: dict[int, str] = {}
        self.tf_label: QLabel | None = None
        self.expand_title: QLabel | None = None
        self._drag_offset: QPoint | None = None
        self._press_pos: QPoint | None = None
        self._press_local: QPoint | None = None
        self._dragging = False
        self._click_timer = QTimer(self, singleShot=True)
        self._click_timer.timeout.connect(self._on_single_click)
        self._click_y = 0
        self._user_moved = False
        self._last_price: dict[str, str] = {}
        self._pos_sig: tuple = ()

        self.setWindowTitle("Market Ticker")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        # macOS hides Tool windows while the app is inactive, i.e. almost always for a ticker.
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
        self._apply_flags()

        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(12, 8, 12, 8)
        self.grid.setHorizontalSpacing(12)
        self.grid.setVerticalSpacing(2)
        self.rows: dict[str, tuple[QLabel, QLabel]] = {}
        self.pos_rows: dict[str, list[tuple[QLabel, QLabel]]] = {}
        self._build()

        store.changed.connect(self._on_changed)
        if charts is not None:
            charts.updated.connect(self._refresh_chart)
        self._refresh_all()
        self._stale_timer = QTimer(self, interval=10_000)
        self._stale_timer.timeout.connect(self._refresh_all)
        self._stale_timer.start()

        self.adjustSize()
        if state.x is not None and state.y is not None:
            self.move(state.x, state.y)
        elif (screen := self.screen()) is not None:
            area = screen.availableGeometry()
            self.move(area.right() - self.width() - 24, area.top() + 24)

    # ---- layout --------------------------------------------------------
    def _build(self) -> None:
        """(Re)create all labels: called at start and when fonts, positions or chart style change."""
        grid = self.grid
        while grid.count():
            item = grid.takeAt(0)
            if item.widget():
                item.widget().hide()  # deleteLater waits for the event loop; never show stale labels
                item.widget().deleteLater()
        for r in range(grid.rowCount()):
            grid.setRowMinimumHeight(r, 0)
        self.rows.clear()
        self.pos_rows.clear()
        self.tw_rows = {}
        self.tw_pos_rows = {}
        self.tw_header = None
        self.chart_views = {}
        self._row_key = {}
        self.tf_label = None
        self.expand_title = None
        self._last_price.clear()

        style = self.chart_cfg["style"] if self.charts is not None else "off"
        keys = self._chart_keys_all()
        if self.expanded not in keys:
            self.expanded = None
        inline = style in ("line", "candle")
        cc = 1 if inline else 0          # extra column for the inline chart
        ncol = 3 + cc

        fs = self.font_size
        base = QFont()
        base.setPointSize(fs)
        mono = QFont("monospace")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        mono.setPointSize(fs)
        small = QFont()
        small.setPointSize(max(7, fs - 3))
        small_mono = QFont(mono)
        small_mono.setPointSize(max(7, fs - 2))
        right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter

        r = 0

        def symbol_row(key: str, label: str) -> tuple[QLabel, QLabel, QLabel]:
            nonlocal r
            name = QLabel(label)
            name.setFont(base)
            name.setStyleSheet(f"color:{TEXT}; font-weight:600;")
            price = QLabel("—")
            price.setFont(mono)
            price.setAlignment(right)
            price.setStyleSheet(f"color:{TEXT};")
            change = QLabel("")
            change.setFont(mono)
            change.setAlignment(right)
            grid.addWidget(name, r, 0)
            if inline:
                view = ChartView(style, INLINE_W, INLINE_H)
                grid.addWidget(view, r, 1)
                self.chart_views[key] = view
            grid.addWidget(price, r, 1 + cc)
            grid.addWidget(change, r, 2 + cc)
            self._row_key[r] = key
            r += 1
            if style == "area":
                view = ChartView("area", 160, AREA_H, levels=True)
                grid.addWidget(view, r, 0, 1, ncol)
                self.chart_views[key] = view
                self._row_key[r] = key
                r += 1
            if style == "expand" and key == self.expanded:
                self.expand_title = QLabel()
                self.expand_title.setFont(small)
                self.expand_title.setStyleSheet(f"color:{MUTED}; padding-top:4px;")
                self.expand_title.setTextFormat(Qt.TextFormat.RichText)
                self.expand_title.linkActivated.connect(self._on_tf_link)
                grid.addWidget(self.expand_title, r, 0, 1, ncol)
                self._row_key[r] = key
                r += 1
                view = ChartView("candle", 230, EXPANDED_H, volume=True, grid=True, last_line=True)
                grid.addWidget(view, r, 0, 1, ncol)
                self.chart_views[key] = view
                self._row_key[r] = key
                r += 1
            return name, price, change

        def position_rows(key: str, count: int) -> list[tuple[QLabel, QLabel]]:
            nonlocal r
            out = []
            for _ in range(count):
                left = QLabel()
                left.setFont(small_mono)
                left.setStyleSheet(f"color:{MUTED};")
                pnl = QLabel()
                pnl.setFont(small_mono)
                pnl.setAlignment(right)
                grid.addWidget(left, r, 0, 1, 2 + cc)
                grid.addWidget(pnl, r, 2 + cc)
                self._row_key[r] = key
                out.append((left, pnl))
                r += 1
            return out

        for sym in self.store.symbols:
            _, price, change = symbol_row(f"c:{sym}", sym)
            self.rows[sym] = (price, change)
            n = sum(1 for p in self.store.positions if p["symbol"] == sym)
            if n:
                self.pos_rows[sym] = position_rows(f"c:{sym}", n)

        if self.store.tw_symbols:
            self.tw_header = QLabel()
            self.tw_header.setFont(small)
            self.tw_header.setStyleSheet(f"color:{MUTED}; padding-top:4px;")
            grid.addWidget(self.tw_header, r, 0, 1, ncol)
            r += 1
        for code in self.store.tw_symbols:
            self.tw_rows[code] = symbol_row(f"tw:{code}", code)
            n = sum(1 for p in self.store.tw_positions if p["symbol"] == code)
            if n:
                self.tw_pos_rows[code] = position_rows(f"tw:{code}", n)

        if style in ("line", "candle", "area"):
            # Timeframe switch for the always-on styles (C has it above its chart).
            self.tf_label = QLabel()
            self.tf_label.setFont(small)
            self.tf_label.setTextFormat(Qt.TextFormat.RichText)
            self.tf_label.linkActivated.connect(self._on_tf_link)
            grid.addWidget(self.tf_label, r, 0, 1, ncol)
            r += 1

        self.status_label = QLabel()
        self.status_label.setFont(small)
        self.time_label = QLabel()
        self.time_label.setFont(small)
        self.time_label.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.time_label.setStyleSheet(f"color:{MUTED};")
        grid.addWidget(self.status_label, r, 0, 1, 2 + cc)
        grid.addWidget(self.time_label, r, 2 + cc)
        self._pos_sig = self._positions_signature()
        self._sync_chart_view()

    # ---- charts --------------------------------------------------------------------
    def _chart_keys_all(self) -> list[str]:
        return [f"c:{s}" for s in self.store.symbols] + [f"tw:{c}" for c in self.store.tw_symbols]

    def _sync_chart_view(self) -> None:
        """Tell the hub which series are on screen, then draw what it already has."""
        if self.charts is None:
            return
        self.charts.set_view(list(self.chart_views), self.chart_cfg["timeframe"])
        self._refresh_tf_labels()
        for key in self.chart_views:
            self._refresh_chart(key)

    def _tf_links(self) -> str:
        cur = self.chart_cfg["timeframe"]
        parts = []
        for tf in TIMEFRAMES:
            if tf == cur:
                parts.append(f"<span style='color:{TEXT}; font-weight:600'>{tf}</span>")
            else:
                parts.append(f"<a href='{tf}' style='color:{MUTED}; text-decoration:none'>{tf}</a>")
        return "&nbsp;&nbsp;".join(parts)

    def _refresh_tf_labels(self) -> None:
        tf = self.chart_cfg["timeframe"]
        if self.tf_label is not None:
            self.tf_label.setText(f"<span style='color:{MUTED}'>K 線 {TIMEFRAME_LABELS[tf]}</span>"
                                  f"&nbsp;&nbsp;&nbsp;{self._tf_links()}")
        if self.expand_title is not None and self.expanded:
            name = self.expanded.split(":", 1)[1]
            self.expand_title.setText(f"<span style='color:{MUTED}'>{name} · {TIMEFRAME_LABELS[tf]}</span>"
                                      f"&nbsp;&nbsp;&nbsp;{self._tf_links()}")

    def _on_tf_link(self, tf: str) -> None:
        if tf in TIMEFRAMES and tf != self.chart_cfg["timeframe"]:
            self.chart_change_requested.emit({"timeframe": tf})

    def _refresh_chart(self, key: str) -> None:
        view = self.chart_views.get(key)
        if view is None or self.charts is None:
            return
        tf = self.chart_cfg["timeframe"]
        up, down = chart_colors(key, self.chart_cfg["colors"])
        bars = self.charts.series(key, tf)
        msg = "載入中…" if self.charts.loading(key, tf) else "沒有資料"
        view.set_data(bars, up, down, msg, slots=self.charts.slots(key, tf, bars),
                      positions=self.charts.positions(key, tf, bars))

    def apply_chart(self, cfg: dict) -> None:
        old = self.chart_cfg
        self.chart_cfg = {**DEFAULT_CHART, **cfg}
        if self.chart_cfg["style"] != old.get("style"):
            self.expanded = None
            self._build()
            self._refresh_all()
        else:
            self._sync_chart_view()

    def toggle_expanded(self, key: str | None) -> None:
        self.expanded = None if key == self.expanded else key
        self._build()
        self._refresh_all()

    def _row_key_at(self, y: int) -> str | None:
        for r, key in self._row_key.items():
            rect = self.grid.cellRect(r, 0)
            if rect.isValid() and rect.top() - 2 <= y <= rect.bottom() + 2:
                return key
        return None

    def _positions_signature(self) -> tuple:
        st = self.store
        return (tuple(st.symbols), tuple(p["symbol"] for p in st.positions), tuple(st.tw_symbols),
                tuple(p["symbol"] for p in st.tw_positions))

    def apply_appearance(self, opacity: float, font_size: int) -> None:
        self.bg_alpha = int(255 * opacity)
        if font_size != self.font_size:
            self.font_size = font_size
            self._build()
            self._refresh_all()
        self.update()

    # ---- window flags --------------------------------------------------
    def _apply_flags(self) -> None:
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
        if self.state.always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)

    # ---- rendering -------------------------------------------------------
    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(self.rect().adjusted(0, 0, -1, -1), 10, 10)
        p.fillPath(path, QColor(24, 26, 30, self.bg_alpha))
        p.setPen(QColor(255, 255, 255, 30))
        p.drawPath(path)

    def _on_changed(self, symbol: str) -> None:
        if self._positions_signature() != self._pos_sig:
            self._build()
            self._refresh_all()
            return
        if symbol.startswith("tw:"):
            self._refresh_tw_row(symbol[3:])
            self._refresh_tw_header()
            self._refresh_footer()
        elif symbol:
            self._refresh_row(symbol)
            self._refresh_footer()
        else:
            self._refresh_all()

    def _refresh_all(self) -> None:
        for sym in self.rows:
            self._refresh_row(sym)
        for code in self.tw_rows:
            self._refresh_tw_row(code)
        self._refresh_tw_header()
        self._refresh_footer()

    def _refresh_tw_header(self) -> None:
        if self.tw_header is None:
            return
        state = "盤中" if self.store.tw_state() == "open" else "已收盤"
        unknown = self.store.tw_unknown
        extra = f" · 查無 {', '.join(sorted(unknown))}" if unknown else ""
        self.tw_header.setText(f"台股 · {state}{extra}")

    def _refresh_tw_row(self, code: str) -> None:
        if code not in self.tw_rows:
            return
        name_l, price_l, change_l = self.tw_rows[code]
        shown = self.store.tw_display(code)
        if shown:
            name, price, change_text, change, stale = shown
            name_l.setText(f"{code} {name[:4]}")
            price_l.setText(price)
            price_l.setStyleSheet(f"color:{MUTED if stale else TEXT};")
            color = MUTED if stale else TW_UP if change > 0 else TW_DOWN if change < 0 else FLAT
            change_l.setText(change_text)
            change_l.setStyleSheet(f"color:{color};")
        for (left_l, pnl_l), (left, right, pnl, stale) in zip(self.tw_pos_rows.get(code, []),
                                                                self.store.tw_position_rows(code)):
            left_l.setText(left)
            pnl_l.setText(right)
            color = MUTED if stale or pnl is None else TW_UP if pnl > 0 else TW_DOWN if pnl < 0 else FLAT
            pnl_l.setStyleSheet(f"color:{color};")

    def _refresh_positions(self, sym: str) -> None:
        labels = self.pos_rows.get(sym, [])
        for (left_l, pnl_l), (left, right, pnl, stale) in zip(labels, self.store.position_rows(sym)):
            left_l.setText(left)
            pnl_l.setText(right)
            color = MUTED if stale or pnl is None else UP if pnl > 0 else DOWN if pnl < 0 else FLAT
            pnl_l.setStyleSheet(f"color:{color};")

    def _refresh_row(self, sym: str) -> None:
        if sym not in self.rows:
            return
        self._refresh_positions(sym)
        price_l, change_l = self.rows[sym]
        shown = self.store.display(sym)
        if not shown:
            return
        price, change_text, change, stale = shown
        color = MUTED if stale else UP if change > 0 else DOWN if change < 0 else FLAT
        base = MUTED if stale else TEXT
        change_l.setText(change_text)
        change_l.setStyleSheet(f"color:{color};")
        prev = self._last_price.get(sym)
        price_l.setText(price)
        self._last_price[sym] = price
        if stale or prev is None or prev == price:
            price_l.setStyleSheet(f"color:{base};")
        else:
            # Brief flash: compare numerically (strip thousands separators).
            try:
                up = float(price.replace(",", "")) > float(prev.replace(",", ""))
            except ValueError:
                up = True
            price_l.setStyleSheet(f"color:{UP if up else DOWN};")
            QTimer.singleShot(400, lambda l=price_l, s=sym: self._refresh_row(s))

    def _refresh_footer(self) -> None:
        st = self.store.status
        cur = self.store.effective_currency()
        unit = cur
        if self.store.currency == "TWD" and cur != "TWD":
            unit = "USDT（等待匯率）"
        self.status_label.setText(f"<span style='color:{STATUS_COLOR.get(st, MUTED)}'>●</span> "
                                  f"<span style='color:{MUTED}'>{STATUS_TEXT.get(st, st)} · {unit}</span>")
        self.time_label.setText(time.strftime("%H:%M:%S"))
        self.adjustSize()

    # ---- interaction ---------------------------------------------------
    def mousePressEvent(self, e) -> None:
        # A press is a click until the pointer travels; only then does it become a window drag.
        if e.button() == Qt.MouseButton.LeftButton:
            self._press_pos = e.globalPosition().toPoint()
            self._press_local = e.position().toPoint()
            self._dragging = False
            e.accept()

    def mouseMoveEvent(self, e) -> None:
        if not e.buttons() & Qt.MouseButton.LeftButton:
            return
        if self._drag_offset is not None:
            self.move(e.globalPosition().toPoint() - self._drag_offset)
            return
        if self._press_pos is None or self._dragging:
            return
        if (e.globalPosition().toPoint() - self._press_pos).manhattanLength() < QApplication.startDragDistance():
            return
        self._dragging = True
        self._user_moved = True
        self._click_timer.stop()
        handle = self.windowHandle()
        if not (handle and handle.startSystemMove()):
            self._drag_offset = self._press_pos - self.frameGeometry().topLeft()
            self.move(e.globalPosition().toPoint() - self._drag_offset)

    def mouseReleaseEvent(self, e) -> None:
        was_click = self._press_pos is not None and not self._dragging
        if was_click and e.button() == Qt.MouseButton.LeftButton and self._press_local is not None:
            # Wait out the double-click interval: a double click toggles the currency instead.
            self._click_y = self._press_local.y()
            self._click_timer.start(QApplication.doubleClickInterval())
        self._press_pos = None
        self._press_local = None
        self._drag_offset = None
        if self._dragging:
            self._dragging = False
            self._save_pos()

    def _on_single_click(self) -> None:
        if self.charts is None or self.chart_cfg["style"] != "expand":
            return
        key = self._row_key_at(self._click_y)
        if key is not None:
            self.toggle_expanded(key)

    def moveEvent(self, e) -> None:
        super().moveEvent(e)
        # Only persist moves the user started (the WM's initial placement is not one).
        # startSystemMove() does not deliver a release event; debounce saves.
        if not self._user_moved:
            return
        if not hasattr(self, "_pos_timer"):
            self._pos_timer = QTimer(self, singleShot=True, interval=500)
            self._pos_timer.timeout.connect(self._save_pos)
        self._pos_timer.start()

    def mouseDoubleClickEvent(self, _e) -> None:
        self._click_timer.stop()
        self._press_pos = None
        self._press_local = None
        self.toggle_currency()

    def contextMenuEvent(self, e) -> None:
        self.build_menu(self).exec(e.globalPos())

    def build_menu(self, parent) -> QMenu:
        m = QMenu(parent)
        self.populate_menu(m)
        return m

    def build_tray_menu(self) -> QMenu:
        """Tray menu with live prices on top, refreshed each time it opens."""
        m = QMenu()

        def refresh():
            m.clear()
            for line in quote_lines(self.store):
                a = m.addAction(line)
                a.setEnabled(False)
            m.addSeparator()
            self.populate_menu(m)

        m.aboutToShow.connect(refresh)
        refresh()
        return m

    def populate_menu(self, m: QMenu) -> None:
        other = "TWD" if self.state.currency == "USDT" else "USDT"
        m.addAction(f"切換成 {other}（雙擊卡片）", self.toggle_currency)
        top = QAction("永遠在最上層", m, checkable=True, checked=self.state.always_on_top)
        top.triggered.connect(self.set_always_on_top)
        m.addAction(top)
        m.addAction("隱藏" if self.isVisible() else "顯示", self.toggle_visible)
        if self.charts is not None:
            k = m.addMenu("K 線圖")
            k.addAction("開啟 K 線視窗", self.chart_window_requested.emit)
            k.addSeparator()
            for st in CHART_STYLES:
                a = QAction(CHART_STYLE_LABELS[st], k, checkable=True, checked=self.chart_cfg["style"] == st)
                a.triggered.connect(lambda _=False, st=st: self.chart_change_requested.emit({"style": st}))
                k.addAction(a)
            k.addSeparator()
            for mode, label in COLOR_MODE_LABELS.items():
                a = QAction(f"顏色：{label}", k, checkable=True, checked=self.chart_cfg["colors"] == mode)
                a.triggered.connect(lambda _=False, mode=mode: self.chart_change_requested.emit({"colors": mode}))
                k.addAction(a)
            k.addSeparator()
            for tf in TIMEFRAMES:
                a = QAction(f"週期 {TIMEFRAME_LABELS[tf]}", k, checkable=True,
                            checked=self.chart_cfg["timeframe"] == tf)
                a.triggered.connect(lambda _=False, tf=tf: self.chart_change_requested.emit({"timeframe": tf}))
                k.addAction(a)
        m.addSeparator()
        m.addAction("開啟控制後台…", self.admin_requested.emit)
        m.addSeparator()
        m.addAction("結束", self.quit_requested.emit)

    def toggle_currency(self) -> None:
        self.set_currency("TWD" if self.state.currency == "USDT" else "USDT")

    def set_currency(self, currency: str) -> None:
        self.state.currency = currency
        self.store.set_currency(currency)
        save_state(self.state)

    def set_always_on_top(self, on: bool) -> None:
        self.state.always_on_top = on
        pos = self.pos()
        self._apply_flags()
        self.move(pos)
        self.show()
        save_state(self.state)

    def toggle_visible(self) -> None:
        self.setVisible(not self.isVisible())
        self.state.visible = self.isVisible()
        save_state(self.state)
        self.visibility_changed.emit(self.state.visible)

    def _save_pos(self) -> None:
        pos = self.pos()
        if (self.state.x, self.state.y) != (pos.x(), pos.y()):
            self.state.x, self.state.y = pos.x(), pos.y()
            save_state(self.state)
