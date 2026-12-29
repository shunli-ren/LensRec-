"""选区控制条：贴在选区「下边框外围」的快捷按钮条（宽度不超过选区左右边框，可折叠）。

- 翻译组：「开始/暂停翻译」「隐藏/显示译文」「隐藏/显示边框」
- 录制组：「录制/停止」「暂停/继续」「截图」「保存位置…」「文件」（打开录制/截图保存文件夹）
- 辅助：「调整选区」「收起 ▾」；折叠后只在选区右下方保留一个「展开 ▸」小按钮

特点：
- 控制条与所有功能按键均为透明背景（仅鼠标悬停时出现淡色高亮），尽量不遮挡底层软件；
- 宽度自动限制在选区左右边框以内；按钮放不下时自动换成两行/多行，绝不超出左右边框；
- 默认紧贴选区下边框外侧显示（下方空间不足时才回退到选区上方/屏幕内）；
- 折叠后仅保留小按钮，不遮挡内容；每个选区的展开/折叠状态互相独立，互不影响；
- 它是独立于翻译悬浮窗的小工具窗口（悬浮窗默认鼠标穿透，控制条按钮始终可点击）；
- 控制条调用 WDA_EXCLUDEFROMCAPTURE 从截图中排除，不会被录进视频或截图。
"""

from __future__ import annotations

from typing import List, Optional, Tuple

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout,
                               QWidget)

from . import theme, win32util
from .logging_setup import get_logger
from .overlay import logical_geometry
from .qt_widgets import SingleClickButton

log = get_logger("region_bar")

# v1.8.3：外围控制条所有文字（按钮 + 分组标签 + 分隔线）颜色统一由
# display.bar_text_color 控制（设置面板「悬浮窗 → 边框与外围文字颜色」可改）。
# 按钮仍为透明背景，仅鼠标悬停/按下时出现基于主题色的淡高亮；状态区别用文字与粗体体现。
_BTN_STYLE = ""   # 兼容旧代码中的符号引用，实际样式由 RegionControlBar._button_style_sheet 动态生成


