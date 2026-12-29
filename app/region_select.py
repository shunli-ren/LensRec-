"""鼠标拖拽框选屏幕区域（支持多显示器、跨屏框选、不同 DPI），并在框选后提供动作条。

交互流程（翻译 + 录屏共用同一个框选区域）：
1. 全屏半透明遮罩上按住左键拖拽，框出要处理的屏幕区域（物理像素坐标）；
   v1.5.1 起可在任意一块屏幕上起手，直接拖到第二块屏幕，框选范围是整个虚拟桌面；
   所有显示器遮罩实时同步显示选区（真正跨屏可视化）；
2. 松开鼠标后，选区旁弹出动作条（独立置顶小窗，始终出现在选区所在的屏幕；
   跨屏选区时出现在松开鼠标/选区右下角附近，不会被起始屏幕裁掉）：
   - 「翻译 + 录制 ⏎」：把选区同时设为实时翻译区域和录制区域，一边翻译一边录屏（默认动作）；
   - 「仅翻译 T」：只做实时翻译（之后按 F9 仍可录制这同一个区域）；
   - 「仅录制 R」：只录制该选区；
   - 「截图翻译 S」：截图 → OCR → 翻译 → 生成译文图片（1:1 原位覆盖）；
   - 「OCR 复制 O」：只识别选区文字并复制到剪贴板；
   - 「取消 Esc」。
3. 快捷键：Enter 翻译+录制、T 仅翻译、R 仅录制、S 截图翻译、O OCR 复制、Esc / 右键取消。
4. 也可以由调用方指定 auto_action（例如按 F1 直接进入“框选即截图翻译”，托盘“框选并录制…”同理），
   松开鼠标后不再弹动作条，直接执行对应动作。
"""

from __future__ import annotations

from typing import List, Optional, Tuple

from PySide6.QtCore import QObject, QPoint, QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QWidget

from . import theme, win32util
from .logging_setup import get_logger
from .overlay import logical_geometry, qt_screen_for, qt_screen_for_monitor
from .qt_widgets import SingleClickButton

log = get_logger("region")

_BTN_STYLE = (
    "QPushButton{background:rgba(22,30,40,240);color:#EAF4FF;border:1px solid #3C6FA8;"
    "border-radius:5px;padding:4px 10px;font-family:'Microsoft YaHei UI';font-size:12px;}"
    "QPushButton:hover{background:rgba(44,96,150,245);}"
    "QPushButton:pressed{background:rgba(30,70,110,245);}"
    "QPushButton:disabled{color:#8A97A8;border-color:#2C3A4A;}"
)
_REC_BTN_STYLE = _BTN_STYLE.replace("border:1px solid #3C6FA8", "border:1px solid #C0554B")
_SNAP_BTN_STYLE = _BTN_STYLE.replace("border:1px solid #3C6FA8", "border:1px solid #8A6FD0")
_BOTH_BTN_STYLE = (
    "QPushButton{background:rgba(28,106,86,245);color:#F0FFF8;border:1px solid #4FD1A1;"
    "border-radius:5px;padding:4px 12px;font-family:'Microsoft YaHei UI';font-size:12px;font-weight:600;}"
    "QPushButton:hover{background:rgba(40,140,112,250);}"
    "QPushButton:pressed{background:rgba(24,88,70,245);}"
)

# 动作 -> 按钮文字（默认第一个是“翻译 + 录制”一体化动作）
_ACTIONS = [
    ("both", "翻译 + 录制 ⏎", _BOTH_BTN_STYLE),
    ("translate", "仅翻译 T", _BTN_STYLE),
    ("record", "仅录制 R", _REC_BTN_STYLE),
    ("snapshot", "截图翻译 S", _SNAP_BTN_STYLE),
    ("ocr", "OCR 复制 O", _BTN_STYLE),
]


