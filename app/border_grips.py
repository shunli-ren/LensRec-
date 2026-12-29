"""选区边框直接操作层：不用进入全屏调整模式，直接在选区边框上拖动即可缩放/移动。

组成：
- 4 条边 + 4 个角 + 1 个「✥ 移动」标签，共 9 个透明小窗口，只覆盖边框附近几像素；
  选区内部完全不拦截鼠标，默认穿透模式下仍可正常点击、滚动、输入底层软件；
- 拖动任意边框/四角：沿 8 个方向缩放选区（限制在当前显示器内，最小 24px）；
- 拖动上边框外侧的「✥ 移动」标签：移动整个选区；
- 拖动时显示实时蓝框预览与尺寸；松开鼠标立即应用；拖动中右键可取消；
- 所有小窗口与预览框都使用 WDA_EXCLUDEFROMCAPTURE 从截图中排除，不会被录进视频/截图。

物理像素矩形 (left, top, width, height) 的更新由主控制器接收 finished 信号后统一应用。
"""

from __future__ import annotations

from typing import Dict, Optional, Tuple

from PySide6.QtCore import QObject, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QWidget

from . import theme, win32util
from .logging_setup import get_logger
from .overlay import logical_geometry

log = get_logger("border_grips")

_MIN_SIZE = 24
_EDGE_T = 7       # 边框两侧可抓取的逻辑像素厚度
_CORNER = 16      # 四角手柄窗口边长（逻辑像素）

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


def calc_rect(mode: str, start: Tuple[int, int, int, int], dx: int, dy: int,
              bounds_rect: Tuple[int, int, int, int], min_size: int = _MIN_SIZE) -> Tuple[int, int, int, int]:
    """按拖拽方向和位移计算新物理矩形。

    bounds_rect 传入整个虚拟桌面（所有显示器并集），因此选区可以自由跨屏移动/缩放，
    不再被限制在起始的那一块显示器里；同时保证最小尺寸且不拖出虚拟桌面。
    """
    x, y, w, h = (int(v) for v in start)
    ml, mt, mw, mh = (int(v) for v in bounds_rect)
    mr, mb = ml + mw, mt + mh
    mn = int(min_size)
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


