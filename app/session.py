"""单个选区会话（v1.6.0）：一个选区拥有一整套独立的翻译/录制/截图组件。

每个 RegionSession 各自持有：
- OverlayWindow     透明置顶译文悬浮窗（独立译文块、独立穿透/交互状态）
- TranslationWorker 后台抓屏 + OCR + 翻译线程
- RegionControlBar  选区下边框外围的控制条
- BorderGripOverlay 选区边框直接拖动/缩放手柄
- RecorderController 独立录屏线程 + 录制指示条 + 红色录制边框
- RegionExitButton  选区右上角红色「✕」退出按钮（只退出本选区）

各选区之间不共享运行状态：暂停/继续翻译、隐藏译文、开始/停止录制、截图、保存位置、
调整选区、退出当前选区，都只作用于本会话；仅 OCR 引擎池与翻译缓存为了性能在进程内共享。
"""

from __future__ import annotations

from typing import Optional, Tuple

from PySide6.QtCore import QObject, Signal

from . import theme
from .border_grips import BorderGripOverlay
from .logging_setup import get_logger
from .overlay import OverlayWindow
from .recorder_ui import RecorderController
from .region_bar import RegionControlBar
from .region_exit import RegionExitButton
from .worker import TranslationWorker

log = get_logger("session")


