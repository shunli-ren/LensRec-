"""透明置顶悬浮窗：绘制译文、鼠标穿透/交互切换、工具栏。

坐标约定：
- 后端（截图/OCR）全部使用物理像素，块坐标相对于「捕获区域」左上角；
- Qt 使用逻辑像素，绘制时统一除以 scale（= 该显示器的 devicePixelRatio）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import (QColor, QFont, QFontMetricsF, QGuiApplication, QPainter,
                           QPainterPath, QPen)
from PySide6.QtWidgets import QPushButton, QWidget

from . import theme, win32util
from .logging_setup import get_logger

log = get_logger("overlay")

CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af\u3000-\u303f\uff00-\uffef]")
TOKEN_RE = re.compile(
    r"[A-Za-z0-9_@#$%^&*()\[\]{}<>+\-=/\\.,:;!?'\"|~`]+|\s+|."
)


@dataclass
class DisplayBlock:
    text: str
    translation: str
    x: int
    y: int
    w: int
    h: int


def qt_screen_for_monitor(mon) -> object:
    """把 Win32 显示器（物理矩形）对应到 Qt 的 QScreen。

    注意：Windows 上 QScreen.name() 往往是显示器 EDID 友好名（如 G22A / HDMI），
    并不等于 Win32 的 \\\\.\\DISPLAY1 / DISPLAY2；之前按 name 匹配全部失败，
    导致副屏上的选区全被映射回主屏（表现为无法移动到第二个屏幕）。
    这里按「名称 → 物理尺寸(逻辑尺寸×DPR) → 物理矩形 → 排列顺序」逐级匹配。
    """
    screens = list(QGuiApplication.screens())
    primary = QGuiApplication.primaryScreen()
    if mon is None:
        return primary
    # 1) 某些环境/驱动下 name 就是设备名
    for s in screens:
        if s.name() == mon.device:
            return s
    # 2) 物理像素尺寸匹配（逻辑宽高 × 该屏 DPR ≈ 显示器物理宽高）
    sized = []
    for s in screens:
        g = s.geometry()
        dpr = float(s.devicePixelRatio() or 1.0)
        pw, ph = round(g.width() * dpr), round(g.height() * dpr)
        if abs(pw - mon.width) <= 2 and abs(ph - mon.height) <= 2:
            sized.append(s)
    if len(sized) == 1:
        return sized[0]
    # 3) DPR=1 时 Qt 逻辑几何与物理矩形完全一致（常见多屏同缩放场景）
    for s in screens:
        g = s.geometry()
        dpr = float(s.devicePixelRatio() or 1.0)
        if abs(dpr - 1.0) < 0.01 and g.x() == mon.left and g.y() == mon.top \
                and g.width() == mon.width and g.height() == mon.height:
            return s
    # 4) 同尺寸/同 DPR 的屏幕：按左上角与显示器排列顺序配对
    pool = sized or screens
    for s in pool:
        g = s.geometry()
        if g.x() == mon.left and g.y() == mon.top:
            return s
    mons_sorted = sorted(win32util.monitors(), key=lambda m: (m.left, m.top))
    mons_all = win32util.monitors()
    try:
        idx_enum = [m.device for m in mons_all].index(mon.device)
    except ValueError:
        idx_enum = -1
    if 0 <= idx_enum < len(screens):
        return screens[idx_enum]
    try:
        idx = [m.device for m in mons_sorted].index(mon.device)
        pool_sorted = sorted(pool, key=lambda s: (s.geometry().x(), s.geometry().y()))
        if idx < len(pool_sorted):
            return pool_sorted[idx]
    except Exception:
        pass
    return primary


def qt_screen_for(phys_rect: Tuple[int, int, int, int]) -> Tuple[object, float]:
    """找到物理矩形所在（重叠最大）的 Qt 屏幕及其 devicePixelRatio。"""
    mon = win32util.monitor_for_rect(phys_rect)
    screen = qt_screen_for_monitor(mon) or QGuiApplication.primaryScreen()
    return screen, float(screen.devicePixelRatio() or 1.0)


def logical_geometry(phys_rect: Tuple[int, int, int, int]) -> Tuple[QRect, float]:
    """物理像素矩形 -> Qt 逻辑几何（跨显示器、不同缩放都能对上）。"""
    mon = win32util.monitor_for_rect(phys_rect)
    screen = qt_screen_for_monitor(mon) or QGuiApplication.primaryScreen()
    dpr = float(screen.devicePixelRatio() or 1.0)
    if mon is None:
        geo = screen.geometry()
        return QRect(geo.x(), geo.y(), 200, 200), dpr
    origin = screen.geometry().topLeft()
    x = origin.x() + round((phys_rect[0] - mon.left) / dpr)
    y = origin.y() + round((phys_rect[1] - mon.top) / dpr)
    w = max(1, round(phys_rect[2] / dpr))
    h = max(1, round(phys_rect[3] / dpr))
    return QRect(x, y, w, h), dpr


class OverlayWindow(QWidget):
    sig_settings = Signal()
    sig_passthrough = Signal()
    sig_reselect = Signal()
    sig_hide = Signal()
    sig_quit = Signal()

    def __init__(self, cfg: dict):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowTitle("实时屏幕翻译")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._cfg = cfg
        self._blocks: List[DisplayBlock] = []
        self._scale = 1.0
        self._passthrough = True
        self._passthrough_ready = False
        self._interactive = False
        self._show_translation = True
        self._show_border = bool(cfg.get("display", {}).get("show_border", True))  # 选区四边框开关
        self._recording_active = False   # 录制中由红色录制边框接管，避免蓝红重叠
        self._status = ""
        self._layout_cache: Dict[tuple, tuple] = {}
        self._affinity_ok = False

        self._build_toolbar()

    # ------------------------------------------------------------------
    # 工具栏（仅在交互模式可见）
    # ------------------------------------------------------------------
    def _build_toolbar(self) -> None:
        from .qt_widgets import SingleClickButton
        self._btns: List[QPushButton] = []
        self._btn_hide: Optional[QPushButton] = None
        # v1.6.3：工具栏「译文」改为「隐藏译文 / 显示译文」动态文字，点一下就能看出当前状态
        for text, slot, tip in (
                ("框选", self.sig_reselect.emit, "框选一个新区域（保留现有选区，可多开；Ctrl+Shift+R）"),
                ("隐藏译文", self.sig_hide.emit, "隐藏当前选区的译文（Ctrl+Alt+Z）"),
                ("穿透", self.sig_passthrough.emit, "当前选区切回鼠标穿透模式，点击直达底层软件（Alt+Q）"),
                ("设置", self.sig_settings.emit, "打开设置面板（多区域一键开启也在设置里）"),
                ("退出", self.sig_quit.emit, "关闭当前选区（不影响其他选区）；退出整个程序请用托盘菜单「退出」")):
            b = SingleClickButton(text, self)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setFixedHeight(26)
            b.setMinimumWidth(44)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setToolTip(tip)
            b.setStyleSheet(
                "QPushButton{background:rgba(20,26,34,235);color:#E8F1FF;border:1px solid #3C6FA8;"
                "border-radius:5px;padding:0 8px;font-family:'Microsoft YaHei UI';font-size:12px;}"
                "QPushButton:hover{background:rgba(44,96,150,240);}"
                "QPushButton:pressed{background:rgba(30,70,110,240);}")
            b.clicked.connect(slot)
            b.hide()
            self._btns.append(b)
            if text == "隐藏译文":
                self._btn_hide = b

    def _sync_toolbar_state(self) -> None:
        """同步悬浮窗工具栏按钮文字/提示（隐藏译文后按钮变为「显示译文」）。"""
        b = getattr(self, "_btn_hide", None)
        if b is None:
            return
        if self._show_translation:
            b.setText("隐藏译文")
            b.setToolTip("隐藏当前选区的译文（Ctrl+Alt+Z）")
        else:
            b.setText("显示译文")
            b.setToolTip("显示当前选区的译文（Ctrl+Alt+Z）")
        self._layout_toolbar()

    def _layout_toolbar(self) -> None:
        """右对齐排布工具栏；选区很窄时自动换行，避免按钮被裁掉点不到。"""
        if not self._btns:
            return
        gap = 6
        max_w = max(44, self.width() - 8)
        rows: List[List[QPushButton]] = []
        cur: List[QPushButton] = []
        cur_w = 0
        for b in self._btns:
            bw = b.sizeHint().width()
            if cur and cur_w + gap + bw > max_w:
                rows.append(cur)
                cur, cur_w = [], 0
            cur.append(b)
            cur_w += (gap if cur_w else 0) + bw
        if cur:
            rows.append(cur)
        y = 6
        for row in rows:
            row_w = sum(b.sizeHint().width() + gap for b in row) - gap
            x = max(4, self.width() - row_w - 6)
            for b in row:
                b.move(x, y)
                x += b.sizeHint().width() + gap
            y += 26 + 4

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._layout_toolbar()

    # ------------------------------------------------------------------
    # 显示状态
    # ------------------------------------------------------------------
    def update_config(self, cfg: dict) -> None:
        self._cfg = cfg
        # 注意：四边框显示状态由 RegionSession 按选区单独管理（控制条「隐藏/显示边框」按钮），
        # 这里不再用全局配置覆盖 _show_border，避免应用其它设置时把某个选区已隐藏的边框又打开。
        self._layout_cache.clear()
        self.update()

    def set_border_visible(self, visible: bool) -> None:
        """显示/隐藏选区四边框（翻译区域细框与录制红框共用此开关）。"""
        visible = bool(visible)
        if self._show_border == visible:
            return
        self._show_border = visible
        self.update()

    def set_recording_active(self, active: bool) -> None:
        """录制期间改由 RecordBorder 画红色选区框，悬浮窗不再重复画蓝框。"""
        active = bool(active)
        if self._recording_active == active:
            return
        self._recording_active = active
        self.update()

    @property
    def border_visible(self) -> bool:
        return self._show_border

    def set_blocks(self, blocks: List[dict], scale: Optional[float] = None) -> None:
        if scale:
            self._scale = max(0.1, float(scale))
        new_blocks = [DisplayBlock(b["text"], b.get("translation") or "",
                                   int(b["x"]), int(b["y"]), int(b["w"]), int(b["h"]))
                      for b in blocks]
        # 内容完全一致就不触发重绘（静态画面 / 强制刷新时省掉整窗重绘）
        if new_blocks == self._blocks:
            return
        self._blocks = new_blocks
        self.update()

    def clear_blocks(self) -> None:
        if not self._blocks:
            return
        self._blocks = []
        self.update()

    def set_translation_visible(self, visible: bool) -> None:
        visible = bool(visible)
        if self._show_translation == visible:
            return
        self._show_translation = visible
        self._sync_toolbar_state()
        self.update()

    @property
    def translation_visible(self) -> bool:
        return self._show_translation

    def set_status(self, text: str) -> None:
        # 状态文字只在交互模式绘制；穿透模式下频繁更新状态不触发重绘
        if text == self._status:
            return
        self._status = text
        if self._interactive:
            self.update()

    def has_content(self) -> bool:
        return bool(self._blocks)

    # ------------------------------------------------------------------
    # 穿透 / 交互
    # ------------------------------------------------------------------
    def apply_styles(self) -> None:
        hwnd = int(self.winId())
        win32util.apply_overlay_style(hwnd, self._passthrough)
        win32util.set_topmost(hwnd)
        if not self._affinity_ok:
            self._affinity_ok = win32util.exclude_from_capture(hwnd)
            if not self._affinity_ok:
                log.info("当前系统不支持 SetWindowDisplayAffinity，改为「截图前临时隐藏」")

    def place(self, phys_rect: Tuple[int, int, int, int]) -> None:
        """把悬浮窗精确铺到物理像素矩形上（跟随目标窗口或用户框选区域）。"""
        geo, dpr = logical_geometry(phys_rect)
        self._scale = dpr
        was_visible = self.isVisible()
        if self.geometry() != geo:
            self.setGeometry(geo)
        if not was_visible:
            self.show()
            self.apply_styles()
        elif not win32util.is_topmost(int(self.winId())):
            win32util.set_topmost(int(self.winId()))

    def set_passthrough(self, passthrough: bool) -> None:
        passthrough = bool(passthrough)
        if self._passthrough_ready and passthrough == self._passthrough:
            return
        self._passthrough_ready = True
        self._passthrough = passthrough
        self._interactive = not passthrough
        self.apply_styles()
        for b in self._btns:
            b.setVisible(self._interactive)
        if self._interactive:
            self.raise_()
            # 不调用 activateWindow：Qt 在被激活时会把分层窗口重绘成不透明白底，
            # 反而破坏透明效果；去掉 WS_EX_NOACTIVATE 后点击按钮本身就能工作。
            self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        else:
            self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._layout_toolbar()
        self.update()

    @property
    def passthrough(self) -> bool:
        return self._passthrough

    # ------------------------------------------------------------------
    # 事件
    # ------------------------------------------------------------------
    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.apply_styles()
        win32util.set_topmost(int(self.winId()))

    def closeEvent(self, event) -> None:  # noqa: N802
        # 关闭悬浮窗不退出程序，也不影响底层软件：只是隐藏
        event.accept()
        self.hide()

    # ------------------------------------------------------------------
    # 绘制
    # ------------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802
        has_text = bool(self._show_translation and self._blocks)
        want_border = bool(self._show_border and not self._recording_active)
        if not has_text:
            if self._interactive or want_border:
                p = QPainter(self)
                if self._interactive:
                    self._paint_interactive_frame(p)
                elif want_border:
                    self._paint_region_border(p)
            return

        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing
                         | QPainter.RenderHint.TextAntialiasing)
        for blk in self._blocks:
            try:
                self._paint_block(p, blk)
            except Exception as exc:  # noqa: BLE001
                log.debug("绘制块失败: %s", exc)
        if self._interactive:
            self._paint_interactive_frame(p)
        elif want_border:
            self._paint_region_border(p)

    @staticmethod
    def _dashed_border_pen(color: QColor, width: float):
        """选区四边框统一使用虚线样式（v1.6.1）。"""
        pen = QPen(color, float(width), Qt.PenStyle.DashLine)
        pen.setDashPattern([6.0, 4.0])
        pen.setCapStyle(Qt.PenCapStyle.FlatCap)
        return pen

    def border_color(self) -> QColor:
        """v1.8.3：选区四边框当前颜色（设置面板可自定义，非法值自动回退默认蓝）。"""
        return theme.parse_color(self._disp("border_color"), theme.DEFAULT_BORDER_COLOR)

    def _paint_region_border(self, p: QPainter) -> None:
        """穿透模式下在翻译选区四边画一圈虚线框（可通过控制条「隐藏边框」或设置显示/隐藏）。"""
        color = theme.parse_color(self._disp("border_color"), theme.DEFAULT_BORDER_COLOR, 190)
        p.setPen(self._dashed_border_pen(color, 1.5))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(self.rect().adjusted(1, 1, -2, -2))

    def _paint_interactive_frame(self, p: QPainter) -> None:
        if self._show_border:
            color = theme.parse_color(self._disp("border_color"), theme.DEFAULT_BORDER_COLOR, 200)
            p.setPen(self._dashed_border_pen(color, 1.25))
            p.setBrush(Qt.BrushStyle.NoBrush)  # 关键：否则会用上一块译文的白色画刷填满整窗
            p.drawRect(self.rect().adjusted(1, 1, -2, -2))
        if self._status:
            p.setPen(QColor("#DCE9FA"))
            f = QFont(self._disp("font_family"))
            f.setPixelSize(12)
            p.setFont(f)
            p.drawText(QRectF(6, self.height() - 22, self.width() - 12, 18),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       self._status)

    def _disp(self, key: str, default=None):
        return self._cfg.get("display", {}).get(key, default)

    def _font_for(self, text: str, box_w: float, box_h: float, max_px: int) -> tuple:
        """返回 (QFont, 行列表, 行高)；带缓存，避免每帧重排。"""
        family = str(self._disp("font_family", "Microsoft YaHei UI"))
        min_px = int(self._disp("min_font_px", 10))
        key = (text, int(box_w), int(box_h), family, max_px, min_px)
        cached = self._layout_cache.get(key)
        if cached is not None:
            return cached

        lo = min_px
        hi = max(min_px, int(max_px))
        w_lim = max(4.0, box_w)
        h_lim = max(6.0, box_h)
        fit_cache = {}

        def _try(size: int):
            """size 号字能否放进原文框；能放下返回 (font, lines, line_h)，否则 None。"""
            if size in fit_cache:
                return fit_cache[size]
            font = QFont(family)
            font.setPixelSize(size)
            fm = QFontMetricsF(font)
            lines = self._wrap(text, fm, w_lim)
            line_h = fm.height() * 1.14
            ok = len(lines) * line_h <= h_lim and all(
                fm.horizontalAdvance(l) <= w_lim for l in lines)
            val = (font, lines, line_h) if ok else None
            fit_cache[size] = val
            return val

        # v1.8.0：字号可容纳性随字号单调递减，用二分查找代替逐像素递减（大段译文布局快 5~8 倍）
        result = _try(lo)
        if result is not None:
            best = result
            while lo <= hi:
                mid = (lo + hi) // 2
                got = _try(mid)
                if got is not None:
                    best = got
                    lo = mid + 1
                else:
                    hi = mid - 1
            result = best

        if result is None:
            font = QFont(family)
            font.setPixelSize(min_px)
            fm = QFontMetricsF(font)
            lines = self._wrap(text, fm, max(4.0, box_w))
            line_h = fm.height() * 1.14
            max_lines = max(1, int(max(6.0, box_h) // line_h))
            if len(lines) > max_lines:
                lines = lines[:max_lines]
                last = lines[-1]
                while last and fm.horizontalAdvance(last + "…") > box_w:
                    last = last[:-1]
                lines[-1] = last + "…"
            result = (font, lines, line_h)

        if len(self._layout_cache) > 800:
            self._layout_cache.clear()
        self._layout_cache[key] = result
        return result

    @staticmethod
    def _wrap(text: str, fm: QFontMetricsF, max_w: float) -> List[str]:
        """中英混排自动换行：CJK 按字断行，拉丁按词断行，超长词按字符切。"""
        lines: List[str] = []
        cur = ""
        for token in TOKEN_RE.findall(text.replace("\r", "\n")):
            if token == "\n":
                lines.append(cur.strip())
                cur = ""
                continue
            if token.isspace():
                if cur and not cur.endswith(" "):
                    cur += " "
                continue
            cand = cur + token
            if fm.horizontalAdvance(cand) <= max_w:
                cur = cand
                continue
            if cur.strip():
                lines.append(cur.rstrip())
                cur = ""
            if fm.horizontalAdvance(token) <= max_w:
                cur = token
            else:
                # 单个超长 token：按字符硬切
                for ch in token:
                    if fm.horizontalAdvance(cur + ch) > max_w and cur:
                        lines.append(cur)
                        cur = ch
                    else:
                        cur += ch
        if cur.strip():
            lines.append(cur.strip())
        return lines or [text.strip()]

    def _paint_block(self, p: QPainter, blk: DisplayBlock) -> None:
        s = self._scale
        rect = QRectF(blk.x / s, blk.y / s, max(2.0, blk.w / s), max(2.0, blk.h / s))
        if rect.width() < 6 or rect.height() < 6:
            return
        font_scale = float(self._disp("font_scale", 1.0))
        mode = str(self._disp("mode", "translation"))
        pad_x, pad_y = 3.0, 2.0
        text = blk.translation.strip() or ""
        if not text:
            return

        max_px = max(8, int(blk.h / s * 0.9)) if mode == "translation" else int(blk.h / s * 0.68)
        max_px = int(max_px * font_scale)

        show_original = mode == "both" and rect.height() > 26
        if show_original:
            orig_h = rect.height() * 0.32
            trans_rect = QRectF(rect.x(), rect.y() + orig_h, rect.width(), rect.height() - orig_h)
        else:
            orig_h = 0.0
            trans_rect = rect

        # 背景：略微内缩，尽量不遮住原文
        bg = QColor(self._disp("bg_color", "#0E1216"))
        bg.setAlpha(int(self._disp("bg_alpha", 180)))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(rect.adjusted(-2, -1.5, 2, 1.5), 3, 3)

        inner_w = max(4.0, trans_rect.width() - pad_x * 2)
        inner_h = max(6.0, trans_rect.height() - pad_y * 2)
        font, lines, line_h = self._font_for(text, inner_w, inner_h, max_px)

        text_color = QColor(self._disp("text_color", "#FFFFFF"))
        outline = bool(self._disp("outline", True))
        outline_color = QColor(self._disp("outline_color", "#000000"))

        y = trans_rect.y() + pad_y + line_h * 0.82
        for line in lines:
            path = QPainterPath()
            path.addText(QPointF(trans_rect.x() + pad_x, y), font, line)
            if outline:
                p.setPen(QPen(outline_color, max(1.2, font.pixelSize() / 18.0)))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawPath(path)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(text_color)
            p.drawPath(path)
            y += line_h

        if show_original:
            small = QFont(font)
            small.setPixelSize(max(7, int(font.pixelSize() * 0.62)))
            fm = QFontMetricsF(small)
            p.setFont(small)
            dim = QColor(text_color)
            dim.setAlpha(150)
            p.setPen(dim)
            orig_text = fm.elidedText(blk.text.replace("\n", " "),
                                      Qt.TextElideMode.ElideRight,
                                      max(6.0, rect.width() - pad_x * 2))
            p.drawText(QRectF(rect.x() + pad_x, rect.y() + 1,
                              rect.width() - pad_x * 2, orig_h),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       orig_text)
