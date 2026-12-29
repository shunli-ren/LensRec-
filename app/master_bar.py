"""悬浮框一键控制（v1.8.1）：一个独立的小悬浮框，批量控制所有选区并支持逐选区单独控制。

功能：
- 全选操作：全部开始/暂停翻译、全部开始/停止录制、全部暂停/继续录屏、全部截图、
  全部隐藏/显示选区、全部收起/展开各选区控制条；
- 逐选区操作：每个选区一行，可单独 翻译 / 录制 / 暂停录屏 / 截图 / 隐藏选区 / 收起控制条 /
  退出选区（v1.8.4，行末独立退出键），只作用于该选区，绝不影响其他选区；
- 可拖动移动（记住上次位置）、可收起成小条、置顶且 WDA_EXCLUDEFROMCAPTURE（不会录进自己）；
- 是否显示由设置 → 悬浮窗「显示悬浮框一键控制」控制（display.show_master_bar）。
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel, QPushButton,
                               QScrollArea, QVBoxLayout, QWidget)

from . import win32util
from .logging_setup import get_logger
from .qt_widgets import SingleClickButton

log = get_logger("master_bar")

# 按钮配色：与选区控制条保持一致的扁平风格，但在深色半透明底板上保证可读
_BTN = (
    "QPushButton{background:rgba(38,52,68,205);color:#EAF3FF;border:1px solid rgba(86,120,158,165);"
    "border-radius:5px;padding:2px 6px;font-family:'Microsoft YaHei UI';}"
    "QPushButton:hover{background:rgba(64,104,150,245);border:1px solid #6EA8E8;}"
    "QPushButton:pressed{background:rgba(36,72,112,245);}"
    "QPushButton:disabled{color:#758394;background:rgba(28,38,50,150);border:1px solid rgba(62,82,104,120);}"
)
_GREEN = (
    "QPushButton{background:rgba(28,88,70,225);color:#8BFFD2;border:1px solid rgba(90,225,170,185);"
    "border-radius:5px;padding:2px 6px;font-family:'Microsoft YaHei UI';font-weight:600;}"
    "QPushButton:hover{background:rgba(38,112,90,245);border:1px solid #7DFFC8;}"
    "QPushButton:pressed{background:rgba(22,72,58,245);}"
)
_REC = (
    "QPushButton{background:rgba(84,38,36,215);color:#FFB8AE;border:1px solid rgba(255,140,125,170);"
    "border-radius:5px;padding:2px 6px;font-family:'Microsoft YaHei UI';}"
    "QPushButton:hover{background:rgba(118,50,46,245);border:1px solid #FF9B8E;}"
    "QPushButton:pressed{background:rgba(66,28,26,245);}"
    "QPushButton:disabled{color:#8A7472;background:rgba(48,30,30,150);border:1px solid rgba(90,60,58,130);}"
)
_REC_STOP = (
    "QPushButton{background:rgba(128,42,36,235);color:#FFD8D2;border:1px solid rgba(255,120,104,210);"
    "border-radius:5px;padding:2px 6px;font-family:'Microsoft YaHei UI';font-weight:600;}"
    "QPushButton:hover{background:rgba(160,54,46,250);border:1px solid #FF9B8E;}"
    "QPushButton:pressed{background:rgba(96,30,26,245);}"
    "QPushButton:disabled{color:#A88D89;background:rgba(70,44,42,170);border:1px solid rgba(110,78,74,150);}"
)
_AMBER = (
    "QPushButton{background:rgba(88,66,24,220);color:#FFE08A;border:1px solid rgba(255,214,110,180);"
    "border-radius:5px;padding:2px 6px;font-family:'Microsoft YaHei UI';}"
    "QPushButton:hover{background:rgba(118,88,30,248);border:1px solid #FFE08A;}"
    "QPushButton:pressed{background:rgba(70,52,18,245);}"
    "QPushButton:disabled{color:#8A806A;background:rgba(46,40,28,150);border:1px solid rgba(84,74,50,130);}"
)
# v1.8.4：逐选区行末独立退出键（与右上角 ✕ 行为一致：只退出本选区，不影响其他选区）
_EXIT = (
    "QPushButton{background:rgba(92,32,40,225);color:#FFD8DC;border:1px solid rgba(255,122,138,190);"
    "border-radius:5px;padding:2px 6px;font-family:'Microsoft YaHei UI';font-weight:600;}"
    "QPushButton:hover{background:rgba(146,42,54,248);border:1px solid #FF9BA8;color:#FFFFFF;}"
    "QPushButton:pressed{background:rgba(74,24,30,248);}"
    "QPushButton:disabled{color:#9C7E84;background:rgba(54,34,38,150);border:1px solid rgba(110,74,80,130);}"
)
_FOLD = (
    "QPushButton{background:rgba(38,52,68,205);color:#DCEBFF;border:1px solid rgba(86,120,158,165);"
    "border-radius:5px;padding:2px 8px;font-family:'Microsoft YaHei UI';font-weight:600;}"
    "QPushButton:hover{background:rgba(64,104,150,245);border:1px solid #6EA8E8;color:#FFFFFF;}"
    "QPushButton:pressed{background:rgba(36,72,112,245);}"
)
_ROW_LABEL = (
    "color:#DCEBFF;font-family:'Microsoft YaHei UI';font-weight:600;background:transparent;"
)
_ROW_LABEL_ACTIVE = (
    "color:#8FD4FF;font-family:'Microsoft YaHei UI';font-weight:700;background:transparent;"
)
_ROW_LABEL_DIM = (
    "color:#8FA2B8;font-family:'Microsoft YaHei UI';background:transparent;"
)


class MasterControlBar(QWidget):
    """悬浮框一键控制：批量控制所有选区 + 每个选区单独控制。"""

    # 全局批量操作
    sig_all_translate = Signal()
    sig_all_record = Signal()
    sig_all_record_pause = Signal()
    sig_all_screenshot = Signal()
    sig_all_hide = Signal()
    sig_all_collapse = Signal()
    # 单选区操作：(sid, action) action = translate / record / record_pause / screenshot / hide / collapse / exit
    sig_region_action = Signal(str, str)
    # 用户拖动结束后的新位置（Qt 逻辑坐标）
    sig_position_changed = Signal(int, int)

    _EXPANDED_WIDTH = 560

    def __init__(self):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowTitle("屏幕翻译 · 悬浮框一键控制")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self._states: List[dict] = []
        self._rows: Dict[str, dict] = {}
        self._order_key: tuple = ()
        self._collapsed = False
        self._placed = False
        self._excluded = False
        self._any_recording = False
        self._dragging = False
        self._drag_offset = QPoint(0, 0)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 6, 10, 8)
        root.setSpacing(4)

        # ---- 顶栏：拖动把手 + 标题 + 自身收起/展开 ----
        self._header = QWidget(self)
        self._header.setStyleSheet("background:transparent;")
        hl = QHBoxLayout(self._header)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(6)
        self.lbl_title = QLabel("悬浮框一键控制 · 暂无选区", self._header)
        self.lbl_title.setStyleSheet(
            "color:#F2F7FF;font-family:'Microsoft YaHei UI';font-size:12px;font-weight:700;"
            "background:transparent;")
        self.lbl_title.setToolTip("按住标题或面板空白处拖动可移动悬浮框；收起后只保留小条")
        self.lbl_title.setCursor(Qt.CursorShape.SizeAllCursor)
        self.btn_fold = SingleClickButton("收起 ▾", self._header)
        self.btn_fold.setStyleSheet(_FOLD)
        self.btn_fold.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_fold.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_fold.setFixedHeight(24)
        self.btn_fold.setToolTip("收起悬浮框，只保留小条；再次点击展开")
        self.btn_fold.clicked.connect(self.toggle_collapsed)
        hl.addWidget(self.lbl_title, 1)
        hl.addWidget(self.btn_fold)
        root.addWidget(self._header)

        # ---- 主体（收起时整体隐藏）----
        self.body = QWidget(self)
        self.body.setStyleSheet("background:transparent;")
        self._body_layout = QVBoxLayout(self.body)
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(4)
        root.addWidget(self.body)

        # 全局一键按钮行
        self._global_row = QWidget(self.body)
        self._global_row.setStyleSheet("background:transparent;")
        gl = QHBoxLayout(self._global_row)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.setSpacing(4)

        def _gbtn(text: str, tip: str, style: str = _BTN, min_w: int = 60) -> QPushButton:
            b = SingleClickButton(text, self._global_row)
            b.setStyleSheet(style)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setFixedHeight(25)
            b.setMinimumWidth(min_w)
            b.setToolTip(tip)
            return b

        self.btn_all_translate = _gbtn("开始全部翻译", "一键开始 / 暂停所有选区的翻译（各自独立，互不影响）", min_w=86)
        self.btn_all_translate.clicked.connect(self.sig_all_translate.emit)
        self.btn_all_record = _gbtn("开始全部录制", "一键开始 / 停止所有选区录制（停止时各选区分别保存，互不影响）", _REC, min_w=86)
        self.btn_all_record.clicked.connect(self.sig_all_record.emit)
        self.btn_all_pause = _gbtn("暂停全部录屏", "一键暂停 / 继续所有正在录制的选区（倒计时/保存中的选区自动跳过）", min_w=86)
        self.btn_all_pause.clicked.connect(self.sig_all_record_pause.emit)
        self.btn_all_shot = _gbtn("全部截图", "一键截取所有选区画面（PNG，保存到各自录制/截图文件夹）", min_w=62)
        self.btn_all_shot.clicked.connect(self.sig_all_screenshot.emit)
        self.btn_all_hide = _gbtn("全部隐藏选区", "一键隐藏 / 显示所有选区的译文、边框与控制条（后台任务继续）", min_w=86)
        self.btn_all_hide.clicked.connect(self.sig_all_hide.emit)
        self.btn_all_collapse = _gbtn("全部收起", "一键收起 / 展开所有选区底部控制条（各自独立保持状态）", min_w=62)
        self.btn_all_collapse.clicked.connect(self.sig_all_collapse.emit)
        for b in (self.btn_all_translate, self.btn_all_record, self.btn_all_pause,
                  self.btn_all_shot, self.btn_all_hide, self.btn_all_collapse):
            gl.addWidget(b)
        self._body_layout.addWidget(self._global_row)

        # 每个选区一行（超过 6 个时滚动）
        self._scroll = QScrollArea(self.body)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setStyleSheet(
            "QScrollArea{background:transparent;border:0;}"
            "QWidget{background:transparent;}"
            "QScrollBar:vertical{width:6px;background:transparent;margin:0;}"
            "QScrollBar::handle:vertical{background:rgba(120,160,200,150);border-radius:3px;min-height:20px;}"
            "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}"
        )
        self.rows_host = QWidget(self._scroll)
        self.rows_host.setStyleSheet("background:transparent;")
        self._rows_layout = QVBoxLayout(self.rows_host)
        self._rows_layout.setContentsMargins(0, 0, 2, 0)
        self._rows_layout.setSpacing(2)
        self._scroll.setWidget(self.rows_host)
        self._body_layout.addWidget(self._scroll)

        self._lbl_empty = QLabel("暂无选区：按 Ctrl+Shift+R 框选，或在设置 → 多区域一键开启 3/5/6 个选区", self.rows_host)
        self._lbl_empty.setWordWrap(True)
        self._lbl_empty.setStyleSheet("color:#8FA8C4;font-family:'Microsoft YaHei UI';font-size:11px;background:transparent;")

        self._refresh_ui_text()
        self._reflow()
        self.hide()

    # ------------------------------------------------------------------
    # 属性
    # ------------------------------------------------------------------
    @property
    def collapsed(self) -> bool:
        return self._collapsed

    def row_buttons(self, sid: str) -> Optional[dict]:
        return self._rows.get(str(sid))

    # ------------------------------------------------------------------
    # 状态更新
    # ------------------------------------------------------------------
    def update_regions(self, states: List[dict]) -> None:
        """由主控制器调用：传入所有选区状态，刷新全局按钮与逐选区按钮。"""
        states = list(states or [])
        self._states = states
        order_key = tuple((str(st.get("sid")), bool(st.get("is_window"))) for st in states)
        if order_key != self._order_key:
            self._order_key = order_key
            self._rebuild_rows()
        self._update_buttons()
        self._reflow()

    def _rebuild_rows(self) -> None:
        while self._rows_layout.count():
            it = self._rows_layout.takeAt(0)
            w = it.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._rows = {}
        if not self._states:
            self._lbl_empty.setParent(self.rows_host)
            self._lbl_empty.show()
            self._rows_layout.addWidget(self._lbl_empty)
            self._rows_layout.addStretch(1)
            return
        self._lbl_empty.hide()
        self._lbl_empty.setParent(None)
        for st in self._states:
            sid = str(st.get("sid"))
            row = QWidget(self.rows_host)
            row.setFixedHeight(24)
            row.setStyleSheet("background:transparent;")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(3)
            lbl = QLabel("", row)
            lbl.setFixedWidth(140)
            lbl.setStyleSheet(_ROW_LABEL)
            lbl.setToolTip("")
            rl.addWidget(lbl)

            def _rb(text: str, tip: str = "", style: str = _BTN, min_w: int = 36) -> QPushButton:
                b = SingleClickButton(text, row)
                b.setStyleSheet(style)
                b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.setFixedHeight(24)
                b.setMinimumWidth(min_w)
                b.setToolTip(tip)
                return b

            b_tr = _rb("开始翻译", "只控制本选区：开始 / 暂停翻译", min_w=54)
            b_rec = _rb("● 录制", "只控制本选区：开始 / 停止录制", _REC, min_w=54)
            b_pause = _rb("暂停", "只控制本选区：暂停 / 继续录屏", min_w=36)
            b_shot = _rb("截图", "只截取本选区画面（保存到录制/截图文件夹）", min_w=36)
            b_hide = _rb("隐藏", "只隐藏 / 显示本选区（译文、边框、控制条；后台任务继续）", min_w=36)
            b_fold = _rb("收起", "只收起 / 展开本选区底部控制条", min_w=36)
            # v1.8.4：行末独立退出键（只退出本选区；录制中会先收尾保存，其他选区不受影响）
            b_exit = _rb("✕ 退出", "只退出本选区（不影响其他选区）", _EXIT, min_w=52)
            b_tr.clicked.connect(lambda checked=False, s=sid: self.sig_region_action.emit(s, "translate"))
            b_rec.clicked.connect(lambda checked=False, s=sid: self.sig_region_action.emit(s, "record"))
            b_pause.clicked.connect(lambda checked=False, s=sid: self.sig_region_action.emit(s, "record_pause"))
            b_shot.clicked.connect(lambda checked=False, s=sid: self.sig_region_action.emit(s, "screenshot"))
            b_hide.clicked.connect(lambda checked=False, s=sid: self.sig_region_action.emit(s, "hide"))
            b_fold.clicked.connect(lambda checked=False, s=sid: self.sig_region_action.emit(s, "collapse"))
            b_exit.clicked.connect(lambda checked=False, s=sid: self.sig_region_action.emit(s, "exit"))
            for b in (b_tr, b_rec, b_pause, b_shot, b_hide, b_fold):
                rl.addWidget(b)
            # 可伸缩空白把「退出」推到整行最右端，与其他常规操作键保持距离，避免误点
            rl.addStretch(1)
            rl.addWidget(b_exit)
            self._rows_layout.addWidget(row)
            self._rows[sid] = {
                "row": row, "label": lbl, "translate": b_tr, "record": b_rec,
                "pause": b_pause, "shot": b_shot, "hide": b_hide, "fold": b_fold,
                "exit": b_exit,
            }
        self._rows_layout.addStretch(1)
        self._apply_scroll_height()

    def _apply_scroll_height(self) -> None:
        n = len(self._states)
        if n <= 0:
            self._scroll.setFixedHeight(26)
        else:
            visible = min(n, 6)
            self._scroll.setFixedHeight(visible * 26 + 2)

    def _update_buttons(self) -> None:
        states = self._states
        n = len(states)
        any_running = any(bool(st.get("running")) for st in states)
        active_recs = [st for st in states if bool(st.get("rec_active"))]
        queued_recs = [st for st in states if bool(st.get("rec_queued")) and not bool(st.get("rec_active"))]
        pausable = [st for st in active_recs if st.get("rec_phase") in ("recording", "paused")]
        any_visible = any(not bool(st.get("hidden")) for st in states)
        collapse_states = [st for st in states if not bool(st.get("is_window"))]
        any_expanded = any(not bool(st.get("collapsed")) for st in collapse_states)
        self._any_recording = bool(active_recs) or bool(queued_recs)

        # ---- 全局按钮 ----
        self.btn_all_translate.setEnabled(n > 0)
        if n:
            self.btn_all_translate.setText("暂停全部翻译" if any_running else "开始全部翻译")
            self.btn_all_translate.setStyleSheet(_GREEN if any_running else _BTN)
        else:
            self.btn_all_translate.setText("开始全部翻译")
            self.btn_all_translate.setStyleSheet(_BTN)

        self.btn_all_record.setEnabled(n > 0)
        if n:
            busy_rec = bool(active_recs) or bool(queued_recs)
            self.btn_all_record.setText("停止全部录制" if busy_rec else "开始全部录制")
            self.btn_all_record.setStyleSheet(_REC_STOP if busy_rec else _REC)
            self.btn_all_record.setToolTip(
                "点击立即取消尚未启动的队列，并停止/保存已开始录制的选区（互不影响）" if queued_recs
                else ("一键停止并分别保存所有选区录制（互不影响）" if active_recs
                      else "一键错峰启动所有选区录制，每个选区独立文件保存（互不影响）"))
        else:
            self.btn_all_record.setText("开始全部录制")
            self.btn_all_record.setStyleSheet(_REC)
            self.btn_all_record.setToolTip("一键开始 / 停止所有选区录制（停止时各选区分别保存，互不影响）")

        self.btn_all_pause.setEnabled(bool(pausable))
        if pausable:
            if any(st.get("rec_phase") == "recording" for st in pausable):
                self.btn_all_pause.setText("暂停全部录屏")
                self.btn_all_pause.setStyleSheet(_BTN)
                self.btn_all_pause.setToolTip("暂停所有正在录制的选区（倒计时/已暂停/保存中的选区自动跳过）")
            else:
                self.btn_all_pause.setText("继续全部录屏")
                self.btn_all_pause.setStyleSheet(_AMBER)
                self.btn_all_pause.setToolTip("继续所有已暂停录制的选区")
        else:
            self.btn_all_pause.setText("暂停全部录屏")
            self.btn_all_pause.setStyleSheet(_BTN)
            self.btn_all_pause.setToolTip("当前没有可暂停的录制；倒计时/保存中的选区不可暂停")

        self.btn_all_shot.setEnabled(n > 0)
        self.btn_all_hide.setEnabled(n > 0)
        if n:
            self.btn_all_hide.setText("全部隐藏选区" if any_visible else "全部显示选区")
            self.btn_all_hide.setStyleSheet(_AMBER if not any_visible else _BTN)
        else:
            self.btn_all_hide.setText("全部隐藏选区")
            self.btn_all_hide.setStyleSheet(_BTN)
        self.btn_all_collapse.setEnabled(bool(collapse_states))
        if collapse_states:
            all_collapsed = not any_expanded
            self.btn_all_collapse.setText("全部展开" if all_collapsed else "全部收起")
            self.btn_all_collapse.setStyleSheet(_AMBER if all_collapsed else _BTN)
        else:
            self.btn_all_collapse.setText("全部收起")
            self.btn_all_collapse.setStyleSheet(_BTN)

        # ---- 逐选区按钮 ----
        for st in states:
            sid = str(st.get("sid"))
            r = self._rows.get(sid)
            if r is None:
                continue
            is_window = bool(st.get("is_window"))
            dim = bool(st.get("hidden"))
            active = bool(st.get("active"))
            label = str(st.get("label") or "选区")
            size = str(st.get("size") or "")
            r["label"].setText(f"{label} · {size}" if size else label)
            r["label"].setStyleSheet(_ROW_LABEL_DIM if dim else (_ROW_LABEL_ACTIVE if active else _ROW_LABEL))
            r["label"].setToolTip(
                f"{label} {size}" + ("（窗口目标）" if is_window else "")
                + (" · 已隐藏选区" if dim else "")
                + (" · 当前活动选区" if active else ""))

            running = bool(st.get("running"))
            r["translate"].setText("暂停翻译" if running else "开始翻译")
            r["translate"].setStyleSheet(_GREEN if running else _BTN)
            r["translate"].setToolTip("只控制本选区：开始 / 暂停翻译（其他选区不受影响）")
            r["translate"].setEnabled(True)

            phase = str(st.get("rec_phase") or "idle") if st.get("rec_active") else "idle"
            queued = bool(st.get("rec_queued")) and phase == "idle"
            bt = r["record"]
            if queued:
                bt.setText("■ 取消")
                bt.setStyleSheet(_REC_STOP)
                bt.setEnabled(True)
                bt.setToolTip("只取消本选区排队启动录制（其他选区不受影响）")
            elif phase == "idle":
                bt.setText("● 录制")
                bt.setStyleSheet(_REC)
                bt.setEnabled(True)
                bt.setToolTip("只控制本选区：开始录制（其他选区不受影响）")
            elif phase == "saving":
                bt.setText("保存中…")
                bt.setStyleSheet(_REC_STOP)
                bt.setEnabled(False)
                bt.setToolTip("本选区正在保存录制文件，请稍候…")
            elif phase == "countdown":
                bt.setText("■ 取消")
                bt.setStyleSheet(_REC_STOP)
                bt.setEnabled(True)
                bt.setToolTip("只取消本选区的录制倒计时（不保存；其他选区不受影响）")
            else:  # recording / paused
                bt.setText("■ 停止")
                bt.setStyleSheet(_REC_STOP)
                bt.setEnabled(True)
                bt.setToolTip("只停止并保存本选区的录制（其他选区不受影响）")

            bp = r["pause"]
            if phase in ("recording", "paused"):
                paused = bool(st.get("rec_paused")) or phase == "paused"
                bp.setEnabled(True)
                bp.setText("继续" if paused else "暂停")
                bp.setStyleSheet(_AMBER if paused else _BTN)
                bp.setToolTip("只控制本选区：继续录制" if paused else "只控制本选区：暂停录制")
            else:
                bp.setEnabled(False)
                bp.setText("暂停")
                bp.setStyleSheet(_BTN)
                bp.setToolTip("本选区当前不可暂停（未录制 / 倒计时 / 保存中）")

            bs = r["shot"]
            bs.setEnabled(True)
            bs.setStyleSheet(_BTN)
            bs.setToolTip("只截取本选区画面为 PNG，保存到录制/截图文件夹")

            bh = r["hide"]
            bh.setText("显示" if dim else "隐藏")
            bh.setStyleSheet(_AMBER if dim else _BTN)
            bh.setToolTip("显示本选区（恢复译文、边框与控制条）" if dim else "隐藏本选区（译文、边框、控制条、录制提示；后台翻译/录制继续）")

            bf = r["fold"]
            collapsed = bool(st.get("collapsed"))
            if is_window:
                bf.setEnabled(False)
                bf.setText("收起")
                bf.setStyleSheet(_BTN)
                bf.setToolTip("按窗口抓取的选区没有底部控制条")
            else:
                bf.setEnabled(True)
                bf.setText("展开" if collapsed else "收起")
                bf.setStyleSheet(_AMBER if collapsed else _BTN)
                bf.setToolTip("展开本选区底部控制条（只影响本选区）" if collapsed else "收起本选区底部控制条（只影响本选区）")

            # v1.8.4：行末退出键提示随当前阶段变化，明确只影响本选区
            be = r.get("exit")
            if be is not None:
                be.setEnabled(True)
                be.setStyleSheet(_EXIT)
                if queued:
                    tip_exit = "取消本选区排队录制并退出本选区（不影响其他选区）"
                elif phase == "countdown":
                    tip_exit = "取消本选区录制倒计时并退出本选区（不影响其他选区）"
                elif phase in ("recording", "paused"):
                    tip_exit = "停止并保存本选区录制后退出本选区（不影响其他选区）"
                elif phase == "saving":
                    tip_exit = "等待本选区录制保存完成后退出（不影响其他选区）"
                else:
                    tip_exit = "只退出本选区（不影响其他选区）"
                be.setToolTip(tip_exit)

        self._refresh_ui_text()

    def _refresh_ui_text(self) -> None:
        n = len(self._states)
        if self._collapsed:
            self.lbl_title.setText(f"一键控制 · {n} 个选区" if n else "一键控制 · 暂无选区")
            self.btn_fold.setText("● 展开 ▸" if self._any_recording else "展开 ▸")
            self.btn_fold.setStyleSheet(_REC_STOP if self._any_recording else _FOLD)
            self.btn_fold.setToolTip("录制中 · 点击展开悬浮框一键控制" if self._any_recording
                                     else "展开悬浮框一键控制（全部 / 单选区操作）")
        else:
            self.lbl_title.setText(f"悬浮框一键控制 · {n} 个选区" if n else "悬浮框一键控制 · 暂无选区")
            self.btn_fold.setText("收起 ▾")
            self.btn_fold.setStyleSheet(_FOLD)
            self.btn_fold.setToolTip("收起悬浮框，只保留小条；再次点击展开")

    # ------------------------------------------------------------------
    # 自身收起 / 展开 + 尺寸与位置
    # ------------------------------------------------------------------
    def toggle_collapsed(self) -> None:
        self.set_collapsed(not self._collapsed)

    def set_collapsed(self, collapsed: bool) -> None:
        collapsed = bool(collapsed)
        changed = collapsed != self._collapsed
        self._collapsed = collapsed
        self.body.setVisible(not collapsed)
        self._refresh_ui_text()
        if changed or self.isVisible():
            self._reflow()

    def _available_screen(self) -> Tuple[int, int]:
        """取当前悬浮框所在屏幕（没有则主屏）的可用宽高。"""
        scr = QGuiApplication.screenAt(self.geometry().center()) if self._placed else None
        if scr is None:
            scr = QGuiApplication.primaryScreen()
        if scr is None:
            return 1280, 800
        g = scr.availableGeometry()
        return int(g.width()), int(g.height())

    def _reflow(self) -> None:
        sw, _sh = self._available_screen()
        if self._collapsed:
            width = 214
        else:
            width = max(360, min(self._EXPANDED_WIDTH, sw - 24))
        self._apply_scroll_height()
        if self._collapsed:
            self._scroll.hide()
            self._global_row.hide()
        else:
            self._scroll.show()
            self._global_row.show()
        self.setFixedWidth(int(width))
        lay = self.layout()
        if lay is not None:
            # v1.8.4 修复：行数减少（逐选区退出）后，QVBoxLayout 缓存的 sizeHint /
            # totalHeightForWidth 仍是旧行数的高度，导致悬浮框不缩小、行控件被挤到旧空白里。
            # 必须先显式失效并激活子布局（body），再失效并激活根布局，才能拿到新高度。
            body_lay = self.body.layout()
            if body_lay is not None:
                body_lay.invalidate()
                body_lay.activate()
            lay.invalidate()
            lay.activate()
            h = -1
            try:
                if lay.hasHeightForWidth():
                    h = int(lay.totalHeightForWidth(width))
            except Exception:
                h = -1
            if h <= 0:
                h = int(lay.sizeHint().height())
        else:
            h = 40
        h = max(32, h)
        self.setFixedSize(int(width), int(h))
        # v1.8.4：行重建/行数减少后立即激活行布局，保证新行与行末「✕ 退出」键的命中区域
        # 同步更新（不必等下一轮事件循环），避免退出后马上再点相邻行时点到旧位置。
        rows_lay = self._rows_layout
        rows_lay.invalidate()
        rows_lay.activate()
        if self._placed and self.isVisible():
            self.move(self._clamp_pos(self.pos()))

    def _clamp_pos(self, pos: QPoint) -> QPoint:
        w, h = max(1, self.width()), max(1, self.height())
        screens = QGuiApplication.screens()
        center = QPoint(int(pos.x() + w // 2), int(pos.y() + h // 2))
        scr = QGuiApplication.screenAt(center) or QGuiApplication.screenAt(pos)
        if scr is None and screens:
            # 跨屏拖动瞬间中心落在屏幕间隙时，取离中心最近的屏幕，避免跳动
            best = None
            best_d = None
            for s in screens:
                g = s.availableGeometry()
                cx = min(max(center.x(), g.left()), g.right())
                cy = min(max(center.y(), g.top()), g.bottom())
                d = (center.x() - cx) ** 2 + (center.y() - cy) ** 2
                if best_d is None or d < best_d:
                    best_d = d
                    best = s
            scr = best
        if scr is None:
            return QPoint(int(pos.x()), int(pos.y()))
        g = scr.availableGeometry()
        x = max(g.left(), min(int(pos.x()), g.right() + 1 - w))
        y = max(g.top(), min(int(pos.y()), g.bottom() + 1 - h))
        return QPoint(int(x), int(y))

    def _default_position(self) -> QPoint:
        """默认停在主屏左上角（避开选区右上角的退出按钮），用户拖动后自动记住位置。"""
        scr = QGuiApplication.primaryScreen()
        if scr is None:
            return QPoint(80, 40)
        g = scr.availableGeometry()
        return self._clamp_pos(QPoint(g.left() + 12, g.top() + 12))

    def show_bar(self, saved_pos: Optional[Tuple[int, int]] = None) -> None:
        """显示悬浮框；首次显示时恢复上次位置（没有则默认屏幕顶部居中）。"""
        self._reflow()
        if not self._placed:
            pos: Optional[QPoint] = None
            if saved_pos and len(saved_pos) == 2:
                try:
                    pos = QPoint(int(saved_pos[0]), int(saved_pos[1]))
                except Exception:
                    pos = None
            self.move(self._clamp_pos(pos if pos is not None else self._default_position()))
            self._placed = True
        else:
            self.move(self._clamp_pos(self.pos()))
        self.show()
        self.raise_()
        self._apply_native()

    def hide_bar(self) -> None:
        self.hide()

    def refresh_topmost(self) -> None:
        if self.isVisible():
            self._apply_native()

    def _apply_native(self) -> None:
        try:
            hwnd = int(self.winId())
            win32util.set_topmost(hwnd)
            if not self._excluded:
                self._excluded = win32util.exclude_from_capture(hwnd)
        except Exception as exc:  # noqa: BLE001
            log.debug("悬浮框一键控制置顶/排除截图设置失败: %s", exc)

    # ------------------------------------------------------------------
    # 拖动移动（拖标题或空白区域；按钮不触发拖动）
    # ------------------------------------------------------------------
    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            w = QApplication.widgetAt(event.globalPosition().toPoint())
            if not isinstance(w, QPushButton):
                self._dragging = True
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._dragging:
            new_pos = event.globalPosition().toPoint() - self._drag_offset
            self.move(self._clamp_pos(new_pos))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            self.move(self._clamp_pos(self.pos()))
            self.sig_position_changed.emit(int(self.x()), int(self.y()))
            event.accept()
            return
        super().mouseReleaseEvent(event)

    # ------------------------------------------------------------------
    # 绘制半透明圆角底板（录制中边框变红作为提示）
    # ------------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen_color = QColor(214, 86, 74, 225) if self._any_recording else QColor(88, 125, 170, 225)
        p.setPen(QPen(pen_color, 1))
        p.setBrush(QColor(12, 18, 26, 226))
        p.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 9, 9)