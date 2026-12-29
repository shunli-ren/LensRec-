"""总装配：托盘、快捷键、多选区会话、后台线程、目标窗口跟随、配置热更新。

v1.6.0 起改为「多选区独立会话」架构：
- self._sessions 保存所有选区（第 0 个是常驻的可复用空白会话 self._blank）；
- 每个选区都是一个 RegionSession，各自拥有独立的悬浮窗、翻译线程、控制条、边框手柄、录屏器与右上角退出按钮；
- 对外仍保留 overlay / worker / recorder / region_bar / border_grips / _running 等属性，
  统一指向「当前活动选区」，因此旧快捷键、托盘菜单和已有测试无需改动即可工作。
"""

from __future__ import annotations

import math
import os
import time
from typing import List, Optional, Tuple

from PySide6.QtCore import QObject, QRect, QTimer, Qt
from PySide6.QtGui import QAction, QActionGroup, QColor, QFont, QGuiApplication, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog, QMenu, QSystemTrayIcon)

from . import theme, win32util
from .config import Config
from .hotkeys import HotkeyManager
from .logging_setup import get_logger
from .master_bar import MasterControlBar
from .overlay import OverlayWindow, logical_geometry, qt_screen_for_monitor
from .recorder import FORMAT_EXT
from .recorder_ui import RecorderController
from .region_bar import RegionControlBar
from .region_edit import RegionAdjuster
from .region_exit import RegionExitButton
from .region_select import RegionSelector
from .session import RegionSession
from .settings_dialog import SettingsDialog
from .snapshot import OcrCopyThread, SnapshotPreviewDialog, SnapshotThread
from .toolbox import ClipboardStore, ClipboardWatcher, ToolboxDialog
from .window_picker import WindowPickerDialog
from .worker import TranslationWorker

log = get_logger("app")


def _make_icon() -> QIcon:
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#1E6FE0"))
    p.drawRoundedRect(3, 3, 58, 58, 14, 14)
    p.setPen(QColor("#FFFFFF"))
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(36)
    f.setBold(True)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "译")
    p.end()
    return QIcon(pm)


