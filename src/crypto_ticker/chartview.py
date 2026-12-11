"""QPainter chart used on the card: line, area or candles, optional volume / grid / last-price line."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QSizePolicy, QWidget

from .charts import hi_lo

MUTED = QColor("#9a9a9a")


def fmt_level(v: float) -> str:
    if v >= 1000:
        return f"{v:,.0f}"
    if v >= 1:
        return f"{v:,.2f}"
    return f"{v:.4g}"


class ChartView(QWidget):
    def __init__(self, mode: str, width: int, height: int, *, volume=False, grid=False, last_line=False,
                 levels=False, parent=None):
        super().__init__(parent)
        self.mode = mode            # "line" | "area" | "candle"
        self.volume = volume
        self.grid = grid
        self.last_line = last_line
        self.levels = levels        # print period high / low at the right edge
        self.bars: list[tuple] = []
        self.up = QColor("#3ddc84")
        self.down = QColor("#ff5c5c")
        self.message = ""
        self.slots = 0              # fixed x-axis length (Taiwan 1D fills the session left to right)
        self.positions: list[int] | None = None
        self.setFixedHeight(height)
        self.setMinimumWidth(width)
        self.setSizePolicy(QSizePolicy.Policy.Expanding if width >= 150 else QSizePolicy.Policy.Fixed,
                           QSizePolicy.Policy.Fixed)
        if width < 150:
            self.setFixedWidth(width)
        # Let clicks fall through to the card (drag / expand handling lives there).
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def set_data(self, bars: list[tuple], up: str, down: str, message: str = "", slots: int = 0,
                 positions: list[int] | None = None) -> None:
        self.bars = list(bars)
        self.slots = slots
        # Slot of each bar on a fixed axis (Taiwan 1D: by time of day); default = sequential.
        self.positions = list(positions) if positions and len(positions) == len(bars) else None
        self.up, self.down = QColor(up), QColor(down)
        self.message = message
        self.update()

    # ---- painting ------------------------------------------------------------------
    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect())
        bars = self.bars
        if len(bars) < (1 if self.slots else 2):
            f = QFont(self.font())
            f.setPointSize(max(7, f.pointSize() - 2))
            p.setFont(f)
            p.setPen(MUTED)
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, self.message or ("…" if rect.width() < 150 else "載入中…"))
            return
        text_w = 0.0
        if self.levels:
            f = QFont(self.font())
            f.setPointSize(max(6, f.pointSize() - 3))
            p.setFont(f)
            hl = hi_lo(bars)
            fm = p.fontMetrics()
            labels = [fmt_level(hl[0]), fmt_level(hl[1])]
            text_w = max(fm.horizontalAdvance(s) for s in labels) + 6
        plot = rect.adjusted(1, 2, -1 - text_w, -2)
        vol_h = plot.height() * 0.22 if self.volume else 0.0
        price_rect = plot.adjusted(0, 0, 0, -(vol_h + (2 if vol_h else 0)))
        if self.levels:
            # High / low next to the price area (not the volume strip below it).
            p.setPen(MUTED)
            half = price_rect.height() / 2
            p.drawText(QRectF(rect.right() - text_w + 4, price_rect.top() - 2, text_w, half),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, labels[0])
            p.drawText(QRectF(rect.right() - text_w + 4, price_rect.center().y(), text_w, half + 2),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom, labels[1])

        if self.mode == "candle":
            hi = max(b[2] for b in bars)
            lo = min(b[3] for b in bars)
        else:
            hi = max(b[4] for b in bars)
            lo = min(b[4] for b in bars)
        span = (hi - lo) or abs(hi) * 0.001 or 1.0

        def y(v: float) -> float:
            return price_rect.top() + (hi - v) / span * price_rect.height()

        if self.grid:
            p.setPen(QPen(QColor(255, 255, 255, 22), 1))
            for i in range(1, 4):
                gy = price_rect.top() + price_rect.height() * i / 4
                p.drawLine(QPointF(price_rect.left(), gy), QPointF(price_rect.right(), gy))

        n = max(len(bars), self.slots, (max(self.positions) + 1) if self.positions else 0)
        idx = self.positions or list(range(len(bars)))
        if self.mode == "candle":
            step = plot.width() / n
            bw = max(1.0, step * 0.62)
            vmax = max((b[5] for b in bars), default=0) or 1.0
            for i, (_, o, h, l, c, v) in zip(idx, bars):
                x = plot.left() + i * step + step / 2
                col = self.up if c >= o else self.down
                p.setPen(QPen(col, 1))
                p.drawLine(QPointF(x, y(h)), QPointF(x, y(l)))
                top, bottom = y(max(o, c)), y(min(o, c))
                p.fillRect(QRectF(x - bw / 2, top, bw, max(1.0, bottom - top)), col)
                if vol_h:
                    vh = v / vmax * vol_h
                    vc = QColor(col)
                    vc.setAlpha(110)
                    p.fillRect(QRectF(x - bw / 2, plot.bottom() - vh, bw, vh), vc)
        else:
            col = self.up if bars[-1][4] >= bars[0][1] else self.down
            dx = plot.width() / max(n - 1, 1)
            pts = [QPointF(plot.left() + i * dx, y(b[4])) for i, b in zip(idx, bars)]
            if self.mode == "area":
                # Close the fill under the first and last real points, not the plot edges.
                poly = QPolygonF([QPointF(pts[0].x(), price_rect.bottom()), *pts,
                                  QPointF(pts[-1].x(), price_rect.bottom())])
                g = QLinearGradient(0, price_rect.top(), 0, price_rect.bottom())
                c1, c2 = QColor(col), QColor(col)
                c1.setAlpha(90)
                c2.setAlpha(0)
                g.setColorAt(0, c1)
                g.setColorAt(1, c2)
                path = QPainterPath()
                path.addPolygon(poly)
                p.fillPath(path, g)
            p.setPen(QPen(col, 1.4))
            p.drawPolyline(QPolygonF(pts))
            if vol_h:
                vmax = max((b[5] for b in bars), default=0) or 1.0
                vc = QColor(col)
                vc.setAlpha(110)
                bw = max(1.0, dx * 0.6)
                for i, b in zip(idx, bars):
                    vh = b[5] / vmax * vol_h
                    p.fillRect(QRectF(plot.left() + i * dx - bw / 2, plot.bottom() - vh, bw, vh), vc)

        if self.last_line:
            ly = y(bars[-1][4])
            p.setPen(QPen(QColor(255, 255, 255, 90), 1, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(price_rect.left(), ly), QPointF(price_rect.right(), ly))