class _ActionBar(QWidget):
    """框选完成后的动作条：独立置顶工具窗口，可跨越显示器出现在选区旁。"""

    def __init__(self, selector: "RegionSelector"):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool)
        self.selector = selector
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation, True)
        # 不抢焦点：点击动作条按钮时键盘快捷键（Enter/T/R/S/O/Esc）仍由框选窗口处理
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setStyleSheet(
            "QWidget{background:rgba(12,18,26,235);border:1px solid #2D4A68;border-radius:8px;}")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(6)
        self.buttons: List[SingleClickButton] = []
        for action, text, style in _ACTIONS:
            b = SingleClickButton(text, self)
            b.setStyleSheet(style)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.clicked.connect(lambda checked=False, a=action: self.selector.confirm_action(a))
            lay.addWidget(b)
            self.buttons.append(b)
        b_cancel = SingleClickButton("取消 Esc", self)
        b_cancel.setStyleSheet(_BTN_STYLE)
        b_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        b_cancel.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        b_cancel.clicked.connect(self.selector.cancel)
        lay.addWidget(b_cancel)
        self.adjustSize()
        self.hide()


class _SelectorWindow(QWidget):
    def __init__(self, selector: "RegionSelector", screen):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool)
        self.selector = selector
        self.screen = screen
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setMouseTracking(True)
        self.setGeometry(screen.geometry())
        self._p0: Optional[QPoint] = None
        self._p1: Optional[QPoint] = None
        self._phys0: Optional[Tuple[int, int]] = None
        self._dpr = float(screen.devicePixelRatio() or 1.0)
        # 该遮罩窗口对应的物理显示器矩形（跨屏框选时用于把共享物理矩形换算到本屏坐标）
        self._mon_rect = self._resolve_mon_rect(screen)
        self._pending_rect: Optional[Tuple[int, int, int, int]] = None

        # 兼容旧测试/旧接口：动作条与按钮由 RegionSelector 统一持有（独立顶层窗口）
        self._bar = selector.action_bar
        self._buttons = selector.action_bar.buttons

    def _resolve_mon_rect(self, screen) -> Tuple[int, int, int, int]:
        for m in win32util.monitors():
            if qt_screen_for_monitor(m) is screen:
                return (int(m.left), int(m.top), int(m.width), int(m.height))
        g = screen.geometry()
        dpr = self._dpr
        return (int(round(g.x() * dpr)), int(round(g.y() * dpr)),
                max(1, int(round(g.width() * dpr))), max(1, int(round(g.height() * dpr))))

    # ---------- 坐标换算 ----------
    def _phys_to_local_rect(self, phys: Tuple[int, int, int, int]) -> Optional[QRectF]:
        mx, my, mw, mh = self._mon_rect
        x1 = max(phys[0], mx)
        y1 = max(phys[1], my)
        x2 = min(phys[0] + phys[2], mx + mw)
        y2 = min(phys[1] + phys[3], my + mh)
        if x2 <= x1 or y2 <= y1:
            return None
        return QRectF((x1 - mx) / self._dpr, (y1 - my) / self._dpr,
                      (x2 - x1) / self._dpr, (y2 - y1) / self._dpr)

    def _contains_phys_point(self, px: int, py: int) -> bool:
        mx, my, mw, mh = self._mon_rect
        return mx <= px < mx + mw and my <= py < my + mh

    def _intersects_phys_rect(self, phys: Optional[Tuple[int, int, int, int]]) -> bool:
        if phys is None:
            return False
        mx, my, mw, mh = self._mon_rect
        return not (phys[0] + phys[2] <= mx or phys[0] >= mx + mw
                    or phys[1] + phys[3] <= my or phys[1] >= my + mh)

    # ---------- 事件 ----------
    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.RightButton:
            self.selector.cancel()
            return
        if e.button() != Qt.MouseButton.LeftButton:
            return
        # 重新拖拽时清掉上一次的待确认选区
        self._pending_rect = None
        self.selector.on_drag_start()
        self._p0 = e.position().toPoint()
        self._p1 = self._p0
        self._phys0 = win32util.get_cursor_pos()
        self.update()

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        if self._p0 is not None:
            self._p1 = e.position().toPoint()
            # 实时把物理选区广播给所有屏幕的遮罩，实现跨屏可视化
            live = self._raw_compute_rect(min_size=0)
            self.selector.set_live_rect(live)

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if e.button() != Qt.MouseButton.LeftButton or self._p0 is None:
            return
        self._p1 = e.position().toPoint()
        self._finish_from_points()

    def _raw_compute_rect(self, min_size: int = 0) -> Optional[Tuple[int, int, int, int]]:
        """物理像素矩形：限制在整个虚拟桌面内（不再限制在起始显示器），可跨屏。"""
        if self._phys0 is None:
            self._phys0 = win32util.get_cursor_pos()
        x1, y1 = win32util.get_cursor_pos()
        vx, vy, vw, vh = win32util.virtual_screen()
        vr, vb = vx + vw, vy + vh
        x1 = max(vx, min(vr, x1))
        y1 = max(vy, min(vb, y1))
        sx = max(vx, min(vr, self._phys0[0]))
        sy = max(vy, min(vb, self._phys0[1]))
        left, top = min(sx, x1), min(sy, y1)
        w, h = abs(x1 - sx), abs(y1 - sy)
        if w < min_size or h < min_size:
            return None
        return int(left), int(top), int(w), int(h)

    def _compute_rect(self) -> Optional[Tuple[int, int, int, int]]:
        return self._raw_compute_rect(min_size=24)

    def _finish_from_points(self) -> None:
        rect = self._compute_rect()
        if rect is None:
            self.selector.cancel()
            return
        self._pending_rect = rect
        # 清除本地十字线，由 selector 广播待确认选区给所有屏幕绘制
        self._p0 = None
        self._p1 = None
        self.selector.on_selection_done(rect)

    def confirm(self, action: str) -> None:
        # 兼容旧测试接口
        if self.selector._pending_rect is not None:
            self.selector.confirm_action(action)

    def keyPressEvent(self, e) -> None:  # noqa: N802
        key = e.key()
        if key == Qt.Key.Key_Escape:
            self.selector.cancel()
            return
        if self.selector._pending_rect is not None:
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.selector.confirm_action("both")
            elif key == Qt.Key.Key_T:
                self.selector.confirm_action("translate")
            elif key == Qt.Key.Key_R:
                self.selector.confirm_action("record")
            elif key == Qt.Key.Key_S:
                self.selector.confirm_action("snapshot")
            elif key == Qt.Key.Key_O:
                self.selector.confirm_action("ocr")
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self._p0 is not None \
                and self._p1 is not None:
            self._finish_from_points()

    # ---------- 绘制 ----------
    def paintEvent(self, e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(6, 10, 16, 120))

        shared = self.selector._shared_rect
        pending = self.selector._shared_pending
        if shared is not None:
            lr = self._phys_to_local_rect(shared)
            if lr is not None:
                p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
                p.fillRect(lr, Qt.GlobalColor.transparent)
                p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
                p.setPen(QPen(theme.parse_color(self.selector._border_color,
                                                theme.DEFAULT_BORDER_COLOR), 2))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(lr)
                # 尺寸标签：只画在选区右下角所在的屏幕上，避免跨屏时重复
                if self._contains_phys_point(shared[0] + shared[2] - 1,
                                             shared[1] + shared[3] - 1):
                    p.setPen(theme.parse_color(self.selector._text_color, theme.DEFAULT_BAR_TEXT_COLOR))
                    f = QFont("Microsoft YaHei UI")
                    f.setPixelSize(13)
                    p.setFont(f)
                    label = f"{shared[2]} × {shared[3]} 物理像素" + ("  ·  已框选" if pending else "")
                    bw = max(220.0, p.fontMetrics().horizontalAdvance(label) + 20.0)
                    bx = max(4.0, min(lr.left(), self.width() - bw - 4.0))
                    by = lr.top() - 26
                    if by < 4:
                        by = lr.top() + 6
                    box = QRectF(bx, by, bw, 22)
                    p.fillRect(box, QColor(12, 18, 26, 230))
                    p.drawText(box, Qt.AlignmentFlag.AlignCenter, label)

        # 十字辅助线：仅正在拖拽的起始窗口绘制
        if self._p0 is not None and self._p1 is not None:
            p.setPen(QPen(theme.parse_color(self.selector._border_color,
                                            theme.DEFAULT_BORDER_COLOR, 90), 1, Qt.PenStyle.DotLine))
            p.drawLine(QPoint(0, self._p1.y()), QPoint(self.width(), self._p1.y()))
            p.drawLine(QPoint(self._p1.x(), 0), QPoint(self._p1.x(), self.height()))

        # 顶部提示
        p.setPen(QColor("#EAF4FF"))
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(15)
        p.setFont(f)
        if pending:
            hint = "选择操作：翻译 + 录制 ⏎ · 仅翻译 T · 仅录制 R · 截图翻译 S · OCR 复制 O · Esc 取消"
        else:
            hint = "按住鼠标拖拽框选（可跨屏拖到另一块屏幕）· 松开后选择翻译/录制 · Esc / 右键取消"
        box_w = min(max(600, self.width() - 40), 960)
        box = QRect((self.width() - box_w) // 2, 28, box_w, 34)
        p.fillRect(box, QColor(10, 16, 24, 220))
        p.drawText(box, Qt.AlignmentFlag.AlignCenter, hint)


class RegionSelector(QObject):
    finished = Signal(object)          # 兼容旧接口：翻译区域 (left, top, width, height) 或 None
    chosen = Signal(str, object)       # (动作, 物理矩形)：translate / record / snapshot / ocr

    def __init__(self):
        super().__init__()
        self._windows: List[_SelectorWindow] = []
        self._done = False
        self.auto_action: Optional[str] = None
        self._pending_rect: Optional[Tuple[int, int, int, int]] = None
        self._shared_rect: Optional[Tuple[int, int, int, int]] = None
        self._shared_pending = False
        self.action_bar: Optional[_ActionBar] = None
        # v1.8.3：框选预览边框/标签颜色（跟随设置里的选区边框颜色与控制条文字颜色）
        self._border_color = theme.DEFAULT_BORDER_COLOR
        self._text_color = theme.DEFAULT_BAR_TEXT_COLOR

    def set_theme(self, border_color=None, text_color=None) -> None:
        if border_color is not None:
            self._border_color = theme.normalize_hex(border_color, theme.DEFAULT_BORDER_COLOR)
        if text_color is not None:
            self._text_color = theme.normalize_hex(text_color, theme.DEFAULT_BAR_TEXT_COLOR)
        for w in self._windows:
            try:
                w.update()
            except Exception:
                pass

    def _ensure_bar(self) -> _ActionBar:
        if self.action_bar is None:
            self.action_bar = _ActionBar(self)
        return self.action_bar

    def start(self, auto_action: Optional[str] = None) -> None:
        """auto_action 非空时：松开鼠标直接执行该动作，不弹动作条。"""
        self._done = False
        self.auto_action = auto_action
        self._pending_rect = None
        self._shared_rect = None
        self._shared_pending = False
        self._ensure_bar()
        self.action_bar.hide()
        self._windows = []
        for screen in QGuiApplication.screens():
            w = _SelectorWindow(self, screen)
            self._windows.append(w)
            w.showFullScreen()
            # v1.7.2：框选遮罩窗口也从截图中排除 —— 其他选区正在录制/翻译时按 Ctrl+Shift+R
            # 再框选新区域，旧选区的录像里不会录进全屏变暗遮罩和框选矩形，内容不会“像卡住一样”被盖住
            try:
                win32util.exclude_from_capture(int(w.winId()))
            except Exception:
                pass
        # 键盘事件交给「鼠标所在屏幕」的遮罩窗口，保证跨屏框选后快捷键就在当前屏生效
        focus_win = self._window_for_phys_point(win32util.get_cursor_pos())
        if focus_win is None and self._windows:
            focus_win = self._windows[0]
        if focus_win is not None:
            focus_win.raise_()
            focus_win.activateWindow()
            focus_win.setFocus()

    def _window_for_phys_point(self, pt: Tuple[int, int]) -> Optional[_SelectorWindow]:
        for w in self._windows:
            if w._contains_phys_point(int(pt[0]), int(pt[1])):
                return w
        return None

    # ---------- 选区状态同步（所有屏幕遮罩共享） ----------
    def on_drag_start(self) -> None:
        self._pending_rect = None
        self._shared_rect = None
        self._shared_pending = False
        for w in self._windows:
            w._pending_rect = None
        if self.action_bar is not None:
            self.action_bar.hide()
        for w in self._windows:
            w.update()

    def set_live_rect(self, rect: Optional[Tuple[int, int, int, int]]) -> None:
        old = self._shared_rect
        self._shared_rect = rect
        self._shared_pending = False
        # 只重绘选区经过的屏幕，另一块屏幕不跟着每帧重画（减少框选时的 CPU 占用）
        for w in self._windows:
            if rect is None or old is None or rect != old:
                if w._intersects_phys_rect(rect) or w._intersects_phys_rect(old) \
                        or getattr(w, "_p0", None) is not None:
                    w.update()

    def on_selection_done(self, rect: Tuple[int, int, int, int]) -> None:
        self._pending_rect = rect
        self._shared_rect = rect
        self._shared_pending = True
        for w in self._windows:
            w.update()
        if self.auto_action:
            self.confirm_action(self.auto_action)
            return
        self.show_action_bar(rect)

    def show_action_bar(self, rect: Tuple[int, int, int, int]) -> None:
        """把动作条放在选区所在屏幕、紧贴选区右下角/下方（不超出该屏可用区域）。"""
        bar = self._ensure_bar()
        bar.adjustSize()
        bw, bh = bar.width(), bar.height()
        geo, _ = logical_geometry(rect)
        screen, _ = qt_screen_for(rect)
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        sg = screen.availableGeometry() if screen is not None else geo
        x = geo.right() + 1 - bw
        y = geo.bottom() + 11
        if y + bh > sg.bottom() + 1:
            y = geo.top() - bh - 10
        if y < sg.top() + 6:
            y = geo.bottom() - bh - 10
        if y < sg.top() + 6:
            y = geo.top() + 8
        x = max(sg.left() + 8, min(x, sg.right() + 1 - bw - 8))
        y = max(sg.top() + 6, min(y, sg.bottom() + 1 - bh - 6))
        bar.move(int(x), int(y))
        bar.show()
        bar.raise_()
        try:
            win32util.exclude_from_capture(int(bar.winId()))
        except Exception:
            pass

    def confirm_action(self, action: str) -> None:
        if self._done or self._pending_rect is None:
            return
        self.finish(self._pending_rect, action)

    def finish(self, rect, action: str = "translate") -> None:
        if self._done:
            return
        self._done = True
        self._pending_rect = None
        self._shared_rect = None
        self._shared_pending = False
        self._close_all()
        if rect is None:
            log.info("取消框选")
            self.finished.emit(None)
            return
        log.info("框选区域(物理像素): %s · 动作=%s", rect, action)
        self.chosen.emit(action, rect)
        if action == "translate":
            # 兼容旧监听者
            self.finished.emit(rect)

    def cancel(self) -> None:
        if self._done:
            return
        self._done = True
        self._pending_rect = None
        self._shared_rect = None
        self._shared_pending = False
        self._close_all()
        self.finished.emit(None)

    def _close_all(self) -> None:
        if self.action_bar is not None:
            try:
                self.action_bar.hide()
            except Exception:
                pass
        for w in self._windows:
            try:
                w.close()
                w.deleteLater()
            except Exception:
                pass
        self._windows = []