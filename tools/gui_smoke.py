"""主控制器 GUI 冒烟自检：构建托盘/热键/设置面板/工具箱，确认无崩溃。"""
from __future__ import annotations

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PySide6.QtCore import QObject, QPointF, QTimer, Signal  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import win32util  # noqa: E402
from app.config import Config  # noqa: E402
from app.controller import AppController  # noqa: E402
from app.settings_dialog import SettingsDialog  # noqa: E402
from app.toolbox import ToolboxDialog  # noqa: E402


def main() -> int:
    win32util.enable_dpi_awareness()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    cfg_path = os.path.join(ROOT, "cache", "gui_smoke_cfg.json")
    if os.path.exists(cfg_path):
        os.remove(cfg_path)
    cfg = Config(cfg_path)

    ctrl = AppController(app, cfg)
    failures: list[str] = []

    def check(name: str, ok: bool, extra: str = "") -> None:
        print(("  [PASS] " if ok else "  [FAIL] ") + name + (f" {extra}" if extra else ""))
        if not ok:
            failures.append(name)

    menu_texts = [a.text() for a in ctrl.menu.actions() if a.text()]
    check("托盘含录屏/工具箱菜单", any("框选并录制" in t for t in menu_texts)
          and any("工具箱" in t for t in menu_texts), f"共{len(menu_texts)}项")
    check("录制开关动作存在", ctrl.act_record_toggle is not None)
    check("工具箱子菜单 4 项", len(ctrl.menu_toolbox.actions()) >= 4)

    # 设置面板（含新 Tab、新热键、load/collect）
    dlg = SettingsDialog(cfg)
    titles = [dlg.tabs.tabText(i) if hasattr(dlg, "tabs") else "" for i in range(dlg.tabs.count())]
    check("设置面板含 录屏 / 工具箱 页签", any("录屏" in t for t in titles) and any("工具箱" in t for t in titles), str(titles))
    dlg.collect()
    check("设置面板 collect 正常", True)
    # v1.7.0：录屏页签新增自研引擎选项（输出分辨率/最长时长/水印/完成后动作），并移除旧编码线程项
    dlg.cmb_rec_outw.setCurrentIndex(dlg.cmb_rec_outw.findData(1920))
    dlg.spin_rec_maxdur.setValue(2)
    dlg.chk_rec_wm_time.setChecked(True)
    dlg.edit_rec_wm_text.setText("测试水印")
    dlg.chk_rec_copy_path.setChecked(True)
    dlg.chk_rec_reveal.setChecked(True)
    _rd = dlg.collect().get("record", {})
    check("设置面板含自研录屏新选项（分辨率/时长/水印/完成后动作）",
          _rd.get("max_output_width") == 1920 and _rd.get("max_duration_s") == 120
          and _rd.get("watermark_time") is True and _rd.get("watermark_text") == "测试水印"
          and _rd.get("copy_path_after_save") is True and _rd.get("reveal_after_save") is True
          and "ffmpeg_threads" not in _rd and not hasattr(dlg, "spin_rec_threads"),
          str({k: _rd.get(k) for k in ("max_output_width", "max_duration_s", "watermark_time",
                                       "watermark_text", "copy_path_after_save", "reveal_after_save")}))
    # v1.7.1：录屏音频选项（系统声音 / 麦克风 / 设备下拉 + 刷新按钮）
    _audio_widgets_ok = all(hasattr(dlg, n) for n in (
        "chk_rec_audio_sys", "chk_rec_audio_mic", "cmb_rec_sys_dev", "cmb_rec_mic_dev", "btn_rec_audio_refresh"))
    check("设置面板含录屏音频选项（系统声音/麦克风/设备下拉/刷新）",
          _audio_widgets_ok and dlg.cmb_rec_sys_dev.count() >= 1 and dlg.cmb_rec_mic_dev.count() >= 1
          and bool(_rd.get("audio_system", None)) is True and _rd.get("audio_mic") is False,
          f"sys_devs={dlg.cmb_rec_sys_dev.count()} mic_devs={dlg.cmb_rec_mic_dev.count()} "
          f"sys={_rd.get('audio_system')} mic={_rd.get('audio_mic')}")
    if _audio_widgets_ok:
        dlg.chk_rec_audio_sys.setChecked(False)
        dlg.chk_rec_audio_mic.setChecked(True)
        app.processEvents()
        mic_locked = not dlg.cmb_rec_sys_dev.isEnabled() and dlg.cmb_rec_mic_dev.isEnabled()
        mic_choice = ""
        if dlg.cmb_rec_mic_dev.count() > 1:
            dlg.cmb_rec_mic_dev.setCurrentIndex(1)
            mic_choice = str(dlg.cmb_rec_mic_dev.currentData() or "")
        _rd_audio = dlg.collect().get("record", {})
        check("录屏音频选项交互与 collect 正确",
              mic_locked and _rd_audio.get("audio_system") is False and _rd_audio.get("audio_mic") is True
              and str(_rd_audio.get("audio_system_device", "")) == ""
              and str(_rd_audio.get("audio_mic_device", "")) == mic_choice,
              f"mic_locked={mic_locked} sys={_rd_audio.get('audio_system')} mic={_rd_audio.get('audio_mic')} "
              f"sys_dev={_rd_audio.get('audio_system_device')!r} mic_dev={_rd_audio.get('audio_mic_device')!r}")
        # 刷新按钮可点击且不抛异常
        dlg.btn_rec_audio_refresh.click()
        app.processEvents()
        check("刷新音频设备按钮可用", dlg.cmb_rec_sys_dev.count() >= 1 and dlg.cmb_rec_mic_dev.count() >= 1)
        # 还原控件状态，避免影响后续对话框状态断言
        dlg.chk_rec_audio_sys.setChecked(True)
        dlg.chk_rec_audio_mic.setChecked(False)
    # v1.6.3：日志面板关闭再打开后仍能实时刷新
    from app.logging_setup import log_bus
    dlg.show()
    app.processEvents()
    log_bus.message.emit("v163-log-probe-before-close")
    app.processEvents()
    log_ok1 = "v163-log-probe-before-close" in dlg.txt_log.toPlainText()
    dlg.close()
    app.processEvents()
    dlg.show()
    app.processEvents()
    log_bus.message.emit("v163-log-probe-after-reopen")
    app.processEvents()
    log_ok2 = "v163-log-probe-after-reopen" in dlg.txt_log.toPlainText()
    dlg.close()
    app.processEvents()
    check("设置面板关闭再打开后日志面板重新订阅并刷新", log_ok1 and log_ok2,
          f"before={log_ok1} after={log_ok2}")
    # v1.6.3：离线包下载中禁用全部下载按钮、取消按钮可用且立即反馈
    import app.settings_dialog as sd_mod

    class _FakeOffline(QObject):
        progress = Signal(int, int, str)
        done = Signal(bool, str)

        def __init__(self, _cfg, _jobs):
            super().__init__()
            self.cancelled = False
            self.running = True

        def start(self):
            pass

        def isRunning(self):
            return self.running

        def cancel(self):
            self.cancelled = True
            self.running = False

    _orig_offline_cls = sd_mod._OfflineThread
    sd_mod._OfflineThread = _FakeOffline
    try:
        dlg._offline_start([("pair", "en", "zh")])
        app.processEvents()
        busy_ok = (all(not b.isEnabled() for b in dlg._offline_buttons)
                   and dlg.btn_offline_cancel.isEnabled()
                   and "开始下载" in dlg.lbl_nllb_msg.text())
        dlg._offline_cancel()
        app.processEvents()
        cancel_ok = (dlg._offline_thread.cancelled is True
                     and not dlg.btn_offline_cancel.isEnabled()
                     and "正在取消" in dlg.lbl_nllb_msg.text())
        dlg._on_offline_done(False, "已取消下载")
        app.processEvents()
        restore_ok = (all(b.isEnabled() for b in dlg._offline_buttons)
                      and not dlg.btn_offline_cancel.isEnabled())
        dlg._offline_thread = None
        check("离线包下载中禁用全部下载按钮并保留取消", busy_ok, dlg.lbl_nllb_msg.text())
        check("离线包取消立即禁用取消按钮并提示正在取消", cancel_ok, dlg.lbl_argos_msg.text())
        check("离线包取消完成后恢复全部下载按钮", restore_ok)
    finally:
        sd_mod._OfflineThread = _orig_offline_cls
        dlg._set_offline_busy(False)
    check("设置含选区四边框开关", hasattr(dlg, "chk_show_border") and dlg.chk_show_border.isChecked())
    dlg.chk_show_border.setChecked(False)
    check("设置可关闭四边框", dlg.collect().get("display", {}).get("show_border") is False)
    dlg.chk_show_border.setChecked(True)

    # 工具箱
    tb = ToolboxDialog(cfg, ctrl.clip_store, ctrl.clip_watcher)
    check("工具箱 3 页签", tb.tabs.count() == 3 if hasattr(tb, "tabs") else True)
    # v1.6.3：源=自动检测时点 ⇄ 不能变成同语种
    tb.set_languages("auto", "zh-CN")
    tb._swap_langs()
    check("工具箱 ⇄：auto→zh-CN 互换为 zh-CN→en",
          tb.cmb_src.currentData() == "zh-CN" and tb.cmb_tgt.currentData() == "en",
          f"src={tb.cmb_src.currentData()} tgt={tb.cmb_tgt.currentData()}")
    tb.set_languages("en", "zh-CN")
    tb._swap_langs()
    check("工具箱 ⇄：en→zh-CN 互换为 zh-CN→en",
          tb.cmb_src.currentData() == "zh-CN" and tb.cmb_tgt.currentData() == "en")
    tb.set_languages("auto", "ja")
    tb._swap_langs()
    check("工具箱 ⇄：auto→ja 互换为 ja→zh-CN",
          tb.cmb_src.currentData() == "ja" and tb.cmb_tgt.currentData() == "zh-CN",
          f"src={tb.cmb_src.currentData()} tgt={tb.cmb_tgt.currentData()}")
    tb.set_languages("auto", "zh-CN")

    # 穿透切换
    ctrl.set_passthrough(False)
    ctrl.set_passthrough(True)
    check("穿透模式切换正常", ctrl.overlay.passthrough is True)

    # 文本框历史读写
    ctrl.clip_store.add("hello")
    check("剪贴板历史写入", bool(ctrl.clip_store.items()) and ctrl.clip_store.items()[0].get("text") == "hello")

    # 框选动作条含「翻译 + 录制」一体化按钮
    from app.region_select import _ACTIONS
    labels = [t for _, t, _ in _ACTIONS]
    check("动作条含 翻译 + 录制", any("翻译 + 录制" in t for t in labels), str(labels))

    # 另存为对话框能正常弹出并可取消（取消返回 None → 不录制）
    ctrl.cfg.set("record.ask_save_path", True)

    def _reject_dialog():
        w = QApplication.activeModalWidget()
        if w is not None:
            w.reject()

    QTimer.singleShot(700, _reject_dialog)
    asked = ctrl._ask_record_output()
    check("另存为对话框可弹出且取消返回 None", asked is None, f"result={asked!r}")
    check("默认保存路径为 mp4", ctrl.recorder.suggested_output_path().lower().endswith(".mp4"))

    # 控制条「保存位置…」：选文件夹后设为输出目录并关闭每次另存为
    import app.controller as controller_mod
    _orig_pick = controller_mod.QFileDialog.getExistingDirectory
    try:
        controller_mod.QFileDialog.getExistingDirectory = staticmethod(
            lambda *a, **k: os.path.join(ROOT, "cache", "test_recordings"))
        ctrl.region_bar.btn_dir.click()
    finally:
        controller_mod.QFileDialog.getExistingDirectory = _orig_pick
    check("控制条保存位置按钮",
          os.path.normcase(str(ctrl.cfg.get("record.output_dir", ""))) == os.path.normcase(os.path.join(ROOT, "cache", "test_recordings"))
          and ctrl.cfg.get("record.ask_save_path") is False,
          f"dir={ctrl.cfg.get('record.output_dir')} ask={ctrl.cfg.get('record.ask_save_path')}")

    # 同一框选区域同时翻译 + 录制
    ctrl.cfg.set("record.countdown_s", 0)
    ctrl.cfg.set("record.fps", 10)
    ctrl.cfg.set("record.format", "mp4")
    ctrl.cfg.set("record.ask_save_path", False)
    ctrl.cfg.set("record.output_dir", os.path.join(ROOT, "cache", "test_recordings"))
    # 倒计时阶段交互：暂停按钮应禁用并明确反馈；「录制」变为「取消」可中止倒计时
    import time
    combo_rect = (300, 200, 480, 270)
    ctrl.cfg.set("record.countdown_s", 3)
    cd_ok = ctrl.recorder.start(combo_rect)
    app.processEvents()
    check("倒计时阶段状态同步", cd_ok and ctrl.recorder.phase == "countdown"
          and ctrl.region_bar.btn_record.text() == "■ 取消" and ctrl.region_bar.btn_record.isEnabled()
          and ctrl.region_bar.btn_pause.isEnabled() is False
          and ctrl.act_record_pause.isEnabled() is False,
          f"phase={ctrl.recorder.phase} rec={ctrl.region_bar.btn_record.text()} pause={ctrl.region_bar.btn_pause.isEnabled()}")
    ctrl.region_bar.btn_pause.click()
    app.processEvents()
    check("倒计时阶段点暂停不误触发暂停", ctrl.recorder.paused is False and ctrl.recorder.phase == "countdown")
    ctrl.region_bar.btn_record.click()
    app.processEvents()
    deadline = time.time() + 4.0
    while ctrl.recorder.is_active and time.time() < deadline:
        app.processEvents()
        time.sleep(0.03)
    app.processEvents()
    check("倒计时取消后恢复空闲按钮状态",
          not ctrl.recorder.is_active and ctrl.recorder.phase == "idle"
          and ctrl.region_bar.btn_record.text() == "● 录制" and ctrl.region_bar.btn_record.isEnabled()
          and ctrl.act_record_toggle.isEnabled(),
          f"rec={ctrl.region_bar.btn_record.text()} phase={ctrl.recorder.phase}")
    ctrl.cfg.set("record.countdown_s", 0)
    ctrl.cfg.set("display.show_border", False)
    ctrl.apply_config()
    check("隐藏四边框生效", ctrl.overlay.border_visible is False)
    ctrl._on_region_action("both", combo_rect)
    same_rect = (tuple(ctrl.cfg.get("target.rect") or ()) == combo_rect
                 and ctrl.recorder.last_rect == combo_rect)
    check("翻译 + 录制同一区域", ctrl._running and ctrl.recorder.is_active and same_rect,
          f"running={ctrl._running} rec={ctrl.recorder.is_active} rect={ctrl.cfg.get('target.rect')}")
    check("选区控制条显示并停靠当前选区", ctrl.region_bar.isVisible() and ctrl.region_bar.rect_phys == combo_rect)

    # 控制条：翻译暂停/继续
    ctrl.region_bar.btn_translate.click()
    check("控制条暂停翻译", ctrl._running is False and ctrl.region_bar.btn_translate.text() == "开始翻译")
    ctrl.region_bar.btn_translate.click()
    check("控制条继续翻译", ctrl._running is True and ctrl.region_bar.btn_translate.text() == "暂停翻译")
    # 控制条：隐藏/显示译文
    ctrl.region_bar.btn_visible.click()
    check("控制条隐藏译文", ctrl.overlay.translation_visible is False
          and ctrl.region_bar.btn_visible.text() == "显示译文")
    ctrl.region_bar.btn_visible.click()
    check("控制条显示译文", ctrl.overlay.translation_visible is True
          and ctrl.region_bar.btn_visible.text() == "隐藏译文")
    # 控制条：录制暂停/继续
    ctrl.region_bar.btn_pause.click()
    check("控制条暂停录制", ctrl.recorder.paused is True and ctrl.region_bar.btn_pause.text() == "继续")
    ctrl.region_bar.btn_pause.click()
    check("控制条继续录制", ctrl.recorder.paused is False and ctrl.region_bar.btn_pause.text() == "暂停")
    check("录制时停止按钮与位置按钮状态", ctrl.region_bar.btn_record.text() == "■ 停止"
          and ctrl.region_bar.btn_dir.isEnabled() is False)
    saved_dir = str(ctrl.cfg.get("record.output_dir", ""))
    ctrl._bar_pick_record_dir()  # 录制中调用应被拦截，不弹目录选择框
    check("录制中保存位置按钮逻辑受保护", str(ctrl.cfg.get("record.output_dir", "")) == saved_dir)

    check("隐藏四边框时录制无红框", ctrl.recorder.border.isVisible() is False)
    ctrl.cfg.set("display.show_border", True)
    ctrl.apply_config()
    check("录制中恢复显示四边框", ctrl.overlay.border_visible is True and ctrl.recorder.border.isVisible() is True)
    check("录制中边框拖拽手柄隐藏", ctrl.border_grips.is_shown is False)

    # 交互模式工具栏：包含「穿透」按钮，且按钮都在悬浮窗范围内可点击
    from app.qt_widgets import SingleClickButton
    ctrl.set_passthrough(False)
    app.processEvents()
    bar_texts = [b.text() for b in ctrl.overlay._btns]
    check("交互模式工具栏含穿透/框选/隐藏译文/设置/退出",
          bar_texts == ["框选", "隐藏译文", "穿透", "设置", "退出"]
          and all(b.isVisible() for b in ctrl.overlay._btns), str(bar_texts))
    hide_btn = next(b for b in ctrl.overlay._btns if "译文" in b.text())
    hide_btn.click()
    app.processEvents()
    check("悬浮窗工具栏「隐藏译文」点击后变为「显示译文」",
          ctrl.overlay.translation_visible is False
          and hide_btn.text() == "显示译文"
          and ctrl.region_bar.btn_visible.text() == "显示译文",
          f"btn={hide_btn.text()} bar={ctrl.region_bar.btn_visible.text()}")
    hide_btn.click()
    app.processEvents()
    check("悬浮窗工具栏「显示译文」点回后恢复「隐藏译文」",
          ctrl.overlay.translation_visible is True and hide_btn.text() == "隐藏译文"
          and ctrl.region_bar.btn_visible.text() == "隐藏译文")
    ov = ctrl.overlay.geometry()
    check("交互模式工具栏按钮均在悬浮窗范围内且防双击",
          all(0 <= b.x() and 0 <= b.y() and b.x() + b.width() <= ov.width()
              and b.y() + b.height() <= ov.height() for b in ctrl.overlay._btns)
          and all(isinstance(b, SingleClickButton) for b in ctrl.overlay._btns),
          str([(b.text(), b.x(), b.y(), b.width()) for b in ctrl.overlay._btns]))
    pass_btn = next(b for b in ctrl.overlay._btns if b.text() == "穿透")
    pass_btn.click()
    app.processEvents()
    check("悬浮窗「穿透」按钮切回鼠标穿透",
          ctrl.overlay.passthrough is True and ctrl.act_pass.isChecked())

    # 控制条：宽度不超出选区左右边框、显示在下边框外围、含截图按钮、可折叠
    from app.overlay import logical_geometry
    geo0, _ = logical_geometry(combo_rect)
    bg0 = ctrl.region_bar.geometry()
    check("控制条不超出选区左右边框且位于下边框外围",
          bg0.left() >= geo0.left() and bg0.right() <= geo0.right()
          and bg0.top() >= geo0.bottom() + 1,
          f"bar=({bg0.x()},{bg0.y()},{bg0.width()},{bg0.height()}) geo={geo0.x()},{geo0.y()},{geo0.width()},{geo0.height()}")
    check("控制条含截图按钮且展开时可见",
          hasattr(ctrl.region_bar, "btn_shot") and ctrl.region_bar.btn_shot.isVisible())
    w_exp = ctrl.region_bar.width()
    ctrl.region_bar.btn_fold.click()
    app.processEvents()
    bgc = ctrl.region_bar.geometry()
    check("控制条可折叠且折叠后不超出左右边框",
          ctrl.region_bar.collapsed and ctrl.region_bar.width() < w_exp
          and bgc.left() >= geo0.left() and bgc.right() <= geo0.right()
          and bgc.top() >= geo0.bottom() + 1,
          f"collapsed=({bgc.x()},{bgc.y()},{bgc.width()},{bgc.height()})")
    check("折叠按钮在录制中显示录制标识", ctrl.region_bar.btn_fold.text().startswith("●"),
          ctrl.region_bar.btn_fold.text())
    ctrl.region_bar.btn_fold.click()
    app.processEvents()
    check("控制条可重新展开", (not ctrl.region_bar.collapsed)
          and ctrl.region_bar.width() == w_exp)
    check("折叠状态已写入配置", ctrl.cfg.get("display.bar_collapsed") is False)
    # v1.6.3：界面隐藏期间（框选/调整选区）录制状态变化不能把已折叠控制条重新冒出来
    ctrl.region_bar.btn_fold.click()
    app.processEvents()
    _sess0 = ctrl._primary()
    _sess0.set_ui_hidden(True)
    app.processEvents()
    ctrl.region_bar.set_record_state(False, False, "idle")
    app.processEvents()
    hidden_ok = not ctrl.region_bar.isVisible()
    _sess0.set_ui_hidden(False)
    ctrl._sync_bar_state()
    app.processEvents()
    restored_ok = (ctrl.region_bar.isVisible() and ctrl.region_bar.collapsed
                   and ctrl.region_bar.btn_fold.text().startswith("●"))
    check("界面隐藏时后台录制状态变化不会让折叠控制条重新显示", hidden_ok and restored_ok,
          f"hidden={hidden_ok} restored={restored_ok} fold={ctrl.region_bar.btn_fold.text()}")
    ctrl.region_bar.btn_fold.click()
    app.processEvents()
    check("折叠控制条可重新展开恢复正常态", not ctrl.region_bar.collapsed)
    check("控制条与悬浮窗按钮均为单次点击控件",
          all(isinstance(b, SingleClickButton) for b in
              (ctrl.region_bar.btn_translate, ctrl.region_bar.btn_visible,
               ctrl.region_bar.btn_record, ctrl.region_bar.btn_pause,
               ctrl.region_bar.btn_shot, ctrl.region_bar.btn_dir,
               ctrl.region_bar.btn_files, ctrl.region_bar.btn_border,
               ctrl.region_bar.btn_adjust, ctrl.region_bar.btn_fold)))
    check("控制条功能按键均为透明背景样式",
          all("background:transparent" in b.styleSheet() for b in
              (ctrl.region_bar.btn_translate, ctrl.region_bar.btn_visible,
               ctrl.region_bar.btn_record, ctrl.region_bar.btn_pause,
               ctrl.region_bar.btn_shot, ctrl.region_bar.btn_dir,
               ctrl.region_bar.btn_files, ctrl.region_bar.btn_border,
               ctrl.region_bar.btn_adjust, ctrl.region_bar.btn_fold)),
          str([b.styleSheet()[:60] for b in (ctrl.region_bar.btn_translate, ctrl.region_bar.btn_record)]))
    check("控制条含隐藏/显示边框按钮（默认显示边框）",
          hasattr(ctrl.region_bar, "btn_border") and ctrl.region_bar.btn_border.isVisible()
          and ctrl.region_bar.btn_border.text() == "隐藏边框"
          and ctrl._primary().border_visible is True and ctrl.overlay.border_visible is True,
          ctrl.region_bar.btn_border.text())
    check("控制条含「文件」按钮且展开时可见",
          hasattr(ctrl.region_bar, "btn_files") and ctrl.region_bar.btn_files.isVisible()
          and ctrl.region_bar.btn_files.text() == "文件", ctrl.region_bar.btn_files.text())
    import app.recorder_ui as _ru
    _open_calls = []
    _orig_startfile = getattr(_ru.os, "startfile", None)
    if _orig_startfile is not None:
        _ru.os.startfile = lambda p: _open_calls.append(str(p))
    try:
        ctrl.region_bar.btn_files.click()
        app.processEvents()
    finally:
        if _orig_startfile is not None:
            _ru.os.startfile = _orig_startfile
    check("控制条「文件」按钮直接打开录制/截图保存文件夹",
          _open_calls == [ctrl.recorder.output_dir()],
          f"calls={_open_calls} dir={ctrl.recorder.output_dir()}")

    def stop_rec():
        # 录制 2 秒后按 F9 停止：只停录制，翻译保持运行
        ctrl.toggle_recording()
        if ctrl.recorder.is_active:
            check("停止录制进入保存中并禁用重复点击",
                  ctrl.recorder.phase == "saving"
                  and ctrl.region_bar.btn_record.text() == "保存中…"
                  and ctrl.region_bar.btn_record.isEnabled() is False
                  and ctrl.region_bar.btn_pause.isEnabled() is False
                  and ctrl.act_record_toggle.isEnabled() is False,
                  f"phase={ctrl.recorder.phase} btn={ctrl.region_bar.btn_record.text()}")
            # 保存中再次触发暂停/停止应安全无副作用
            ctrl.recorder.toggle_pause()
            ctrl.toggle_recording()
        check("停止录制不影响翻译", ctrl._running is True)

    def finish():
        dlg.close()
        tb.close()
        ctrl.quit()

    def run_adjust_tests():
        from app.overlay import logical_geometry
        if ctrl.recorder.is_active:
            QTimer.singleShot(200, run_adjust_tests)
            return
        # 控制条进入「调整选区」：拖动框内移动 + 拖动右下角放大
        ctrl.region_bar.btn_adjust.click()
        adj = ctrl._adjuster
        win = adj.window if adj is not None else None
        check("控制条进入调整选区", adj is not None and win is not None)
        if adj is None or win is None:
            finish()
            return
        lr = win._local_rectf()
        center = QPointF(lr.center())
        win._begin_drag(center)
        win._drag_to(QPointF(center.x() + 30, center.y() + 20))
        win._end_drag()
        lr2 = win._local_rectf()
        corner = QPointF(lr2.right(), lr2.bottom())
        win._begin_drag(corner)
        win._drag_to(QPointF(corner.x() + 50, corner.y() + 40))
        win._end_drag()
        expected = tuple(adj.rect_phys)
        check("拖动可移动并改变选区大小", expected != tuple(combo_rect)
              and expected[2] > combo_rect[2] and expected[3] > combo_rect[3], str(expected))
        win.accept_current()
        app.processEvents()
        check("调整选区生效并同步翻译与控制条",
              tuple(ctrl.cfg.get("target.rect") or ()) == expected
              and ctrl.region_bar.rect_phys == expected
              and ctrl.overlay.isVisible(),
              f"target={ctrl.cfg.get('target.rect')} bar={ctrl.region_bar.rect_phys}")

        # 再次调整后取消：保持原选区
        ctrl.start_region_adjust()
        adj2 = ctrl._adjuster
        win2 = adj2.window if adj2 is not None else None
        check("可再次进入调整选区", adj2 is not None and win2 is not None)
        if win2 is not None:
            lr3 = win2._local_rectf()
            c2 = QPointF(lr3.center())
            win2._begin_drag(c2)
            win2._drag_to(QPointF(c2.x() + 40, c2.y() + 25))
            win2._end_drag()
            win2.cancel_current()
            app.processEvents()
        check("取消调整保持原选区",
              tuple(ctrl.cfg.get("target.rect") or ()) == expected
              and ctrl.region_bar.rect_phys == expected
              and ctrl.overlay.isVisible(),
              f"target={ctrl.cfg.get('target.rect')} bar={ctrl.region_bar.rect_phys}")

        # 直接拖动选区边框：拖「移动」标签移动，拖右下角缩放
        g = ctrl.border_grips
        check("停止录制后选区边框拖拽手柄出现", g.is_shown and g.rect_phys == expected)
        g._begin_drag("move", None, (expected[0] + 100, expected[1] + 100))
        g._drag_to((expected[0] + 120, expected[1] + 115))
        g._end_drag()
        app.processEvents()
        moved = (expected[0] + 20, expected[1] + 15, expected[2], expected[3])
        check("直接拖动边框「移动」标签可移动选区",
              tuple(ctrl.cfg.get("target.rect") or ()) == moved
              and ctrl.region_bar.rect_phys == moved
              and g.rect_phys == moved
              and ctrl.overlay.geometry() == logical_geometry(moved)[0],
              f"moved={moved} target={ctrl.cfg.get('target.rect')} bar={ctrl.region_bar.rect_phys}")

        g._begin_drag("se", None, (500, 500))
        g._drag_to((540, 530))
        g._end_drag()
        app.processEvents()
        resized = (moved[0], moved[1], moved[2] + 40, moved[3] + 30)
        check("直接拖动边框右下角可缩放选区",
              tuple(ctrl.cfg.get("target.rect") or ()) == resized
              and ctrl.region_bar.rect_phys == resized
              and g.rect_phys == resized,
              f"resized={resized} target={ctrl.cfg.get('target.rect')} bar={ctrl.region_bar.rect_phys}")
        geo1, _ = logical_geometry(resized)
        bg1 = ctrl.region_bar.geometry()
        check("直接调整后控制条仍不超出左右边框且位于下边框外围",
              bg1.left() >= geo1.left() and bg1.right() <= geo1.right()
              and bg1.top() >= geo1.bottom() + 1,
              f"bar=({bg1.x()},{bg1.y()},{bg1.width()},{bg1.height()})")

        # 控制条「截图」按钮：PNG 保存到与录制相同的文件夹
        out_dir = ctrl.recorder.output_dir()
        os.makedirs(out_dir, exist_ok=True)
        before_files = set(os.listdir(out_dir))
        ctrl.region_bar.btn_shot.click()
        app.processEvents()
        new_files = [f for f in (set(os.listdir(out_dir)) - before_files)
                     if f.startswith("shot_") and f.lower().endswith(".png")]
        shot_ok = False
        if len(new_files) == 1:
            try:
                from PIL import Image
                with Image.open(os.path.join(out_dir, new_files[0])) as im:
                    shot_ok = im.width == resized[2] and im.height == resized[3]
            except Exception:
                shot_ok = False
        check("控制条截图按钮保存 PNG 到录像保存目录",
              len(new_files) == 1 and shot_ok,
              f"new={new_files} dir={out_dir}")
        for fn in new_files:
            try:
                os.remove(os.path.join(out_dir, fn))
            except Exception:
                pass

        # ---------------- 跨屏幕（多显示器）用例 ----------------
        import ctypes
        from app import win32util
        from app.overlay import logical_geometry, qt_screen_for_monitor
        mons = win32util.monitors(force=True)
        primary = win32util.monitor_for_point(0, 0)
        mon2 = next((m for m in mons
                     if primary is not None and m.device != primary.device and m.width >= 640), None)
        if mon2 is not None:
            cur = tuple(ctrl.cfg.get("target.rect") or ())
            target = (int(mon2.left) + 300, int(mon2.top) + 260, cur[2], cur[3])
            g = ctrl.border_grips
            sc = (cur[0] + 20, cur[1] + 20)
            g._begin_drag("move", None, sc)
            g._drag_to((sc[0] + target[0] - cur[0], sc[1] + target[1] - cur[1]))
            g._end_drag()
            app.processEvents()
            screen2 = qt_screen_for_monitor(mon2)
            screen2_name = screen2.name() if screen2 is not None else ""
            geo2, _ = logical_geometry(target)
            bg2 = ctrl.region_bar.geometry()
            check("直接拖边框可把选区移动到第二块屏幕",
                  tuple(ctrl.cfg.get("target.rect") or ()) == target
                  and g.rect_phys == target and ctrl.region_bar.rect_phys == target
                  and ctrl.overlay.geometry() == geo2 and ctrl.overlay.isVisible(),
                  f"target={ctrl.cfg.get('target.rect')} overlay={ctrl.overlay.geometry()} exp={geo2}")
            bar_scr = QGuiApplication.screenAt(bg2.center())
            check("副屏上的悬浮窗/控制条映射到第二块屏幕且不越界",
                  bar_scr is not None and bar_scr.name() == screen2_name
                  and bg2.left() >= geo2.left() and bg2.right() <= geo2.right()
                  and bg2.top() >= geo2.bottom() + 1
                  and geo2.left() >= mon2.left,
                  f"bar={bg2} geo={geo2} screen={bar_scr.name() if bar_scr else None} exp={screen2_name}")

            # 调整选区：在副屏上进入，拖动跨回主屏
            ctrl.start_region_adjust()
            adj3 = ctrl._adjuster
            win3 = adj3.window if adj3 is not None else None
            lr_ok = bool(win3 is not None and abs(win3._local_rectf().left() - target[0]) <= 2)
            check("副屏选区可进入调整模式且遮罩覆盖全部屏幕",
                  win3 is not None and win3._vgeo.width() >= mon2.left + mon2.width and lr_ok,
                  f"lr={win3._local_rectf() if win3 else None} vgeo={win3._vgeo if win3 else None}")
            if win3 is not None:
                lr = win3._local_rectf()
                c3 = QPointF(lr.center())
                win3._begin_drag(c3)
                win3._drag_to(QPointF(c3.x() + (120 - target[0]), c3.y() + (160 - target[1])))
                win3._end_drag()
                moved2 = tuple(adj3.rect_phys or ())
                win3.accept_current()
                app.processEvents()
                exp2 = (120, 160, target[2], target[3])
                geo3, _ = logical_geometry(exp2)
                bg3 = ctrl.region_bar.geometry()
                check("调整选区可跨屏幕从副屏拖回主屏",
                      moved2 == exp2 and tuple(ctrl.cfg.get("target.rect") or ()) == exp2
                      and ctrl.overlay.geometry() == geo3
                      and bg3.left() >= geo3.left() and bg3.right() <= geo3.right()
                      and bg3.top() >= geo3.bottom() + 1,
                      f"moved={moved2} cfg={ctrl.cfg.get('target.rect')} bar={bg3}")

            # 框选：从主屏直接拖到副屏，动作条出现在选区所在屏幕
            from app.region_select import RegionSelector
            sel = RegionSelector()
            got = []
            sel.chosen.connect(lambda a, r: got.append((a, r)))
            sel.start()
            app.processEvents()
            if sel._windows:
                w_src = next((w for w in sel._windows if w._contains_phys_point(100, 100)),
                             sel._windows[0])
                phys0 = (int(mon2.left) - 150, 400)
                end_pt = (int(mon2.left) + 500, 800)
                w_src._phys0 = phys0
                ctypes.windll.user32.SetCursorPos(int(end_pt[0]), int(end_pt[1]))
                app.processEvents()
                w_src._finish_from_points()
                app.processEvents()
                exp_sel = (phys0[0], phys0[1], end_pt[0] - phys0[0], end_pt[1] - phys0[1])
                bar_sel = sel.action_bar
                bar_ok = bool(bar_sel is not None and bar_sel.isVisible())
                bar_scr2 = QGuiApplication.screenAt(bar_sel.geometry().center()) if bar_ok else None
                check("框选可从主屏直接拖到第二块屏幕并弹出动作条",
                      bar_ok and sel._pending_rect == exp_sel
                      and bar_scr2 is not None and bar_scr2.name() == screen2_name
                      and screen2.availableGeometry().contains(bar_sel.geometry()),
                      f"pending={sel._pending_rect} exp={exp_sel} bar={bar_sel.geometry() if bar_ok else None}")
                # v1.7.2：框选遮罩与动作条设置 WDA_EXCLUDEFROMCAPTURE，旧选区录制中再框选不会把遮罩录进去
                _aff_val = ctypes.c_ulong(0)
                def _win_aff(hwnd):
                    _ok_a = ctypes.windll.user32.GetWindowDisplayAffinity(
                        ctypes.c_void_p(int(hwnd)), ctypes.byref(_aff_val))
                    return int(_aff_val.value) if _ok_a else 0
                _wda_sel = all(_win_aff(w.winId()) == 0x11 for w in sel._windows)
                _wda_bar = _win_aff(bar_sel.winId()) == 0x11 if bar_ok else False
                check("框选遮罩/动作条从截图中排除（不污染正在录制的选区）",
                      _wda_sel and _wda_bar, f"windows={len(sel._windows)} sel={_wda_sel} bar={_wda_bar}")
                sel.confirm_action("record")
                app.processEvents()
                check("跨屏框选确认后返回完整物理矩形",
                      bool(got) and got[0][0] == "record" and tuple(got[0][1]) == exp_sel, str(got))
            ctypes.windll.user32.SetCursorPos(80, 80)
        else:
            print("  [SKIP] 当前只有一块显示器，跳过跨屏用例")

        # ---------------- 多选区独立运行（v1.6.0）用例 ----------------
        def wait_until(cond, timeout=8.0, step=0.04):
            t_end = time.time() + timeout
            while time.time() < t_end:
                app.processEvents()
                if cond():
                    return True
                time.sleep(step)
            app.processEvents()
            return bool(cond())

        # 1) 右上角退出按钮：点击只退出当前选区，不退出程序
        old_sess = ctrl._primary()
        old_exit = ctrl.exit_button
        old_geo, _ = logical_geometry(tuple(old_sess.rect))
        eg = old_exit.geometry()
        exit_near_tr = (old_exit.isVisible()
                        and old_geo.right() - 36 <= eg.center().x() <= old_geo.right() + 36
                        and (eg.bottom() <= old_geo.top() + 6 or eg.top() <= old_geo.top() + 6))
        check("选区右上角有独立退出按钮", exit_near_tr, f"exit={eg} geo={old_geo}")
        old_exit.click()
        app.processEvents()
        wait_until(lambda: ctrl.session_count() == 0, 1.5)
        check("右上角退出按钮只关闭当前选区（程序不退出）",
              ctrl.session_count() == 0 and not old_sess.has_region
              and ctrl.cfg.get("target.rect") is None,
              f"count={ctrl.session_count()} target={ctrl.cfg.get('target.rect')}")

        # 2) 打开 3 个独立选区：布局不重叠，各自有悬浮窗/控制条/退出按钮且都开始翻译
        out_dir_multi = os.path.join(ROOT, "cache", "test_recordings")
        os.makedirs(out_dir_multi, exist_ok=True)
        ctrl.cfg.set("record.ask_save_path", False)
        ctrl.cfg.set("record.countdown_s", 0)
        ctrl.cfg.set("record.fps", 10)
        ctrl.cfg.set("record.format", "mp4")
        ctrl.cfg.set("record.output_dir", out_dir_multi)
        # 故意设置 start_translate=True（模拟旧版本配置），验证一键开启仍不会自动开始翻译
        ctrl.cfg.set("multi.start_translate", True)
        ctrl.cfg.set("capture.interval_ms", 800)
        ctrl.open_multiple_regions(3)
        app.processEvents()
        regs = ctrl._region_sessions()
        check("一键开启 3 个独立选区（默认全部暂停，不自动开始翻译）",
              len(regs) == 3 and all(not s.running for s in regs)
              and len({id(s.overlay) for s in regs}) == 3
              and len({id(s.worker) for s in regs}) == 3
              and len({id(s.recorder) for s in regs}) == 3,
              f"count={len(regs)} running={[s.running for s in regs]}")
        rects3 = [tuple(int(v) for v in s.rect) for s in regs]
        pair_overlap = False
        for i in range(len(rects3)):
            for j in range(i + 1, len(rects3)):
                if ctrl._overlap_area(rects3[i], rects3[j]) > 0:
                    pair_overlap = True
        check("一键开启的 3 个选区互不重叠", len(set(rects3)) == 3 and not pair_overlap, str(rects3))
        all_chrome = True
        all_exit_tr = True
        all_exit_clickable = True
        from app import win32util
        for s in regs:
            s_geo, _ = logical_geometry(tuple(s.rect))
            se = s.exit_btn.geometry()
            all_chrome = all_chrome and s.overlay.isVisible() and s.bar.isVisible() and s.exit_btn.isVisible()
            all_exit_tr = all_exit_tr and (
                s_geo.right() - 36 <= se.center().x() <= s_geo.right() + 36
                and (se.bottom() <= s_geo.top() + 6 or se.top() <= s_geo.top() + 6))
            if s.exit_btn.isVisible():
                ex_style = win32util._get_long(int(s.exit_btn.winId()), win32util.GWL_EXSTYLE)
                all_exit_clickable = all_exit_clickable and not (ex_style & win32util.WS_EX_TRANSPARENT)
        check("每个选区各自有悬浮窗/控制条/右上角退出按钮（穿透模式下仍可点击）",
              all_chrome and all_exit_tr and all_exit_clickable,
              f"chrome={all_chrome} tr={all_exit_tr} clickable={all_exit_clickable}")
        # 每个选区的控制条都不超出自己左右边框，且位于本选区下边框外围
        bars_ok = all(
            logical_geometry(tuple(s.rect))[0].left() <= s.bar.geometry().left()
            and s.bar.geometry().right() <= logical_geometry(tuple(s.rect))[0].right()
            and s.bar.geometry().top() >= logical_geometry(tuple(s.rect))[0].bottom() + 1
            for s in regs)
        check("多选区各自的控制条都停靠在自己选区下方且不越界", bars_ok,
              str([tuple(s.bar.geometry().getRect()) for s in regs]))

        # 3) 功能互不影响：暂停/隐藏 B 不影响 A、C
        sA, sB, sC = regs[0], regs[1], regs[2]
        # 控制条「收起 / 展开」只影响当前选区：A 收起时 B、C 保持展开
        sA.bar.btn_fold.click()
        app.processEvents()
        check("控制条「收起」只影响当前选区（A 收起，B/C 保持展开）",
              sA.bar.collapsed and not sB.bar.collapsed and not sC.bar.collapsed
              and sA.bar.width() < sB.bar.width(),
              f"A={sA.bar.collapsed}/{sA.bar.width()} B={sB.bar.collapsed}/{sB.bar.width()} C={sC.bar.collapsed}/{sC.bar.width()}")
        sA.bar.btn_fold.click()
        app.processEvents()
        check("A 控制条可单独重新展开（B/C 不受影响）",
              not sA.bar.collapsed and not sB.bar.collapsed and not sC.bar.collapsed)
        # 控制条「隐藏边框 / 显示边框」只影响当前选区
        check("每个选区控制条都带隐藏/显示边框按钮与「文件」按钮",
              all(hasattr(s.bar, "btn_border") and s.bar.btn_border.text() == "隐藏边框"
                  and hasattr(s.bar, "btn_files") and s.bar.btn_files.isVisible()
                  and s.bar.btn_files.text() == "文件" for s in regs))
        _orig_exit_a = sA.exit_btn.isVisible()
        sA.bar.btn_border.click()
        app.processEvents()
        check("控制条隐藏边框只影响当前选区 A（A 隐藏虚线框/手柄/右上角退出键，B/C 仍显示）",
              (not sA.border_visible) and (not sA.overlay.border_visible)
              and (not sA.grips.is_shown) and sA.bar.btn_border.text() == "显示边框"
              and (not sA.exit_btn.isVisible())
              and sB.border_visible and sB.overlay.border_visible and sB.exit_btn.isVisible()
              and sC.border_visible and sC.overlay.border_visible and sC.exit_btn.isVisible(),
              f"A={sA.border_visible}/{sA.bar.btn_border.text()}/exit={sA.exit_btn.isVisible()} B={sB.border_visible} C={sC.border_visible}")
        sA.bar.btn_border.click()
        app.processEvents()
        check("再次点边框按钮恢复 A 的四边框与右上角退出键",
              sA.border_visible and sA.overlay.border_visible and sA.grips.is_shown
              and sA.bar.btn_border.text() == "隐藏边框" and sA.exit_btn.isVisible(),
              f"A={sA.border_visible} grips={sA.grips.is_shown} exit={sA.exit_btn.isVisible()}")
        # 手动让 A、B、C 各自开始翻译，再验证暂停/隐藏 B 不影响 A、C
        for _s in (sA, sB, sC):
            _s.bar.btn_translate.click()
        app.processEvents()
        check("手动点各选区「开始翻译」后各自独立运行",
              sA.running and sB.running and sC.running,
              f"A={sA.running} B={sB.running} C={sC.running}")
        sB.bar.btn_translate.click()
        app.processEvents()
        check("暂停选区 B 翻译不影响 A、C",
              sA.running and sC.running and not sB.running,
              f"A={sA.running} B={sB.running} C={sC.running}")
        sB.bar.btn_visible.click()
        app.processEvents()
        check("隐藏选区 B 译文不影响 A、C",
              sB.overlay.translation_visible is False
              and sA.overlay.translation_visible is True
              and sC.overlay.translation_visible is True)
        sB.bar.btn_visible.click()
        app.processEvents()
        # v1.6.3：暂停翻译后，工作线程尚未完成的旧帧不能把译文重新画出来
        sB.overlay.clear_blocks()
        sB.worker.blocks_ready.emit([{"text": "stale", "translation": "旧帧译文",
                                      "x": 0, "y": 0, "w": 20, "h": 10}])
        app.processEvents()
        check("暂停翻译后工作线程迟到的旧帧不会重新显示",
              len(sB.overlay._blocks) == 0, f"blocks={sB.overlay._blocks}")

        # 只录制选区 B，然后点选区 B 自己的右上角 ✕：自动停止保存，A、C 继续翻译
        before_files = set(os.listdir(out_dir_multi))
        sB.bar.btn_record.click()
        app.processEvents()
        rec_started = wait_until(lambda: sB.recorder.is_active and sB.recorder.phase == "recording", 2.5)
        check("选区 B 独立开始录制，A、C 不受影响",
              rec_started and sB.recorder.is_active
              and not sA.recorder.is_active and not sC.recorder.is_active,
              f"phaseB={sB.recorder.phase} A={sA.recorder.is_active} C={sC.recorder.is_active}")
        # 让 B 录一小段，验证退出时保存的是 B 自己的文件
        t_wait = time.time() + 0.55
        while time.time() < t_wait:
            app.processEvents()
            time.sleep(0.03)
        sB.exit_btn.click()
        app.processEvents()
        closed_b = wait_until(lambda: (sB not in ctrl._sessions and not ctrl._closing_sessions), 8.0)
        new_mp4 = [f for f in (set(os.listdir(out_dir_multi)) - before_files)
                   if f.startswith("rec_") and f.lower().endswith(".mp4")]
        mp4_ok = bool(new_mp4) and os.path.getsize(os.path.join(out_dir_multi, new_mp4[0])) > 0
        check("选区右上角退出按钮关闭 B 并自动保存其录制文件",
              closed_b and mp4_ok, f"closed={closed_b} new={new_mp4}")
        check("退出选区 B 不影响选区 A、C 继续运行",
              ctrl.session_count() == 2 and sA in ctrl._sessions and sC in ctrl._sessions
              and sA.running and sC.running
              and sA.overlay.isVisible() and sC.overlay.isVisible()
              and sA.exit_btn.isVisible() and sC.exit_btn.isVisible(),
              f"count={ctrl.session_count()} A={sA.running} C={sC.running}")
        for fn in new_mp4:
            try:
                os.remove(os.path.join(out_dir_multi, fn))
            except Exception:
                pass

        # 关闭全部选区后回到 0 个选区，托盘程序仍在
        ctrl.close_all_regions()
        wait_until(lambda: ctrl.session_count() == 0 and not ctrl._closing_sessions, 3.0)
        check("关闭全部选区后不影响托盘程序",
              ctrl.session_count() == 0 and ctrl.tray.isVisible(), f"count={ctrl.session_count()}")

        # 4) 设置面板「多区域（多开）」页签：一键开启按钮 3/5/6 + 自定义数量
        ctrl.cfg.set("multi.start_translate", False)
        ctrl.cfg.set("record.ask_save_path", False)
        ctrl.cfg.set("record.output_dir", out_dir_multi)
        ctrl.open_settings(tab_key="multi")
        app.processEvents()
        sd = ctrl._settings
        tabs_labels = [sd.tabs.tabText(i) for i in range(sd.tabs.count())]
        check("设置面板含「多区域（多开）」页签和一键开启 3/5/6 按钮",
              sd is not None and any("多区域" in t for t in tabs_labels)
              and hasattr(sd, "btn_multi_3") and hasattr(sd, "btn_multi_5")
              and hasattr(sd, "btn_multi_6")
              and sd.tabs.currentIndex() == 5,
              str(tabs_labels))
        # 点设置里的「一键开启 3 个区域」→ 应用设置、隐藏设置窗、打开 3 个选区
        sd.btn_multi_3.click()
        app.processEvents()
        check("设置面板一键开启 3 个选区按钮生效",
              ctrl.session_count() == 3 and not sd.isVisible()
              and sd.lbl_region_count.text().startswith("当前已打开 3"),
              f"count={ctrl.session_count()} label={sd.lbl_region_count.text()}")
        ctrl.close_all_regions()
        wait_until(lambda: ctrl.session_count() == 0 and not ctrl._closing_sessions, 3.0)

        # 5) 5 个 / 6 个一键开启数量与自定义数量
        ctrl.open_multiple_regions(5)
        app.processEvents()
        regs5 = ctrl._region_sessions()
        r5 = [tuple(int(v) for v in s.rect) for s in regs5]
        overlap5 = any(ctrl._overlap_area(r5[i], r5[j]) > 0
                       for i in range(len(r5)) for j in range(i + 1, len(r5)))
        check("一键开启 5 个独立选区（不重叠、各带退出按钮）",
              len(regs5) == 5 and not overlap5 and all(s.exit_btn.isVisible() for s in regs5),
              f"count={len(regs5)} overlap={overlap5}")
        # 已有 5 个「一键开启」的自动选区时再开到 6 个：原选区按 6 宫格重排并补足，仍然互不重叠
        ctrl.open_multiple_regions(6)
        app.processEvents()
        regs6 = ctrl._region_sessions()
        r6 = [tuple(int(v) for v in s.rect) for s in regs6]
        overlap6 = any(ctrl._overlap_area(r6[i], r6[j]) > 0
                       for i in range(len(r6)) for j in range(i + 1, len(r6)))
        check("一键开启 6 个独立选区（由 5 个自动重排补足、不重叠、不重复）",
              len(regs6) == 6 and not overlap6 and len(set(r6)) == 6
              and all(s.exit_btn.isVisible() for s in regs6),
              f"count={len(regs6)} overlap={overlap6}")
        # 已打开 6 个时再次点 3 个：不重复叠加
        ctrl.open_multiple_regions(3)
        app.processEvents()
        check("已打开数量达到目标时不重复叠加选区",
              ctrl.session_count() == 6 and len({tuple(s.rect) for s in ctrl._region_sessions()}) == 6)
        ctrl.close_all_regions()
        wait_until(lambda: ctrl.session_count() == 0 and not ctrl._closing_sessions, 3.0)

        # 5b) 有选区正在录制时再「一键开启更多」：不能把录制中的选区重排挪位
        ctrl.cfg.set("multi.start_translate", False)
        ctrl.cfg.set("record.ask_save_path", False)
        ctrl.cfg.set("record.output_dir", out_dir_multi)
        ctrl.open_multiple_regions(5)
        app.processEvents()
        regs5r = ctrl._region_sessions()
        rec_target = regs5r[0]
        before_rect = tuple(rec_target.rect)
        before_rec_files = set(os.listdir(out_dir_multi))
        rec_target.bar.btn_record.click()
        app.processEvents()
        rec_running = wait_until(lambda: rec_target.recorder.phase == "recording", 2.5)
        t_wait = time.time() + 0.5
        while time.time() < t_wait:
            app.processEvents()
            time.sleep(0.03)
        ctrl.open_multiple_regions(8)
        app.processEvents()
        now_regs = ctrl._region_sessions()
        others = [s for s in now_regs if s is not rec_target]
        no_overlap = all(ctrl._overlap_area(before_rect, tuple(s.rect)) == 0 for s in others)
        check("任一选区录制中一键开启更多不会重排/覆盖录制中的选区",
              rec_running and tuple(rec_target.rect) == before_rect
              and rec_target.recorder.is_active and rec_target.bar.isVisible()
              and no_overlap,
              f"running={rec_running} rect={rec_target.rect} before={before_rect} others={[s.rect for s in others]}")
        if rec_target.recorder.is_active:
            rec_target.bar.btn_record.click()
        rec_stopped = wait_until(lambda: not rec_target.recorder.is_active, 10.0)
        new_rec = [f for f in (set(os.listdir(out_dir_multi)) - before_rec_files)
                   if f.startswith("rec_")]
        for fn in new_rec:
            try:
                os.remove(os.path.join(out_dir_multi, fn))
            except Exception:
                pass
        ctrl.close_all_regions()
        wait_until(lambda: ctrl.session_count() == 0 and not ctrl._closing_sessions, 3.0)
        check("录制选区停止后仍可正常关闭全部选区", rec_stopped and ctrl.session_count() == 0,
              f"stopped={rec_stopped} count={ctrl.session_count()}")

        # 6) 常驻会话（第一个选区）正在录制时点右上角 ✕：能收尾保存并复位，之后还能继续一键开启
        ctrl.cfg.set("multi.start_translate", False)
        ctrl.cfg.set("record.ask_save_path", False)
        ctrl.cfg.set("record.output_dir", out_dir_multi)
        ctrl.open_multiple_regions(2)
        app.processEvents()
        regs2 = ctrl._region_sessions()
        first = regs2[0]
        before2 = set(os.listdir(out_dir_multi))
        first.bar.btn_record.click()
        app.processEvents()
        rec2 = wait_until(lambda: first.recorder.is_active and first.recorder.phase == "recording", 2.5)
        t_wait = time.time() + 0.4
        while time.time() < t_wait:
            app.processEvents()
            time.sleep(0.03)
        first.exit_btn.click()
        app.processEvents()
        reset_ok = wait_until(lambda: ctrl.session_count() == 1 and not ctrl._closing_sessions, 8.0)
        new2 = [f for f in (set(os.listdir(out_dir_multi)) - before2)
                if f.startswith("rec_") and f.lower().endswith(".mp4")]
        check("第一个选区录制中点右上角退出：自动保存并复位空白会话，不卡住关闭队列",
              rec2 and reset_ok and bool(new2) and ctrl.session_count() == 1,
              f"rec={rec2} reset={reset_ok} new={new2} closing={len(ctrl._closing_sessions)}")
        for fn in new2:
            try:
                os.remove(os.path.join(out_dir_multi, fn))
            except Exception:
                pass
        # 复位后的常驻会话可被再次复用
        ctrl.open_multiple_regions(2)
        app.processEvents()
        check("退出第一个选区后仍可一键补足回 2 个独立选区",
              ctrl.session_count() == 2 and all(s.has_region for s in ctrl._region_sessions()),
              f"count={ctrl.session_count()}")
        ctrl.close_all_regions()
        wait_until(lambda: ctrl.session_count() == 0 and not ctrl._closing_sessions, 3.0)
        sd.close()
        finish()

    def safe_adjust_tests():
        try:
            run_adjust_tests()
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            check("调整/跨屏测试未抛异常", False, str(exc))
            finish()

    QTimer.singleShot(2200, stop_rec)
    QTimer.singleShot(3000, safe_adjust_tests)
    app.exec()
    print("===== GUI 冒烟 =====")
    print("  " + ("PASS" if not failures else "FAIL: " + ", ".join(failures)))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())