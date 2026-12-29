"""录屏的界面部分：录制指示条、录制边框、控制器（QThread 编排）。

- RecordingIndicator：置顶小工具条，显示倒计时 / REC 计时 / 暂停状态，带「暂停/继续」「停止」按钮；
  自动停靠在录制区域上方（上方没空间就放下方），不遮挡录制内容。
- RecordBorder：仅在系统支持 SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE) 时显示录制边框，
  鼠标穿透且不会被录进视频。
- RecorderController：给主控制器和托盘/热键使用的统一入口。
"""

from __future__ import annotations

import os
import subprocess
from typing import Optional, Tuple

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QPushButton, QWidget)

from . import theme, win32util
from .logging_setup import get_logger
from .overlay import logical_geometry
from .qt_widgets import SingleClickButton
from .recorder import (ANIM_FORMATS, FORMAT_EXT, RecorderThread, RecordSettings,
                       default_output_dir, format_duration, make_output_path,
                       settings_from_config)

log = get_logger("recorder_ui")

_BTN_STYLE = ""   # v1.8.3：兼容保留；录制指示条文字/按钮样式由主题色动态生成


class RecordingIndicator(QWidget):
    """录制中悬浮指示条（不透明小面板，可点击）。"""

    sig_pause = Signal()
    sig_stop = Signal()

    def __init__(self):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowTitle("屏幕翻译 · 录制")
        self.setFixedHeight(38)
        self.setFixedWidth(292)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 4, 8, 4)
        lay.setSpacing(8)
        self._text_color = theme.DEFAULT_BAR_TEXT_COLOR
        self.lbl_dot = QLabel("●")
        self.lbl_dot.setStyleSheet("color:#FF5A4E;font-size:15px;background:transparent;")
        self.lbl_dot.setFixedWidth(14)
        self.lbl_text = QLabel("准备录制")
        self.lbl_text.setStyleSheet(self._text_style())
        self.btn_pause = SingleClickButton("暂停")
        self.btn_pause.setStyleSheet(self._btn_style(stop=False))
        self.btn_pause.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_pause.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_pause.clicked.connect(self.sig_pause.emit)
        self.btn_stop = SingleClickButton("停止")
        self.btn_stop.setStyleSheet(self._btn_style(stop=True))
        self.btn_stop.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_stop.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_stop.clicked.connect(self.sig_stop.emit)

        lay.addWidget(self.lbl_dot)
        lay.addWidget(self.lbl_text, 1)
        lay.addWidget(self.btn_pause)
        lay.addWidget(self.btn_stop)

        self._phase = "countdown"   # countdown / recording / paused / saving
        self._paused = False
        self._excluded = False      # 指示条尽量从录制画面中排除，避免录进工具条

    # ---------- 主题色（v1.8.3：外围边框文字颜色） ----------
    def _text_style(self) -> str:
        c = theme.parse_color(self._text_color, theme.DEFAULT_BAR_TEXT_COLOR)
        return (f"color:{c.name().upper()};font-family:'Microsoft YaHei UI';font-size:13px;"
                "font-weight:600;background:transparent;")

    def _btn_style(self, stop: bool = False) -> str:
        c = theme.parse_color(self._text_color, theme.DEFAULT_BAR_TEXT_COLOR)
        fg = c.name().upper()
        if stop:
            bg, hover, pressed, border = ("rgba(120,40,36,240)", "rgba(150,60,52,245)",
                                          "rgba(92,28,24,245)", "#C0554B")
        else:
            bg, hover, pressed, border = ("rgba(44,58,76,240)", "rgba(64,104,150,245)",
                                          "rgba(38,72,110,245)", "#4E7DB0")
        return (
            f"QPushButton{{background:{bg};color:{fg};border:1px solid {border};"
            "border-radius:5px;padding:2px 10px;font-family:'Microsoft YaHei UI';font-size:12px;}"
            f"QPushButton:hover{{background:{hover};}}"
            f"QPushButton:pressed{{background:{pressed};}}"
            f"QPushButton:disabled{{color:{theme.rgba_css(c, 120)};border-color:#3A4654;}}"
        )

    def set_theme(self, text_color) -> None:
        """设置录制指示条文字/按钮文字颜色（设置面板「边框与外围文字颜色」实时生效）。"""
        new = theme.normalize_hex(text_color, theme.DEFAULT_BAR_TEXT_COLOR)
        if new == self._text_color:
            return
        self._text_color = new
        self.lbl_text.setStyleSheet(self._text_style())
        self.btn_pause.setStyleSheet(self._btn_style(stop=False))
        self.btn_stop.setStyleSheet(self._btn_style(stop=True))
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(theme.parse_color(self._text_color, theme.DEFAULT_BAR_TEXT_COLOR, 180), 1))
        p.setBrush(QColor(14, 19, 27, 242))
        p.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 9, 9)

    # ---------- 状态 ----------
    def set_countdown(self, n: int) -> None:
        self._phase = "countdown"
        self.lbl_dot.setStyleSheet("color:#FFB454;font-size:15px;background:transparent;")
        self.lbl_text.setText(f"{n} 秒后开始录制…")
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.btn_stop.setText("取消")

    def set_recording(self) -> None:
        self._phase = "recording"
        self._paused = False
        self.lbl_dot.setStyleSheet("color:#FF5A4E;font-size:15px;background:transparent;")
        self.lbl_text.setText("REC  00:00")
        self.btn_pause.setEnabled(True)
        self.btn_pause.setText("暂停")
        self.btn_stop.setEnabled(True)
        self.btn_stop.setText("停止")

    def update_tick(self, seconds: int, paused: bool) -> None:
        if self._phase in ("countdown", "saving"):
            return
        self._paused = paused
        self._phase = "paused" if paused else "recording"
        self.lbl_dot.setStyleSheet(
            "color:#FFB454;font-size:15px;background:transparent;" if paused
            else "color:#FF5A4E;font-size:15px;background:transparent;")
        prefix = "已暂停" if paused else "REC"
        self.lbl_text.setText(f"{prefix}  {format_duration(seconds)}")
        self.btn_pause.setText("继续" if paused else "暂停")

    def set_saving(self) -> None:
        self._phase = "saving"
        self.lbl_dot.setStyleSheet("color:#7FB6FF;font-size:15px;background:transparent;")
        self.lbl_text.setText("正在保存录制文件…")
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.btn_stop.setText("保存中")

    # ---------- 位置 ----------
    def place(self, phys_rect: Tuple[int, int, int, int]) -> None:
        """把指示条放到录制区域外侧（优先上方，其次下方），不遮挡录制画面。"""
        geo, _ = logical_geometry(phys_rect)
        screen = QGuiApplication.screenAt(geo.center()) or QGuiApplication.primaryScreen()
        sg = screen.geometry() if screen else geo
        w, h = self.width(), self.height()
        x = geo.x() + max(0, min(8, geo.width() - w))
        x = max(sg.x() + 4, min(sg.x() + sg.width() - w - 4, x))
        y = geo.y() - h - 8
        if y < sg.y() + 4:
            y = geo.y() + geo.height() + 8
        if y + h > sg.y() + sg.height() - 4:
            y = max(sg.y() + 4, geo.y() + 4)  # 实在没地方就贴在区域内左上角（仅提示用）
        self.setGeometry(int(x), int(y), w, h)
        self.show()
        self.raise_()
        try:
            hwnd = int(self.winId())
            win32util.set_topmost(hwnd)
            if not self._excluded:
                self._excluded = win32util.exclude_from_capture(hwnd)
        except Exception:
            pass


