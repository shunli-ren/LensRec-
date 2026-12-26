"""每个选区右上角的独立「退出」按钮（v1.6.0 多选区）。

- 每个打开的选区各自拥有一个红色「✕」按钮，位于选区右上角（优先在边框外，屏幕边缘放不下时回退到右上角内侧）；
- 它是独立置顶、可点击、且从截图中排除的小工具窗口，所以不受悬浮窗「鼠标穿透」影响，穿透模式下也能点；
- 点击只退出当前选区，不退出程序，也不影响其他选区的翻译 / 录制 / 截图。
"""

from __future__ import annotations

from typing import Tuple

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QWidget

from . import win32util
from .logging_setup import get_logger
from .overlay import logical_geometry
from .qt_widgets import SingleClickButton

log = get_logger("region_exit")

_EXIT_STYLE = (
    "QPushButton{background:rgba(158,40,36,244);color:#FFFFFF;border:1px solid #FF958A;"
    "border-radius:13px;font-family:'Microsoft YaHei UI';font-size:14px;font-weight:700;"
    "padding:0;}"
    "QPushButton:hover{background:rgba(204,56,48,250);border-color:#FFD0CA;}"
    "QPushButton:pressed{background:rgba(122,28,24,250);}"
)


class RegionExitButton(SingleClickButton):
    """选区右上角「✕」按钮：只关闭所属选区。"""

    clicked_exit = Signal()

    def __init__(self):
        super().__init__("✕")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.WindowStaysOnTopHint
                            | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(26, 26)
        self.setStyleSheet(_EXIT_STYLE)
        self.setToolTip("退出当前选区（只关闭这一个选区，不影响其他选区）")
        self.setAccessibleName("退出当前选区")
        self._rect = None
        self._excluded = False
        self._styled = False
        # clicked_exit 是业务信号；内部统一转成它，避免外部重复连接 clicked 造成多次关闭
        self.clicked.connect(self.clicked_exit.emit)

    @property
    def rect_phys(self):
        return self._rect

    def _ensure_style(self) -> None:
        try:
            hwnd = int(self.winId())
            if not self._styled:
                win32util.set_clickable_tool(hwnd)
                self._styled = True
            win32util.set_topmost(hwnd)
            if not self._excluded:
                self._excluded = win32util.exclude_from_capture(hwnd)
        except Exception as exc:  # noqa: BLE001
            log.debug("退出按钮置顶/排除截图设置失败: %s", exc)

    def place(self, phys_rect: Tuple[int, int, int, int]) -> None:
        """停靠到选区右上角（优先不遮挡选区内容）：右侧外沿 → 上方外沿 → 右上角内侧。"""
        rect = tuple(int(v) for v in phys_rect)
        self._rect = rect
        geo, _ = logical_geometry(rect)
        screen = QGuiApplication.screenAt(geo.center()) or QGuiApplication.primaryScreen()
        sg = screen.availableGeometry() if screen is not None else geo
        w, h = self.width(), self.height()
        x = geo.right() + 5
        y = geo.top()
        if x + w > sg.right() + 1:
            # 右边紧贴屏幕边缘：放到选区上方外沿、靠右对齐（不遮挡交互工具栏）
            x = geo.right() + 1 - w - 2
            y = geo.top() - h - 4
        if y < sg.top():
            # 顶部也贴屏幕边缘：回退到右上角内侧 2px
            x = geo.right() + 1 - w - 2
            y = geo.top() + 2
        x = max(sg.left(), min(int(x), sg.right() + 1 - w))
        y = max(sg.top(), min(int(y), sg.bottom() + 1 - h))
        self.setGeometry(int(x), int(y), w, h)
        self.show()
        self.raise_()
        self._ensure_style()

    def refresh_topmost(self) -> None:
        if not self.isVisible():
            return
        try:
            hwnd = int(self.winId())
            if not win32util.is_topmost(hwnd):
                win32util.set_topmost(hwnd)
        except Exception:
            pass