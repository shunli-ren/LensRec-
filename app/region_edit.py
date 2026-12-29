"""选区调整编辑器：框选完成后可随意拖动选区位置、拖动边框/四角改变大小。

v1.5.1 起支持多显示器 / 跨屏幕：
- 遮罩窗口覆盖整个「虚拟桌面」（所有显示器并集），因此可以把选区直接拖到第二个屏幕，
  也可以把选区缩放成横跨两块屏幕的大框；
- 坐标换算按「每块物理显示器 -> 对应 Qt 屏幕」逐屏映射，混合 DPI 下也不会错位；
- 鼠标命中/拖动在真实鼠标路径上直接读取系统物理光标坐标，避免跨屏 DPI 切换时的坐标跳变。

交互：
- 鼠标移到选区边框/四角变为缩放光标，按住拖动即可改变大小（8 个方向）；
- 鼠标移到选区内部变为移动光标，按住拖动即可移动整个选区（可跨屏）；
- Enter 或「✓ 完成」应用；Esc 或「取消」放弃；右键也可取消。

输出物理像素矩形 (left, top, width, height)，由主控制器更新翻译区域 / 录制区域 / 控制条位置。
"""

from __future__ import annotations

from typing import List, Optional, Tuple

from PySide6.QtCore import QObject, QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from . import theme, win32util
from .logging_setup import get_logger
from .overlay import qt_screen_for_monitor
from .qt_widgets import SingleClickButton

log = get_logger("region_edit")

_MIN_SIZE = 24  # 与录屏引擎最小区域一致

_BTN_STYLE = (
    "QPushButton{background:rgba(22,30,40,240);color:#EAF4FF;border:1px solid #3C6FA8;"
    "border-radius:5px;padding:3px 10px;font-family:'Microsoft YaHei UI';font-size:12px;}"
    "QPushButton:hover{background:rgba(44,96,150,245);}"
    "QPushButton:pressed{background:rgba(30,70,110,245);}"
)
_OK_STYLE = _BTN_STYLE.replace("border:1px solid #3C6FA8", "border:1px solid #4FD1A1") \
    .replace("rgba(22,30,40,240)", "rgba(24,92,74,242)")

_CURSORS = {
    "nw": Qt.CursorShape.SizeFDiagCursor,
    "se": Qt.CursorShape.SizeFDiagCursor,
    "ne": Qt.CursorShape.SizeBDiagCursor,
    "sw": Qt.CursorShape.SizeBDiagCursor,
    "n": Qt.CursorShape.SizeVerCursor,
    "s": Qt.CursorShape.SizeVerCursor,
    "e": Qt.CursorShape.SizeHorCursor,
    "w": Qt.CursorShape.SizeHorCursor,
    "move": Qt.CursorShape.SizeAllCursor,
}