class RecordBorder(QWidget):
    """录制区域边框：鼠标穿透 + 从截图中排除（不支持时保持隐藏，避免录进视频）。"""

    def __init__(self):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._ok = False
        self._color_hex = theme.DEFAULT_RECORD_BORDER_COLOR

    def set_color(self, color) -> None:
        """v1.8.3：录制选区四边框颜色（设置面板可自定义）。"""
        new = theme.normalize_hex(color, theme.DEFAULT_RECORD_BORDER_COLOR)
        if new == self._color_hex:
            return
        self._color_hex = new
        self.update()

    def place(self, phys_rect: Tuple[int, int, int, int]) -> None:
        geo, _ = logical_geometry(phys_rect)
        self.setGeometry(geo)
        self.show()
        try:
            hwnd = int(self.winId())
            win32util.apply_overlay_style(hwnd, True)
            win32util.set_topmost(hwnd)
            if not self._ok:
                self._ok = win32util.exclude_from_capture(hwnd)
        except Exception as exc:  # noqa: BLE001
            log.debug("录制边框设置失败: %s", exc)
            self._ok = False
        if not self._ok:
            # 不能从截图中排除时宁可不要边框，也不要把红线录进成片
            self.hide()

    def paintEvent(self, event) -> None:  # noqa: N802
        # v1.6.1：选区四边框统一为虚线样式（录制中为红色虚线框）
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = theme.parse_color(self._color_hex, theme.DEFAULT_RECORD_BORDER_COLOR, 235)
        pen = QPen(color, 2, Qt.PenStyle.DashLine)
        pen.setDashPattern([6.0, 4.0])
        pen.setCapStyle(Qt.PenCapStyle.FlatCap)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(self.rect().adjusted(1, 1, -2, -2))


