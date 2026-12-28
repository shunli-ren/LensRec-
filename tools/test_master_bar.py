# -*- coding: utf-8 -*-
"""v1.8.1 悬浮框一键控制专项 GUI/集成自检（tools/test_master_bar.py）。

覆盖：
- 悬浮框一键控制默认显示、无选区空状态、设置/托盘显示隐藏；
- 一键开启 3 个选区后悬浮框出现 3 行单选区控制；
- 全部翻译 / 单选区暂停不影响其他 / 全部暂停；
- 单选区隐藏、全部隐藏/显示、单选区显示、隐藏时后台翻译/录制继续；
- 单选区收起/展开、全部收起/展开、互不影响；
- 全部录制（独立文件）、暂停/继续全部录屏、单独停止一个选区其他继续录、全部停止；
- 全部截图 + 单选区截图，保存到录制同目录；
- 悬浮框自身收起/展开、拖动移动并持久化位置；
- 框选/调整状态自动隐藏悬浮框，恢复后重新显示；
- 设置面板「显示悬浮框一键控制」开关实时生效。
"""
from __future__ import annotations

import os
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import win32util  # noqa: E402
from app.config import Config  # noqa: E402
from app.controller import AppController  # noqa: E402


def main() -> int:
    win32util.enable_dpi_awareness()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    os.makedirs(os.path.join(ROOT, "cache"), exist_ok=True)
    cfg_path = os.path.join(ROOT, "cache", "test_v181_master_cfg.json")
    if os.path.exists(cfg_path):
        os.remove(cfg_path)
    out_dir = os.path.join(ROOT, "cache", "test_recordings_v181")
    shutil.rmtree(out_dir, ignore_errors=True)
    os.makedirs(out_dir, exist_ok=True)
    cfg = Config(cfg_path)
    cfg.set("record.ask_save_path", False)
    cfg.set("record.countdown_s", 0)
    cfg.set("record.fps", 10)
    cfg.set("record.format", "mp4")
    cfg.set("record.output_dir", out_dir)
    cfg.set("record.audio_system", False)
    cfg.set("record.audio_mic", False)
    cfg.set("record.auto_throttle", True)
    cfg.set("capture.interval_ms", 800)
    cfg.set("multi.start_translate", True)  # 旧配置值也验证一键开启仍保持暂停
    cfg.set("display.show_master_bar", True)
    cfg.set("display.master_pos", None)
    cfg.save()

    ctrl = AppController(app, cfg)
    failures: list[str] = []

    def check(name: str, ok: bool, extra: str = "") -> None:
        print(("  [PASS] " if ok else "  [FAIL] ") + name + (f" {extra}" if extra else ""))
        if not ok:
            failures.append(name)

    def pump(sec: float) -> None:
        end = time.time() + sec
        while time.time() < end:
            app.processEvents()
            time.sleep(0.02)

    def wait_until(fn, timeout: float = 5.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            app.processEvents()
            if fn():
                return True
            time.sleep(0.02)
        return bool(fn())

    def row(sid: str) -> dict:
        r = ctrl.master_bar.row_buttons(sid)
        assert r is not None, f"悬浮框缺少选区行 {sid}"
        return r

    def new_files(prefix_before: set, ext: str) -> list:
        return sorted(f for f in (set(os.listdir(out_dir)) - prefix_before) if f.lower().endswith(ext))

    mb = ctrl.master_bar
    try:
        # ---------- 1. 初始显示 / 空状态 ----------
        pump(0.3)
        check("悬浮框一键控制启动默认显示且置顶", mb.isVisible()
              and bool(mb.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
              and win32util.is_topmost(int(mb.winId())),
              f"visible={mb.isVisible()} geo={tuple(mb.geometry().getRect())}")
        check("空状态显示暂无选区且全局按钮禁用", "暂无选区" in mb.lbl_title.text()
              and not mb.btn_all_translate.isEnabled() and not mb.btn_all_record.isEnabled()
              and not mb.btn_all_shot.isEnabled() and not mb.btn_all_hide.isEnabled()
              and not mb.btn_all_collapse.isEnabled() and not mb.btn_all_pause.isEnabled())
        check("托盘含「显示悬浮框一键控制」开关", hasattr(ctrl, "act_master_bar")
              and ctrl.act_master_bar.isCheckable() and ctrl.act_master_bar.isChecked())

        # ---------- 2. 一键开启 3 个选区 ----------
        ctrl.open_multiple_regions(3)
        pump(0.3)
        regs = ctrl._region_sessions()
        sA, sB, sC = regs[0], regs[1], regs[2]
        check("一键开启 3 个选区后悬浮框出现 3 行独立控制",
              len(regs) == 3 and all(mb.row_buttons(s.sid) is not None for s in regs)
              and "3 个选区" in mb.lbl_title.text()
              and mb.btn_all_translate.isEnabled() and mb.btn_all_record.isEnabled()
              and mb.btn_all_shot.isEnabled() and mb.btn_all_hide.isEnabled()
              and mb.btn_all_collapse.isEnabled() and not mb.btn_all_pause.isEnabled(),
              f"title={mb.lbl_title.text()}")
        check("一键开启后仍全部暂停，悬浮框按钮文字正确",
              all(not s.running for s in regs)
              and mb.btn_all_translate.text() == "开始全部翻译"
              and mb.btn_all_record.text() == "开始全部录制"
              and mb.btn_all_hide.text() == "全部隐藏选区"
              and mb.btn_all_collapse.text() == "全部收起"
              and all(row(s.sid)["translate"].text() == "开始翻译" for s in regs))

        # ---------- 3. 全部翻译 / 单选区暂停 / 全部暂停 ----------
        mb.btn_all_translate.click()
        pump(0.2)
        check("悬浮框「开始全部翻译」同时开始 3 个选区翻译",
              all(s.running for s in regs) and mb.btn_all_translate.text() == "暂停全部翻译"
              and all(row(s.sid)["translate"].text() == "暂停翻译" for s in regs))
        row(sA.sid)["translate"].click()
        pump(0.2)
        check("悬浮框单选区暂停 A 翻译不影响 B/C",
              (not sA.running) and sB.running and sC.running
              and row(sA.sid)["translate"].text() == "开始翻译"
              and row(sB.sid)["translate"].text() == "暂停翻译"
              and row(sC.sid)["translate"].text() == "暂停翻译")
        row(sA.sid)["translate"].click()
        pump(0.2)
        check("悬浮框单选区恢复 A 翻译", all(s.running for s in regs))
        mb.btn_all_translate.click()
        pump(0.2)
        check("悬浮框「暂停全部翻译」暂停全部选区",
              all(not s.running for s in regs) and mb.btn_all_translate.text() == "开始全部翻译")
        pump(0.4)

        # ---------- 4. 隐藏选区 / 显示选区 ----------
        row(sA.sid)["hide"].click()
        pump(0.2)
        check("悬浮框单独隐藏 A：A 界面全隐藏，B/C 不受影响且 A 后台状态保留",
              sA.region_hidden and not sA.overlay.isVisible() and not sA.bar.isVisible()
              and not sA.grips.is_shown and not sA.exit_btn.isVisible()
              and sB.overlay.isVisible() and sB.bar.isVisible() and sB.exit_btn.isVisible()
              and sC.overlay.isVisible() and sC.bar.isVisible() and sC.exit_btn.isVisible()
              and row(sA.sid)["hide"].text() == "显示"
              and mb.btn_all_hide.text() == "全部隐藏选区")
        mb.btn_all_hide.click()
        pump(0.2)
        check("悬浮框「全部隐藏选区」隐藏全部选区并变为「全部显示选区」",
              sA.region_hidden and sB.region_hidden and sC.region_hidden
              and not sB.overlay.isVisible() and not sC.overlay.isVisible()
              and mb.btn_all_hide.text() == "全部显示选区"
              and all(row(s.sid)["hide"].text() == "显示" for s in regs))
        row(sA.sid)["hide"].click()
        pump(0.2)
        check("全部隐藏时单独显示 A：只恢复 A 的译文/边框/控制条/退出键",
              (not sA.region_hidden) and sA.overlay.isVisible() and sA.bar.isVisible()
              and sA.grips.is_shown and sA.exit_btn.isVisible()
              and sB.region_hidden and sC.region_hidden
              and not sB.overlay.isVisible() and not sC.overlay.isVisible()
              and mb.btn_all_hide.text() == "全部隐藏选区")
        mb.btn_all_hide.click()
        pump(0.2)
        mb.btn_all_hide.click()
        pump(0.2)
        check("「全部显示选区」恢复全部选区",
              not any(s.region_hidden for s in regs)
              and all(s.overlay.isVisible() and s.bar.isVisible() and s.exit_btn.isVisible() for s in regs)
              and mb.btn_all_hide.text() == "全部隐藏选区")

        # ---------- 5. 收起 / 展开 ----------
        row(sA.sid)["fold"].click()
        pump(0.2)
        check("悬浮框单选区收起 A 不影响 B/C",
              sA.bar.collapsed and not sB.bar.collapsed and not sC.bar.collapsed
              and sA.bar.width() < sB.bar.width()
              and row(sA.sid)["fold"].text() == "展开"
              and row(sB.sid)["fold"].text() == "收起"
              and mb.btn_all_collapse.text() == "全部收起",
              f"A={sA.bar.width()} B={sB.bar.width()}")
        mb.btn_all_collapse.click()
        pump(0.2)
        check("悬浮框「全部收起」收起全部选区控制条",
              all(s.bar.collapsed for s in regs)
              and mb.btn_all_collapse.text() == "全部展开"
              and all(row(s.sid)["fold"].text() == "展开" for s in regs))
        row(sB.sid)["fold"].click()
        pump(0.2)
        check("全部收起时单独展开 B 不影响 A/C",
              (not sB.bar.collapsed) and sA.bar.collapsed and sC.bar.collapsed
              and mb.btn_all_collapse.text() == "全部收起")
        mb.btn_all_collapse.click()
        pump(0.2)
        mb.btn_all_collapse.click()
        pump(0.2)
        check("悬浮框「全部展开」恢复全部控制条",
              not any(s.bar.collapsed for s in regs)
              and mb.btn_all_collapse.text() == "全部收起")

        # ---------- 6. 全部录制 / 暂停继续 / 单独停止 / 全部停止 ----------
        before = set(os.listdir(out_dir))
        mb.btn_all_record.click()
        pump(0.2)
        started = wait_until(lambda: all(s.recorder.is_active and s.recorder.phase == "recording" for s in regs), 5.0)
        check("悬浮框「开始全部录制」同时启动 3 个选区录制（独立文件路径）",
              started and mb.btn_all_record.text() == "停止全部录制"
              and mb.btn_all_pause.isEnabled() and mb.btn_all_pause.text() == "暂停全部录屏"
              and all(row(s.sid)["record"].text() == "■ 停止" for s in regs),
              f"phases={[s.recorder.phase for s in regs]}")
        mb.btn_all_pause.click()
        pump(0.25)
        check("悬浮框「暂停全部录屏」暂停全部录制且单独按钮变「继续」",
              all(s.recorder.is_active and s.recorder.phase == "paused" and s.recorder.paused for s in regs)
              and mb.btn_all_pause.text() == "继续全部录屏"
              and all(row(s.sid)["pause"].text() == "继续" for s in regs),
              f"phases={[s.recorder.phase for s in regs]}")
        mb.btn_all_pause.click()
        pump(0.25)
        check("悬浮框「继续全部录屏」恢复全部录制",
              all(s.recorder.is_active and s.recorder.phase == "recording" and not s.recorder.paused for s in regs)
              and mb.btn_all_pause.text() == "暂停全部录屏")
        # 开始隐藏 A，再在隐藏状态下验证录制继续且录制指示/红框隐藏
        row(sA.sid)["hide"].click()
        pump(0.25)
        check("录制中单独隐藏 A：A 录制继续、指示条/录制红框隐藏，B/C 录制正常显示",
              sA.recorder.is_active and sA.recorder.phase == "recording"
              and not sA.recorder.indicator.isVisible() and not sA.recorder.border.isVisible()
              and sB.recorder.indicator.isVisible() and sC.recorder.indicator.isVisible(),
              f"A={sA.recorder.phase}/{sA.recorder.indicator.isVisible()} B={sB.recorder.indicator.isVisible()}")
        # 暂停 B，验证单选区暂停/继续
        row(sB.sid)["pause"].click()
        pump(0.2)
        check("悬浮框单选区暂停 B 录屏不影响 A/C",
              sB.recorder.phase == "paused" and sA.recorder.phase == "recording"
              and sC.recorder.phase == "recording"
              and row(sB.sid)["pause"].text() == "继续")
        row(sB.sid)["pause"].click()
        pump(0.2)
        check("悬浮框单选区继续 B 录屏", sB.recorder.phase == "recording")
        # 单独停止 A：B/C 仍在录
        row(sA.sid)["record"].click()
        a_stopped = wait_until(lambda: not sA.recorder.is_active, 10.0)
        pump(0.3)
        check("悬浮框单独停止 A 录制保存：B/C 继续录制不受影响",
              a_stopped and sB.recorder.is_active and sC.recorder.is_active
              and sB.recorder.phase == "recording" and sC.recorder.phase == "recording",
              f"A={sA.recorder.is_active} B={sB.recorder.is_active}/{sB.recorder.phase} C={sC.recorder.is_active}/{sC.recorder.phase}")
        # 单独停止 B：C 仍在录
        row(sB.sid)["record"].click()
        b_stopped = wait_until(lambda: not sB.recorder.is_active, 10.0)
        pump(0.3)
        check("悬浮框单独停止 B 录制保存：C 继续录制不受影响",
              b_stopped and sC.recorder.is_active and sC.recorder.phase == "recording")
        row(sC.sid)["record"].click()
        c_stopped = wait_until(lambda: not sC.recorder.is_active, 10.0)
        pump(0.4)
        files1 = new_files(before, ".mp4")
        sizes1 = [os.path.getsize(os.path.join(out_dir, f)) for f in files1]
        check("3 个选区分别保存为 3 个独立 MP4（非空）",
              a_stopped and b_stopped and c_stopped and len(files1) == 3
              and all(sz > 0 for sz in sizes1),
              f"files={files1} sizes={sizes1}")
        # 隐藏的 A 录制结束后显示 A 仍正常；再显示 A
        row(sA.sid)["hide"].click()
        pump(0.25)
        check("显示 A 后恢复全部界面且不显示旧的录制指示条",
              (not sA.region_hidden) and sA.overlay.isVisible() and sA.bar.isVisible()
              and sA.exit_btn.isVisible() and not sA.recorder.indicator.isVisible())

        # 全部录制 → 全部停止
        before2 = set(os.listdir(out_dir))
        mb.btn_all_record.click()
        pump(0.2)
        started2 = wait_until(lambda: all(s.recorder.is_active and s.recorder.phase == "recording" for s in regs), 5.0)
        pump(0.35)
        mb.btn_all_record.click()  # 此时文字为 停止全部录制
        all_stopped = wait_until(lambda: all(not s.recorder.is_active for s in regs), 12.0)
        pump(0.4)
        files2 = new_files(before2, ".mp4")
        sizes2 = [os.path.getsize(os.path.join(out_dir, f)) for f in files2]
        check("悬浮框「停止全部录制」分别停止并保存全部选区",
              started2 and all_stopped and len(files2) == 3 and all(sz > 0 for sz in sizes2)
              and mb.btn_all_record.text() == "开始全部录制",
              f"files={files2} sizes={sizes2}")
        check("单独停止/全部停止各选区文件互不覆盖（共 6 个不同文件）",
              len(set(files1) | set(files2)) == 6)

        # ---------- 7. 截图 ----------
        before3 = set(os.listdir(out_dir))
        mb.btn_all_shot.click()
        pump(0.5)
        shots = new_files(before3, ".png")
        shot_sizes = [os.path.getsize(os.path.join(out_dir, f)) for f in shots]
        check("悬浮框「全部截图」为每个选区各保存一张 PNG",
              len(shots) == 3 and all(sz > 0 for sz in shot_sizes), f"shots={shots} sizes={shot_sizes}")
        before4 = set(os.listdir(out_dir))
        row(sB.sid)["shot"].click()
        pump(0.4)
        shots1 = new_files(before4, ".png")
        check("悬浮框单选区截图只生成 1 张 PNG",
              len(shots1) == 1 and os.path.getsize(os.path.join(out_dir, shots1[0])) > 0,
              f"shots={shots1}")

        # ---------- 8. 自身收起/展开 + 拖动 + 位置持久化 ----------
        w_expand = mb.width()
        mb.btn_fold.click()
        pump(0.2)
        collapsed_ok = mb.collapsed and mb.width() < w_expand and not mb.body.isVisible() \
            and "一键控制" in mb.lbl_title.text()
        mb.btn_fold.click()
        pump(0.2)
        check("悬浮框可自身收起成小条并展开",
              collapsed_ok and (not mb.collapsed) and mb.width() == w_expand and mb.body.isVisible(),
              f"collapsed={collapsed_ok} width={mb.width()} expand={w_expand}")
        old_pos = mb.pos()
        gstart = mb.mapToGlobal(QPoint(24, 10))
        press = QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(24, 10), QPointF(gstart),
                            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        app.sendEvent(mb, press)
        g2 = gstart + QPoint(90, 70)
        move = QMouseEvent(QEvent.Type.MouseMove, QPointF(24 + 90, 10 + 70), QPointF(g2),
                           Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        app.sendEvent(mb, move)
        rel = QMouseEvent(QEvent.Type.MouseButtonRelease, QPointF(24 + 90, 10 + 70), QPointF(g2),
                          Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
        app.sendEvent(mb, rel)
        pump(0.2)
        new_pos = mb.pos()
        saved_pos = cfg.get("display.master_pos")
        check("悬浮框可拖动移动并持久化位置",
              (new_pos - old_pos) == QPoint(90, 70)
              and isinstance(saved_pos, (list, tuple)) and len(saved_pos) == 2
              and int(saved_pos[0]) == new_pos.x() and int(saved_pos[1]) == new_pos.y(),
              f"old={old_pos} new={new_pos} saved={saved_pos}")

        # ---------- 9. 框选/调整时自动隐藏，结束后恢复 ----------
        ctrl._selector_active = True
        ctrl._sync_master_bar_visibility()
        pump(0.1)
        hidden_in_select = not mb.isVisible()
        ctrl._selector_active = False
        ctrl._restore_overlay_visibility()
        pump(0.1)
        check("进入框选时悬浮框自动隐藏，结束后重新显示",
              hidden_in_select and mb.isVisible())
        ctrl._adjuster = object()  # 模拟调整态（不触发真实全屏调整器）
        ctrl._sync_master_bar_visibility()
        pump(0.1)
        hidden_in_adjust = not mb.isVisible()
        ctrl._adjuster = None
        ctrl._sync_master_bar_visibility()
        pump(0.1)
        check("进入调整选区时悬浮框自动隐藏，取消/完成后恢复显示",
              hidden_in_adjust and mb.isVisible())

        # ---------- 10. 设置面板显示/隐藏 + 托盘开关 ----------
        ctrl.open_settings(tab_key="display")
        pump(0.2)
        dlg = ctrl._settings
        sd = dlg
        check("设置 → 悬浮窗 含「悬浮框一键控制」显示开关且默认勾选",
              sd is not None and hasattr(sd, "chk_show_master_bar") and sd.chk_show_master_bar.isChecked()
              and sd.collect().get("display", {}).get("show_master_bar") is True)
        sd.chk_show_master_bar.setChecked(False)
        sd._apply()
        pump(0.2)
        check("设置取消勾选后悬浮框立即隐藏、托盘开关同步取消",
              (not cfg.get("display.show_master_bar")) and not mb.isVisible()
              and not ctrl.act_master_bar.isChecked())
        sd.chk_show_master_bar.setChecked(True)
        sd._apply()
        pump(0.2)
        check("设置重新勾选后悬浮框立即显示并保持上次位置",
              cfg.get("display.show_master_bar") is True and mb.isVisible()
              and mb.pos() == new_pos and ctrl.act_master_bar.isChecked(),
              f"pos={mb.pos()} saved={new_pos}")
        sd.close()
        pump(0.1)
        ctrl.act_master_bar.trigger()
        pump(0.2)
        hidden_by_tray = not cfg.get("display.show_master_bar") and not mb.isVisible()
        ctrl.act_master_bar.trigger()
        pump(0.2)
        check("托盘「显示悬浮框一键控制」可隐藏并可重新显示",
              hidden_by_tray and cfg.get("display.show_master_bar") is True and mb.isVisible()
              and ctrl.act_master_bar.isChecked())
        # 设置面板打开时托盘切换同步复选框
        ctrl.open_settings(tab_key="display")
        pump(0.1)
        dlg2 = ctrl._settings
        ctrl.act_master_bar.trigger()  # 隐藏
        pump(0.1)
        sync_off = (not ctrl._settings.chk_show_master_bar.isChecked())
        ctrl.act_master_bar.trigger()  # 显示
        pump(0.1)
        sync_on = ctrl._settings.chk_show_master_bar.isChecked()
        dlg2.close()
        check("托盘切换时设置面板复选框同步更新", sync_off and sync_on)

    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        check("v1.8.1 悬浮框一键控制测试未抛异常", False, str(exc))
    finally:
        # 停掉所有录制，关闭选区与程序
        try:
            for s in list(ctrl._region_sessions()):
                if s.recorder.is_active:
                    s.recorder.stop()
            pump(0.5)
            ctrl.close_all_regions()
            wait_until(lambda: ctrl.session_count() == 0 and not ctrl._closing_sessions, 5.0)
            ctrl.quit()
            pump(0.4)
        except Exception:
            pass
        shutil.rmtree(out_dir, ignore_errors=True)
        try:
            if os.path.exists(cfg_path):
                os.remove(cfg_path)
        except Exception:
            pass

    print("===== v1.8.1 悬浮框一键控制 =====")
    print("  " + ("PASS" if not failures else "FAIL: " + ", ".join(failures)))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