class _GripWindow(QWidget):
    """一个边框抓手小窗口（透明、无边框、置顶、不抢焦点、不进入截图）。"""

    def __init__(self, owner: "BorderGripOverlay", zone: str):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool)
        self._owner = owner
        self._zone = zone
        self._styled = False
        self._excluded = False
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setCursor(_CURSORS.get(zone, Qt.CursorShape.ArrowCursor))
        self.setToolTip({
            "move": "按住拖动：移动整个选区",
            "n": "按住拖动：调整上边",
            "s": "按住拖动：调整下边",
            "e": "按住拖动：调整右边",
            "w": "按住拖动：调整左边",
            "nw": "按住拖动：缩放左上角",
            "ne": "按住拖动：缩放右上角",
            "sw": "按住拖动：缩放左下角",
            "se": "按住拖动：缩放右下角",
        }.get(zone, ""))
        if self._zone == "move":
            self.setFixedHeight(22)
        elif self._zone in ("n", "s"):
            # 上下边横跨整个选区宽度，只固定厚度
            self.setFixedHeight(_EDGE_T * 2)
        elif self._zone in ("w", "e"):
            # 左右边竖跨整个选区高度，只固定宽度
            self.setFixedWidth(_EDGE_T * 2)
        elif self._zone in ("nw", "ne", "sw", "se"):
            self.setFixedSize(_CORNER, _CORNER)

    # ---- 鼠标交互 ----
    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self._owner._begin_drag(self._zone, self)
            e.accept()
        elif e.button() == Qt.MouseButton.RightButton and self._owner.dragging:
            self._owner.cancel_drag()
            e.accept()
        else:
            super().mousePressEvent(e)

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        if self._owner.dragging:
            self._owner._drag_to()
            e.accept()
        else:
            super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton and self._owner.dragging:
            self._owner._end_drag()
            e.accept()
        else:
            super().mouseReleaseEvent(e)

    # ---- 绘制 ----
    def paintEvent(self, e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        # 关键：铺一层 alpha=1 的极淡底色，让分层透明窗口整块都能命中鼠标
        p.fillRect(self.rect(), QColor(0, 0, 0, 1))
        base = theme.parse_color(self._owner.border_color, theme.DEFAULT_BORDER_COLOR)
        if self._zone in ("nw", "ne", "sw", "se"):
            c = self.rect().center()
            p.setPen(QPen(base.darker(135), 1.5))
            p.setBrush(QColor("#EAF4FF"))
            p.drawRect(QRectF(c.x() - 4.5, c.y() - 4.5, 9, 9))
        elif self._zone in ("n", "s"):
            w, h = self.width(), self.height()
            bar = QRectF(w / 2 - 14, h / 2 - 2.5, 28, 5)
            p.setPen(Qt.PenStyle.NoPen)
            edge = QColor(base)
            edge.setAlpha(220)
            p.setBrush(edge)
            p.drawRoundedRect(bar, 2.5, 2.5)
        elif self._zone in ("w", "e"):
            w, h = self.width(), self.height()
            bar = QRectF(w / 2 - 2.5, h / 2 - 14, 5, 28)
            p.setPen(Qt.PenStyle.NoPen)
            edge = QColor(base)
            edge.setAlpha(220)
            p.setBrush(edge)
            p.drawRoundedRect(bar, 2.5, 2.5)
        elif self._zone == "move":
            edge = QColor(base)
            edge.setAlpha(245)
            p.setPen(QPen(edge, 1))
            p.setBrush(QColor(14, 22, 34, 238))
            p.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 6, 6)
            p.setPen(theme.parse_color(self._owner.text_color, theme.DEFAULT_BAR_TEXT_COLOR))
            f = QFont("Microsoft YaHei UI")
            f.setPixelSize(11)
            p.setFont(f)
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "✥ 移动")