class RegionSession(QObject):
    """一个框选区域对应的独立运行会话。"""

    activated = Signal(str)                 # 用户与本选区交互（控制条/边框/按钮）
    running_changed = Signal(str, bool)
    visible_changed = Signal(str, bool)
    passthrough_changed = Signal(str, bool)
    region_hidden_changed = Signal(str, bool)
    rect_changed = Signal(str, object)
    stats_updated = Signal(str, dict)
    record_state_changed = Signal(str, bool, str)
    error = Signal(str)
    notify = Signal(str)

    # 需要主控制器统一处理的请求（对话框 / 全屏调整 / 新增选区 / 退出）
    request_close = Signal(str)
    request_settings = Signal()
    request_new_region = Signal()
    request_toggle_record = Signal(str)
    request_pick_dir = Signal(str)
    request_screenshot = Signal(str)
    request_adjust = Signal(str)

    def __init__(self, cfg, sid: str, rect: Optional[Tuple[int, int, int, int]] = None,
                 passthrough: bool = True):
        super().__init__()
        self.cfg = cfg
        self.sid = str(sid)
        self.rect: Optional[Tuple[int, int, int, int]] = None
        self.window_hwnd = 0
        self.is_window = False
        self.running = False
        self.closed = False
        self._ui_hidden = False
        # v1.8.1：逐选区「隐藏选区」状态（隐藏译文/边框/控制条/退出键/录制提示，后台任务继续）
        self.region_hidden = False
        self._last_stats: dict = {}
        # v1.6.1：每个选区独立的四边框显示状态与控制条折叠状态（互不同步、互不影响）
        self.border_visible = bool(cfg.get("display.show_border", True))
        self._cfg_show_border_default = self.border_visible
        self.bar_collapsed = False

        # 独立的界面与后台线程
        self.overlay = OverlayWindow(cfg.data)
        self.overlay.set_border_visible(self.border_visible)
        self.worker = TranslationWorker(cfg.data)
        self.bar = RegionControlBar()
        # 控制条初始总是展开的；每个选区之后各自折叠/展开，不跟随其他选区
        self.bar.set_collapsed(False, emit=False)
        self.grips = BorderGripOverlay()
        self.exit_btn = RegionExitButton()
        self.recorder = RecorderController(cfg, self)
        self.recorder.set_local_border_visible(self.border_visible)
        self.apply_theme_colors()   # v1.8.3：初始化选区边框/外围文字颜色

        # 初始统一为鼠标穿透
        self.overlay.set_passthrough(bool(passthrough))

        self._wire()
        self.worker.start()
        if rect is not None:
            self.adopt(tuple(int(v) for v in rect), show=False)

    # ------------------------------------------------------------------
    # 信号连接
    # ------------------------------------------------------------------
    def _wire(self) -> None:
        w = self.worker
        # v1.6.3：译文块经会话过滤：暂停/关闭后不接收工作线程尚未完成的旧帧结果
        w.blocks_ready.connect(self._on_worker_blocks)
        w.stats.connect(self._on_worker_stats)
        w.error.connect(self.error.emit)

        ov = self.overlay
        ov.sig_settings.connect(self.request_settings.emit)
        ov.sig_reselect.connect(self.request_new_region.emit)
        ov.sig_hide.connect(self._overlay_toggle_visible)
        ov.sig_passthrough.connect(self._overlay_toggle_passthrough)
        ov.sig_quit.connect(lambda: self.request_close.emit(self.sid))

        bar = self.bar
        bar.sig_toggle_translate.connect(self._bar_toggle_translate)
        bar.sig_toggle_visible.connect(self._bar_toggle_visible)
        bar.sig_toggle_record.connect(self._bar_toggle_record)
        bar.sig_toggle_pause.connect(self._bar_toggle_pause)
        bar.sig_pick_dir.connect(self._bar_pick_dir)
        bar.sig_open_dir.connect(self._bar_open_dir)
        bar.sig_screenshot.connect(self._bar_screenshot)
        bar.sig_adjust.connect(self._bar_adjust)
        bar.sig_toggle_border.connect(self._bar_toggle_border)
        bar.collapsed_changed.connect(self._on_bar_collapsed)

        self.grips.started.connect(lambda: self.activated.emit(self.sid))
        self.grips.finished.connect(self._on_grips_finished)
        self.grips.cancelled.connect(self.sync_border_grips)

        self.exit_btn.clicked_exit.connect(lambda: self.request_close.emit(self.sid))

        rec = self.recorder
        rec.notify.connect(self._on_record_notify)
        rec.state_changed.connect(lambda _a: self._on_record_changed())
        rec.pause_changed.connect(lambda _p: self._on_record_changed())
        rec.phase_changed.connect(lambda _ph: self._on_record_changed())

    # ------------------------------------------------------------------
    # 属性
    # ------------------------------------------------------------------
    @property
    def has_region(self) -> bool:
        return bool(self.rect and len(self.rect) == 4 and self.rect[2] >= 24 and self.rect[3] >= 24)

    @property
    def is_recording(self) -> bool:
        return bool(self.recorder.is_active)

    @property
    def passthrough(self) -> bool:
        return bool(self.overlay.passthrough)

    def stats(self) -> dict:
        return dict(self._last_stats)

    # ------------------------------------------------------------------
    # 配置目标 / 启停
    # ------------------------------------------------------------------
    def adopt(self, rect: Tuple[int, int, int, int], start_translation: bool = False,
              show: bool = True, passthrough: Optional[bool] = None) -> None:
        """把本会话绑定到一个框选区域（首次使用或空白会话复用）。"""
        rect = tuple(int(v) for v in rect)
        if len(rect) != 4:
            return
        self.rect = rect
        self.window_hwnd = 0
        self.is_window = False
        self.closed = False
        self._ui_hidden = False
        self.region_hidden = False
        try:
            self.recorder.set_region_hidden(False)
        except Exception:
            pass
        self._reset_bar_collapsed()
        default_show_border = bool(self.cfg.get("display.show_border", True))
        self._cfg_show_border_default = default_show_border
        self.set_border_visible(default_show_border)
        if passthrough is not None:
            self.overlay.set_passthrough(bool(passthrough))
        self.overlay.clear_blocks()
        self.overlay.set_recording_active(False)
        self.overlay.set_status("翻译中…" if start_translation else "已暂停")
        # 新的抓取区域：强制重新识别一次
        self.worker.configure(self.cfg.data, rect, 0, "region")
        self.worker.set_active(False)
        self.running = False
        if show:
            self.overlay.place(rect)
            self.restore_chrome()
        self.running_changed.emit(self.sid, False)
        if start_translation:
            self.set_running(True)
        self.sync_bar_state()

    def adopt_window(self, hwnd: int, rect: Tuple[int, int, int, int],
                     start_translation: bool = True, show: bool = True) -> None:
        """把本会话绑定到一个软件窗口（按窗口抓取并跟随移动）。"""
        rect = tuple(int(v) for v in rect)
        self.rect = rect
        self.window_hwnd = int(hwnd)
        self.is_window = True
        self.closed = False
        self._ui_hidden = False
        self.region_hidden = False
        try:
            self.recorder.set_region_hidden(False)
        except Exception:
            pass
        self._reset_bar_collapsed()
        default_show_border = bool(self.cfg.get("display.show_border", True))
        self._cfg_show_border_default = default_show_border
        self.set_border_visible(default_show_border)
        self.overlay.clear_blocks()
        self.overlay.set_recording_active(False)
        self.overlay.set_status("翻译中…" if start_translation else "已暂停")
        self.worker.configure(self.cfg.data, rect, int(hwnd), "window")
        self.worker.set_active(False)
        self.running = False
        self.bar.hide()
        self.grips.hide()
        self.exit_btn.hide()
        if show:
            self.overlay.place(rect)
        if start_translation:
            self.set_running(True)
        else:
            self.running_changed.emit(self.sid, False)

    def update_window_rect(self, rect: Tuple[int, int, int, int]) -> None:
        if self.closed or not self.is_window or not self.has_region:
            return
        rect = tuple(int(v) for v in rect)
        if rect == self.rect:
            return
        self.rect = rect
        self.worker.configure(self.cfg.data, rect, self.window_hwnd, "window")
        if not self.region_hidden:
            self.overlay.place(rect)
        self.rect_changed.emit(self.sid, rect)

    def set_running(self, running: bool, announce: bool = False) -> None:
        running = bool(running)
        if not self.has_region:
            running = False
        self.running = running
        self.worker.set_active(running)
        if not running:
            self.overlay.clear_blocks()
        self.overlay.set_status("翻译中…" if running else "已暂停")
        self.sync_bar_state()
        self.running_changed.emit(self.sid, running)

    def toggle_running(self) -> None:
        if not self.has_region:
            return
        self.set_running(not self.running)

    # ------------------------------------------------------------------
    # 可见性 / 穿透
    # ------------------------------------------------------------------
    def set_translation_visible(self, visible: bool) -> None:
        visible = bool(visible)
        self.overlay.set_translation_visible(visible)
        self.bar.set_visible_state(visible)
        self.visible_changed.emit(self.sid, visible)

    def toggle_translation_visible(self) -> None:
        self.activated.emit(self.sid)
        self.set_translation_visible(not self.overlay.translation_visible)

    def set_passthrough(self, passthrough: bool) -> None:
        self.overlay.set_passthrough(bool(passthrough))
        self.passthrough_changed.emit(self.sid, bool(passthrough))

    def toggle_passthrough(self) -> None:
        self.activated.emit(self.sid)
        self.set_passthrough(not self.overlay.passthrough)

    def _overlay_toggle_visible(self) -> None:
        self.toggle_translation_visible()

    def _overlay_toggle_passthrough(self) -> None:
        self.toggle_passthrough()

    # ------------------------------------------------------------------
    # 隐藏选区 / 显示选区（v1.8.1：悬浮框一键控制调用，逐选区独立）
    # ------------------------------------------------------------------
    def set_region_hidden(self, hidden: bool) -> None:
        """隐藏 / 显示当前选区的全部界面（译文、边框、控制条、退出键、录制提示）。

        后台翻译与录制不受影响，也绝不影响其他选区；隐藏后可通过悬浮框一键控制单独恢复。
        """
        if self.closed or not self.has_region:
            return
        hidden = bool(hidden)
        if hidden == self.region_hidden:
            return
        self.region_hidden = hidden
        if hidden:
            for w in (self.overlay, self.bar, self.grips, self.exit_btn):
                try:
                    w.hide()
                except Exception:
                    pass
            try:
                self.recorder.set_region_hidden(True)
            except Exception as exc:  # noqa: BLE001
                log.debug("选区 %s 隐藏录制界面失败: %s", self.sid, exc)
        else:
            try:
                self.recorder.set_region_hidden(False)
            except Exception as exc:  # noqa: BLE001
                log.debug("选区 %s 恢复录制界面失败: %s", self.sid, exc)
            if not self._ui_hidden:
                self.restore_chrome()
        self.region_hidden_changed.emit(self.sid, hidden)

    def toggle_region_hidden(self) -> None:
        if not self.closed and self.has_region:
            self.set_region_hidden(not self.region_hidden)

    # ------------------------------------------------------------------
    # 控制条 / 边框 / 右上角退出按钮 布局
    # ------------------------------------------------------------------
    def set_ui_hidden(self, hidden: bool) -> None:
        """框选 / 调整选区期间临时隐藏本选区的所有窗口（后台线程照常运行）。"""
        hidden = bool(hidden)
        self._ui_hidden = hidden
        if hidden:
            self.overlay.hide()
            self.bar.hide()
            self.grips.hide()
            self.exit_btn.hide()
        else:
            self.restore_chrome()

    def restore_chrome(self) -> None:
        if self.closed or self._ui_hidden or self.region_hidden or not self.has_region:
            return
        self.overlay.place(self.rect)
        self.overlay.set_passthrough(self.overlay.passthrough)
        if self.is_window:
            self.bar.hide()
            self.grips.hide()
            self.exit_btn.hide()
            return
        self.sync_bar_state()
        self.bar.place(self.rect)
        # v1.6.2：隐藏边框时右上角退出按钮也一起隐藏；显示边框时再恢复
        if self.border_visible:
            self.exit_btn.place(self.rect)
        else:
            self.exit_btn.hide()
        self.sync_border_grips()

    def sync_bar_state(self) -> None:
        try:
            self.bar.set_translate_state(bool(self.running))
            self.bar.set_visible_state(bool(self.overlay.translation_visible))
            self.bar.set_border_state(bool(self.border_visible))
            active = bool(self.recorder.is_active)
            self.bar.set_record_state(active, bool(self.recorder.paused),
                                      self.recorder.phase if active else "idle")
            self.bar.set_dir_tooltip(self.recorder.output_dir())
        except Exception as exc:  # noqa: BLE001
            log.debug("同步选区 %s 控制条状态失败: %s", self.sid, exc)

    # ------------------------------------------------------------------
    # 四边框显示开关（v1.6.1：每个选区独立）与控制条折叠（每个选区独立）
    # ------------------------------------------------------------------
    def set_border_visible(self, visible: bool) -> None:
        """只切换当前选区的四边框（翻译虚线框、边框拖拽手柄、录制红框），不影响其他选区。"""
        visible = bool(visible)
        self.border_visible = visible
        try:
            self.overlay.set_border_visible(visible)
        except Exception:
            pass
        try:
            self.recorder.set_local_border_visible(visible)
        except Exception:
            pass
        try:
            self.bar.set_border_state(visible)
        except Exception:
            pass
        # v1.6.2：隐藏边框时右上角退出按钮也隐藏（只影响当前选区），再显示边框时恢复。
        # v1.6.3：只有本选区界面当前确实处于显示状态（overlay 可见）才摆放退出键，
        # 避免 adopt(show=False) 时孤立的 ✕ 先冒出来。
        try:
            if (visible and not self.closed and not self._ui_hidden and not self.region_hidden
                    and self.has_region and not self.is_window and self.overlay.isVisible()):
                self.exit_btn.place(self.rect)
            else:
                self.exit_btn.hide()
        except Exception:
            pass
        self.sync_border_grips()

    def toggle_border_visible(self) -> None:
        self.set_border_visible(not self.border_visible)

    def _reset_bar_collapsed(self) -> None:
        """新绑定选区时控制条恢复展开状态（只重置本会话，不影响其他选区）。"""
        self.bar_collapsed = False
        try:
            if self.bar.collapsed:
                self.bar.set_collapsed(False, emit=False)
        except Exception:
            pass

    def sync_dir_tooltip(self) -> None:
        try:
            self.bar.set_dir_tooltip(self.recorder.output_dir())
        except Exception:
            pass

    def sync_border_grips(self) -> None:
        try:
            if self.grips.dragging:
                return
            if (self.closed or self._ui_hidden or self.region_hidden or not self.has_region
                    or self.is_window or self.recorder.is_active
                    or not bool(self.border_visible)
                    or not self.overlay.isVisible()):
                self.grips.hide()
                return
            self.grips.place(self.rect)
        except Exception as exc:  # noqa: BLE001
            log.debug("同步选区 %s 边框手柄失败: %s", self.sid, exc)

    def sync_chrome(self) -> None:
        """按当前状态重新停靠控制条 / 边框手柄 / 退出按钮（位置或显示开关变化时调用）。"""
        if self.closed or self._ui_hidden or self.region_hidden or not self.has_region:
            self.bar.hide()
            self.grips.hide()
            self.exit_btn.hide()
            return
        if self.is_window:
            self.bar.hide()
            self.grips.hide()
            self.exit_btn.hide()
            return
        self.overlay.place(self.rect)
        self.sync_bar_state()
        self.bar.place(self.rect)
        if self.border_visible:
            self.exit_btn.place(self.rect)
        else:
            self.exit_btn.hide()
        self.sync_border_grips()

    def update_rect(self, new_rect: Tuple[int, int, int, int], quiet: bool = False) -> None:
        new_rect = tuple(int(v) for v in new_rect)
        if self.closed or not self.has_region or len(new_rect) != 4:
            return
        self.rect = new_rect
        self.worker.configure(self.cfg.data, new_rect, self.window_hwnd,
                              "window" if self.is_window else "region")
        if not self.region_hidden and not self._ui_hidden:
            self.overlay.clear_blocks()
            self.overlay.place(new_rect)
        self.sync_chrome()
        if not quiet:
            self.rect_changed.emit(self.sid, new_rect)

    def apply_theme_colors(self) -> None:
        """v1.8.3：把设置里的选区四边框色 / 录制边框色 / 外围控制条文字色应用到本选区界面。"""
        border = self.cfg.get("display.border_color", theme.DEFAULT_BORDER_COLOR)
        bar_text = self.cfg.get("display.bar_text_color", theme.DEFAULT_BAR_TEXT_COLOR)
        try:
            self.bar.set_text_color(bar_text)
            self.grips.set_theme(border, bar_text)
            self.recorder.refresh_theme()
            self.overlay.update()
        except Exception as exc:  # noqa: BLE001
            log.debug("选区 %s 应用主题色失败: %s", getattr(self, "sid", "?"), exc)

    def apply_config(self) -> None:
        """设置面板应用后：刷新本选区的译文样式、边框/文字颜色、录制红框与位置。

        v1.6.1：
        - 四边框：只有用户在设置里改了全局默认 display.show_border 时，才把所有选区统一成新值；
          其它情况下保留各选区用控制条「隐藏/显示边框」按钮单独设置的状态；
        - 控制条折叠状态由各选区独立维护，应用设置不再把其它选区强制展开/折叠。
        """
        default_show = bool(self.cfg.get("display.show_border", True))
        if default_show != self._cfg_show_border_default:
            self._cfg_show_border_default = default_show
            self.set_border_visible(default_show)
        self.overlay.update_config(self.cfg.data)
        self.apply_theme_colors()   # v1.8.3：四边框 / 外围边框文字颜色实时生效
        if self.has_region:
            self.worker.configure(self.cfg.data, self.rect, self.window_hwnd,
                                  "window" if self.is_window else "region")
            if not self._ui_hidden and not self.region_hidden:
                self.overlay.place(self.rect)
                self.overlay.set_passthrough(self.overlay.passthrough)
            self.sync_chrome()
        self.sync_bar_state()

    # ------------------------------------------------------------------
    # 控制条按钮回调（只影响本选区）
    # ------------------------------------------------------------------
    def _bar_toggle_translate(self) -> None:
        self.activated.emit(self.sid)
        self.toggle_running()

    def _bar_toggle_visible(self) -> None:
        self.toggle_translation_visible()

    def _bar_toggle_record(self) -> None:
        self.activated.emit(self.sid)
        self.request_toggle_record.emit(self.sid)

    def _bar_toggle_pause(self) -> None:
        self.activated.emit(self.sid)
        self.recorder.toggle_pause()

    def _bar_pick_dir(self) -> None:
        self.activated.emit(self.sid)
        self.request_pick_dir.emit(self.sid)

    def _bar_open_dir(self) -> None:
        """v1.6.2：控制条「文件」按钮——直接在资源管理器打开当前选区的录制/截图保存文件夹。"""
        self.activated.emit(self.sid)
        self.recorder.open_output_dir()

    def _bar_screenshot(self) -> None:
        self.activated.emit(self.sid)
        self.request_screenshot.emit(self.sid)

    def _bar_adjust(self) -> None:
        self.activated.emit(self.sid)
        self.request_adjust.emit(self.sid)

    def _bar_toggle_border(self) -> None:
        self.activated.emit(self.sid)
        self.toggle_border_visible()

    def _on_bar_collapsed(self, collapsed: bool) -> None:
        self.activated.emit(self.sid)
        # v1.6.1：折叠状态只记录在本选区（bar_collapsed），不传给其它选区；
        # 控制器只负责把最近一次折叠值写入配置作为兼容记录，不再遍历同步所有控制条。
        self.bar_collapsed = bool(collapsed)
        if hasattr(self, "_collapse_notify"):
            self._collapse_notify(self.sid, bool(collapsed))

    def _on_grips_finished(self, rect) -> None:
        self.activated.emit(self.sid)
        self.update_rect(tuple(int(v) for v in rect))

    # ------------------------------------------------------------------
    # 工作线程 / 录制回调
    # ------------------------------------------------------------------
    def _on_worker_blocks(self, blocks: list) -> None:
        """v1.6.3：只有会话处于运行且未关闭时才显示译文块。

        暂停翻译/退出选区时，工作线程可能仍在一次 OCR/翻译请求里；它完成后送来的
        旧帧结果不能把刚清空的译文又画出来，也不能覆盖「已暂停」状态。
        """
        if self.closed or not self.running:
            return
        self.overlay.set_blocks(blocks)

    def _on_worker_stats(self, data: dict) -> None:
        self._last_stats = dict(data or {})
        if self.closed or not self.running:
            return
        state = self._last_stats.get("state", "")
        if state == "idle":
            self.overlay.set_status("未识别到文字")
        else:
            blocks = self._last_stats.get("blocks", 0)
            ms = self._last_stats.get("ms", 0)
            self.overlay.set_status(f"{blocks} 块 · {ms}ms")
        self.stats_updated.emit(self.sid, dict(self._last_stats))

    def _on_record_notify(self, msg: str, is_error: bool) -> None:
        if is_error:
            self.error.emit(msg)
        else:
            self.notify.emit(msg)

    def _on_record_changed(self) -> None:
        # v1.6.3：已退出/正在关闭的选区不再同步界面，避免把已隐藏的控制条重新显示出来
        if self.closed:
            return
        active = bool(self.recorder.is_active)
        phase = self.recorder.phase if active else "idle"
        self.overlay.set_recording_active(active)
        self.sync_bar_state()
        self.sync_border_grips()
        self.record_state_changed.emit(self.sid, active, phase)

    # ------------------------------------------------------------------
    # 复位 / 关闭 / 清理
    # ------------------------------------------------------------------
    def reset_blank(self) -> None:
        """把本会话复位为隐藏的空白会话（不退出工作线程，供下次框选复用）。"""
        try:
            if self.recorder.is_active:
                self.recorder.stop()
        except Exception:
            pass
        self.running = False
        self.closed = False
        self.rect = None
        self.window_hwnd = 0
        self.is_window = False
        self._ui_hidden = False
        self.region_hidden = False
        try:
            self.recorder.set_region_hidden(False)
        except Exception:
            pass
        self._last_stats = {}
        self._reset_bar_collapsed()
        try:
            self.worker.set_active(False)
            self.worker.set_region(None)
        except Exception:
            pass
        try:
            self.overlay.clear_blocks()
            self.overlay.set_translation_visible(True)
            self.overlay.set_recording_active(False)
            self.overlay.set_status("")
            self.overlay.hide()
        except Exception:
            pass
        for w in (self.bar, self.grips, self.exit_btn):
            try:
                w.hide()
            except Exception:
                pass
        try:
            self.bar.set_translate_state(False)
            self.bar.set_visible_state(True)
            self.bar.set_border_state(bool(self.cfg.get("display.show_border", True)))
            self.bar.set_record_state(False, False, "idle")
        except Exception:
            pass
        self.running_changed.emit(self.sid, False)
        self.visible_changed.emit(self.sid, True)

    def hide_all(self) -> None:
        """退出选区 / 退出程序时立刻隐藏本选区所有可见窗口。"""
        self.closed = True
        for w in (self.overlay, self.bar, self.grips, self.exit_btn):
            try:
                w.hide()
            except Exception:
                pass
        try:
            if not self.recorder.is_active:
                self.recorder.indicator.hide()
                self.recorder.border.hide()
        except Exception:
            pass

    def dispose(self) -> None:
        """工作线程与录制线程都结束后销毁本会话的窗口资源。"""
        try:
            self.recorder.indicator.close()
            self.recorder.indicator.deleteLater()
            self.recorder.border.close()
            self.recorder.border.deleteLater()
        except Exception:
            pass
        try:
            self.grips.dispose()
        except Exception:
            pass
        for w in (self.overlay, self.bar, self.exit_btn):
            try:
                w.close()
                w.deleteLater()
            except Exception:
                pass
        try:
            self.worker.deleteLater()
        except Exception:
            pass
        self.deleteLater()

    def refresh_topmost(self) -> None:
        if self.closed:
            return
        try:
            if self.overlay.isVisible():
                from . import win32util
                hwnd = int(self.overlay.winId())
                if not win32util.is_topmost(hwnd):
                    win32util.set_topmost(hwnd)
        except Exception:
            pass
        try:
            self.bar.refresh_topmost()
            self.grips.refresh_topmost()
            self.exit_btn.refresh_topmost()
            if self.recorder.is_active:
                from . import win32util
                for w in (self.recorder.indicator, self.recorder.border):
                    if w.isVisible():
                        hwnd = int(w.winId())
                        if not win32util.is_topmost(hwnd):
                            win32util.set_topmost(hwnd)
        except Exception:
            pass