class AppController(QObject):
    def __init__(self, app: QApplication, cfg: Config):
        super().__init__()
        self.app = app
        self.cfg = cfg
        self._quitting = False
        self._target_mode = str(cfg.get("target.mode", "region"))
        self._target_hwnd = int(cfg.get("target.hwnd", 0) or 0)
        self._settings: Optional[SettingsDialog] = None
        self._selector_active = False
        self._last_error = ""
        self._last_error_ts = 0.0
        self._last_stats: dict = {}
        self._toolbox: Optional[ToolboxDialog] = None
        self._snapshot_thread: Optional[SnapshotThread] = None
        self._snapshot_dialog: Optional[SnapshotPreviewDialog] = None
        self._ocr_thread: Optional[OcrCopyThread] = None
        self._adjuster: Optional[RegionAdjuster] = None
        self._adjust_old_rect: Optional[tuple] = None
        self._adjust_was_target = False
        self._adjust_session: Optional[RegionSession] = None
        self._last_hotkey_ts: dict = {}

        # ---- 多选区会话 ----
        self._sessions: List[RegionSession] = []
        self._closing_sessions: List[RegionSession] = []
        self._active_sid: Optional[str] = None
        self._next_sid = 1
        self._passthrough_default = True
        self._suppress_pass_toast = 0
        self._quit_poll_timer: Optional[QTimer] = None

        self.selector = RegionSelector()
        self._apply_theme_to_transient_ui()
        # 常驻空白会话：未框选时也保证 overlay/worker/recorder 等属性始终可用；首次框选直接复用
        self._blank = RegionSession(cfg, "s0", rect=None, passthrough=True)
        self._sessions.append(self._blank)
        self._active_sid = self._blank.sid
        self.hotkeys = HotkeyManager(self._blank.overlay, app)

        # ---- v1.8.1：悬浮框一键控制（批量控制所有选区 + 逐选区单独控制）----
        self.master_bar = MasterControlBar()
        self.master_bar.sig_all_translate.connect(self._master_toggle_translate_all)
        self.master_bar.sig_all_record.connect(self._master_toggle_record_all)
        self.master_bar.sig_all_record_pause.connect(self._master_toggle_record_pause_all)
        self.master_bar.sig_all_screenshot.connect(self._master_screenshot_all)
        self.master_bar.sig_all_hide.connect(self._master_toggle_hide_all)
        self.master_bar.sig_all_collapse.connect(self._master_toggle_collapse_all)
        self.master_bar.sig_region_action.connect(self._master_region_action)
        self.master_bar.sig_position_changed.connect(self._on_master_moved)

        # v1.8.2：一键全部录制改为 QTimer 错峰逐路启动（每 45ms 启动一个选区），
        # 避免 12 路同时创建窗口/编码器/打开音频把主线程卡住 1 秒以上，启动期间界面保持可响应。
        self._master_record_queue: List[Tuple[str, str]] = []   # 待启动 (sid, out_path)
        self._master_record_fps_cap: float = 0.0
        self._master_record_started: List[str] = []
        self._master_record_failed: int = 0
        self._master_record_out_dir: str = ""
        self._master_record_timer = QTimer(self)
        self._master_record_timer.setSingleShot(True)
        self._master_record_timer.setInterval(45)
        self._master_record_timer.timeout.connect(self._master_start_next_record)

        # ---- Tools3000 风格能力：录屏、剪贴板历史、工具箱 ----
        self.clip_store = ClipboardStore(
            max_items=int(cfg.get("toolbox.clipboard_max", 200) or 200))
        self.clip_watcher = ClipboardWatcher(
            self.clip_store, enabled=bool(cfg.get("toolbox.clipboard_enabled", True)))

        self._build_tray()
        self._wire_session(self._blank)

        # 启动就在后台预检翻译源并完成一次握手，用户框选完就能立刻出译文
        from .translate import warmup
        tr_cfg = dict(self.cfg.get("translate", {}))
        tr_cfg["source_lang"] = self.cfg.get("language.source", "auto")
        tr_cfg["target_lang"] = self.cfg.get("language.target", "zh-CN")
        warmup(tr_cfg)

        self._restore_target()
        if self.cfg.get("start_paused", True):
            self.set_running(False, announce=False)
        else:
            self.set_running(True, announce=False)
        self._sync_tray_run()
        self._sync_tray_visible()
        self._sync_tray_passthrough()
        # v1.8.1：启动时按配置显示/隐藏悬浮框一键控制（默认显示）
        self._refresh_master_bar()
        self._sync_master_bar_visibility()

        self._bind_hotkeys()
        self._follow_timer = QTimer(self)
        self._follow_timer.setInterval(800)
        self._follow_timer.timeout.connect(self._follow_target_window)
        self._follow_timer.start()

        self._topmost_timer = QTimer(self)
        self._topmost_timer.setInterval(4000)
        self._topmost_timer.timeout.connect(self._keep_topmost)
        self._topmost_timer.start()

        self._first_tip()

    # ------------------------------------------------------------------
    # 兼容属性：都指向「当前活动选区」（无选区时指向常驻空白会话）
    # ------------------------------------------------------------------
    def _session_by_id(self, sid) -> Optional[RegionSession]:
        sid = str(sid)
        for s in self._sessions:
            if s.sid == sid:
                return s
        return None

    def _region_sessions(self) -> List[RegionSession]:
        return [s for s in self._sessions if s.has_region and not s.closed]

    def _primary(self) -> RegionSession:
        s = self._session_by_id(self._active_sid) if self._active_sid is not None else None
        if s is not None and s in self._sessions and s.has_region and not s.closed:
            return s
        regs = self._region_sessions()
        if regs:
            return regs[0]
        return self._blank

    def _session_label(self, sess: RegionSession) -> str:
        regs = self._region_sessions()
        for i, s in enumerate(regs, 1):
            if s is sess:
                return f"选区 #{i}"
        return "选区"

    @property
    def overlay(self) -> OverlayWindow:
        return self._primary().overlay

    @property
    def worker(self) -> TranslationWorker:
        return self._primary().worker

    @property
    def region_bar(self) -> RegionControlBar:
        return self._primary().bar

    @property
    def border_grips(self):
        return self._primary().grips

    @property
    def recorder(self) -> RecorderController:
        return self._primary().recorder

    @property
    def _running(self) -> bool:
        p = self._primary()
        return bool(p.running and p.has_region)

    # 兼容旧接口：选区退出按钮（当前选区）
    @property
    def exit_button(self) -> RegionExitButton:
        return self._primary().exit_btn

    def session_count(self) -> int:
        return len(self._region_sessions())

    # ------------------------------------------------------------------
    # 托盘
    # ------------------------------------------------------------------
    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(_make_icon(), self)
        self.tray.setToolTip("屏幕翻译 · 已暂停")
        self.menu = QMenu()

        self.act_run = QAction("开始全部翻译", self)
        self.act_run.setCheckable(True)
        self.act_run.triggered.connect(lambda checked: self.set_running(checked))

        act_region = QAction("框选新区域（翻译 + 录制 / 截图翻译，可多开）…", self)
        act_region.triggered.connect(lambda: self.start_region_select())
        act_adjust = QAction("调整当前选区（拖动移动 / 边框缩放）…", self)
        act_adjust.triggered.connect(self.start_region_adjust)
        act_window = QAction("选择窗口…", self)
        act_window.triggered.connect(self.choose_window)

        # 多区域一键开启（设置里同样有按钮，可自定义数量）
        self.menu_multi = QMenu("多区域一键开启", self.menu)
        counts = self.cfg.get("multi.counts", [3, 5, 6])
        try:
            counts = [int(v) for v in counts if int(v) >= 1]
        except Exception:
            counts = [3, 5, 6]
        if not counts:
            counts = [3, 5, 6]
        for n in counts:
            act = QAction(f"一键开启 {n} 个选区（自动分屏）", self)
            act.triggered.connect(lambda checked=False, k=int(n): self.open_multiple_regions(k))
            self.menu_multi.addAction(act)
        self.menu_multi.addSeparator()
        act_multi_cfg = QAction("在设置中自定义数量…", self)
        act_multi_cfg.triggered.connect(lambda: self.open_settings(tab_key="multi"))
        self.menu_multi.addAction(act_multi_cfg)

        self.menu_regions = QMenu("已打开的选区（独立运行）", self.menu)
        self.menu_regions.aboutToShow.connect(self._rebuild_regions_menu)

        # ---- Tools3000 风格：录屏 + 工具箱 ----
        self.act_record_region = QAction("框选并录制…", self)
        self.act_record_region.triggered.connect(lambda: self.start_region_select("record"))
        self.act_record_toggle = QAction("开始录制（F9）", self)
        self.act_record_toggle.triggered.connect(self.toggle_recording)
        self.act_record_pause = QAction("暂停 / 继续录制", self)
        self.act_record_pause.setEnabled(False)
        self.act_record_pause.triggered.connect(self._toggle_active_record_pause)
        act_record_dir = QAction("打开录像目录", self)
        act_record_dir.triggered.connect(self._open_record_dir)
        act_region_shot = QAction("截取当前选区截图（与录制同目录）", self)
        act_region_shot.triggered.connect(self._bar_screenshot)

        self.menu_toolbox = QMenu("工具箱（Tools3000）", self.menu)
        act_tb_text = QAction("文本翻译…（Alt+Shift+T）", self)
        act_tb_text.triggered.connect(lambda: self.open_toolbox(tab=0))
        act_tb_clip = QAction("剪贴板历史…（Alt+V）", self)
        act_tb_clip.triggered.connect(self.open_clipboard_toolbox)
        act_tb_snap = QAction("截图翻译成图…（F1）", self)
        act_tb_snap.triggered.connect(self.start_snapshot_flow)
        act_tb_ocr = QAction("框选 OCR 复制文字…", self)
        act_tb_ocr.triggered.connect(self.start_ocr_flow)
        self.menu_toolbox.addAction(act_tb_text)
        self.menu_toolbox.addAction(act_tb_clip)
        self.menu_toolbox.addSeparator()
        self.menu_toolbox.addAction(act_tb_snap)
        self.menu_toolbox.addAction(act_tb_ocr)

        self.act_pass = QAction("鼠标穿透（点击直达底层）", self)
        self.act_pass.setCheckable(True)
        self.act_pass.setChecked(True)
        self.act_pass.triggered.connect(lambda checked: self.set_passthrough(checked))

        self.act_show = QAction("隐藏全部译文", self)
        self.act_show.setCheckable(True)
        self.act_show.setChecked(True)
        self.act_show.triggered.connect(lambda checked: self.set_translation_visible(checked))

        # v1.8.1：托盘也可快速显示/隐藏悬浮框一键控制（与 设置 → 悬浮窗 同步）
        self.act_master_bar = QAction("显示悬浮框一键控制", self)
        self.act_master_bar.setCheckable(True)
        self.act_master_bar.setChecked(self._master_bar_enabled())
        self.act_master_bar.triggered.connect(self._toggle_master_bar_from_tray)

        # 翻译源快速切换（19 个引擎，不用每次都开设置面板）
        from .translate import PROVIDERS, provider_items
        self.menu_provider = QMenu("翻译源", self.menu)
        self._provider_actions = {}
        group = QActionGroup(self.menu_provider)
        group.setExclusive(True)
        current = self.cfg.get("translate.provider", "auto")
        for label, pid in provider_items():
            act = QAction(label, self, checkable=True)
            act.setChecked(pid == current)
            act.triggered.connect(lambda checked=False, p=pid: self._set_provider(p))
            group.addAction(act)
            self._provider_actions[pid] = act
            self.menu_provider.addAction(act)
        self._provider_names = {k: v.display_name for k, v in PROVIDERS.items()}
        self._provider_names["auto"] = "自动选择"

        act_settings = QAction("设置…", self)
        act_settings.triggered.connect(self.open_settings)
        act_logs = QAction("打开日志目录", self)
        act_logs.triggered.connect(self._open_logs)
        act_quit = QAction("退出程序", self)
        act_quit.triggered.connect(self.quit)

        self.menu.addAction(self.act_run)
        self.menu.addSeparator()
        self.menu.addAction(act_region)
        self.menu.addMenu(self.menu_multi)
        self.menu.addMenu(self.menu_regions)
        self.menu.addAction(act_adjust)
        self.menu.addAction(act_window)
        self.menu.addSeparator()
        self.menu.addAction(self.act_pass)
        self.menu.addAction(self.act_show)
        self.menu.addAction(self.act_master_bar)
        self.menu.addMenu(self.menu_provider)
        self.menu.addSeparator()
        self.menu.addAction(self.act_record_region)
        self.menu.addAction(self.act_record_toggle)
        self.menu.addAction(self.act_record_pause)
        self.menu.addAction(act_record_dir)
        self.menu.addAction(act_region_shot)
        self.menu.addMenu(self.menu_toolbox)
        self.menu.addSeparator()
        self.menu.addAction(act_settings)
        self.menu.addAction(act_logs)
        self.menu.addSeparator()
        self.menu.addAction(act_quit)

        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _rebuild_regions_menu(self) -> None:
        self.menu_regions.clear()
        regs = self._region_sessions()
        if not regs:
            a = QAction("（当前没有打开的选区）", self.menu_regions)
            a.setEnabled(False)
            self.menu_regions.addAction(a)
            return
        for i, s in enumerate(regs, 1):
            if s is self._primary():
                state = "当前"
            else:
                state = ""
            if s.recorder.is_active:
                st = "录制中"
            elif s.running:
                st = "翻译中"
            else:
                st = "已暂停"
            title = f"选区 #{i} · {s.rect[2]}×{s.rect[3]} · {st}"
            if state:
                title += f"（{state}）"
            sub = self.menu_regions.addMenu(title)
            a_cur = sub.addAction("设为当前选区（F9 / 托盘操作作用于它）")
            a_cur.triggered.connect(lambda checked=False, sid=s.sid, idx=i:
                                    self._focus_region(sid, idx))
            a_adj = sub.addAction("全屏调整该选区…")
            a_adj.triggered.connect(lambda checked=False, sid=s.sid: self._session_adjust(sid))
            a_close = sub.addAction("只退出该选区（不影响其他选区）")
            a_close.triggered.connect(lambda checked=False, sid=s.sid: self.close_session(sid))
        self.menu_regions.addSeparator()
        a_all = self.menu_regions.addAction("关闭全部选区（保留托盘程序）")
        a_all.triggered.connect(self.close_all_regions)

    def _focus_region(self, sid: str, idx: int) -> None:
        if self._activate_session(sid):
            self._toast(f"已切换到选区 #{idx}（F9 / 调整 / 托盘操作作用于它）")

    def _on_tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            all_pass = all(s.passthrough for s in self._region_sessions()) if self._region_sessions() else True
            self.set_passthrough(not all_pass)
        elif reason == QSystemTrayIcon.ActivationReason.MiddleClick:
            self._hotkey_toggle_run()

    # ------------------------------------------------------------------
    # 会话装配 / 激活 / 关闭 / 回收
    # ------------------------------------------------------------------
    def _wire_session(self, sess: RegionSession) -> None:
        sess.activated.connect(lambda sid: self._activate_session(sid, announce=False))
        sess.running_changed.connect(self._on_session_running_changed)
        sess.visible_changed.connect(self._on_session_visible_changed)
        sess.passthrough_changed.connect(self._on_session_passthrough_changed)
        sess.region_hidden_changed.connect(
            lambda sid, hidden, s=sess: self._on_session_region_hidden(s, hidden))
        sess.rect_changed.connect(lambda sid, r, s=sess: self._on_session_rect_changed(s, r))
        sess.stats_updated.connect(lambda sid, d, s=sess: self._on_session_stats(s, d))
        sess.error.connect(lambda msg, s=sess: self._on_session_error(s, msg))
        sess.notify.connect(lambda msg, s=sess: self._on_session_notify(s, msg))
        sess.record_state_changed.connect(
            lambda sid, active, phase, s=sess: self._on_session_record_state(s, active, phase))
        sess.request_close.connect(self.close_session)
        sess.request_settings.connect(self.open_settings)
        sess.request_new_region.connect(lambda: self.start_region_select())
        sess.request_toggle_record.connect(self._session_toggle_record)
        sess.request_pick_dir.connect(self._session_pick_dir)
        sess.request_screenshot.connect(self._session_screenshot)
        sess.request_adjust.connect(self._session_adjust)
        sess._collapse_notify = self._on_session_collapsed
        sess.worker.finished.connect(self._maybe_finish_closing)
        sess.recorder.finished.connect(lambda *_: self._maybe_finish_closing())

    def _activate_session(self, sid, announce: bool = False) -> bool:
        s = self._session_by_id(sid)
        if s is None or s.closed or not s.has_region:
            return False
        self._active_sid = s.sid
        self._target_mode = "window" if s.is_window else "region"
        self._target_hwnd = int(s.window_hwnd or 0)
        self.cfg.set("target.mode", self._target_mode)
        self.cfg.set("target.rect", list(s.rect))
        self.cfg.set("target.hwnd", self._target_hwnd)
        # 托盘录制按钮反映新当前选区的录制阶段
        self._sync_record_ui(s.recorder.is_active,
                             s.recorder.phase if s.recorder.is_active else "idle", sess=s)
        self._refresh_tooltip()
        self._refresh_master_bar()
        return True

    def _save_session_state(self, save: bool = True) -> None:
        regs = self._region_sessions()
        s = self._session_by_id(self._active_sid) if self._active_sid is not None else None
        if s is None or s.closed or not s.has_region:
            s = regs[0] if regs else None
        if s is not None:
            self._active_sid = s.sid
            self._target_mode = "window" if s.is_window else "region"
            self._target_hwnd = int(s.window_hwnd or 0)
            self.cfg.set("target.mode", self._target_mode)
            self.cfg.set("target.rect", list(s.rect))
            self.cfg.set("target.hwnd", self._target_hwnd)
        else:
            self._active_sid = self._blank.sid
            self._target_mode = "region"
            self._target_hwnd = 0
            self.cfg.set("target.mode", "region")
            self.cfg.set("target.rect", None)
            self.cfg.set("target.hwnd", 0)
        self.cfg.set("multi.last_regions", [list(x.rect) for x in regs if not x.is_window])
        if save:
            self.cfg.save()
        self._update_region_count_ui()
        self._refresh_master_bar()

    def _update_region_count_ui(self) -> None:
        if self._settings is not None:
            try:
                self._settings.set_region_count(self.session_count())
            except Exception:
                pass

    def _find_region_by_rect(self, rect) -> Optional[RegionSession]:
        rect = tuple(int(v) for v in rect)
        for s in self._region_sessions():
            if not s.is_window and tuple(int(v) for v in s.rect) == rect:
                return s
        return None

    def _new_session_object(self) -> RegionSession:
        sid = f"s{self._next_sid}"
        self._next_sid += 1
        sess = RegionSession(self.cfg, sid, rect=None, passthrough=self._passthrough_default)
        self._wire_session(sess)
        self._sessions.append(sess)
        return sess

    def _create_region_session(self, rect, start_translation: bool = False,
                               activate: bool = True, show: bool = True) -> RegionSession:
        """为矩形创建（或复用同矩形 / 空白）独立会话。"""
        rect = tuple(int(v) for v in rect)
        existing = self._find_region_by_rect(rect)
        if existing is not None:
            if activate:
                self._activate_session(existing.sid)
            if start_translation and not existing.running:
                existing.set_running(True)
            return existing
        blank = self._blank
        if (blank is not None and blank in self._sessions and not blank.has_region
                and not blank.closed and not blank.is_recording):
            sess = blank
            sess.sid = sess.sid  # 保持 s0，常驻会话复用
        else:
            sess = self._new_session_object()
        sess.adopt(rect, start_translation=start_translation, show=show,
                   passthrough=self._passthrough_default)
        if activate:
            self._activate_session(sess.sid)
        self._save_session_state(save=True)
        return sess

    def _connect_closing(self, sess: RegionSession) -> None:
        # 已在 _wire_session 里连接了 worker.finished / recorder.finished，这里只保证调度一次检查
        QTimer.singleShot(100, self._maybe_finish_closing)

    def _maybe_finish_closing(self) -> None:
        if not self._closing_sessions:
            return
        still: List[RegionSession] = []
        for s in list(self._closing_sessions):
            busy_worker = False
            busy_rec = False
            try:
                busy_worker = s.worker.isRunning()
            except Exception:
                pass
            try:
                busy_rec = s.recorder.is_active
            except Exception:
                pass
            is_blank_closing = bool(getattr(s, "_close_as_blank", False))
            # 常驻空白会话的工作线程按设计保持运行供下次复用，不能等它退出
            if (not is_blank_closing and busy_worker) or busy_rec:
                still.append(s)
                continue
            self._closing_sessions.remove(s)
            try:
                s.recorder.indicator.hide()
                s.recorder.border.hide()
            except Exception:
                pass
            if getattr(s, "_close_as_blank", False):
                s._close_as_blank = False
                try:
                    s.reset_blank()
                except Exception as exc:  # noqa: BLE001
                    log.debug("重置空白会话失败: %s", exc)
                # 空白会话重新可用后，如果当前没有任何选区，同步活动会话
                if not self._region_sessions() and self._active_sid is None:
                    self._active_sid = s.sid
                self._sync_tray_run()
                self._sync_tray_visible()
                self._sync_tray_passthrough()
                self._refresh_master_bar()
            else:
                try:
                    s.dispose()
                    if s in self._sessions:
                        self._sessions.remove(s)
                except Exception as exc:  # noqa: BLE001
                    log.debug("清理关闭会话失败: %s", exc)
                self._refresh_master_bar()
        if still:
            self._closing_sessions = still
            QTimer.singleShot(200, self._maybe_finish_closing)

    # ------------------------------------------------------------------
    # 信号回调（选区会话 → 控制器）
    # ------------------------------------------------------------------
    def _on_session_running_changed(self, sid: str, running: bool) -> None:
        self._sync_tray_run()
        self._refresh_tooltip()
        self._refresh_master_bar()

    def _sync_tray_run(self) -> None:
        regs = self._region_sessions()
        any_running = any(s.running for s in regs)
        self.act_run.setChecked(any_running)
        self.act_run.setText("暂停全部翻译" if any_running else "开始全部翻译")

    def _on_session_visible_changed(self, sid: str, visible: bool) -> None:
        self._sync_tray_visible()

    def _sync_tray_visible(self) -> None:
        regs = self._region_sessions()
        all_visible = all(s.overlay.translation_visible for s in regs) if regs else True
        self.act_show.setChecked(all_visible)
        self.act_show.setText("隐藏全部译文" if all_visible else "显示全部译文")
        self._refresh_tooltip()

    def _on_session_passthrough_changed(self, sid: str, passthrough: bool) -> None:
        self._sync_tray_passthrough()
        if self._suppress_pass_toast > 0:
            return
        if passthrough:
            self._toast("已切回鼠标穿透：点击、滚动、输入直接作用于底层软件")
        else:
            self._toast("交互模式：当前选区可点击悬浮窗按钮；点「穿透」或按 Alt+Q 回到穿透")

    def _sync_tray_passthrough(self) -> None:
        regs = self._region_sessions()
        all_pass = all(s.passthrough for s in regs) if regs else bool(self._passthrough_default)
        self.act_pass.setChecked(all_pass)
        self._refresh_tooltip()

    def _on_session_rect_changed(self, sess: RegionSession, rect) -> None:
        if sess not in self._sessions or sess.closed:
            return
        if sess.is_window:
            if sess is self._primary():
                self._target_hwnd = int(sess.window_hwnd or 0)
                self._target_mode = "window"
                self.cfg.set("target.mode", "window")
                self.cfg.set("target.rect", list(sess.rect))
                self.cfg.set("target.hwnd", self._target_hwnd)
            return
        self._activate_session(sess.sid)
        self._save_session_state(save=True)
        self._refresh_tooltip()
        self._refresh_master_bar()
        self._toast(f"{self._session_label(sess)}：选区已更新为 {rect[2]}×{rect[3]}（物理像素）")

    def _on_session_stats(self, sess: RegionSession, data: dict) -> None:
        if sess is self._primary() and sess.running:
            self._last_stats = dict(data or {})
            self._on_stats(self._last_stats)
        else:
            self._refresh_tooltip()

    def _on_session_error(self, sess: RegionSession, msg: str) -> None:
        if not msg:
            return
        if sess in self._closing_sessions:
            self._on_error(f"已退出选区：{msg}")
            return
        if sess not in self._sessions or sess.closed:
            return
        if len(self._region_sessions()) > 1:
            msg = f"{self._session_label(sess)}：{msg}"
        self._on_error(msg)

    def _on_session_notify(self, sess: RegionSession, msg: str) -> None:
        if not msg:
            return
        if sess in self._closing_sessions:
            # 例如退出正在录制的选区：仍把「录制完成：路径」提示给用户
            self._toast(f"已退出选区 · {msg}")
            return
        if sess not in self._sessions or sess.closed:
            return
        if len(self._region_sessions()) > 1 and not msg.startswith("选区"):
            msg = f"{self._session_label(sess)}：{msg}"
        self._toast(msg)

    def _on_session_record_state(self, sess: RegionSession, active: bool, phase: str) -> None:
        if sess not in self._sessions:
            QTimer.singleShot(0, self._maybe_finish_closing)
            return
        if sess.closed:
            return
        if sess is self._primary():
            self._sync_record_ui(active, phase if active else "idle", sess=sess)
        self._refresh_tooltip()
        self._refresh_master_bar()

    def _on_session_region_hidden(self, sess: RegionSession, hidden: bool) -> None:
        """v1.8.1：某选区隐藏/显示状态变化（只刷新悬浮框与提示，不影响其他选区）。"""
        if sess not in self._sessions:
            return
        self._refresh_master_bar()
        self._refresh_tooltip()

    def _on_session_collapsed(self, sid: str, collapsed: bool) -> None:
        """v1.6.1：控制条收起/展开只作用于当前选区，不再同步其他选区。

        配置 display.bar_collapsed 仅作为兼容记录保存最近一次状态（新选区默认总是展开），
        不再把别的选区控制条强制收起或展开。
        """
        self._activate_session(sid)
        self.cfg.set("display.bar_collapsed", bool(collapsed))
        self.cfg.save()
        s = self._session_by_id(sid)
        if s is not None and s.has_region and not s.is_window and not s._ui_hidden and not s.region_hidden:
            try:
                s.bar.place(s.rect)
            except Exception:
                pass
        self._refresh_master_bar()

    # ------------------------------------------------------------------
    # v1.8.1：悬浮框一键控制（全局批量 + 逐选区单独控制，互不影响）
    # ------------------------------------------------------------------
    def _master_bar_enabled(self) -> bool:
        return bool(self.cfg.get("display.show_master_bar", True))

    def _master_saved_pos(self) -> Optional[Tuple[int, int]]:
        pos = self.cfg.get("display.master_pos")
        if isinstance(pos, (list, tuple)) and len(pos) == 2:
            try:
                return int(pos[0]), int(pos[1])
            except Exception:
                return None
        return None

    def _refresh_master_bar(self) -> None:
        bar = getattr(self, "master_bar", None)
        if bar is None:
            return
        states = []
        queued_sids = {sid for sid, _p in getattr(self, "_master_record_queue", [])}
        for i, s in enumerate(self._region_sessions(), 1):
            try:
                rec = s.recorder
                active = bool(rec.is_active)
                phase = str(rec.phase) if active else "idle"
                paused = bool(rec.paused)
                rect = tuple(int(v) for v in (s.rect or (0, 0, 0, 0)))
                states.append({
                    "sid": s.sid,
                    "label": f"窗口 #{i}" if s.is_window else f"选区 #{i}",
                    "size": f"{rect[2]}×{rect[3]}",
                    "is_window": bool(s.is_window),
                    "running": bool(s.running),
                    "rec_active": active,
                    "rec_queued": bool(s.sid in queued_sids),
                    "rec_phase": phase,
                    "rec_paused": paused,
                    "hidden": bool(s.region_hidden),
                    "collapsed": bool(s.bar.collapsed),
                    "active": bool(s.sid == self._active_sid),
                })
            except Exception as exc:  # noqa: BLE001
                log.debug("收集选区 %s 悬浮框状态失败: %s", getattr(s, "sid", "?"), exc)
        try:
            bar.update_regions(states)
        except Exception as exc:  # noqa: BLE001
            log.debug("刷新悬浮框一键控制失败: %s", exc)

    def _sync_master_bar_visibility(self) -> None:
        """按设置 display.show_master_bar 与当前是否在框选/调整来显示或隐藏悬浮框。"""
        bar = getattr(self, "master_bar", None)
        if bar is None:
            return
        if (self._quitting or not self._master_bar_enabled()
                or self._selector_active or self._adjuster is not None):
            bar.hide_bar()
        else:
            bar.show_bar(saved_pos=self._master_saved_pos())

    def set_master_bar_visible(self, visible: bool, save: bool = True, toast: bool = False) -> None:
        """设置面板 / 托盘 / 代码统一入口：显示或隐藏悬浮框一键控制。"""
        visible = bool(visible)
        self.cfg.set("display.show_master_bar", visible)
        if save:
            self.cfg.save()
        act = getattr(self, "act_master_bar", None)
        if act is not None:
            act.blockSignals(True)
            act.setChecked(visible)
            act.blockSignals(False)
        if self._settings is not None:
            try:
                self._settings.set_master_bar_checked(visible)
            except Exception:
                pass
        self._sync_master_bar_visibility()
        self._refresh_master_bar()
        if toast:
            if visible:
                self._toast("已显示悬浮框一键控制（可批量控制所有选区，也可单独控制每个选区）")
            else:
                self._toast("已隐藏悬浮框一键控制（可在 设置 → 悬浮窗 或托盘菜单重新显示）")

    def _toggle_master_bar_from_tray(self, checked: bool) -> None:
        self.set_master_bar_visible(bool(checked), save=True, toast=True)

    def _on_master_moved(self, x: int, y: int) -> None:
        try:
            self.cfg.set("display.master_pos", [int(x), int(y)])
            self.cfg.save()
        except Exception as exc:  # noqa: BLE001
            log.debug("保存悬浮框位置失败: %s", exc)

    def _master_toggle_translate_all(self) -> None:
        regs = self._region_sessions()
        if not regs:
            self._toast("当前没有选区：按 Ctrl+Shift+R 框选，或在设置 → 多区域一键开启")
            return
        any_running = any(s.running for s in regs)
        new_state = not any_running
        for s in regs:
            s.set_running(new_state)
        self._sync_tray_run()
        self._refresh_master_bar()
        self._toast(f"已{'开始' if new_state else '暂停'} {len(regs)} 个选区的翻译（各自独立，互不影响）")

    @staticmethod
    def _master_fps_cap_for(n: int) -> float:
        """一键开启 N 路录制时的起始帧率上限（0 表示不限制）。

        12 路 30fps + 12 路 H.264 编码 + OCR 同时起步时，CPU 瞬时峰值会让整个软件卡死；
        按并发路数给出合理上限，既保证每路画面更新流畅，又给界面/翻译留出 CPU 余量。
        """
        if n >= 10:
            return 15.0
        if n >= 7:
            return 18.0
        if n >= 5:
            return 20.0
        if n >= 3:
            return 24.0
        return 0.0

    def _is_master_queued(self, sid: str) -> bool:
        return any(q == sid for q, _p in self._master_record_queue)

    def _remove_master_record_queue_item(self, sid: str) -> bool:
        """v1.8.4：从一键录制错峰队列中移除指定选区（单独取消 / 退出选区 / 手动另开录共用）。

        只移除这一个选区；若移除后队列为空则停止定时器并清理本轮汇总计数。
        已经启动录制/保存中的选区不受影响。
        """
        if not self._is_master_queued(sid):
            return False
        self._master_record_queue = [(q, p) for (q, p) in self._master_record_queue if q != sid]
        if not self._master_record_queue:
            try:
                self._master_record_timer.stop()
            except Exception:
                pass
            self._master_record_started = []
            self._master_record_failed = 0
            self._master_record_fps_cap = 0.0
            self._master_record_out_dir = ""
        return True

    def _cancel_master_record_queue(self, announce: bool = False) -> int:
        """取消尚未启动的一键录制队列（不影响已经启动录制/保存中的选区）。"""
        pending = len(self._master_record_queue)
        try:
            self._master_record_timer.stop()
        except Exception:
            pass
        self._master_record_queue = []
        self._master_record_fps_cap = 0.0
        self._master_record_started = []
        self._master_record_failed = 0
        self._master_record_out_dir = ""
        if pending and announce:
            self._toast(f"已取消 {pending} 个尚未启动的选区录制")
        self._refresh_master_bar()
        return pending

    def _master_start_all_records(self, regs: List[RegionSession]) -> None:
        """一键开始所有选区录制：只询问一次保存文件夹，每个选区独立文件，错峰逐路启动。

        v1.8.2：不在 UI 线程一次性循环启动 12 路（旧实现阻塞 1.3s+ 且多线程并发初始化音频崩溃），
        而是把待启动选区放入队列，首路立即启动、其余每 45ms 启动一路；启动期间悬浮框显示
        「■ 取消 / 启动中…」，再次点「停止全部录制」会取消剩余队列并停止已启动的选区。
        """
        from datetime import datetime
        rc = self.cfg.get("record", {}) or {}
        ask = bool(rc.get("ask_save_path", True))
        out_dir = regs[0].recorder.output_dir()
        if ask:
            try:
                d = QFileDialog.getExistingDirectory(
                    None, "选择全部选区录像的保存文件夹（取消则不开始录制）", out_dir)
            except Exception as exc:  # noqa: BLE001
                self._on_error(f"选择录像保存文件夹失败：{exc}")
                return
            if not d:
                self._toast("已取消全部录制")
                return
            out_dir = os.path.abspath(d)
            try:
                os.makedirs(out_dir, exist_ok=True)
                self.cfg.set("record.last_dir", out_dir)
                self.cfg.set("record.output_dir", out_dir)
                self.cfg.save()
                self._sync_all_dir_tooltips()
            except Exception:
                pass
        else:
            out_dir = os.path.abspath(out_dir)
        fmt = str(rc.get("format", "mp4") or "mp4").lower()
        if fmt not in FORMAT_EXT:
            fmt = "mp4"
        ext = "." + FORMAT_EXT.get(fmt, "mp4")
        try:
            os.makedirs(out_dir, exist_ok=True)
        except Exception as exc:  # noqa: BLE001
            self._on_error(f"无法创建录像保存文件夹：{exc}")
            return
        # 清掉可能残留的旧队列
        try:
            self._master_record_timer.stop()
        except Exception:
            pass
        self._master_record_queue = []
        self._master_record_started = []
        self._master_record_failed = 0
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        for i, s in enumerate(regs, 1):
            if s.closed or not s.has_region or not s.rect or s.recorder.is_active:
                continue
            base = f"rec_{stamp}_r{i}"
            path = os.path.join(out_dir, base + ext)
            k = 1
            while os.path.exists(path):
                path = os.path.join(out_dir, f"{base}_{k}{ext}")
                k += 1
            self._master_record_queue.append((s.sid, path))
        if not self._master_record_queue:
            self._toast("当前没有可录制的选区（可能都在录制或保存中）")
            return
        self._master_record_fps_cap = self._master_fps_cap_for(len(self._master_record_queue))
        self._master_record_out_dir = out_dir
        log.info("一键录制：共 %d 个选区，错峰逐路启动，起始帧率上限=%s fps",
                 len(self._master_record_queue), self._master_record_fps_cap or "不限制")
        # 立刻启动第一路（让悬浮框马上进入「停止全部录制」状态），其余由定时器继续
        self._master_start_next_record()

    def _master_start_next_record(self) -> None:
        """定时器回调：从队列取一个选区启动录制，每 tick 只启动一路，保持界面流畅。"""
        while self._master_record_queue:
            sid, path = self._master_record_queue.pop(0)
            s = self._session_by_id(sid)
            if s is None or s.closed or not s.has_region or not s.rect or s.recorder.is_active:
                continue
            ok = False
            try:
                ok = s.recorder.start(tuple(s.rect), out_path=path, save_cfg=False,
                                      fps_cap=(self._master_record_fps_cap or None))
            except Exception as exc:  # noqa: BLE001
                log.warning("%s 一键录制启动失败: %s", self._session_label(s), exc)
            if ok:
                self._master_record_started.append(sid)
            else:
                self._master_record_failed += 1
            break  # 每 tick 只启动一路（失败也留到下一 tick，避免单帧里连续失败阻塞 UI）
        self._refresh_master_bar()
        if self._master_record_queue:
            if not self._quitting:
                self._master_record_timer.start()
            return
        # 队列全部处理完：汇总结果并只保存一次配置
        started = len(self._master_record_started)
        failed = int(self._master_record_failed)
        out_dir = self._master_record_out_dir
        self._master_record_started = []
        self._master_record_failed = 0
        self._master_record_fps_cap = 0.0
        self._master_record_out_dir = ""
        try:
            self.cfg.save()
        except Exception:
            pass
        self._refresh_master_bar()
        if started:
            extra = f"，{failed} 个启动失败" if failed else ""
            self._toast(f"已开始 {started} 个选区的录制{extra}（独立保存到 {out_dir}）")
        elif failed:
            self._on_error(f"全部选区录制启动失败（{failed} 个），请查看日志")

    def _master_toggle_record_all(self) -> None:
        regs = self._region_sessions()
        if not regs:
            self._toast("当前没有选区：按 Ctrl+Shift+R 框选，或在设置 → 多区域一键开启")
            return
        queued = bool(self._master_record_queue)
        active = [s for s in regs if s.recorder.is_active]
        if queued or active:
            if queued:
                self._cancel_master_record_queue(announce=False)
            stopped = 0
            saving = 0
            for s in active:
                if s.recorder.phase == "saving":
                    saving += 1
                    continue
                try:
                    s.recorder.stop()
                    stopped += 1
                except Exception as exc:  # noqa: BLE001
                    log.warning("%s 停止录制失败: %s", self._session_label(s), exc)
            self._refresh_master_bar()
            if stopped:
                self._toast(f"正在分别停止并保存 {stopped} 个选区的录制（互不影响）")
            elif queued:
                self._toast("已取消全部录制启动")
            else:
                self._toast("选区的录制正在保存中，请稍候…")
            return
        self._master_start_all_records(regs)

    def _master_toggle_record_pause_all(self) -> None:
        regs = self._region_sessions()
        if not regs:
            return
        active = [s for s in regs if s.recorder.is_active]
        pausable = [s for s in active if s.recorder.phase in ("recording", "paused")]
        if not pausable:
            self._toast("当前没有可暂停的录制（倒计时 / 保存中的选区不可暂停）")
            self._refresh_master_bar()
            return
        any_recording = any(s.recorder.phase == "recording" for s in pausable)
        changed = 0
        for s in pausable:
            ph = s.recorder.phase
            if any_recording and ph == "recording":
                if s.recorder.toggle_pause():
                    changed += 1
            elif (not any_recording) and ph == "paused":
                if s.recorder.toggle_pause():
                    changed += 1
        self._refresh_master_bar()
        if changed:
            self._toast(f"已{'暂停' if any_recording else '继续'} {changed} 个选区的录屏（互不影响）")

    def _master_screenshot_all(self) -> None:
        regs = self._region_sessions()
        if not regs:
            self._toast("当前没有选区：按 Ctrl+Shift+R 框选，或在设置 → 多区域一键开启")
            return
        ok = 0
        failed = 0
        last_dir = ""
        for s in regs:
            if s.closed or not s.has_region or not s.rect:
                failed += 1
                continue
            out_dir = s.recorder.output_dir()
            last_dir = out_dir
            path = self.take_region_screenshot(tuple(s.rect), out_dir=out_dir)
            if path:
                ok += 1
            else:
                failed += 1
        if ok:
            extra = f"，{failed} 个失败" if failed else ""
            self._toast(f"已截图 {ok} 个选区{extra}（PNG 保存到 {last_dir}）")
        elif failed:
            self._toast("全部选区截图失败，请查看日志")

    def _master_toggle_hide_all(self) -> None:
        regs = self._region_sessions()
        if not regs:
            self._toast("当前没有选区：按 Ctrl+Shift+R 框选，或在设置 → 多区域一键开启")
            return
        any_visible = any(not s.region_hidden for s in regs)
        target_hidden = any_visible
        for s in regs:
            s.set_region_hidden(target_hidden)
        self._refresh_master_bar()
        if target_hidden:
            self._toast(f"已隐藏 {len(regs)} 个选区（后台翻译/录制继续，可在悬浮框单独显示或全部显示）")
        else:
            self._toast(f"已显示 {len(regs)} 个选区")

    def _set_session_collapsed_master(self, sess: RegionSession, collapsed: bool,
                                      save: bool = True) -> None:
        if sess is None or sess.closed or not sess.has_region or sess.is_window:
            return
        collapsed = bool(collapsed)
        sess.bar_collapsed = collapsed
        try:
            sess.bar.set_collapsed(collapsed, emit=False)
        except Exception as exc:  # noqa: BLE001
            log.debug("设置 %s 控制条折叠失败: %s", sess.sid, exc)
        if save:
            try:
                self.cfg.set("display.bar_collapsed", collapsed)
                self.cfg.save()
            except Exception:
                pass

    def _master_toggle_collapse_all(self) -> None:
        regs = [s for s in self._region_sessions() if not s.is_window]
        if not regs:
            self._toast("当前没有可收起的框选控制条")
            return
        any_expanded = any(not s.bar.collapsed for s in regs)
        target = any_expanded  # 有展开的 → 全部收起；全部已收起 → 全部展开
        for s in regs:
            self._set_session_collapsed_master(s, target, save=False)
        try:
            self.cfg.set("display.bar_collapsed", target)
            self.cfg.save()
        except Exception:
            pass
        self._refresh_master_bar()
        self._toast(f"已{'收起' if target else '展开'} {len(regs)} 个选区的控制条（互不影响）")

    def _master_region_action(self, sid: str, action: str) -> None:
        """悬浮框一键控制中某一选区的单独按钮：只影响该选区。"""
        s = self._session_by_id(sid)
        if s is None or s.closed or not s.has_region:
            self._refresh_master_bar()
            return
        action = str(action)
        try:
            if action == "translate":
                self._activate_session(s.sid)
                s.toggle_running()
            elif action == "record":
                # v1.8.2：排队待启动的选区点「■ 取消」只移除本选区队列项，其他选区继续启动
                if self._is_master_queued(s.sid):
                    self._remove_master_record_queue_item(s.sid)
                    self._refresh_master_bar()
                    self._toast(f"已取消{self._session_label(s)}的录制启动（其他选区不受影响）")
                    return
                self._activate_session(s.sid)
                self._toggle_record_for(s)
            elif action == "record_pause":
                if s.recorder.is_active and s.recorder.phase in ("recording", "paused"):
                    s.recorder.toggle_pause()
            elif action == "screenshot":
                self._session_screenshot(s.sid)
            elif action == "hide":
                s.toggle_region_hidden()
            elif action == "collapse":
                self._set_session_collapsed_master(s, not bool(s.bar.collapsed), save=True)
            elif action == "exit":
                # v1.8.4：行末退出键——复用右上角 ✕ 同一套 close_session 逻辑：
                # 只停止/收尾并退出这一个选区（录制中先保存），其他选区继续运行不受影响
                self.close_session(s.sid)
        except Exception as exc:  # noqa: BLE001
            log.exception("悬浮框单独控制 %s 执行 %s 失败", sid, action)
            self._on_error(f"{self._session_label(s)} 操作失败：{exc}")
        self._refresh_master_bar()

    # ------------------------------------------------------------------
    # 状态控制（全局 / 当前选区）
    # ------------------------------------------------------------------
    def set_running(self, running: bool, announce: bool = True,
                    session: Optional[RegionSession] = None) -> None:
        if session is not None:
            targets = [session] if (session.has_region and not session.closed) else []
        else:
            targets = self._region_sessions()
        if running and not targets:
            self._toast("请先按 Ctrl+Shift+R 框选翻译区域，或在托盘菜单里选择窗口 / 多区域一键开启")
            self._sync_tray_run()
            return
        for s in targets:
            s.set_running(bool(running))
        if announce:
            n = len(targets)
            if n == 1:
                self._toast("已开始翻译" if running else "已暂停翻译")
            else:
                self._toast(f"已{'开始' if running else '暂停'} {n} 个选区的翻译")
        self._sync_tray_run()

    def _toggle_session_running(self, sess: RegionSession) -> None:
        if sess.has_region:
            sess.toggle_running()

    def _has_target(self) -> bool:
        return bool(self._region_sessions())

    def set_passthrough(self, passthrough: bool, session: Optional[RegionSession] = None) -> None:
        passthrough = bool(passthrough)
        if session is not None:
            targets = [session]
        else:
            targets = self._region_sessions()
        if not targets:
            self._passthrough_default = passthrough
            try:
                self._blank.overlay.set_passthrough(passthrough)
            except Exception:
                pass
            self.act_pass.setChecked(passthrough)
            self._refresh_tooltip()
            self._toast("已切回鼠标穿透" if passthrough else "交互模式")
            return
        if session is None:
            self._passthrough_default = passthrough
        self._suppress_pass_toast += 1
        try:
            for s in targets:
                s.set_passthrough(passthrough)
        finally:
            self._suppress_pass_toast -= 1
        self._sync_tray_passthrough()
        if passthrough:
            self._toast("已切回鼠标穿透：点击、滚动、输入直接作用于底层软件")
        else:
            self._toast("交互模式：点击悬浮窗按钮（框选/译文/穿透/设置/退出）；按 Alt+Q 或点「穿透」回到穿透")

    def set_translation_visible(self, visible: bool,
                                session: Optional[RegionSession] = None) -> None:
        visible = bool(visible)
        targets = [session] if session is not None else self._region_sessions()
        if not targets:
            try:
                self._blank.overlay.set_translation_visible(visible)
            except Exception:
                pass
            self._sync_tray_visible()
            return
        for s in targets:
            s.set_translation_visible(visible)
        self._sync_tray_visible()

    # ------------------------------------------------------------------
    # 目标区域恢复 / 框选
    # ------------------------------------------------------------------
    def _restore_target(self) -> None:
        rect = self.cfg.get("target.rect")
        hwnd = int(self.cfg.get("target.hwnd", 0) or 0)
        if self._target_mode == "window" and hwnd and win32util.is_window(hwnd):
            r = win32util.get_client_rect_screen(hwnd)
            if r[2] > 20 and r[3] > 20 and r[0] > -3000 and r[1] > -3000:
                self._blank.adopt_window(hwnd, r, start_translation=False, show=True)
                self._active_sid = self._blank.sid
                self._target_hwnd = hwnd
                self._target_mode = "window"
                return
        if rect and len(rect) == 4 and rect[2] > 10 and rect[3] > 10 \
                and rect[0] > -3000 and rect[1] > -3000:
            # 配置里有上次的翻译区域：绑定到常驻空白会话（默认暂停，随后由 start_paused 控制）
            self._blank.adopt(tuple(int(v) for v in rect), start_translation=False,
                              show=True, passthrough=self._passthrough_default)
            self._active_sid = self._blank.sid
            self._target_mode = "region"
            self._target_hwnd = 0
            self._active_sid = self._blank.sid

    def start_region_select(self, auto_action: Optional[str] = None) -> None:
        if self._selector_active:
            return
        if self._adjuster is not None:
            self._toast("请先完成或取消当前的「调整选区」")
            return
        self._selector_active = True
        # 框选期间隐藏所有选区界面与悬浮框一键控制，避免遮挡视线（后台线程照常运行，不中断其他选区）
        try:
            self.master_bar.hide_bar()
        except Exception:
            pass
        for s in self._sessions:
            if not s.closed:
                try:
                    s.set_ui_hidden(True)
                except Exception:
                    pass
        self._disconnect_selector()
        self.selector.chosen.connect(self._on_region_action)
        self.selector.finished.connect(self._on_region_finished)
        self._selector_connected = True
        self.selector.start(auto_action=auto_action)

    def _disconnect_selector(self) -> None:
        # v1.6.3：只在确实连接过时才 disconnect，避免 Qt 每次启动框选都打印 Failed to disconnect 警告
        if not getattr(self, "_selector_connected", False):
            return
        for sig, slot in ((self.selector.chosen, self._on_region_action),
                          (self.selector.finished, self._on_region_finished)):
            try:
                sig.disconnect(slot)
            except Exception:
                pass
        self._selector_connected = False

    def _restore_overlay_visibility(self) -> None:
        """框选 / 取消结束后恢复所有选区的悬浮窗、控制条、边框与退出按钮。"""
        for s in list(self._sessions):
            if s.closed or not s.has_region:
                continue
            try:
                s.set_ui_hidden(False)
            except Exception as exc:  # noqa: BLE001
                log.debug("恢复选区界面失败: %s", exc)
        self._sync_master_bar_visibility()

    def _on_region_finished(self, rect) -> None:
        # 只有取消才会走到这里（rect=None）；动作由 _on_region_action 处理
        if rect is not None:
            return
        self._selector_active = False
        self._disconnect_selector()
        self._restore_overlay_visibility()

    def _on_region_action(self, action: str, rect) -> None:
        self._selector_active = False
        self._disconnect_selector()
        if not rect:
            self._restore_overlay_visibility()
            return
        rect = tuple(int(v) for v in rect)
        if action == "both":
            # 翻译 + 录制一体化：为这个框选区域创建独立会话；多个选区可同时各自翻译/录制
            sess = self._create_region_session(rect, start_translation=True, activate=True, show=True)
            self._restore_overlay_visibility()
            self._activate_session(sess.sid)
            out_path = self._ask_record_output()
            if out_path is None:
                # 用户取消「另存为」：只翻译，不录制
                self._toast(f"{self._session_label(sess)}：已取消选择保存位置，仅开始翻译（未录制）")
                return
            if self._start_recording_for(sess, out_path or None):
                sec = int(self.cfg.get("record.countdown_s", 3) or 0)
                fname = os.path.basename(out_path) if out_path else "默认录像目录"
                label = self._session_label(sess)
                if sec > 0:
                    self._toast(f"{label}：翻译中 · {sec} 秒后录制同一区域 → {fname}")
                else:
                    self._toast(f"{label}：翻译并录制同一区域 {rect[2]}×{rect[3]} → {fname}")
            else:
                self._toast(f"{self._session_label(sess)}：翻译已开始，但录制未启动（可能该选区已在录制）")
        elif action == "record":
            sess = self._create_region_session(rect, start_translation=False, activate=True, show=True)
            self._restore_overlay_visibility()
            self._activate_session(sess.sid)
            out_path = self._ask_record_output()
            if out_path is None:
                self._toast(f"{self._session_label(sess)}：已取消录制")
                return
            if self._start_recording_for(sess, out_path or None):
                fname = os.path.basename(out_path) if out_path else "默认录像目录"
                self._toast(f"{self._session_label(sess)}：开始录制 {rect[2]}×{rect[3]} → {fname}")
        elif action == "snapshot":
            self._restore_overlay_visibility()
            self.start_snapshot(rect)
        elif action == "ocr":
            self._restore_overlay_visibility()
            self.start_ocr_copy(rect)
        else:
            self._apply_translate_region(rect)

    def _apply_translate_region(self, rect, announce: bool = True) -> None:
        rect = tuple(int(v) for v in rect)
        sess = self._create_region_session(rect, start_translation=False, activate=True, show=True)
        self._restore_overlay_visibility()
        sess.set_running(True)
        self._save_session_state(save=True)
        if announce:
            self._toast(f"{self._session_label(sess)}：已设为翻译区域 {rect[2]}×{rect[3]}，开始翻译")

    def choose_window(self) -> None:
        dlg = WindowPickerDialog()
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.selected_hwnd:
            return
        hwnd = dlg.selected_hwnd
        rect = win32util.get_client_rect_screen(hwnd)
        if rect[2] < 40 or rect[3] < 40:
            self._toast("该窗口太小或已最小化，无法作为翻译目标")
            return
        # 如果已有一个窗口会话指向同一窗口则复用，否则新建独立会话
        sess = None
        for s in self._region_sessions():
            if s.is_window and s.window_hwnd == hwnd:
                sess = s
                break
        if sess is None:
            blank = self._blank
            if (not blank.has_region and not blank.closed and not blank.is_recording):
                sess = blank
            else:
                sess = self._new_session_object()
            sess.adopt_window(hwnd, rect, start_translation=True, show=True)
        else:
            sess.update_window_rect(rect)
            sess.set_running(True)
        self._activate_session(sess.sid)
        self._save_session_state(save=True)
        self.overlay.set_passthrough(bool(self._passthrough_default))
        self._toast(f"已锁定窗口：{win32util.get_window_title(hwnd)[:30]}")

    def _follow_target_window(self) -> None:
        for sess in list(self._sessions):
            if sess.closed or not sess.is_window or not sess.window_hwnd:
                continue
            hwnd = sess.window_hwnd
            if not win32util.is_window(hwnd):
                log.info("目标窗口已关闭，自动关闭对应选区会话")
                self._toast("目标窗口已关闭，对应窗口选区已退出")
                self.close_session(sess.sid)
                continue
            rect = win32util.get_client_rect_screen(hwnd)
            if rect[2] < 40 or rect[3] < 40:
                continue
            if rect[0] < -10000 or rect[1] < -10000:
                continue  # 最小化
            cur = sess.rect or (0, 0, 0, 0)
            if max(abs(rect[i] - cur[i]) for i in range(4)) >= 2:
                sess.update_window_rect(rect)

    # ------------------------------------------------------------------
    # 录屏 / 工具箱 / 截图翻译 / OCR
    # ------------------------------------------------------------------
    def _start_recording_for(self, sess: RegionSession, out_path: Optional[str] = None) -> bool:
        rect = sess.rect
        if not rect:
            self._toast("当前选区没有有效区域，无法录制")
            return False
        if sess.recorder.start(tuple(rect), out_path=out_path or None):
            self._activate_session(sess.sid)
            return True
        return False

    def _toggle_record_for(self, sess: RegionSession) -> None:
        # v1.8.4：若本选区正在「开始全部录制」的错峰队列里等待启动，
        # 用户手动点本选区录制/F9 时先把本项移出队列，避免队列稍后重复处理或汇总数量不准
        if self._remove_master_record_queue_item(sess.sid):
            self._refresh_master_bar()
        if sess.recorder.is_active:
            if sess.recorder.phase == "saving":
                self._toast("正在保存录制文件，请稍候…")
                return
            sess.recorder.stop()
            return
        if not sess.has_region:
            self._toast("当前没有选区，请先按 Ctrl+Shift+R 框选")
            return
        self._activate_session(sess.sid)
        out_path = self._ask_record_output()
        if out_path is None:
            self._toast("已取消录制")
            return
        if self._start_recording_for(sess, out_path or None):
            fname = os.path.basename(out_path) if out_path else "默认录像目录"
            self._toast(f"{self._session_label(sess)}：开始录制 {sess.rect[2]}×{sess.rect[3]} → {fname}")

    def _session_toggle_record(self, sid: str) -> None:
        s = self._session_by_id(sid)
        if s is None or s.closed:
            return
        self._activate_session(s.sid)
        self._toggle_record_for(s)

    def _toggle_active_record_pause(self) -> None:
        s = self._primary()
        s.recorder.toggle_pause()

    def _sync_record_ui(self, active: bool, phase: str = "",
                        sess: Optional[RegionSession] = None) -> None:
        """把当前活动选区的录制阶段同步到托盘菜单、选区控制条、悬浮窗与边框手柄。"""
        sess = sess or self._primary()
        rec = sess.recorder
        phase = (phase or (rec.phase if active else "idle"))
        if not active:
            phase = "idle"
        # 托盘菜单
        self.act_record_pause.setEnabled(phase in ("recording", "paused"))
        if phase == "paused":
            self.act_record_pause.setText("继续录制")
            self.act_record_pause.setToolTip("继续当前选区的录制")
        elif phase == "recording":
            self.act_record_pause.setText("暂停录制")
            self.act_record_pause.setToolTip("暂停当前选区的录制")
        else:
            self.act_record_pause.setText("暂停 / 继续录制")
            self.act_record_pause.setToolTip(
                "倒计时阶段不可暂停" if phase == "countdown"
                else ("正在保存录制文件" if phase == "saving" else ""))
        if phase == "saving":
            self.act_record_toggle.setEnabled(False)
            self.act_record_toggle.setText("保存录制中…（F9）")
        else:
            self.act_record_toggle.setEnabled(True)
            if phase == "countdown":
                self.act_record_toggle.setText("取消倒计时（F9）")
            elif phase in ("recording", "paused"):
                self.act_record_toggle.setText("停止录制并保存（F9）")
            else:
                self.act_record_toggle.setText("开始录制（F9）")
        # 选区控制条（会话内部通常已经同步，这里再保证一次状态一致）
        sess.bar.set_record_state(bool(active), bool(rec.paused), phase)

    def _open_record_dir(self) -> None:
        self._primary().recorder.open_output_dir()

    def _session_pick_dir(self, sid: str) -> None:
        s = self._session_by_id(sid)
        if s is None or s.closed:
            return
        self._activate_session(s.sid)
        if s.recorder.is_active:
            self._toast(f"{self._session_label(s)}：录制中不能修改保存位置，请先停止录制")
            return
        try:
            start_dir = s.recorder.output_dir()
            d = QFileDialog.getExistingDirectory(None, "选择录像/截图保存文件夹", start_dir)
        except Exception as exc:  # noqa: BLE001
            self._on_error(f"选择录像保存位置失败：{exc}")
            return
        if not d:
            return
        d = os.path.abspath(d)
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass
        self.cfg.set("record.output_dir", d)
        self.cfg.set("record.last_dir", d)
        self.cfg.set("record.ask_save_path", False)
        self.cfg.save()
        self._sync_all_dir_tooltips()
        self._toast(f"保存位置已设为：{d}（之后所有选区的录像与截图都保存到此文件夹）")

    def _sync_all_dir_tooltips(self) -> None:
        for s in self._sessions:
            try:
                s.sync_dir_tooltip()
            except Exception:
                pass

    def _session_screenshot(self, sid: str) -> None:
        s = self._session_by_id(sid)
        if s is None or s.closed:
            return
        self._activate_session(s.sid)
        rect = s.rect
        if not rect:
            self._toast("当前选区没有有效区域，无法截图")
            return
        path = self.take_region_screenshot(rect, out_dir=s.recorder.output_dir())
        if path:
            self._toast(f"{self._session_label(s)}：截图已保存：{path}")

    def _session_adjust(self, sid: str) -> None:
        s = self._session_by_id(sid)
        if s is None or s.closed:
            return
        self._activate_session(s.sid)
        self.start_region_adjust(session=s)

    def toggle_recording(self) -> None:
        """F9：对当前活动选区开始/停止录制；无选区时进入框选。"""
        regs = self._region_sessions()
        if regs:
            sess = self._primary()
            self._toggle_record_for(sess)
            return
        # 兼容旧行为：没有翻译选区但已有上次录制区域时，直接录制上次区域
        last = self._primary().recorder.last_rect
        if last:
            out_path = self._ask_record_output()
            if out_path is None:
                self._toast("已取消录制")
                return
            if self._primary().recorder.start(tuple(last), out_path=out_path or None):
                fname = os.path.basename(out_path) if out_path else "默认录像目录"
                self._toast(f"开始录制 {last[2]}×{last[3]} → {fname}")
            return
        self.start_region_select("record")

    def open_toolbox(self, tab: int = 0, text: Optional[str] = None,
                     auto_translate: bool = False) -> None:
        if self._toolbox is None:
            self._toolbox = ToolboxDialog(self.cfg, self.clip_store, self.clip_watcher, None)
            self._toolbox.sig_request_snapshot.connect(self.start_snapshot_flow)
            self._toolbox.sig_request_ocr.connect(self.start_ocr_flow)
        # v1.6.3：每次打开同步语言、翻译源与剪贴板监听勾选状态，避免工具箱里显示的是旧配置
        self._toolbox.sync_from_config()
        self._toolbox.open_with_text(text=text, auto_translate=auto_translate, tab=tab)

    def open_clipboard_toolbox(self) -> None:
        self.open_toolbox(tab=1)

    def _open_toolbox_with_clipboard(self) -> None:
        """Alt+Shift+T：打开文本翻译窗并自动带入剪贴板文本（同 Tools3000 习惯）。"""
        try:
            clip = QGuiApplication.clipboard().text() or ""
        except Exception:
            clip = ""
        self.open_toolbox(tab=0, text=clip[:20000] if clip.strip() else None)

    def start_snapshot_flow(self) -> None:
        self.start_region_select("snapshot")

    def start_ocr_flow(self) -> None:
        self.start_region_select("ocr")

    def start_snapshot(self, rect) -> None:
        rect = tuple(int(v) for v in rect)
        if self._snapshot_thread is not None and self._snapshot_thread.isRunning():
            self._toast("上一张截图还在翻译中，请稍候")
            return
        self._toast("正在识别并翻译选区…")
        th = SnapshotThread(self.cfg.data, rect, self)
        th.done.connect(self._on_snapshot_done)
        self._snapshot_thread = th
        th.start()

    def _on_snapshot_done(self, ok: bool, msg: str, image) -> None:
        th = self._snapshot_thread
        self._snapshot_thread = None
        if th is not None:
            try:
                th.wait(500)
            except Exception:
                pass
            th.deleteLater()
        if not ok or image is None:
            self._on_error(f"截图翻译：{msg}")
            return
        try:
            if self._snapshot_dialog is not None:
                self._snapshot_dialog.close()
            self._snapshot_dialog = SnapshotPreviewDialog(image, msg, None)
            self._snapshot_dialog.show()
        except Exception as exc:  # noqa: BLE001
            log.exception("显示截图翻译结果失败")
            self._on_error(f"显示截图翻译结果失败：{exc}")
            return
        self._toast(f"截图翻译完成：{msg}")

    def start_ocr_copy(self, rect) -> None:
        rect = tuple(int(v) for v in rect)
        if self._ocr_thread is not None and self._ocr_thread.isRunning():
            return
        self._toast("正在识别选区文字…")
        th = OcrCopyThread(self.cfg.data, rect, self)
        th.done.connect(self._on_ocr_done)
        self._ocr_thread = th
        th.start()

    def _on_ocr_done(self, ok: bool, text: str) -> None:
        th = self._ocr_thread
        self._ocr_thread = None
        if th is not None:
            try:
                th.wait(500)
            except Exception:
                pass
            th.deleteLater()
        if not ok:
            self._on_error(f"OCR 复制：{text}")
            return
        try:
            QGuiApplication.clipboard().setText(text)
        except Exception as exc:  # noqa: BLE001
            self._on_error(f"写入剪贴板失败：{exc}")
            return
        self._toast(f"已识别 {len(text.splitlines())} 行文字并复制到剪贴板")

    # ------------------------------------------------------------------
    # 选区控制条（兼容旧入口 → 转给当前活动选区）
    # ------------------------------------------------------------------
    def _sync_bar_state(self) -> None:
        try:
            self._primary().sync_bar_state()
        except Exception:
            pass

    def _show_region_bar(self, rect=None) -> None:
        if self._selector_active:
            return
        s = self._primary()
        if rect and s.has_region:
            # 旧接口：控制条已绑定在会话上，这里只保证它停靠到当前 rect
            if tuple(int(v) for v in s.rect) != tuple(int(v) for v in rect):
                return
        if s.has_region and not s.closed and not s._ui_hidden:
            s.sync_chrome()

    def _sync_region_bar_to_target(self) -> None:
        if self._selector_active:
            return
        self._sync_bar_state()

    def _sync_border_grips(self) -> None:
        try:
            self._primary().sync_border_grips()
        except Exception as exc:  # noqa: BLE001
            log.debug("同步选区边框操作层失败: %s", exc)

    def _current_region_rect(self):
        s = self._primary()
        if self._selector_active or not s.has_region:
            return None
        return tuple(int(v) for v in s.rect)

    def _bar_screenshot(self) -> None:
        s = self._primary()
        if not s.has_region:
            self._toast("当前没有选区，请先按 Ctrl+Shift+R 框选")
            return
        self._session_screenshot(s.sid)

    def _bar_toggle_translate(self) -> None:
        self._primary().toggle_running()

    def _bar_toggle_visible(self) -> None:
        self._primary().toggle_translation_visible()

    def _bar_toggle_record(self) -> None:
        self._toggle_record_for(self._primary())

    def _bar_pick_record_dir(self) -> None:
        s = self._primary()
        self._session_pick_dir(s.sid)

    def _on_bar_collapsed(self, collapsed: bool) -> None:
        self.cfg.set("display.bar_collapsed", bool(collapsed))
        self.cfg.save()

    def _on_border_drag_finished(self, rect) -> None:
        if self._quitting or not rect:
            return
        s = self._primary()
        if s.has_region:
            s.update_rect(tuple(int(v) for v in rect))

    def _commit_region_rect(self, new_rect, was_target: bool, old_rect=None) -> None:
        if self._quitting or not new_rect or len(new_rect) != 4:
            return
        s = self._primary()
        if s.has_region:
            self._activate_session(s.sid)
            s.update_rect(tuple(int(v) for v in new_rect))

    # ------------------------------------------------------------------
    # 截图（保存到与录制相同的文件夹）
    # ------------------------------------------------------------------
    def take_region_screenshot(self, rect, out_dir: Optional[str] = None):
        """截取选区当前画面为 PNG，保存到指定目录（默认录像输出目录，与录制文件同一保存位置）。"""
        try:
            rect = tuple(int(v) for v in rect)
            if len(rect) != 4 or rect[2] < 1 or rect[3] < 1:
                self._on_error("截图区域无效")
                return None
            from datetime import datetime
            import numpy as np
            from PIL import Image
            from .capture import grab_once
            frame = grab_once(rect, "mss")
            if frame is None or getattr(frame, "size", 0) == 0:
                self._on_error("截图失败：无法抓取当前选区画面")
                return None
            out_dir = out_dir or self._primary().recorder.output_dir()
            os.makedirs(out_dir, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            base = os.path.join(out_dir, f"shot_{stamp}")
            path = base + ".png"
            idx = 1
            while os.path.exists(path):
                path = f"{base}_{idx}.png"
                idx += 1
            rgb = np.ascontiguousarray(frame[:, :, ::-1])  # BGR -> RGB
            Image.fromarray(rgb).save(path, "PNG")
            log.info("选区截图已保存：%s（%s×%s）", path, rect[2], rect[3])
            return path
        except Exception as exc:  # noqa: BLE001
            log.exception("选区截图失败")
            self._on_error(f"截图失败：{exc}")
            return None

    # ------------------------------------------------------------------
    # 选区调整（全屏精调：只作用于目标选区，其他选区不受影响）
    # ------------------------------------------------------------------
    def start_region_adjust(self, session: Optional[RegionSession] = None) -> None:
        if self._selector_active or self._adjuster is not None:
            return
        s = session or self._primary()
        if s is None or not s.has_region or s.closed:
            self._toast("当前没有可调整的选区，请先按 Ctrl+Shift+R 框选")
            return
        self._activate_session(s.sid)
        if s.recorder.is_active:
            self._toast("录制中无法调整选区，请先停止录制（F9）")
            return
        rect = tuple(int(v) for v in s.rect)
        self._adjust_old_rect = rect
        self._adjust_was_target = True
        self._adjust_session = s
        try:
            s.set_ui_hidden(True)
        except Exception:
            pass
        try:
            self.master_bar.hide_bar()
        except Exception:
            pass
        adj = RegionAdjuster()
        adj.set_border_color(self.cfg.get("display.border_color", theme.DEFAULT_BORDER_COLOR))
        adj.accepted.connect(self._on_adjust_accepted)
        adj.cancelled.connect(self._on_adjust_cancelled)
        self._adjuster = adj
        if not adj.start(rect):
            self._adjuster = None
            self._adjust_session = None
            self._adjust_old_rect = None
            self._adjust_was_target = False
            try:
                s.set_ui_hidden(False)
            except Exception:
                pass
            self._sync_master_bar_visibility()
            self._toast("无法进入选区调整模式")

    def _on_adjust_accepted(self, rect) -> None:
        s = self._adjust_session
        self._adjuster = None
        self._adjust_session = None
        self._adjust_old_rect = None
        self._adjust_was_target = False
        if self._quitting or not rect:
            return
        if s is not None and s in self._sessions and s.has_region and not s.closed:
            s._ui_hidden = False
            self._activate_session(s.sid)
            s.update_rect(tuple(int(v) for v in rect))
        self._sync_master_bar_visibility()
        self._refresh_master_bar()

    def _on_adjust_cancelled(self) -> None:
        s = self._adjust_session
        self._adjuster = None
        self._adjust_session = None
        self._adjust_old_rect = None
        self._adjust_was_target = False
        if self._quitting:
            return
        if s is not None and s in self._sessions and s.has_region and not s.closed:
            try:
                s.set_ui_hidden(False)
            except Exception:
                pass
        self._sync_master_bar_visibility()
        self._refresh_master_bar()
        self._toast("已取消调整选区")

    def _ask_record_output(self) -> Optional[str]:
        """录制前选择保存位置。

        返回值：
        - None：用户在「另存为」里点了取消（调用方应放弃录制）；
        - ""：设置里关闭了「每次询问保存位置」，使用配置的录像目录自动命名；
        - 其他：用户选定的完整文件路径（扩展名决定录制格式）。
        """
        rc = self.cfg.get("record", {}) or {}
        if not bool(rc.get("ask_save_path", True)):
            return ""
        default_path = self._primary().recorder.suggested_output_path()
        filters = "MP4 视频 (*.mp4);;WebM 视频 (*.webm);;GIF 动图 (*.gif);;WebP 动图 (*.webp)"
        try:
            dlg = QFileDialog(None, "选择录像保存位置（取消则不录制）", default_path, filters)
            dlg.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
            dlg.setFileMode(QFileDialog.FileMode.AnyFile)
            dlg.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return None
            files = dlg.selectedFiles()
            path = files[0] if files else ""
        except Exception as exc:  # noqa: BLE001
            log.warning("弹出录像保存位置对话框失败，改用默认路径：%s", exc)
            return ""
        if not path:
            return None
        path = os.path.abspath(path)
        if not os.path.splitext(path)[1]:
            fmt = str(rc.get("format", "mp4") or "mp4")
            if fmt not in ("mp4", "webm", "gif", "webp"):
                fmt = "mp4"
            path = f"{path}.{fmt}"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self.cfg.set("record.last_dir", os.path.dirname(path))
            self.cfg.set("record.output_dir", os.path.dirname(path))
            self.cfg.save()
            self._sync_all_dir_tooltips()
        except Exception:
            pass
        return path

    # ------------------------------------------------------------------
    # 多选区：一键开启 N 个独立选区 / 关闭全部
    # ------------------------------------------------------------------
    def _physical_work_area(self, mon) -> Tuple[int, int, int, int]:
        """某块显示器的可用工作区（物理像素，已去掉任务栏）。"""
        if mon is None:
            return win32util.virtual_screen()
        x0, y0, w0, h0 = mon.left, mon.top, max(1, mon.width), max(1, mon.height)
        try:
            screen = qt_screen_for_monitor(mon)
            if screen is None:
                raise RuntimeError("no screen")
            g = screen.geometry()
            a = screen.availableGeometry()
            sx = w0 / float(max(1, g.width()))
            sy = h0 / float(max(1, g.height()))
            left = x0 + round((a.x() - g.x()) * sx)
            top = y0 + round((a.y() - g.y()) * sy)
            right = x0 + round((a.x() + a.width() - g.x()) * sx)
            bottom = y0 + round((a.y() + a.height() - g.y()) * sy)
            return int(left), int(top), int(max(200, right - left)), int(max(160, bottom - top))
        except Exception:
            return int(x0), int(y0), int(w0), int(h0)

    @staticmethod
    def _overlap_area(a, b) -> float:
        ax, ay, aw, ah = (int(v) for v in a)
        bx, by, bw, bh = (int(v) for v in b)
        ix = max(0, min(ax + aw, bx + bw) - max(ax, bx))
        iy = max(0, min(ay + ah, by + bh) - max(ay, by))
        return float(ix * iy)

    def _pick_cursor_monitor(self):
        """取鼠标光标所在显示器（失败时退回主屏/第一块屏）。"""
        try:
            cx, cy = win32util.get_cursor_pos()
            mon = win32util.monitor_for_point(cx, cy) or win32util.monitor_for_point(0, 0)
            if mon is not None:
                return mon
        except Exception:
            pass
        ms = win32util.monitors()
        return ms[0] if ms else None

    def _monitor_inner_area(self, mon) -> Tuple[int, int, int, int]:
        """显示器可用工作区去掉四周边距后的「可摆放选区」区域（物理像素）。"""
        wl, wt, ww, wh = self._physical_work_area(mon)
        # 顶部给「✥ 移动」/右上角退出按钮留位置，底部给选区控制条留位置
        ml, mr, mt, mb = 16, 16, 34, 88
        return (int(wl + ml), int(wt + mt), int(max(240, ww - ml - mr)), int(max(200, wh - mt - mb)))

    def _grid_slots_raw(self, total: int, mon=None) -> List[tuple]:
        """把指定显示器可用区按网格切出 total 个区域（不做已有选区过滤）。"""
        if mon is None:
            mon = self._pick_cursor_monitor()
        wl, wt, ww, wh = self._physical_work_area(mon)
        gap = max(4, int(self.cfg.get("multi.gap", 14) or 14))
        # 行间距额外留出选区控制条高度（约 63px + 外边距 10px），避免上一行控制条压住下一行选区
        vgap = gap + 72
        # 顶部给「✥ 移动」/右上角退出按钮留位置，底部给选区控制条留位置
        ml, mr = 16, 16
        mt, mb = 34, 88
        avail_w = max(240, ww - ml - mr)
        avail_h = max(200, wh - mt - mb)
        n = max(1, int(total))
        if n == 1:
            cols = 1
        elif n == 2:
            cols = 2
        elif n == 3:
            cols = 3
        elif n == 4:
            cols = 2
        elif n in (5, 6):
            cols = 3
        else:
            cols = max(2, min(6, int(math.ceil(math.sqrt(n * 1.6)))))
        cols = min(cols, n)
        rows = int(math.ceil(n / cols))
        cell_w = max(160, int((avail_w - gap * (cols - 1)) / cols))
        cell_h = max(110, int((avail_h - vgap * (rows - 1)) / rows))
        slots: List[tuple] = []
        for idx in range(n):
            r, c = divmod(idx, cols)
            x = wl + ml + c * (cell_w + gap)
            y = wt + mt + r * (cell_h + vgap)
            # 最后一行不足 cols 个时居中排布，视觉更均衡
            if r == rows - 1:
                in_row = n - r * cols
                row_w = in_row * cell_w + (in_row - 1) * gap
                x = wl + ml + max(0, (avail_w - row_w) // 2) + c * (cell_w + gap)
            slots.append((int(x), int(y), int(cell_w), int(cell_h)))
        return slots

    def _compute_grid_slots(self, total: int, existing: List[Tuple[int, int, int, int]]) -> List[tuple]:
        """把屏幕可用区按网格切出 total 个区域（避开已有选区的槽位排前面）。"""
        slots = self._grid_slots_raw(total)
        free, rest = [], []
        for slot in slots:
            area = float(slot[2] * slot[3])
            overlap = any(self._overlap_area(slot, e) > area * 0.12 for e in existing) if existing else False
            (rest if overlap else free).append(slot)
        return free + rest

    @staticmethod
    def _subtract_rect(container, obstacle):
        """从 container 中减去 obstacle，返回最多 4 个互不重叠的剩余矩形（边缘切分）。"""
        cx, cy, cw, ch = (int(v) for v in container)
        ox, oy, ow, oh = (int(v) for v in obstacle)
        x1 = max(cx, ox)
        y1 = max(cy, oy)
        x2 = min(cx + cw, ox + ow)
        y2 = min(cy + ch, oy + oh)
        if x2 <= x1 or y2 <= y1:
            return [container]
        res = []
        if y1 > cy:
            res.append((cx, cy, cw, y1 - cy))
        if y2 < cy + ch:
            res.append((cx, y2, cw, cy + ch - y2))
        if x1 > cx:
            res.append((cx, y1, x1 - cx, y2 - y1))
        if x2 < cx + cw:
            res.append((x2, y1, cx + cw - x2, y2 - y1))
        return [r for r in res if r[2] >= 60 and r[3] >= 60]

    def _allocate_free_slots(self, need: int, obstacles: List[tuple], total: int,
                             prefer_mon=None) -> List[tuple]:
        """在屏幕空余区域里尽量摆下 need 个互不重叠的选区。

        先把当前显示器可摆放区域按已有选区切成若干空闲矩形，再在空闲矩形里按目标网格单元
        大小摆放；本屏放不下时再尝试其它显示器。完全放不下则少开，不主动叠加到已有选区上。
        """
        if need <= 0:
            return []
        raw = self._grid_slots_raw(total, prefer_mon or self._pick_cursor_monitor())
        tw = raw[0][2] if raw else 520
        th = raw[0][3] if raw else 360
        gap = max(4, int(self.cfg.get("multi.gap", 14) or 14))
        prefer = prefer_mon or self._pick_cursor_monitor()
        mons = []
        if prefer is not None:
            mons.append(prefer)
        try:
            for m in win32util.monitors():
                if prefer is None or (m.left, m.top, m.width, m.height) != (prefer.left, prefer.top, prefer.width, prefer.height):
                    mons.append(m)
        except Exception:
            pass
        chosen: List[tuple] = []
        for mon in mons:
            if len(chosen) >= need:
                break
            area = self._monitor_inner_area(mon)
            tw_m = max(160, min(int(tw), area[2]))
            th_m = max(110, min(int(th), area[3]))
            free_rects = [area]
            for obs in obstacles:
                nxt = []
                for fr in free_rects:
                    nxt.extend(self._subtract_rect(fr, obs))
                free_rects = nxt
                if not free_rects:
                    break
            free_rects.sort(key=lambda r: r[2] * r[3], reverse=True)
            used = list(obstacles) + list(chosen)
            for fr in free_rects:
                if len(chosen) >= need:
                    break
                if fr[2] < 200 or fr[3] < 140:
                    continue
                cw = min(tw_m, max(200, int(fr[2])))
                ch = min(th_m, max(140, int(fr[3])))
                cols = max(1, int((fr[2] + gap) // (cw + gap)))
                rows = max(1, int((fr[3] + gap) // (ch + gap)))
                for r in range(rows):
                    if len(chosen) >= need:
                        break
                    for c in range(cols):
                        if len(chosen) >= need:
                            break
                        cell = (int(fr[0] + c * (cw + gap)), int(fr[1] + r * (ch + gap)), int(cw), int(ch))
                        if cell[0] + cell[2] > fr[0] + fr[2] or cell[1] + cell[3] > fr[1] + fr[3]:
                            continue
                        cell_area = float(cell[2] * cell[3])
                        if any(self._overlap_area(cell, o) > cell_area * 0.10 for o in used):
                            continue
                        chosen.append(cell)
                        used.append(cell)
        return chosen[:need]

    def open_multiple_regions(self, n: int) -> None:
        """一键开启 N 个独立框选区域。

        - 还没有选区：按网格直接开 N 个；
        - 当前选区正好是上一次「一键开启」的自动网格：按新数量重新排布原选区并补足新选区
          （例如 3 个 → 5 个：原来的 3 个缩到 5 宫格前 3 格，再新开 2 个）；
        - 当前是手动框选/拖动过的选区：尽量在空余位置补开，不覆盖已有选区；本屏不够会尝试其它显示器。
        """
        try:
            n = int(n)
        except Exception:
            n = 3
        n = max(1, min(12, n))
        regs = self._region_sessions()
        # 窗口目标（按句柄抓取）不算「框选区域」数量；一键多开只统计普通框选选区
        frame_regs = [s for s in regs if not s.is_window]
        cur = len(frame_regs)
        if cur >= n:
            self._toast(f"当前已打开 {cur} 个选区（已达到/超过 {n} 个），未重复创建")
            self._update_region_count_ui()
            return
        if self._selector_active or self._adjuster is not None:
            self._toast("请先完成或取消当前的框选 / 调整选区")
            return
        need = n - cur
        mon = self._pick_cursor_monitor()
        raw_slots = self._grid_slots_raw(n, mon)
        existing = [tuple(int(v) for v in s.rect) for s in frame_regs]
        # 识别「上一次一键开启留下的自动网格」（允许用户关掉其中一两个后再一键补足）
        last_grid = self.cfg.get("multi.last_grid_rects", []) or []
        last_set = [tuple(int(v) for v in r) for r in last_grid
                    if isinstance(r, (list, tuple)) and len(r) == 4]
        # v1.6.3：任一选区正在录制时不做自动重排（否则会把录制中的选区挪位，导致红框/画面错位）
        any_recording = any(s.recorder.is_active for s in frame_regs)
        is_auto = (bool(cur and last_set and not any_recording
                        and len(set(existing)) == cur and all(e in last_set for e in existing)))
        retiles: List[tuple] = []
        chosen: List[tuple] = []
        mode = "manual"
        if cur == 0:
            chosen = list(raw_slots)
            mode = "grid"
        elif is_auto:
            retiles = list(zip(frame_regs, raw_slots[:cur]))
            chosen = list(raw_slots[cur:n])
            mode = "grid_retile"
        else:
            # 手动选区：先挑与已有选区不重叠的网格槽位，不够再用空余区域切分摆放
            free_slots = []
            for slot in raw_slots:
                area = float(slot[2] * slot[3])
                if any(self._overlap_area(slot, e) > area * 0.12 for e in existing):
                    continue
                if any(self._overlap_area(slot, e) > area * 0.12 for e in free_slots):
                    continue
                free_slots.append(slot)
            chosen = free_slots[:need]
            if len(chosen) < need:
                obstacles = list(existing) + [tuple(int(v) for v in c) for c in chosen]
                chosen.extend(self._allocate_free_slots(need - len(chosen), obstacles, n, mon))

        # 自动布局扩展：先把原有选区安静地挪到新网格槽位（不逐个弹提示）
        if retiles:
            for sess, slot in retiles:
                try:
                    sess.update_rect(tuple(slot), quiet=True)
                except Exception:  # noqa: BLE001
                    log.exception("一键多开：重排原选区失败")
            try:
                self._refresh_tooltip()
                if self._active_sid in [s.sid for s, _ in retiles]:
                    self._last_target_rect = self._primary().rect
            except Exception:
                pass

        created: List[RegionSession] = []
        for rect in chosen[:need]:
            try:
                s = self._create_region_session(tuple(rect), start_translation=False,
                                                activate=False, show=True)
                created.append(s)
            except Exception as exc:  # noqa: BLE001
                log.exception("一键创建选区失败")
                self._on_error(f"创建选区失败：{exc}")
        # v1.6.1：按用户要求，多区域「一键开启」后所有选区一律保持暂停（不自动开始翻译），
        # 避免 3/5/6 个选区刚创建就同时 OCR 抢 CPU；需要时再点各选区「开始翻译」或按 Alt+S。
        for s in created:
            s.set_running(False)
        if created:
            self._activate_session(created[-1].sid)
        # 记录自动网格，便于下次「一键开启更多」时整体重排；手动补开/未凑齐则清空标记
        if mode in ("grid", "grid_retile") and len(created) == need:
            self.cfg.set("multi.last_grid_rects", [list(r) for r in raw_slots])
        elif mode == "manual":
            self.cfg.set("multi.last_grid_rects", [])
        self._save_session_state(save=True)
        total_now = len([s for s in self._region_sessions() if not s.is_window])
        if created:
            extra_note = "（原选区已按新布局自动重排）" if retiles else ""
            if len(created) < need:
                tail = f"屏幕空余位置有限，仅补开 {len(created)} 个（共 {total_now} 个）"
            else:
                tail = f"共 {total_now} 个独立选区；每个选区可各自翻译 / 录制 / 截图 / 调整，点右上角 ✕ 只退出该选区"
            self._toast(f"已一键开启 {len(created)} 个独立选区{extra_note}，{tail}")
        elif cur > 0:
            self._toast(f"当前屏幕空余位置不足，无法再补开选区（现有 {cur} 个）；可先移动/缩小已有选区，或关闭部分选区后再试")
        else:
            self._toast("未能创建新选区，请检查屏幕可用区域")
        self._update_region_count_ui()

    def close_session(self, sid: str) -> None:
        """只退出指定选区：停止本选区线程与录制，不影响其他选区与托盘程序。"""
        s = self._session_by_id(sid)
        if s is None or s.closed or not s.has_region:
            return
        label = self._session_label(s)
        # v1.8.4：退出选区时同步移除它在「一键录制」队列中的待启动项，
        # 避免该 sid 留在队列里导致悬浮框状态/后续汇总提示不准确
        if self._remove_master_record_queue_item(s.sid):
            log.info("退出 %s：已移除其一键录制排队项", label)
        was_rec = s.recorder.is_active
        rec_phase = s.recorder.phase if was_rec else "idle"
        # 停止本选区翻译，清空译文
        s.running = False
        try:
            s.worker.set_active(False)
            s.overlay.clear_blocks()
        except Exception:
            pass
        # 立即隐藏本选区所有界面；若正在录制/倒计时，交给录制线程收尾保存
        try:
            s.hide_all()
        except Exception:
            pass
        if was_rec:
            try:
                if rec_phase != "saving":
                    s.recorder.stop()
            except Exception:
                pass
        else:
            try:
                s.recorder.indicator.hide()
                s.recorder.border.hide()
            except Exception:
                pass

        is_blank = (s is self._blank)
        if is_blank:
            s._close_as_blank = True
            if s.recorder.is_active:
                if s not in self._closing_sessions:
                    self._closing_sessions.append(s)
                self._connect_closing(s)
            else:
                # 没有录制保存任务：直接复位为空白会话
                try:
                    s.reset_blank()
                except Exception as exc:  # noqa: BLE001
                    log.debug("复位空白会话失败: %s", exc)
        else:
            try:
                s.worker.stop()
            except Exception:
                pass
            if s in self._sessions:
                self._sessions.remove(s)
            if s not in self._closing_sessions:
                self._closing_sessions.append(s)
            self._connect_closing(s)

        # 切换活动选区
        regs = self._region_sessions()
        if self._active_sid == s.sid or not self._region_sessions():
            if regs:
                self._activate_session(regs[0].sid)
            else:
                self._active_sid = self._blank.sid
        self._save_session_state(save=True)
        self._sync_tray_run()
        self._sync_tray_visible()
        self._sync_tray_passthrough()
        self._last_stats = self._primary().stats() if regs else {}
        self._refresh_tooltip()
        remaining = len(regs)
        if remaining:
            self._toast(f"已退出{label}，其余 {remaining} 个选区继续运行（互不影响）")
        else:
            self._toast(f"已退出{label}；程序仍在托盘运行，可按 Ctrl+Shift+R 重新框选")

    def close_all_regions(self) -> None:
        regs = list(self._region_sessions())
        if not regs:
            self._toast("当前没有打开的选区")
            return
        if self._master_record_queue:
            self._cancel_master_record_queue(announce=False)
        for s in regs:
            self.close_session(s.sid)
        self._toast("已关闭全部选区；程序仍在托盘运行")

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        log.info("退出程序")
        # v1.8.2：退出时先取消尚未启动的一键录制队列（已启动的录制下面会统一收尾保存）
        try:
            self._master_record_timer.stop()
        except Exception:
            pass
        self._master_record_queue = []
        self._master_record_started = []
        self._master_record_failed = 0
        self._master_record_fps_cap = 0.0
        self._master_record_out_dir = ""
        try:
            if self._adjuster is not None:
                self._adjuster.abort()
        except Exception:
            pass
        try:
            self.hotkeys.unbind_all()
        except Exception:
            pass
        # 保存当前活动选区到配置（不批量清空），下次启动可恢复
        try:
            regs = self._region_sessions()
            if regs:
                s = self._primary()
                self.cfg.set("target.mode", "window" if s.is_window else "region")
                self.cfg.set("target.rect", list(s.rect))
                self.cfg.set("target.hwnd", int(s.window_hwnd or 0))
        except Exception:
            pass
        all_sessions: List[RegionSession] = []
        for s in list(self._sessions) + list(self._closing_sessions):
            if s not in all_sessions:
                all_sessions.append(s)
        for s in all_sessions:
            try:
                s.hide_all()
            except Exception:
                pass
            try:
                # v1.8.2：先对所有正在录制的选区非阻塞地发停止请求（并行收尾），
                # 再在下面的轮询里等所有线程结束；旧实现逐个阻塞 wait(8000)，12 路会卡死退出流程。
                s.recorder.request_stop()
            except Exception:
                pass
            try:
                s.worker.set_active(False)
                s.worker.stop()
            except Exception:
                pass
        for th in (self._snapshot_thread, self._ocr_thread):
            try:
                if th is not None and th.isRunning():
                    th.wait(1500)
            except Exception:
                pass
        try:
            self.cfg.save()
        except Exception:
            pass
        try:
            self.tray.hide()
        except Exception:
            pass
        try:
            self.master_bar.hide_bar()
            self.master_bar.close()
        except Exception:
            pass
        try:
            for s in all_sessions:
                s.bar.hide()
                s.grips.hide()
                s.exit_btn.hide()
        except Exception:
            pass

        def _workers_done() -> bool:
            for s in all_sessions:
                try:
                    if s.worker.isRunning():
                        return False
                except Exception:
                    pass
                try:
                    if s.recorder.thread_alive():
                        return False
                except Exception:
                    pass
            return True

        if _workers_done():
            QApplication.quit()
            return
        # 工作线程可能正在等待网络请求，录制线程可能正在保存/封装（多路并行收尾）：
        # 轮询等待它们自己结束再退出；超时后只对仍未结束的线程做强制兜底。
        self._quit_poll_at = time.perf_counter()
        timer = QTimer(self)
        self._quit_poll_timer = timer
        timer.setInterval(60)

        def _poll() -> None:
            elapsed = time.perf_counter() - self._quit_poll_at
            if _workers_done():
                timer.stop()
                QApplication.quit()
                return
            if elapsed > 10.0:
                for s in all_sessions:
                    try:
                        if s.recorder.thread_alive():
                            s.recorder.wait_stopped(0.3)
                    except Exception:
                        pass
                timer.stop()
                QApplication.quit()

        timer.timeout.connect(_poll)
        timer.start()

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    def open_settings(self, tab_key: Optional[str] = None) -> None:
        if self._settings is None:
            self._settings = SettingsDialog(self.cfg, None)
            self._settings.config_changed.connect(self.apply_config)
            self._settings.request_open_regions.connect(self.open_multiple_regions)
            self._settings.request_close_all_regions.connect(self.close_all_regions)
        self._settings.set_region_count(self.session_count())
        if tab_key:
            try:
                self._settings.select_tab(tab_key)
            except Exception:
                pass
        self._settings.show()
        self._settings.raise_()
        self._settings.activateWindow()

    def _set_provider(self, pid: str) -> None:
        """托盘里直接切换翻译源（所有选区一起生效）。"""
        self.cfg.set("translate.provider", pid)
        self.cfg.save()
        self.apply_config()
        self._toast(f"翻译源：{self._provider_names.get(pid, pid)}")

    def _apply_theme_to_transient_ui(self) -> None:
        """v1.8.3：把主题色同步到框选/调整选区等临时界面（悬浮窗见 RegionSession.apply_theme_colors）。"""
        border = self.cfg.get("display.border_color", theme.DEFAULT_BORDER_COLOR)
        bar_text = self.cfg.get("display.bar_text_color", theme.DEFAULT_BAR_TEXT_COLOR)
        try:
            self.selector.set_theme(border, bar_text)
        except Exception as exc:  # noqa: BLE001
            log.debug("应用选区块主题色失败: %s", exc)

    def apply_config(self) -> None:
        for s in list(self._sessions):
            if s.closed:
                continue
            try:
                s.apply_config()
            except Exception as exc:  # noqa: BLE001
                log.debug("应用配置到选区 %s 失败: %s", s.sid, exc)
        self._apply_theme_to_transient_ui()
        self.clip_watcher.set_enabled(bool(self.cfg.get("toolbox.clipboard_enabled", True)))
        self.clip_store.set_max_items(int(self.cfg.get("toolbox.clipboard_max", 200) or 200))
        self._sync_all_dir_tooltips()
        self._sync_bar_state()
        self._sync_border_grips()
        failed = self._bind_hotkeys(show_toast=False)
        cur = self.cfg.get("translate.provider", "auto")
        for pid, act in getattr(self, "_provider_actions", {}).items():
            act.setChecked(pid == cur)
        self._sync_tray_run()
        self._sync_tray_visible()
        self._sync_tray_passthrough()
        self._update_region_count_ui()
        # v1.8.1：设置 → 悬浮窗「显示悬浮框一键控制」实时生效
        show_master = self._master_bar_enabled()
        act_mb = getattr(self, "act_master_bar", None)
        if act_mb is not None:
            act_mb.blockSignals(True)
            act_mb.setChecked(show_master)
            act_mb.blockSignals(False)
        self._sync_master_bar_visibility()
        if self._settings is not None:
            try:
                self._settings.set_master_bar_checked(show_master)
            except Exception:
                pass
        self._refresh_master_bar()
        msg = "设置已应用"
        if failed:
            msg += f"（快捷键注册失败：{'、'.join(failed)}，可能被其他软件占用）"
        self._toast(msg)
        log.info("配置已更新")

    # ------------------------------------------------------------------
    # 热键
    # ------------------------------------------------------------------
    def _hotkey_allowed(self, key: str, min_interval: float = 0.35) -> bool:
        now = time.perf_counter()
        last = self._last_hotkey_ts.get(key, 0.0)
        if now - last < min_interval:
            return False
        self._last_hotkey_ts[key] = now
        return True

    def _hotkey_toggle_run(self) -> None:
        if self._hotkey_allowed("toggle_translate"):
            regs = self._region_sessions()
            if any(s.running for s in regs):
                self.set_running(False)
            else:
                self.set_running(True)

    def _hotkey_toggle_record(self) -> None:
        if self._hotkey_allowed("toggle_record"):
            self.toggle_recording()

    def _bind_hotkeys(self, show_toast: bool = True) -> list:
        self.hotkeys.unbind_all()
        hk = self.cfg.get("hotkeys", {})
        if not hk.get("enabled", True):
            return []
        failed = []
        pairs = [
            ("toggle_passthrough", hk.get("toggle_passthrough"), self.act_pass.trigger),
            ("toggle_translate", hk.get("toggle_translate"), self._hotkey_toggle_run),
            ("reselect", hk.get("reselect"), self.start_region_select),
            ("toggle_hide", hk.get("toggle_hide"), self._hotkey_toggle_hide),
            ("settings", hk.get("settings"), self.open_settings),
            # ---- Tools3000 风格新增热键 ----
            ("toggle_record", hk.get("toggle_record"), self._hotkey_toggle_record),
            ("toolbox", hk.get("toolbox"), self._open_toolbox_with_clipboard),
            ("clipboard", hk.get("clipboard"), self.open_clipboard_toolbox),
            ("snapshot_translate", hk.get("snapshot_translate"), self.start_snapshot_flow),
        ]
        for name, combo, cb in pairs:
            if combo and not self.hotkeys.bind(name, combo, cb):
                failed.append(f"{combo}")
        if failed and show_toast:
            self._toast("以下快捷键注册失败（可能被占用）：" + "、".join(failed))
        return failed

    def _hotkey_toggle_hide(self) -> None:
        regs = self._region_sessions()
        all_visible = all(s.overlay.translation_visible for s in regs) if regs else True
        self.set_translation_visible(not all_visible)

    # ------------------------------------------------------------------
    # 状态显示
    # ------------------------------------------------------------------
    def _on_stats(self, data: dict) -> None:
        state = data.get("state", "")
        ms = data.get("ms", 0)
        blocks = data.get("blocks", 0)
        if state == "idle":
            try:
                self._primary().overlay.set_status("未识别到文字")
            except Exception:
                pass
        else:
            try:
                self._primary().overlay.set_status(f"{blocks} 块 · {ms}ms")
            except Exception:
                pass
        self._refresh_tooltip()

    def _refresh_tooltip(self) -> None:
        regs = self._region_sessions()
        state = "翻译中" if any(s.running for s in regs) else "已暂停"
        mode = "穿透" if (all(s.passthrough for s in regs) if regs else True) else "交互"
        detail = self._last_stats.get("detail") or ""
        text = f"屏幕翻译 · {len(regs)} 个选区 · {state} · {mode}"
        if detail:
            text += f" · {detail}"
        if text == getattr(self, "_last_tooltip", ""):
            return
        self._last_tooltip = text
        self.tray.setToolTip(text)

    def _on_error(self, msg: str) -> None:
        if not msg:
            return
        now = time.time()
        if msg == self._last_error and now - self._last_error_ts < 8:
            return
        self._last_error, self._last_error_ts = msg, now
        log.warning(msg)
        try:
            self.tray.showMessage("屏幕翻译", msg, QSystemTrayIcon.MessageIcon.Warning, 5000)
        except Exception:
            pass

    def _toast(self, text: str) -> None:
        try:
            if self.tray.isVisible():
                self.tray.showMessage("屏幕翻译", text, QSystemTrayIcon.MessageIcon.Information, 2500)
        except Exception:
            pass

    def _first_tip(self) -> None:
        if self._has_target():
            return
        n = len(self.cfg.get("multi.counts", [3, 5, 6]) or [3, 5, 6])
        _ = n
        self._toast("已启动（默认暂停）。Ctrl+Shift+R 框选可多开；设置→多区域可一键开启 3/5/6 个选区")

    def _keep_topmost(self) -> None:
        for s in list(self._sessions):
            try:
                s.refresh_topmost()
            except Exception:
                pass
        try:
            self.master_bar.refresh_topmost()
        except Exception:
            pass

    def _open_logs(self) -> None:
        from .config import LOG_DIR
        os.makedirs(LOG_DIR, exist_ok=True)
        os.startfile(LOG_DIR)  # noqa: SIM115