class _DragPreview(QWidget):
    """拖动选区边框时的实时蓝框预览（透明、鼠标穿透、不进入截图）。"""

    def __init__(self):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._rect: Optional[Tuple[int, int, int, int]] = None
        self._geo: Optional[QRect] = None
        self._excluded = False
        self._border_color = theme.DEFAULT_BORDER_COLOR
        self._text_color = theme.DEFAULT_BAR_TEXT_COLOR

    def set_theme(self, border_color, text_color) -> None:
        self._border_color = theme.normalize_hex(border_color, theme.DEFAULT_BORDER_COLOR)
        self._text_color = theme.normalize_hex(text_color, theme.DEFAULT_BAR_TEXT_COLOR)
        self.update()

    def _ensure_style(self) -> None:
        try:
            hwnd = int(self.winId())
            win32util.apply_overlay_style(hwnd, True)   # 穿透 + 不抢焦点
            win32util.set_topmost(hwnd)
            if not self._excluded:
                self._excluded = win32util.exclude_from_capture(hwnd)
        except Exception as exc:  # noqa: BLE001
            log.debug("预览框置顶/排除截图设置失败: %s", exc)

    def show_rect(self, phys_rect: Tuple[int, int, int, int]) -> None:
        rect = tuple(int(v) for v in phys_rect)
        geo, _ = logical_geometry(rect)
        # 预览层覆盖整个虚拟桌面（所有屏幕并集）：跨屏拖动时蓝框能连续显示在两块屏幕上
        vgeo = QRect()
        for s in QGuiApplication.screens():
            g = s.geometry()
            vgeo = g if vgeo.isNull() else vgeo.united(g)
        if vgeo.isNull():
            vgeo = geo
        if self.geometry() != vgeo:
            self.setGeometry(vgeo)
        self._rect = rect
        self._geo = geo
        if not self.isVisible():
            self.show()
        self._ensure_style()
        self.update()
        self.raise_()

    def paintEvent(self, e) -> None:  # noqa: N802
        if self._geo is None or self._rect is None:
            return
        lr = QRectF(self._geo.x() - self.x(), self._geo.y() - self.y(),
                    max(1, self._geo.width()), max(1, self._geo.height()))
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        base = theme.parse_color(self._border_color, theme.DEFAULT_BORDER_COLOR)
        # 四边框（跟随设置里的选区边框颜色）
        p.setPen(QPen(QColor(base), 2.5))
        fill = QColor(base)
        fill.setAlpha(18)
        p.setBrush(fill)
        p.drawRect(lr)
        # 8 个缩放手柄
        hs = 4.5
        pts = [
            (lr.left(), lr.top()), (lr.center().x(), lr.top()), (lr.right(), lr.top()),
            (lr.left(), lr.center().y()), (lr.right(), lr.center().y()),
            (lr.left(), lr.bottom()), (lr.center().x(), lr.bottom()), (lr.right(), lr.bottom()),
        ]
        p.setPen(QPen(base.darker(135), 1.5))
        p.setBrush(QColor("#EAF4FF"))
        for px, py in pts:
            p.drawRect(QRectF(px - hs, py - hs, hs * 2, hs * 2))
        # 尺寸标签
        text = f"{self._rect[2]} × {self._rect[3]}"
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(12)
        p.setFont(f)
        tw = p.fontMetrics().horizontalAdvance(text) + 16
        th = 22.0
        tx = lr.left()
        ty = lr.top() - th - 6
        if ty < 2:
            ty = lr.top() + 6
        tx = max(2.0, min(tx, self.width() - tw - 2.0))
        box = QRectF(tx, ty, tw, th)
        box_edge = base.darker(115)
        box_edge.setAlpha(235)
        p.setPen(QPen(box_edge, 1))
        p.setBrush(QColor(12, 18, 26, 235))
        p.drawRoundedRect(box, 5, 5)
        p.setPen(theme.parse_color(self._text_color, theme.DEFAULT_BAR_TEXT_COLOR))
        p.drawText(box, Qt.AlignmentFlag.AlignCenter, text)