def _intersect_rect(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> Optional[Tuple[int, int, int, int]]:
    x1 = max(a[0], b[0])
    y1 = max(a[1], b[1])
    x2 = min(a[0] + a[2], b[0] + b[2])
    y2 = min(a[1] + a[3], b[1] + b[3])
    if x2 <= x1 or y2 <= y1:
        return None
    return (int(x1), int(y1), int(x2 - x1), int(y2 - y1))


class _AdjustWindow(QWidget):
    def __init__(self, owner: "RegionAdjuster", phys_rect, min_size: int = _MIN_SIZE):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool)
        self._owner = owner
        self._rect: Tuple[int, int, int, int] = tuple(int(v) for v in phys_rect)
        self._min_size = int(min_size)
        self._mode: Optional[str] = None
        self._drag_start: Optional[Tuple[int, int]] = None
        self._drag_rect: Optional[Tuple[int, int, int, int]] = None
        self._done = False
        self._bounds: Tuple[int, int, int, int] = win32util.virtual_screen()

        # 建立「物理显示器 <-> Qt 屏幕」映射表；遮罩窗口覆盖全部屏幕组成的虚拟桌面
        screens = list(QGuiApplication.screens())
        vgeo = QRect()
        for s in screens:
            g = s.geometry()
            vgeo = g if vgeo.isNull() else vgeo.united(g)
        if vgeo.isNull():
            vgeo = QRect(0, 0, 1, 1)
        self._vgeo = vgeo

        self._entries: List[dict] = []
        seen_screens = set()
        for mon in win32util.monitors(force=True):
            scr = qt_screen_for_monitor(mon)
            if scr is None:
                continue
            seen_screens.add(id(scr))
            self._entries.append({
                "mon": mon,
                "screen": scr,
                "dpr": float(scr.devicePixelRatio() or 1.0),
            })
        # 极端情况下（显示器枚举不到）兜底：按每个 Qt 屏幕自身几何做 1:1 映射
        for scr in screens:
            if id(scr) in seen_screens:
                continue
            g = scr.geometry()
            dpr = float(scr.devicePixelRatio() or 1.0)
            mon = win32util.MonitorInfo(
                device=scr.name(), left=g.x(), top=g.y(),
                width=max(1, round(g.width() * dpr)), height=max(1, round(g.height() * dpr)),
                scale=dpr,
            )
            self._entries.append({"mon": mon, "screen": scr, "dpr": dpr})

        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setMouseTracking(True)
        self.setGeometry(vgeo)
        self.setWindowTitle("调整选区")

        # 选区旁的小工具条：尺寸 + 完成 / 取消
        self._bar = QWidget(self)
        self._bar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._bar.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation, True)
        self._bar.setStyleSheet(
            "QWidget{background:rgba(12,18,26,235);border:1px solid #2D4A68;border-radius:8px;}")
        lay = QHBoxLayout(self._bar)
        lay.setContentsMargins(8, 5, 8, 5)
        lay.setSpacing(6)
        self._lbl = QLabel("")
        self._lbl.setStyleSheet("color:#DCE9FA;font-family:'Microsoft YaHei UI';font-size:12px;"
                                "background:transparent;border:none;")
        lay.addWidget(self._lbl)
        self._btn_ok = SingleClickButton("✓ 完成 ⏎", self._bar)
        self._btn_ok.setStyleSheet(_OK_STYLE)
        self._btn_ok.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_ok.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._btn_ok.clicked.connect(self.accept_current)
        lay.addWidget(self._btn_ok)
        self._btn_cancel = SingleClickButton("取消 Esc", self._bar)
        self._btn_cancel.setStyleSheet(_BTN_STYLE)
        self._btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_cancel.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._btn_cancel.clicked.connect(self.cancel_current)
        lay.addWidget(self._btn_cancel)
        self._bar.adjustSize()
        self._layout_bar()

    # ------------------------------------------------------------------
    # 物理/逻辑坐标换算（逐屏映射，跨屏拖动也能正确换算）
    # ------------------------------------------------------------------
    @staticmethod
    def _mon_rect(entry: dict) -> Tuple[int, int, int, int]:
        m = entry["mon"]
        return (int(m.left), int(m.top), int(m.width), int(m.height))

    def _entry_for_phys_point(self, px: int, py: int) -> dict:
        for e in self._entries:
            m = e["mon"]
            if m.left <= px < m.left + m.width and m.top <= py < m.top + m.height:
                return e
        # 落在两屏间隙/边界外：选最近的
        def _dist(e: dict) -> int:
            m = e["mon"]
            dx = max(m.left - px, 0, px - (m.left + m.width))
            dy = max(m.top - py, 0, py - (m.top + m.height))
            return dx * dx + dy * dy
        return min(self._entries, key=_dist)

    def _entry_for_logical_point(self, gx: float, gy: float) -> dict:
        for e in self._entries:
            g = e["screen"].geometry()
            if g.x() <= gx < g.x() + g.width() and g.y() <= gy < g.y() + g.height():
                return e
        return self._entry_for_rectcenter(self._rect)

    def _entry_for_rectcenter(self, rect: Tuple[int, int, int, int]) -> dict:
        cx = rect[0] + rect[2] / 2.0
        cy = rect[1] + rect[3] / 2.0
        return self._entry_for_phys_point(int(cx), int(cy))

    def _phys_to_local_point(self, entry: dict, px: float, py: float) -> QPointF:
        m = entry["mon"]
        g = entry["screen"].geometry()
        dpr = entry["dpr"]
        return QPointF(
            (g.x() - self._vgeo.x()) + (px - m.left) / dpr,
            (g.y() - self._vgeo.y()) + (py - m.top) / dpr,
        )

    def _phys_to_local_rect(self, entry: dict, rect: Tuple[int, int, int, int]) -> QRectF:
        p = self._phys_to_local_point(entry, rect[0], rect[1])
        dpr = entry["dpr"]
        return QRectF(p.x(), p.y(), rect[2] / dpr, rect[3] / dpr)

    def _local_rectf(self) -> QRectF:
        """选区在遮罩窗口内的逻辑矩形（按选区中心所在屏幕映射；跨屏时用于工具条定位）。"""
        entry = self._entry_for_rectcenter(self._rect)
        return self._phys_to_local_rect(entry, self._rect)

    def _event_phys(self, pos: QPointF) -> Tuple[int, int]:
        """遮罩窗口内逻辑坐标 -> 系统物理像素坐标（先还原为全局逻辑坐标，再按所在屏幕换算）。"""
        gx = self._vgeo.x() + float(pos.x())
        gy = self._vgeo.y() + float(pos.y())
        entry = self._entry_for_logical_point(gx, gy)
        m = entry["mon"]
        g = entry["screen"].geometry()
        dpr = entry["dpr"]
        return (int(round(m.left + (gx - g.x()) * dpr)),
                int(round(m.top + (gy - g.y()) * dpr)))

    def _set_rect(self, rect) -> None:
        self._rect = tuple(int(v) for v in rect)
        self._layout_bar()
        self.update()

    # ------------------------------------------------------------------
    # 命中区域 / 光标
    # ------------------------------------------------------------------
    def _hit_zone(self, pos: QPointF) -> Optional[str]:
        """按物理像素做命中判断：跨屏 / 混合 DPI 时依然准确。"""
        if not self._entries:
            return None
        px, py = self._event_phys(pos)
        gx, gy = self._vgeo.x() + pos.x(), self._vgeo.y() + pos.y()
        dpr = self._entry_for_logical_point(gx, gy)["dpr"]
        edge, corner = 9.0 * dpr, 13.0 * dpr
        L, T, w, h = self._rect
        R, B = L + w, T + h
        if L - edge <= px <= R + edge and T - edge <= py <= B + edge:
            near_l = abs(px - L) <= edge
            near_r = abs(px - R) <= edge
            near_t = abs(py - T) <= edge
            near_b = abs(py - B) <= edge
            if near_l and near_t:
                return "nw"
            if near_r and near_t:
                return "ne"
            if near_l and near_b:
                return "sw"
            if near_r and near_b:
                return "se"
            if near_t and L <= px <= R:
                return "n"
            if near_b and L <= px <= R:
                return "s"
            if near_l and T <= py <= B:
                return "w"
            if near_r and T <= py <= B:
                return "e"
            if L <= px <= R and T <= py <= B:
                return "move"
        return None

    def _apply_cursor(self, zone: Optional[str]) -> None:
        self.setCursor(_CURSORS.get(zone or "", Qt.CursorShape.ArrowCursor))

    # ------------------------------------------------------------------
    # 拖拽计算（独立成方法，便于自动化自检）
    # ------------------------------------------------------------------
    def _calc_rect(self, mode: str, start: Tuple[int, int, int, int],
                   dx: int, dy: int) -> Tuple[int, int, int, int]:
        """以整个虚拟桌面为边界计算新矩形：可跨屏移动 / 放大到副屏。"""
        x, y, w, h = (int(v) for v in start)
        ml, mt, mw, mh = (int(v) for v in self._bounds)
        mr, mb = ml + mw, mt + mh
        mn = self._min_size
        if mode == "move":
            nl = max(ml, min(mr - w, x + dx))
            nt = max(mt, min(mb - h, y + dy))
            return int(nl), int(nt), int(w), int(h)
        L, T, R, B = x, y, x + w, y + h
        if "w" in mode:
            L = max(ml, min(R - mn, L + dx))
        if "e" in mode:
            R = min(mr, max(L + mn, R + dx))
        if "n" in mode:
            T = max(mt, min(B - mn, T + dy))
        if "s" in mode:
            B = min(mb, max(T + mn, B + dy))
        return int(L), int(T), int(R - L), int(B - T)

    def _begin_drag(self, pos: QPointF, button=Qt.MouseButton.LeftButton,
                    use_cursor: bool = False) -> None:
        if button == Qt.MouseButton.RightButton:
            self.cancel_current()
            return
        if button != Qt.MouseButton.LeftButton:
            return
        zone = self._hit_zone(pos)
        if not zone:
            return
        self._mode = zone
        # 真实鼠标操作时直接读系统物理光标坐标：跨屏 / 高 DPI 下不会出现坐标跳变
        self._drag_start = win32util.get_cursor_pos() if use_cursor else self._event_phys(pos)
        self._drag_rect = self._rect
        self._bounds = win32util.virtual_screen()  # 刷新虚拟桌面范围（防止使用中插拔显示器）
        self._apply_cursor(zone)

    def _drag_to(self, pos: QPointF, use_cursor: bool = False) -> None:
        if not self._mode or self._drag_start is None or self._drag_rect is None:
            self._apply_cursor(self._hit_zone(pos))
            return
        if use_cursor:
            px, py = win32util.get_cursor_pos()
        else:
            px, py = self._event_phys(pos)
        dx = px - self._drag_start[0]
        dy = py - self._drag_start[1]
        self._set_rect(self._calc_rect(self._mode, self._drag_rect, dx, dy))

    def _end_drag(self) -> None:
        self._mode = None
        self._drag_start = None
        self._drag_rect = None

    # ------------------------------------------------------------------
    # Qt 事件
    # ------------------------------------------------------------------
    def mousePressEvent(self, e) -> None:  # noqa: N802
        self._begin_drag(e.position(), e.button(), use_cursor=True)

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        self._drag_to(e.position(), use_cursor=True)

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self._end_drag()
            self._apply_cursor(self._hit_zone(e.position()))

    def keyPressEvent(self, e) -> None:  # noqa: N802
        if e.key() == Qt.Key.Key_Escape:
            self.cancel_current()
        elif e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.accept_current()

    def closeEvent(self, e) -> None:  # noqa: N802
        if not self._done:
            self._done = True
            try:
                self._owner.cancelled.emit()
            except Exception:
                pass
        e.accept()

    def accept_current(self) -> None:
        if self._done:
            return
        self._done = True
        rect = tuple(int(v) for v in self._rect)
        self._owner.accepted.emit(rect)
        self.close()

    def cancel_current(self) -> None:
        if self._done:
            return
        self._done = True
        self._owner.cancelled.emit()
        self.close()

    # ------------------------------------------------------------------
    # 布局 / 绘制
    # ------------------------------------------------------------------
    def _screen_local_area(self, entry: dict) -> QRectF:
        g = entry["screen"].geometry()
        return QRectF(g.x() - self._vgeo.x(), g.y() - self._vgeo.y(), g.width(), g.height())

    def _layout_bar(self) -> None:
        entry = self._entry_for_rectcenter(self._rect)
        lr = self._phys_to_local_rect(entry, self._rect)
        area = self._screen_local_area(entry)
        self._lbl.setText(f"选区  {self._rect[2]} × {self._rect[3]}")
        self._bar.adjustSize()
        bw, bh = self._bar.width(), self._bar.height()
        x = int(lr.right() + 1 - bw)
        y = int(lr.bottom() + 10)
        if y + bh > area.bottom() - 6:
            y = int(lr.top() - bh - 10)
        if y < area.top() + 6:
            y = int(lr.top() + 8)
        x = max(int(area.left()) + 6, min(x, int(area.right()) - bw - 6))
        y = max(int(area.top()) + 6, min(y, int(area.bottom()) - bh - 6))
        self._bar.move(x, y)
        self._bar.show()
        self._bar.raise_()

    def paintEvent(self, e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(6, 10, 16, 130))

        # 逐屏清除选区内部（跨屏选区在每块屏幕上按各自缩放扣出）
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
        for entry in self._entries:
            seg = _intersect_rect(self._rect, self._mon_rect(entry))
            if seg is not None:
                p.fillRect(self._phys_to_local_rect(entry, seg), Qt.GlobalColor.transparent)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)

        # 边框：逐屏画各自可见段（跟随设置里的选区边框颜色）
        border = theme.parse_color(self._owner._border_color, theme.DEFAULT_BORDER_COLOR)
        p.setPen(QPen(QColor(border), 2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        for entry in self._entries:
            seg = _intersect_rect(self._rect, self._mon_rect(entry))
            if seg is not None:
                p.drawRect(self._phys_to_local_rect(entry, seg))

        # 8 个缩放手柄（四角 + 四边中点）：按手柄物理位置所在屏幕换算
        hs = 4.5
        L, T, w, h = self._rect
        R, B = L + w, T + h
        pts_phys = [
            (L, T), (L + w / 2.0, T), (R, T),
            (L, T + h / 2.0), (R, T + h / 2.0),
            (L, B), (L + w / 2.0, B), (R, B),
        ]
        p.setPen(QPen(border.darker(135), 1.5))
        p.setBrush(QColor("#EAF4FF"))
        for px, py in pts_phys:
            entry = self._entry_for_phys_point(int(round(px)), int(round(py)))
            lp = self._phys_to_local_point(entry, px, py)
            p.drawRect(QRectF(lp.x() - hs, lp.y() - hs, hs * 2, hs * 2))

        # 顶部操作提示：放在选区中心所在的屏幕上，避免落在两块屏幕之间的接缝
        entry = self._entry_for_rectcenter(self._rect)
        area = self._screen_local_area(entry)
        p.setPen(QColor("#EAF4FF"))
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(15)
        p.setFont(f)
        hint = "拖动边框/四角缩放 · 拖动框内移动（可跨屏）· Enter 完成 · Esc 取消"
        box_w = min(max(620.0, area.width() - 40.0), 860.0)
        box = QRectF(area.left() + (area.width() - box_w) / 2, area.top() + 20, box_w, 34)
        p.fillRect(box, QColor(10, 16, 24, 225))
        p.drawText(box, Qt.AlignmentFlag.AlignCenter, hint)


class RegionAdjuster(QObject):
    """选区调整模式的对外入口。"""

    accepted = Signal(object)   # 新的物理像素矩形 (left, top, width, height)
    cancelled = Signal()

    def __init__(self):
        super().__init__()
        self._win: Optional[_AdjustWindow] = None
        self._border_color = theme.DEFAULT_BORDER_COLOR

    def set_border_color(self, color) -> None:
        """v1.8.3：选区调整模式的预览边框颜色（跟随设置里的选区边框颜色）。"""
        self._border_color = theme.normalize_hex(color, theme.DEFAULT_BORDER_COLOR)
        if self._win is not None:
            try:
                self._win.update()
            except Exception:
                pass

    @property
    def window(self) -> Optional[_AdjustWindow]:
        return self._win

    @property
    def rect_phys(self) -> Optional[Tuple[int, int, int, int]]:
        return self._win._rect if self._win is not None else None

    def start(self, rect: Tuple[int, int, int, int], min_size: int = _MIN_SIZE) -> bool:
        rect = tuple(int(v) for v in rect)
        if self._win is not None:
            try:
                self._win.close()
            except Exception:
                pass
            self._win = None
        if not QGuiApplication.screens():
            log.warning("调整选区初始化失败：没有可用显示器 %s", rect)
            return False
        try:
            self._win = _AdjustWindow(self, rect, min_size=min_size)
        except Exception as exc:  # noqa: BLE001
            log.exception("调整选区窗口创建失败: %s", exc)
            self._win = None
            return False
        self._win.setGeometry(self._win._vgeo)
        self._win.show()
        self._win.raise_()
        self._win.activateWindow()
        self._win.setFocus()
        log.info("进入选区调整：%s（覆盖虚拟桌面 %s）", rect, self._win._vgeo)
        return True

    def abort(self) -> None:
        if self._win is not None:
            try:
                self._win.cancel_current()
            except Exception:
                pass