class RecorderController(QObject):
    """录制编排：把 RecorderThread 和指示条、边框、通知串起来。"""

    notify = Signal(str, bool)        # (消息, 是否错误)
    finished = Signal(bool, str)      # (是否成功, 路径或错误)
    state_changed = Signal(bool)      # 是否正在录制（含倒计时）
    pause_changed = Signal(bool)      # 录制暂停/继续状态（选区控制条同步用）
    phase_changed = Signal(str)       # 阶段：idle / countdown / recording / paused / saving

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._thread: Optional[RecorderThread] = None
        self._active = False
        self._paused = False
        self._last_seconds = 0
        self._last_rect: Optional[Tuple[int, int, int, int]] = None
        self.indicator = RecordingIndicator()
        self.border = RecordBorder()
        self.indicator.sig_pause.connect(self.toggle_pause)
        self.indicator.sig_stop.connect(self.stop)
        self.last_output = ""
        self._phase_emitted = "idle"
        # v1.6.1：每个选区可单独通过控制条「隐藏/显示边框」控制录制红框是否显示；
        # None 表示沿用配置 display.show_border（设置面板里的全局默认）。
        self._local_border_visible: Optional[bool] = None
        # v1.8.1：逐选区「隐藏选区」时，录制仍继续但隐藏录制指示条与红框（由悬浮框一键控制恢复）
        self._region_hidden = False
        self.refresh_theme()

    def refresh_theme(self) -> None:
        """v1.8.3：刷新录制边框颜色与录制指示条文字颜色（设置面板应用后实时生效）。"""
        try:
            bar_color = self.cfg.get("display.bar_text_color", theme.DEFAULT_BAR_TEXT_COLOR)
            rec_color = self.cfg.get("display.record_border_color", theme.DEFAULT_RECORD_BORDER_COLOR)
            self.indicator.set_theme(bar_color)
            self.border.set_color(rec_color)
        except Exception as exc:  # noqa: BLE001
            log.debug("刷新录制主题色失败: %s", exc)

    # ---------- 状态 ----------
    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def phase(self) -> str:
        """当前阶段：idle / countdown / recording / paused / saving。"""
        if not self._active:
            return "idle"
        return str(self.indicator._phase or "recording")

    def _emit_phase(self) -> None:
        ph = self.phase
        if ph != self._phase_emitted:
            self._phase_emitted = ph
            self.phase_changed.emit(ph)

    @property
    def last_rect(self) -> Optional[Tuple[int, int, int, int]]:
        if self._last_rect:
            return self._last_rect
        r = self.cfg.get("record.last_rect")
        if r and len(r) == 4 and r[2] > 20 and r[3] > 20:
            return tuple(int(v) for v in r)
        return None

    def output_dir(self) -> str:
        return default_output_dir(self.cfg.get("record", {}))

    def open_output_dir(self) -> None:
        try:
            d = self.output_dir()
            os.makedirs(d, exist_ok=True)
            os.startfile(d)  # noqa: SIM115
        except Exception as exc:  # noqa: BLE001
            self.notify.emit(f"打开录像目录失败：{exc}", True)

    # ---------- 控制 ----------
    def start(self, rect: Tuple[int, int, int, int], fmt: Optional[str] = None,
              out_path: Optional[str] = None, save_cfg: bool = True,
              fps_cap: Optional[float] = None) -> bool:
        if self._active:
            self.notify.emit("已经在录制中：按 F9 停止，或点指示条上的「停止」", False)
            return False
        try:
            rect = tuple(int(v) for v in rect)
        except Exception:
            return False
        if len(rect) != 4 or rect[2] < 24 or rect[3] < 24:
            self.notify.emit("录制区域太小，无法录制", True)
            return False

        rc = self.cfg.get("record", {}) or {}
        s: RecordSettings = settings_from_config(self.cfg.data, rect)
        # v1.8.2：一键多路录制时按并发路数主动限制各路起始帧率，避免同时起步抢满 CPU；
        # 单路/两路手动录制不传 fps_cap，保持用户设置的原始帧率。
        if fps_cap and float(fps_cap) > 0 and s.fmt not in ANIM_FORMATS:
            old_fps = int(s.capture_fps)
            capped = int(round(max(5.0, min(float(old_fps), float(fps_cap)))))
            if capped < old_fps:
                log.info("多路并发录制：帧率按当前并发路数限制 %d → %d fps", old_fps, capped)
                s.fps = capped
        if fmt and fmt in FORMAT_EXT:
            s.fmt = fmt
        if out_path:
            out_path = os.path.abspath(out_path)
            ext = os.path.splitext(out_path)[1].lower().lstrip(".")
            if ext in FORMAT_EXT:
                # 以用户选择的文件扩展名为准，自动切换编码格式
                s.fmt = ext
            else:
                # 没写扩展名或写了不支持的扩展名时，补上当前格式后缀
                out_path = out_path + "." + s.fmt
            s.out_path = out_path
            try:
                self.cfg.set("record.last_dir", os.path.dirname(out_path))
            except Exception:
                pass
        else:
            s.out_path = make_output_path(rc, s.fmt)

        self._last_rect = rect
        self.cfg.set("record.last_rect", list(rect))
        if save_cfg:
            self.cfg.save()

        th = RecorderThread(s, self)
        th.countdown.connect(self._on_countdown)
        th.tick.connect(self._on_tick)
        th.done.connect(self._on_done)
        th.notify.connect(self._on_thread_notify)
        self._thread = th
        self._active = True
        self._paused = False

        self.indicator.place(rect)
        if self._region_hidden:
            self.indicator.hide()
        self.indicator.set_countdown(max(1, int(s.countdown_s)) if s.countdown_s > 0 else 1)
        if s.countdown_s <= 0:
            self.indicator.set_recording()
        show_rec_border = (bool(self.cfg.get("display.show_border", True))
                           if self._local_border_visible is None
                           else bool(self._local_border_visible))
        if show_rec_border and not self._region_hidden:
            self.border.place(rect)
        else:
            self.border.hide()
        th.start()
        self.state_changed.emit(True)
        self._emit_phase()
        log.info("发起录制：区域 %s，格式 %s，文件 %s", rect, s.fmt, s.out_path)
        return True

    def set_local_border_visible(self, visible: bool) -> None:
        """v1.6.1：控制条「隐藏/显示边框」只切换当前选区的录制红框（录制中也立即生效）。"""
        self._local_border_visible = bool(visible)
        self.apply_border_visibility(bool(visible))

    def set_region_hidden(self, hidden: bool) -> None:
        """v1.8.1：隐藏本选区时同时隐藏录制指示条/红框（录制线程不受影响，继续正常出片）。"""
        hidden = bool(hidden)
        self._region_hidden = hidden
        try:
            if hidden:
                self.indicator.hide()
                self.border.hide()
            elif self._active and self._last_rect:
                self.indicator.place(self._last_rect)
                self.apply_border_visibility()
        except Exception as exc:  # noqa: BLE001
            log.debug("切换录制界面隐藏状态失败: %s", exc)

    def apply_border_visibility(self, show: Optional[bool] = None) -> None:
        """设置里切换「选区四边框」后实时生效：录制中立即显示/隐藏红色边框。

        show 不为 None 时使用指定值（当前选区的独立开关）；否则优先用本选区的独立开关，
        再退回全局配置 display.show_border。
        """
        if show is None:
            if self._local_border_visible is not None:
                show = bool(self._local_border_visible)
            else:
                show = bool(self.cfg.get("display.show_border", True))
        show = bool(show)
        if self._region_hidden:
            self.border.hide()
            return
        if self._active and self._last_rect and show:
            self.border.place(self._last_rect)
        else:
            self.border.hide()

    def suggested_output_path(self, fmt: Optional[str] = None) -> str:
        """给「另存为」对话框用的默认路径：上次选择的目录 → 设置的输出目录 → recordings。"""
        from datetime import datetime
        rc = self.cfg.get("record", {}) or {}
        out_fmt = fmt or str(rc.get("format", "mp4") or "mp4")
        if out_fmt not in FORMAT_EXT:
            out_fmt = "mp4"
        last_dir = str(rc.get("last_dir", "") or "").strip()
        base = last_dir if last_dir and os.path.isdir(last_dir) else self.output_dir()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return os.path.join(base, f"rec_{stamp}.{out_fmt}")

    def toggle_pause(self) -> bool:
        """暂停/继续录制。倒计时、保存阶段不执行任何切换，并给出明确提示。"""
        th = self._thread
        if not self._active or th is None:
            return False
        ph = self.phase
        if ph == "countdown":
            self.notify.emit("倒计时结束后才能暂停录制", False)
            return False
        if ph == "saving":
            self.notify.emit("正在保存录制文件，请稍候…", False)
            return False
        new_state = not self._paused
        self._paused = new_state
        th.set_paused(new_state)
        self.indicator.update_tick(self._last_seconds, new_state)
        self.pause_changed.emit(new_state)
        self._emit_phase()
        log.info("录制%s", "暂停" if new_state else "继续")
        return True

    def stop(self) -> None:
        if not self._active or self._thread is None:
            return
        if self.phase == "saving":
            return  # 已经在保存中，避免重复点击造成状态抖动
        if self._thread.isRunning():
            self.indicator.set_saving()
            self._emit_phase()
            self._thread.stop()

    def toggle(self, rect: Optional[Tuple[int, int, int, int]] = None) -> None:
        """F9：录制中→停止；未录制→开始录制指定区域（或最近一次区域）。"""
        if self._active:
            self.stop()
            return
        target = rect or self.last_rect
        if not target:
            self.notify.emit("还没有录制区域：先按 Ctrl+Shift+R 框选并点「翻译 + 录制」或「仅录制」", False)
            return
        self.start(target)

    # ---------- 线程信号（主线程） ----------
    def _on_thread_notify(self, msg: str, is_error: bool) -> None:
        """v1.7.1：转发录制线程（音频采集/封装）的提示与警告。"""
        self.notify.emit(str(msg), bool(is_error))

    def _on_countdown(self, n: int) -> None:
        if not self._active:
            return
        if n > 0:
            self.indicator.set_countdown(n)
        else:
            self.indicator.set_recording()
        self._emit_phase()

    def _on_tick(self, seconds: int, paused: bool) -> None:
        if not self._active:
            return
        self._last_seconds = int(seconds)
        if self._paused != paused:
            self._paused = paused
            self.pause_changed.emit(bool(paused))
        self.indicator.update_tick(int(seconds), bool(paused))
        self._emit_phase()

    def _on_done(self, ok: bool, msg: str) -> None:
        self._active = False
        self._paused = False
        try:
            self.indicator.hide()
        except Exception:
            pass
        try:
            self.border.hide()
        except Exception:
            pass
        th = self._thread
        self._thread = None
        auto_stopped = bool(getattr(th, "auto_stopped", False)) if th is not None else False
        if th is not None:
            # v1.8.2：不再在主线程 wait(1500)。done 信号发出后线程马上就结束，
            # 用 finished→deleteLater 异步回收；否则多路同时自动收尾时会把界面卡住数秒。
            try:
                if th.isRunning():
                    th.finished.connect(th.deleteLater)
                else:
                    th.deleteLater()
            except Exception:
                pass
        self.state_changed.emit(False)
        self._emit_phase()
        if ok:
            self.last_output = msg
            # v1.7.0：录制完成后的便捷动作（均可在设置 → 录屏 中开关，默认关闭）
            extra = ""
            if auto_stopped:
                extra = "（已自动保存）"
            copied = False
            if bool(self.cfg.get("record.copy_path_after_save", False)):
                try:
                    QGuiApplication.clipboard().setText(msg)
                    copied = True
                except Exception as exc:  # noqa: BLE001
                    log.warning("复制录制路径到剪贴板失败: %s", exc)
            if bool(self.cfg.get("record.reveal_after_save", False)):
                try:
                    if os.path.exists(msg):
                        subprocess.Popen(["explorer.exe", "/select,", os.path.normpath(msg)])
                except Exception as exc:  # noqa: BLE001
                    log.warning("在资源管理器中定位录制文件失败: %s", exc)
            if copied:
                extra += "（路径已复制到剪贴板）"
            self.notify.emit(f"录制完成{extra}：{msg}", False)
            log.info("录制文件已保存：%s%s", msg, "（自动保存）" if auto_stopped else "")
        else:
            if "已取消" not in msg:
                self.notify.emit(f"录制失败：{msg}", True)
                log.warning("录制失败：%s", msg)
            else:
                self.notify.emit("已取消录制", False)
        self.finished.emit(bool(ok), msg)

    def request_stop(self) -> bool:
        """v1.8.2：非阻塞地请求停止（只发停止事件与状态切换，供多路一起退出/停止时先统一通知）。"""
        if not self._active or self._thread is None:
            return False
        if self.phase != "saving" and self._thread.isRunning():
            try:
                self.indicator.set_saving()
                self._emit_phase()
                self._thread.stop()
            except Exception as exc:  # noqa: BLE001
                log.warning("请求停止录制失败: %s", exc)
        return True

    def thread_alive(self) -> bool:
        th = self._thread
        try:
            return bool(th is not None and th.isRunning())
        except Exception:
            return False

    def wait_stopped(self, timeout: float = 8.0) -> bool:
        """等待后台录制线程收尾（带超时，超时后强制终止避免 Qt 退出崩溃）；返回是否正常结束。"""
        th = self._thread
        if th is None:
            return True
        try:
            if th.isRunning() and not th.wait(int(max(0.0, float(timeout)) * 1000)):
                th.terminate()
                th.wait(1000)
                return False
            return True
        except Exception:
            return True

    def shutdown(self, timeout: float = 8.0) -> None:
        """退出程序时确保录制线程收尾，避免留下半截文件或线程未结束导致崩溃。"""
        if self._active and self._thread is not None:
            try:
                self._thread.stop()
                # 动图（GIF/WebP）收尾要逐帧压成文件，给足 8 秒；仍超时则强制结束线程避免退出时崩溃
                self.wait_stopped(timeout)
            except Exception:
                pass
        try:
            self.indicator.hide()
            self.border.hide()
        except Exception:
            pass