class BorderGripOverlay(QObject):
    """选区边框直接操作层的对外入口。"""

    started = Signal()            # 开始拖动
    finished = Signal(object)     # 松开鼠标：新的物理像素矩形 (left, top, width, height)
    cancelled = Signal()          # 右键取消

    def __init__(self) -> None:
        super().__init__()
        self._grips: Dict[str, _GripWindow] = {}
        self._preview = _DragPreview()
        self._rect: Optional[Tuple[int, int, int, int]] = None
        self._shown = False
        self._dragging = False
        self._mode = ""
        self._start_rect: Optional[Tuple[int, int, int, int]] = None
        self._start_cursor: Tuple[int, int] = (0, 0)
        self._cur_rect: Optional[Tuple[int, int, int, int]] = None
        self._bounds_rect: Tuple[int, int, int, int] = win32util.virtual_screen()
        self._grab_widget: Optional[_GripWindow] = None
        # v1.8.3：边框与「✥ 移动」文字颜色（设置面板可改）
        self.border_color = theme.DEFAULT_BORDER_COLOR
        self.text_color = theme.DEFAULT_BAR_TEXT_COLOR

    def set_theme(self, border_color=None, text_color=None) -> None:
        """更新边框手柄/拖动预览的边框色与文字色（所有颜色实时刷新）。"""
        if border_color is not None:
            self.border_color = theme.normalize_hex(border_color, theme.DEFAULT_BORDER_COLOR)
        if text_color is not None:
            self.text_color = theme.normalize_hex(text_color, theme.DEFAULT_BAR_TEXT_COLOR)
        self._preview.set_theme(self.border_color, self.text_color)
        for g in self._grips.values():
            try:
                g.update()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    @property
    def rect_phys(self) -> Optional[Tuple[int, int, int, int]]:
        return self._rect

    @property
    def dragging(self) -> bool:
        return self._dragging

    @property
    def is_shown(self) -> bool:
        return bool(self._shown or self._dragging)

    # ------------------------------------------------------------------
    # 放置 / 隐藏
    # ------------------------------------------------------------------
    def _ensure_grips(self) -> None:
        if self._grips:
            return
        for zone in ("n", "s", "w", "e", "nw", "ne", "sw", "se", "move"):
            self._grips[zone] = _GripWindow(self, zone)

    def _style_grip(self, g: _GripWindow) -> None:
        g.show()
        g.raise_()
        try:
            hwnd = int(g.winId())
            if not g._styled:
                win32util.set_clickable_tool(hwnd)
                g._styled = True
            win32util.set_topmost(hwnd)
            if not g._excluded:
                g._excluded = win32util.exclude_from_capture(hwnd)
        except Exception as exc:  # noqa: BLE001
            log.debug("边框手柄置顶/排除截图设置失败: %s", exc)

    def place(self, phys_rect: Tuple[int, int, int, int]) -> None:
        """按选区物理矩形摆放 4 边 + 4 角 + 移动标签（只覆盖边框附近）。"""
        if self._dragging:
            return
        rect = tuple(int(v) for v in phys_rect)
        if len(rect) != 4 or rect[2] < 8 or rect[3] < 8:
            self.hide()
            return
        # 同一选区且手柄都还在显示：不重复摆位/置顶/改样式（控制条和边框同步会频繁调用）
        if self._shown and self._rect == rect and self._grips and \
                all(g.isVisible() for g in self._grips.values()):
            return
        self._rect = rect
        self._shown = True
        self._ensure_grips()
        geo, _ = logical_geometry(rect)
        screen = QGuiApplication.screenAt(geo.center()) or QGuiApplication.primaryScreen()
        sg = screen.availableGeometry() if screen is not None else geo
        gw, gh = max(1, int(geo.width())), max(1, int(geo.height()))
        T = _EDGE_T
        C = _CORNER
        L, Tp, R, B = geo.left(), geo.top(), geo.right() + 1, geo.bottom() + 1

        geoms: Dict[str, QRect] = {
            "n": QRect(L - T, Tp - T, gw + 2 * T, 2 * T),
            "s": QRect(L - T, B - T, gw + 2 * T, 2 * T),
            "w": QRect(L - T, Tp + T, 2 * T, max(1, gh - 2 * T)),
            "e": QRect(R - T, Tp + T, 2 * T, max(1, gh - 2 * T)),
            "nw": QRect(L - C // 2, Tp - C // 2, C, C),
            "ne": QRect(R - C // 2, Tp - C // 2, C, C),
            "sw": QRect(L - C // 2, B - C // 2, C, C),
            "se": QRect(R - C // 2, B - C // 2, C, C),
        }
        for zone, g in geoms.items():
            self._grips[zone].setGeometry(g)

        # 「✥ 移动」标签：贴在上边框外侧，左右不超出选框；顶部没空间时放进上边框内侧
        mg = self._grips["move"]
        mw = max(24, min(62, gw))
        mh = 22
        mx = int(geo.center().x() - mw // 2)
        mx = max(L, min(mx, R - mw))
        my = Tp - mh - 4
        if my < sg.top() + 2:
            my = Tp + 2
        if my + mh > sg.bottom() + 1:
            my = max(sg.top() + 2, sg.bottom() + 1 - mh - 2)
        mg.setFixedSize(int(mw), mh)
        mg.setGeometry(int(mx), int(my), int(mw), mh)

        # 先显示边，再显示角，最后显示移动标签，保证角/标签在上层
        for zone in ("n", "s", "w", "e", "nw", "ne", "sw", "se", "move"):
            self._style_grip(self._grips[zone])

    def hide(self) -> None:
        # 已经隐藏时不重复 hide 9 个窗口（控制条/录制状态频繁同步时会反复调用）
        if not self._shown and not any(g.isVisible() for g in self._grips.values()):
            return
        self._shown = False
        for g in self._grips.values():
            try:
                g.hide()
            except Exception:
                pass
        try:
            self._preview.hide()
        except Exception:
            pass

    def refresh_topmost(self) -> None:
        if not self._shown or self._dragging:
            return
        for g in self._grips.values():
            if g.isVisible():
                hwnd = int(g.winId())
                if win32util.is_topmost(hwnd):
                    continue
                try:
                    win32util.set_topmost(hwnd)
                except Exception:
                    pass

    def dispose(self) -> None:
        """多选区关闭时销毁 9 个抓手小窗口和预览框（不影响其他选区的实例）。"""
        self._shown = False
        for g in self._grips.values():
            try:
                g.hide()
                g.close()
                g.deleteLater()
            except Exception:
                pass
        self._grips.clear()
        try:
            self._preview.hide()
            self._preview.close()
            self._preview.deleteLater()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 拖拽（独立成方法，便于自动化自检；explicit_cursor 可传入物理坐标）
    # ------------------------------------------------------------------
    def _begin_drag(self, zone: str, widget: Optional[_GripWindow] = None,
                    explicit_cursor: Optional[Tuple[int, int]] = None) -> None:
        if self._dragging or self._rect is None:
            return
        self._dragging = True
        self._mode = zone
        self._start_rect = self._rect
        self._cur_rect = self._rect
        self._start_cursor = tuple(int(v) for v in (explicit_cursor or win32util.get_cursor_pos()))
        self._grab_widget = widget
        if widget is not None:
            try:
                widget.grabMouse()
            except Exception:
                pass
        # 整个虚拟桌面（主屏 + 副屏）都是可拖动范围，支持把选区直接拖到第二个屏幕
        self._bounds_rect = win32util.virtual_screen()
        for zone, g in self._grips.items():
            # 正在拖动的抓手窗口必须保持可见，否则隐藏窗口会释放鼠标捕获，拖出边框后就收不到移动事件
            if widget is not None and g is widget:
                continue
            g.hide()
        self._preview.show_rect(self._start_rect)
        self.started.emit()

    def _drag_to(self, explicit_cursor: Optional[Tuple[int, int]] = None) -> None:
        if not self._dragging or self._start_rect is None:
            return
        cx, cy = (explicit_cursor if explicit_cursor is not None else win32util.get_cursor_pos())
        dx = int(cx) - int(self._start_cursor[0])
        dy = int(cy) - int(self._start_cursor[1])
        rect = calc_rect(self._mode, self._start_rect, dx, dy, self._bounds_rect, _MIN_SIZE)
        self._cur_rect = rect
        self._preview.show_rect(rect)

    def _end_drag(self) -> None:
        if not self._dragging:
            return
        self._dragging = False
        if self._grab_widget is not None:
            try:
                self._grab_widget.releaseMouse()
            except Exception:
                pass
        self._grab_widget = None
        try:
            self._preview.hide()
        except Exception:
            pass
        rect = self._cur_rect or self._start_rect or self._rect
        self._mode = ""
        self._start_rect = None
        self._cur_rect = None
        if rect:
            self.finished.emit(tuple(int(v) for v in rect))

    def cancel_drag(self) -> None:
        if not self._dragging:
            return
        self._dragging = False
        if self._grab_widget is not None:
            try:
                self._grab_widget.releaseMouse()
            except Exception:
                pass
        self._grab_widget = None
        try:
            self._preview.hide()
        except Exception:
            pass
        self._mode = ""
        self._start_rect = None
        self._cur_rect = None
        self.cancelled.emit()