class RegionControlBar(QWidget):
    """选区下边框外围的快捷控制条（宽度不超过选区左右边框，可折叠）。"""

    sig_toggle_translate = Signal()
    sig_toggle_visible = Signal()
    sig_toggle_record = Signal()
    sig_toggle_pause = Signal()
    sig_pick_dir = Signal()
    sig_open_dir = Signal()
    sig_screenshot = Signal()
    sig_adjust = Signal()
    sig_toggle_border = Signal()
    collapsed_changed = Signal(bool)

    def __init__(self):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowTitle("屏幕翻译 · 选区控制")
        self._rect: Optional[Tuple[int, int, int, int]] = None
        self._excluded = False
        self._running = False
        self._visible = True
        self._rec_active = False
        self._rec_paused = False
        self._rec_phase = ""
        self._collapsed = False
        self._border_visible = True
        self._dir_tip = ""
        self._files_tip = ""
        self._placed_key = None
        # v1.8.3：外围控制条文字颜色（可在设置面板修改，默认 #EAF3FF）
        self._text_color = theme.DEFAULT_BAR_TEXT_COLOR
        self._theme_ready = False
        self._labels: List[QLabel] = []
        self._seps: List[QFrame] = []

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(8, 4, 8, 4)
        self._layout.setSpacing(3)

        def _group_label(text: str) -> QLabel:
            lbl = QLabel(text, self)
            lbl.setStyleSheet(self._label_style())
            self._labels.append(lbl)
            return lbl

        def _button(text: str, tip: str, style: str = "") -> QPushButton:
            # style 参数保留兼容旧调用；实际样式由主题色动态生成，保证所有按钮文字颜色一致可改
            b = SingleClickButton(text, self)
            b.setStyleSheet(self._button_style_sheet())
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setFixedHeight(26)
            b.setToolTip(tip)
            return b

        def _sep() -> QFrame:
            s = QFrame(self)
            s.setFrameShape(QFrame.Shape.VLine)
            s.setStyleSheet(self._sep_style())
            s.setFixedWidth(1)
            s.setFixedHeight(16)
            self._seps.append(s)
            return s

        lbl_trans = _group_label("翻译")
        self.btn_translate = _button("开始翻译", "开始 / 暂停翻译（Alt+S）")
        self.btn_translate.clicked.connect(self.sig_toggle_translate.emit)
        self.btn_visible = _button("隐藏译文", "隐藏 / 显示译文（Ctrl+Alt+Z）")
        self.btn_visible.clicked.connect(self.sig_toggle_visible.emit)

        sep1 = _sep()
        lbl_rec = _group_label("录屏")
        self.btn_record = _button("● 录制", "开始 / 停止录制当前选区（F9）")
        self.btn_record.clicked.connect(self.sig_toggle_record.emit)
        self.btn_pause = _button("暂停", "暂停 / 继续录制")
        self.btn_pause.setEnabled(False)
        self.btn_pause.clicked.connect(self.sig_toggle_pause.emit)
        self.btn_shot = _button("截图", "截取当前选区画面（PNG），保存到与录制相同的文件夹")
        self.btn_shot.clicked.connect(self.sig_screenshot.emit)
        self.btn_dir = _button("保存位置…", "选择录像/截图保存文件夹；选定后录制与截图都保存到该文件夹")
        self.btn_dir.clicked.connect(self.sig_pick_dir.emit)
        # v1.6.2：新增「文件」按钮：直接打开当前选区的录制/截图保存文件夹（资源管理器）
        self.btn_files = _button("文件", "打开当前录制/截图的保存文件夹（资源管理器直接定位到该文件夹）")
        self.btn_files.clicked.connect(self.sig_open_dir.emit)

        sep2 = _sep()
        # v1.6.1：隐藏/显示当前选区四边框（虚线框与拖拽手柄），只影响本选区
        self.btn_border = _button("隐藏边框", "隐藏 / 显示当前选区的四边框（虚线框与拖拽手柄）")
        self.btn_border.clicked.connect(self.sig_toggle_border.emit)
        self.btn_adjust = _button("调整选区", "也可直接在选区边框拖动缩放、拖顶部「移动」标签移动")
        self.btn_adjust.clicked.connect(self.sig_adjust.emit)
        self.btn_fold = _button("收起 ▾", "折叠控制条，只保留右下角「展开」小按钮")
        self.btn_fold.clicked.connect(self.toggle_collapsed)

        # 顺序即展开时按钮排列顺序（自动换行）
        self._items: List[QWidget] = [
            lbl_trans, self.btn_translate, self.btn_visible, sep1,
            lbl_rec, self.btn_record, self.btn_pause, self.btn_shot, self.btn_dir,
            self.btn_files, sep2,
            self.btn_border, self.btn_adjust, self.btn_fold,
        ]

        # 先按展开状态做一次布局（此时还没有选区，仅为了有合理初始尺寸）
        self._apply_layout(520, True)
        self._theme_ready = True

    # ------------------------------------------------------------------
    # v1.8.3：主题色（外围边框文字颜色可自定义）
    # ------------------------------------------------------------------
    def _theme_qcolor(self) -> QColor:
        return theme.parse_color(self._text_color, theme.DEFAULT_BAR_TEXT_COLOR)

    def _button_style_sheet(self, bold: bool = False, padding: str = "3px 7px",
                            radius: int = 5) -> str:
        """按当前文字颜色生成透明按钮样式：正常/悬停/按下/禁用全部跟随主题色。"""
        c = self._theme_qcolor()
        fg = theme.rgba_css(c, 255)
        hover_bg = theme.rgba_css(c, 44)
        hover_bd = theme.rgba_css(c, 126)
        press_bg = theme.rgba_css(c, 86)
        dis_fg = theme.rgba_css(c, 104)
        weight = "font-weight:600;" if bold else ""
        return (
            f"QPushButton{{background:transparent;color:{fg};border:1px solid transparent;"
            f"border-radius:{radius}px;padding:{padding};font-family:'Microsoft YaHei UI';"
            f"font-size:12px;{weight}}}"
            f"QPushButton:hover{{background:{hover_bg};border:1px solid {hover_bd};}}"
            f"QPushButton:pressed{{background:{press_bg};}}"
            f"QPushButton:disabled{{color:{dis_fg};border-color:transparent;background:transparent;}}"
        )

    def _apply_button_style(self, btn: QPushButton, bold: bool = False) -> None:
        padding = "2px 7px" if btn is getattr(self, "btn_fold", None) else "3px 7px"
        btn.setStyleSheet(self._button_style_sheet(bold=bold, padding=padding))

    def _label_style(self) -> str:
        c = self._theme_qcolor()
        return (f"color:{theme.rgba_css(c, 200)};font-family:'Microsoft YaHei UI';font-size:11px;"
                "background:transparent;")

    def _sep_style(self) -> str:
        c = self._theme_qcolor()
        rgba = theme.rgba_css(c, 96)
        return f"color:{rgba};background:{rgba};max-width:1px;"

    def set_text_color(self, color, force: bool = False) -> None:
        """设置外围控制条文字颜色（按钮文字 + 分组标签 + 分隔线 + 折叠/展开按钮）。"""
        new = theme.normalize_hex(color, theme.DEFAULT_BAR_TEXT_COLOR)
        if not force and self._theme_ready and new == self._text_color:
            return
        self._text_color = new
        self._apply_theme_styles()
        self._theme_ready = True
        self.update()

    def _apply_theme_styles(self) -> None:
        c = self._theme_qcolor()
        # 分组标签与分隔线
        label_css = (f"color:{theme.rgba_css(c, 200)};font-family:'Microsoft YaHei UI';"
                     "font-size:11px;background:transparent;")
        for lbl in getattr(self, "_labels", []):
            lbl.setStyleSheet(label_css)
        sep_css = self._sep_style()
        for sep in getattr(self, "_seps", []):
            sep.setStyleSheet(sep_css)
        # 所有按钮：状态用「文字变化 + 粗体」区分，颜色统一跟随主题色
        if hasattr(self, "btn_translate"):
            self._apply_button_style(self.btn_translate, bold=self._running)
            self._apply_button_style(self.btn_visible)
            self._apply_button_style(self.btn_record, bold=self._rec_active)
            self._apply_button_style(self.btn_pause, bold=self._rec_paused)
            self._apply_button_style(self.btn_shot)
            self._apply_button_style(self.btn_dir)
            self._apply_button_style(self.btn_files)
            self._apply_button_style(self.btn_border, bold=self._border_visible)
            self._apply_button_style(self.btn_adjust)
            self._style_fold_btn(self._collapsed)

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    @property
    def text_color(self) -> str:
        return self._text_color
    @property
    def rect_phys(self) -> Optional[Tuple[int, int, int, int]]:
        return self._rect

    @property
    def collapsed(self) -> bool:
        return self._collapsed

    def set_translate_state(self, running: bool) -> None:
        running = bool(running)
        if self._running == running and self.btn_translate.text() == ("暂停翻译" if running else "开始翻译"):
            return
        self._running = running
        self.btn_translate.setText("暂停翻译" if self._running else "开始翻译")
        self._apply_button_style(self.btn_translate, bold=self._running)

    def set_visible_state(self, visible: bool) -> None:
        visible = bool(visible)
        if self._visible == visible and self.btn_visible.text() == ("隐藏译文" if visible else "显示译文"):
            return
        self._visible = visible
        self.btn_visible.setText("隐藏译文" if self._visible else "显示译文")

    def set_border_state(self, visible: bool) -> None:
        """同步当前选区的四边框显示状态：显示时按钮写「隐藏边框」，隐藏时写「显示边框」。"""
        visible = bool(visible)
        if self._border_visible == visible and self.btn_border.text() == ("隐藏边框" if visible else "显示边框"):
            return
        self._border_visible = visible
        self.btn_border.setText("隐藏边框" if self._border_visible else "显示边框")
        self._apply_button_style(self.btn_border, bold=self._border_visible)
        if self._border_visible:
            self.btn_border.setToolTip("隐藏当前选区的四边框（虚线框与拖拽手柄）；只影响本选区")
        else:
            self.btn_border.setToolTip("显示当前选区的四边框（虚线框与拖拽手柄）；只影响本选区")

    def _fold_label(self) -> str:
        if self._rec_active:
            return "● 展开 ▸"
        return "展开 ▸"

    def _fold_style(self) -> str:
        return self._button_style_sheet(bold=self._rec_active, padding="2px 7px")

    def _style_fold_btn(self, collapsed: bool) -> None:
        self.btn_fold.setStyleSheet(self._fold_style())
        if collapsed:
            self.btn_fold.setText(self._fold_label())
            if self._rec_active:
                self.btn_fold.setToolTip("录制中 · 点击展开选区控制条（暂停 / 停止 / 截图）")
            else:
                self.btn_fold.setToolTip("展开选区控制条（翻译 / 录屏 / 截图 / 保存位置… / 文件）")
        else:
            self.btn_fold.setText("收起 ▾")
            self.btn_fold.setToolTip("折叠控制条，只保留右下角「展开」小按钮")

    def set_record_state(self, active: bool, paused: bool = False, phase: str = "") -> None:
        """同步录制状态到控制条按钮。

        phase: idle / countdown / recording / paused / saving
        - 倒计时：「录制」按钮变为「■ 取消」，暂停按钮禁用（避免之前点了暂停没反应）；
        - 录制中：「■ 停止」+ 可用的「暂停/继续」；
        - 保存中：「保存中…」且禁用停止/暂停，防止重复点击造成状态抖动。
        """
        active = bool(active)
        if not active:
            phase = "idle"
            paused = False
        else:
            if not phase:
                phase = "paused" if paused else "recording"
            paused = (phase == "paused")
        key = (active, bool(paused), phase)
        if getattr(self, "_rec_key", None) == key:
            return
        self._rec_key = key
        self._rec_active = active
        self._rec_paused = bool(paused)
        self._rec_phase = phase

        if not active:
            self.btn_record.setEnabled(True)
            self.btn_record.setText("● 录制")
            self._apply_button_style(self.btn_record, bold=False)
            self.btn_record.setToolTip("开始录制当前选区（F9）")
            self.btn_pause.setEnabled(False)
            self.btn_pause.setText("暂停")
            self.btn_pause.setToolTip("暂停 / 继续录制")
            self.btn_dir.setEnabled(True)
            self.btn_dir.setToolTip("选择录像/截图保存文件夹；选定后录制与截图都保存到该文件夹")
            self.btn_adjust.setEnabled(True)
            self.btn_adjust.setToolTip("也可直接在选区边框拖动缩放、拖顶部「移动」标签移动（可跨屏）")
        else:
            self.btn_dir.setEnabled(False)
            self.btn_dir.setToolTip("录制中不能更改保存位置；停止录制后可重新选择")
            self.btn_adjust.setEnabled(False)
            self.btn_adjust.setToolTip("录制中不能调整选区；停止录制后可拖动边框/「移动」标签")
            if phase == "saving":
                self.btn_record.setEnabled(False)
                self.btn_record.setText("保存中…")
                self._apply_button_style(self.btn_record, bold=True)
                self.btn_record.setToolTip("正在保存录制文件，请稍候…")
                self.btn_pause.setEnabled(False)
                self.btn_pause.setText("暂停")
                self.btn_pause.setToolTip("正在保存录制文件，无法暂停")
            elif phase == "countdown":
                self.btn_record.setEnabled(True)
                self.btn_record.setText("■ 取消")
                self._apply_button_style(self.btn_record, bold=True)
                self.btn_record.setToolTip("取消倒计时并放弃本次录制（F9）")
                self.btn_pause.setEnabled(False)
                self.btn_pause.setText("暂停")
                self.btn_pause.setToolTip("倒计时结束后才能暂停录制")
            else:  # recording / paused
                self.btn_record.setEnabled(True)
                self.btn_record.setText("■ 停止")
                self._apply_button_style(self.btn_record, bold=True)
                self.btn_record.setToolTip("停止录制并保存文件（F9）")
                self.btn_pause.setEnabled(True)
                self.btn_pause.setText("继续" if self._rec_paused else "暂停")
                self.btn_pause.setToolTip("继续录制" if self._rec_paused else "暂停录制")

        # 折叠状态下的「展开」按钮需要同步成录制中样式；并重新计算宽度/位置，避免文字被裁。
        # v1.6.3：只有控制条当前确实可见时才重新摆位——否则框选/调整选区期间（_ui_hidden）或
        # 正在关闭选区时，后台录制的阶段变化会把已隐藏的「展开」小按钮重新 show 出来。
        if self._collapsed:
            self._style_fold_btn(True)
            if self._rect is not None and self.isVisible():
                self._placed_key = None
                self.place(self._rect)

    def set_dir_tooltip(self, path: str) -> None:
        # 「文件」按钮随时可点（录制中也允许打开保存文件夹），单独更新它的提示
        files_text = (f"打开当前录制/截图保存文件夹：{path}\n"
                      "点击直接在资源管理器中打开该文件夹")
        if files_text != self._files_tip:
            self._files_tip = files_text
            self.btn_files.setToolTip(files_text)
        if self._rec_active:
            return
        text = (f"当前保存文件夹：{path}\n点击选择新的录像/截图保存文件夹"
                "（选定后录制与截图都直接保存到该文件夹）")
        if text == self._dir_tip:
            return
        self._dir_tip = text
        self.btn_dir.setToolTip(text)

    # ------------------------------------------------------------------
    # 折叠 / 展开
    # ------------------------------------------------------------------
    def toggle_collapsed(self) -> None:
        self.set_collapsed(not self._collapsed)

    def set_collapsed(self, collapsed: bool, emit: bool = True) -> None:
        """设置折叠状态；折叠后只显示「展开 ▸」小按钮，位置仍在选区下边框外围。"""
        collapsed = bool(collapsed)
        changed = collapsed != self._collapsed
        self._collapsed = collapsed
        # 只有控制条当前可见时才立即重新布局/摆位；隐藏状态下等下次 place() 再按新状态显示
        if self._rect is not None and self.isVisible():
            self.place(self._rect)
        else:
            # 即使当前隐藏，也同步折叠/展开文字与样式，保证下次显示或主题切换时状态一致
            self._style_fold_btn(collapsed)
        if changed and emit:
            self.collapsed_changed.emit(collapsed)

    # ------------------------------------------------------------------
    # 自适应换行布局
    # ------------------------------------------------------------------
    @staticmethod
    def _widget_width(w: QWidget) -> int:
        if isinstance(w, QFrame):
            return max(1, w.width())
        return max(24, int(w.sizeHint().width()))

    def _clear_rows(self) -> None:
        while self._layout.count():
            it = self._layout.takeAt(0)
            sub = it.layout()
            if sub is not None:
                while sub.count():
                    sub.takeAt(0)
                sub.deleteLater()

    def _ideal_width(self) -> int:
        widths = [self._widget_width(w) for w in self._items]
        spacing = 4
        return 16 + sum(widths) + spacing * max(0, len(widths) - 1)

    def _relayout(self, avail_w: int, expanded: bool) -> Tuple[int, int]:
        """按可用宽度重建按钮行（放不下自动换行）。返回 (宽, 高)。"""
        self._clear_rows()
        avail_w = max(1, int(avail_w))
        if not expanded:
            for w in self._items:
                w.hide()
            self._style_fold_btn(True)
            self.btn_fold.show()
            fold_w = self.btn_fold.sizeHint().width()
            width = min(max(44, fold_w + 16), avail_w)
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(0)
            row.addWidget(self.btn_fold)
            self._layout.addLayout(row)
            return width, 4 + 26 + 4

        self._style_fold_btn(False)
        for w in self._items:
            w.show()

        spacing = 4
        inner = max(24, avail_w - 16)
        rows: List[List[QWidget]] = []
        cur: List[QWidget] = []
        cur_w = 0
        for w in self._items:
            iw = self._widget_width(w)
            add = iw if not cur else iw + spacing
            if cur and cur_w + add > inner:
                # 分隔线不放在新行行首
                if isinstance(w, QFrame):
                    continue
                rows.append(cur)
                cur = [w]
                cur_w = iw
            else:
                cur.append(w)
                cur_w += add
        if cur:
            rows.append(cur)
        for row_widgets in rows:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(spacing)
            for w in row_widgets:
                row.addWidget(w)
            row.addStretch(1)
            self._layout.addLayout(row)
        height = 8 + len(rows) * 26 + max(0, len(rows) - 1) * 3
        return avail_w, height

    def _apply_layout(self, avail_w: int, expanded: bool) -> None:
        w, h = self._relayout(avail_w, expanded)
        self.setFixedSize(int(w), int(h))

    # ------------------------------------------------------------------
    # 位置与显示
    # ------------------------------------------------------------------
    def place(self, phys_rect: Tuple[int, int, int, int]) -> None:
        """停靠在选区下边框外侧：宽度不超过选区左右边框，放不下自动换行，可折叠。"""
        self._rect = tuple(int(v) for v in phys_rect)
        geo, _ = logical_geometry(self._rect)
        gw = max(1, int(geo.width()))
        screen = QGuiApplication.screenAt(geo.center()) or QGuiApplication.primaryScreen()
        sg = screen.availableGeometry() if screen is not None else geo
        # 同一个选区、同一个折叠状态、屏幕可用区也没变：控制条位置和布局完全相同，直接跳过
        place_key = (self._rect, bool(self._collapsed),
                     bool(self._rec_active) if self._collapsed else False,
                     (sg.x(), sg.y(), sg.width(), sg.height()),
                     (geo.x(), geo.y(), geo.width(), geo.height()))
        if self.isVisible() and self._placed_key == place_key:
            return

        if self._collapsed:
            # 折叠：只保留「展开」小按钮，右对齐贴在选区下边框外侧
            self._style_fold_btn(True)
            fold_w = self.btn_fold.sizeHint().width()
            bar_w = int(min(max(44, fold_w + 16), gw))
            self._apply_layout(max(1, bar_w), False)
        else:
            # 展开：理想宽度与选区同宽取小值（绝不超出左右边框）
            ideal = self._ideal_width()
            bar_w = int(min(ideal, gw))
            self._apply_layout(max(1, bar_w), True)

        w, h = self.width(), self.height()
        margin = 10  # 留出边框拖拽手柄的厚度（7px），避免与手柄重叠

        # 水平：展开时左边与选区左边对齐，折叠时右边与选区右边对齐；
        # 并保证 x 永远落在选区左右边框以内（选区很窄时也不超出）
        if self._collapsed:
            x = geo.right() + 1 - w
        else:
            x = geo.left()
        x = max(geo.left(), min(int(x), geo.right() + 1 - w))
        x = max(sg.left(), min(int(x), sg.right() + 1 - w))

        # 垂直：优先显示在下边框外围；下方确实放不下时才退回上方/屏幕内
        y = geo.bottom() + 1 + margin
        if y + h > sg.bottom() + 1:
            above = geo.top() - h - margin
            if above >= sg.top():
                y = above
            else:
                y = sg.bottom() + 1 - h - 2
                if y < sg.top():
                    y = sg.top()

        self.move(int(x), int(y))
        self.show()
        self.raise_()
        self._placed_key = place_key
        try:
            hwnd = int(self.winId())
            win32util.set_topmost(hwnd)
            if not self._excluded:
                self._excluded = win32util.exclude_from_capture(hwnd)
        except Exception as exc:  # noqa: BLE001
            log.debug("选区控制条置顶/排除截图设置失败: %s", exc)

    def refresh_topmost(self) -> None:
        if not self.isVisible():
            return
        try:
            win32util.set_topmost(int(self.winId()))
        except Exception:
            pass

    def paintEvent(self, event) -> None:  # noqa: N802
        # v1.6.1：控制条整体背景透明（不再画深色圆角底板），底层软件界面直接可见。
        # 仍铺一层 alpha=1 的极淡底色：肉眼完全透明，但能保证分层透明窗口整条区域都命中鼠标、按钮可点击。
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, 1))