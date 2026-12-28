# -*- coding: utf-8 -*-
"""v1.8.2 一键控制 / 多选区交互专项回归（tools/test_v182_interactions.py）。

覆盖本次修复与全按键审查重点：
- 一键开始全部录制改为错峰队列：排队态显示「■ 取消」，可单独取消排队中的选区；
- 排队期间再次点「停止全部录制」能立即取消队列并停止已启动的选区；
- 排队中的选区被退出（右上角关闭）不影响其他选区继续启动；
- 快速连点「开始/停止全部录制 / 全部截图 / 全部暂停 / 全部隐藏 / 全部收起」不崩溃、状态一致；
- 暂停/继续全部录屏在「部分暂停、部分录制」混合状态下的语义；
- 隐藏选区（含隐藏录制中选区）后仍可通过悬浮框单独停止/显示；
- 全部翻译在混合状态下的开始/暂停切换；
- 收尾后所有视频/截图文件存在且非空。
"""
from __future__ import annotations

import os
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PySide6.QtWidgets import QApplication  # noqa: E402

from app import win32util  # noqa: E402
from app.config import Config  # noqa: E402
from app.controller import AppController  # noqa: E402


def main() -> int:
    try:
        import cv2
        cv2.setNumThreads(1)
    except Exception:
        pass
    win32util.enable_dpi_awareness()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    cfg_path = os.path.join(ROOT, "cache", "test_v182_interactions_cfg.json")
    if os.path.exists(cfg_path):
        os.remove(cfg_path)
    out_dir = os.path.join(ROOT, "cache", "test_recordings_v182")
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
    cfg.set("capture.interval_ms", 800)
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
            time.sleep(0.015)

    def wait_until(fn, timeout: float = 12.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            app.processEvents()
            if fn():
                return True
            time.sleep(0.02)
        return bool(fn())

    def files(ext: str) -> list:
        return sorted(f for f in os.listdir(out_dir) if f.lower().endswith(ext))

    def row(sid: str) -> dict:
        r = ctrl.master_bar.row_buttons(sid)
        assert r is not None, f"悬浮框缺少选区行 {sid}"
        return r

    def active_sessions() -> list:
        return [s for s in ctrl._region_sessions() if s.recorder.is_active]

    def all_idle() -> bool:
        return (not ctrl._master_record_queue and not active_sessions()
                and all(s.recorder.phase in ("idle", "") for s in ctrl._region_sessions()))

    mb = ctrl.master_bar
    try:
        print("===== v1.8.2 一键控制 / 多选区交互回归 =====")
        print("--- 1. 错峰开始全部录制 + 单独取消排队项 ---")
        ctrl.open_multiple_regions(6)
        pump(0.4)
        regs = ctrl._region_sessions()
        check("一键开启 6 个选区并显示 6 行独立控制",
              len(regs) == 6 and all(mb.row_buttons(s.sid) is not None for s in regs),
              f"n={len(regs)}")
        mb.btn_all_record.click()
        pump(0.03)
        queue_now = list(ctrl._master_record_queue)
        check("点击「开始全部录制」后立即返回、其余选区进入排队而非卡死",
              len(queue_now) >= 4 and mb.btn_all_record.text() == "停止全部录制"
              and ctrl._master_record_fps_cap > 0,
              f"queue={len(queue_now)} cap={ctrl._master_record_fps_cap} active={len(active_sessions())}")
        queued_rows = [row(q[0])["record"].text() for q in queue_now]
        check("排队中的选区行显示「■ 取消」且可点击",
              bool(queued_rows) and all(t == "■ 取消" for t in queued_rows)
              and all(row(q[0])["record"].isEnabled() for q in queue_now),
              f"rows={queued_rows[:3]}")
        # 单独取消最后一个排队项
        cancel_sid, cancel_path = queue_now[-1]
        cancel_s = ctrl._session_by_id(cancel_sid)
        row(cancel_sid)["record"].click()
        pump(0.05)
        # 期间定时器可能又启动了下一路，所以用「排队 + 已启动 = 5」判断
        check("悬浮框单独取消一个排队选区：只移除该项，其余继续",
              ctrl._is_master_queued(cancel_sid) is False
              and not cancel_s.recorder.is_active
              and row(cancel_sid)["record"].text() == "● 录制"
              and len(ctrl._master_record_queue) + len(active_sessions()) == 5,
              f"queue={len(ctrl._master_record_queue)} active={len(active_sessions())}")
        ok = wait_until(lambda: not ctrl._master_record_queue
                        and len(active_sessions()) == 5, timeout=8.0)
        check("剩余 5 个选区依次启动录制，被取消的选区保持空闲",
              ok and all(s.recorder.phase == "recording"
                         for s in ctrl._region_sessions() if s.sid != cancel_sid)
              and not cancel_s.recorder.is_active,
              f"active={len(active_sessions())} phases={[s.recorder.phase for s in ctrl._region_sessions()]}")
        check("全部启动后每行录制按钮显示「■ 停止」、文件不覆盖",
              all(row(s.sid)["record"].text() == "■ 停止"
                  for s in ctrl._region_sessions() if s.sid != cancel_sid)
              and not os.path.exists(cancel_path))

        print("--- 2. 录制中截图 / 暂停继续 / 隐藏显示 / 收起展开 ---")
        png_before = len(files(".png"))
        mb.btn_all_shot.click()
        ok = wait_until(lambda: len(files(".png")) >= png_before + 5, timeout=5.0)
        check("录制中「全部截图」：每个选区各存一张 PNG 且录制不中断",
              ok and len(active_sessions()) == 5
              and all(s.recorder.phase == "recording" for s in active_sessions()),
              f"png={len(files('.png')) - png_before} active={len(active_sessions())}")

        mb.btn_all_pause.click()
        pump(0.25)
        check("「暂停全部录屏」暂停全部 5 路并变为「继续全部录屏」",
              all(s.recorder.phase == "paused" for s in active_sessions())
              and len(active_sessions()) == 5
              and mb.btn_all_pause.text() == "继续全部录屏"
              and mb.btn_all_pause.isEnabled(),
              f"phases={[s.recorder.phase for s in active_sessions()]}")
        first_active = next(s for s in ctrl._region_sessions() if s.recorder.is_active)
        row(first_active.sid)["pause"].click()
        pump(0.2)
        others_paused = [s for s in active_sessions() if s.sid != first_active.sid
                         and s.recorder.phase == "paused"]
        check("单选区「继续」只恢复该选区，其余保持暂停",
              first_active.recorder.phase == "recording" and len(others_paused) == 4
              and row(first_active.sid)["pause"].text() == "暂停"
              and mb.btn_all_pause.text() == "暂停全部录屏",
              f"first={first_active.recorder.phase} others_paused={len(others_paused)}")
        mb.btn_all_pause.click()
        pump(0.25)
        check("混合状态下点「暂停全部录屏」只暂停正在录制的那一路",
              all(s.recorder.phase == "paused" for s in active_sessions())
              and mb.btn_all_pause.text() == "继续全部录屏")
        mb.btn_all_pause.click()
        pump(0.25)
        check("「继续全部录屏」恢复全部 5 路",
              len([s for s in active_sessions() if s.recorder.phase == "recording"]) == 5
              and mb.btn_all_pause.text() == "暂停全部录屏")

        # 隐藏两个录制中的选区
        act = active_sessions()
        row(act[0].sid)["hide"].click()
        row(act[1].sid)["hide"].click()
        pump(0.1)
        check("单选区「隐藏」只隐藏该选区，录制后台继续",
              act[0].region_hidden and act[1].region_hidden
              and act[0].recorder.is_active and act[1].recorder.is_active
              and row(act[0].sid)["hide"].text() == "显示"
              and mb.btn_all_hide.text() == "全部隐藏选区",
              f"hidden={[act[0].region_hidden, act[1].region_hidden]}")
        mb.btn_all_hide.click()
        pump(0.1)
        check("「全部隐藏选区」隐藏全部选区并变为「全部显示选区」",
              all(s.region_hidden for s in ctrl._region_sessions())
              and mb.btn_all_hide.text() == "全部显示选区"
              and len(active_sessions()) == 5)
        # 隐藏状态下通过悬浮框停止一个正在录制的选区
        row(act[0].sid)["record"].click()
        ok = wait_until(lambda: not act[0].recorder.is_active and len(active_sessions()) == 4, timeout=8.0)
        check("隐藏的录制中选区可在悬浮框单独「■ 停止」保存，其余 4 路继续",
              ok and act[0].region_hidden and act[0].recorder.phase == "idle"
              and all(s.recorder.phase == "recording" for s in active_sessions()),
              f"active={len(active_sessions())} hidden={act[0].region_hidden}")
        mb.btn_all_hide.click()
        pump(0.15)
        check("「全部显示选区」恢复全部选区界面",
              all(not s.region_hidden for s in ctrl._region_sessions())
              and mb.btn_all_hide.text() == "全部隐藏选区")

        mb.btn_all_collapse.click()
        pump(0.15)
        non_win = [s for s in ctrl._region_sessions() if not s.is_window]
        check("「全部收起」收起所有选区底部控制条并变为「全部展开」",
              bool(non_win) and all(s.bar.collapsed for s in non_win)
              and mb.btn_all_collapse.text() == "全部展开")
        target_expand = next(s for s in active_sessions())
        row(target_expand.sid)["fold"].click()
        pump(0.15)
        check("单选区「展开」只展开该选区，其他仍保持收起",
              (not target_expand.bar.collapsed)
              and len([s for s in non_win if not s.bar.collapsed]) == 1
              and mb.btn_all_collapse.text() == "全部收起")
        mb.btn_all_collapse.click()
        pump(0.15)
        check("再次「全部收起」把展开的选区重新收起",
              all(s.bar.collapsed for s in non_win))

        # 悬浮框自身收起/展开
        mb.btn_fold.click()
        pump(0.15)
        check("悬浮框自身可收起为小条且录制中显示提示点",
              mb._collapsed and "●" in mb.btn_fold.text() and "一键控制" in mb.lbl_title.text(),
              f"fold={mb.btn_fold.text()!r}")
        mb.btn_fold.click()
        pump(0.15)
        check("悬浮框可再次展开",
              not mb._collapsed and "悬浮框一键控制" in mb.lbl_title.text())

        print("--- 3. 停止全部录制：各自保存、互不影响 ---")
        mb.btn_all_record.click()
        ok = wait_until(all_idle, timeout=15.0)
        mp4_names = files(".mp4")
        check("「停止全部录制」分别停止并保存剩余 4 路，全部回到空闲",
              ok and len(active_sessions()) == 0 and len(mp4_names) == 5,
              f"files={mp4_names}")
        check("全部录制文件非空",
              len(mp4_names) == 5 and all(os.path.getsize(os.path.join(out_dir, f)) > 1024 for f in mp4_names),
              f"sizes={[os.path.getsize(os.path.join(out_dir, f)) for f in mp4_names]}")

        print("--- 4. 快速连点「开始→停止」取消队列 / 立即重新开始 ---")
        before = set(files(".mp4"))
        mb.btn_all_record.click()
        pump(0.12)
        queued_during = len(ctrl._master_record_queue)
        mb.btn_all_record.click()  # 停止全部：取消剩余队列并停止已启动
        ok = wait_until(all_idle, timeout=15.0)
        after_abort = set(files(".mp4")) - before
        check("排队中立即点「停止全部录制」：取消队列并停止已启动项，不崩溃",
              ok and queued_during > 0 and len(after_abort) < 6,
              f"queued_when_stop={queued_during} saved={len(after_abort)}")
        before2 = set(files(".mp4"))
        mb.btn_all_record.click()
        ok = wait_until(lambda: not ctrl._master_record_queue
                        and len(active_sessions()) == 6, timeout=8.0)
        check("取消后重新「开始全部录制」仍能正常启动全部 6 路",
              ok and all(s.recorder.phase == "recording" for s in active_sessions()),
              f"active={len(active_sessions())}")
        mb.btn_all_record.click()
        ok = wait_until(all_idle, timeout=15.0)
        after2 = set(files(".mp4")) - before2
        check("重新开始的 6 路各自保存为非空文件",
              ok and len(after2) == 6 and all(os.path.getsize(os.path.join(out_dir, f)) > 1024 for f in after2),
              f"new={len(after2)}")

        print("--- 5. 排队中关闭某个选区不影响其他选区 ---")
        mb.btn_all_record.click()
        pump(0.04)
        q = list(ctrl._master_record_queue)
        victim_sid = q[-1][0] if q else None
        if victim_sid is not None:
            ctrl.close_session(victim_sid)
        ok = wait_until(lambda: not ctrl._master_record_queue, timeout=8.0)
        remaining_active = len(active_sessions())
        check("排队中的选区被退出：其余队列继续启动，不崩溃",
              victim_sid is not None and ok and victim_sid not in [s.sid for s in ctrl._region_sessions()]
              and remaining_active == len(ctrl._region_sessions()) and remaining_active >= 4,
              f"victim={victim_sid} active={remaining_active} total={len(ctrl._region_sessions())}")
        mb.btn_all_record.click()
        ok = wait_until(all_idle, timeout=15.0)
        check("关闭排队选区后停止全部仍能保存其余录制",
              ok and len(active_sessions()) == 0)

        print("--- 6. 全部翻译混合状态切换 ---")
        regs2 = ctrl._region_sessions()
        mb.btn_all_translate.click()
        pump(0.25)
        check("「开始全部翻译」同时开启全部选区翻译",
              all(s.running for s in regs2) and mb.btn_all_translate.text() == "暂停全部翻译",
              f"n={len(regs2)}")
        row(regs2[0].sid)["translate"].click()
        pump(0.15)
        check("单选区「暂停翻译」只暂停该选区",
              (not regs2[0].running) and all(s.running for s in regs2[1:])
              and mb.btn_all_translate.text() == "暂停全部翻译")
        mb.btn_all_translate.click()
        pump(0.2)
        check("混合状态下点「暂停全部翻译」暂停其余正在运行的选区",
              all(not s.running for s in regs2) and mb.btn_all_translate.text() == "开始全部翻译")
        mb.btn_all_translate.click()
        pump(0.2)
        check("再次「开始全部翻译」恢复全部选区",
              all(s.running for s in regs2))
        mb.btn_all_translate.click()
        pump(0.2)
        check("「暂停全部翻译」暂停全部选区",
              all(not s.running for s in regs2))

        print("--- 7. 隐藏/全部隐藏状态下快捷键与单选区按钮 ---")
        act2 = regs2[0]
        act2.set_region_hidden(True)
        pump(0.1)
        check("隐藏选区后悬浮框仍显示「显示」且后台状态可单独操作",
              act2.region_hidden and row(act2.sid)["hide"].text() == "显示"
              and mb.row_buttons(act2.sid) is not None)
        # 隐藏状态下切翻译
        row(act2.sid)["translate"].click()
        pump(0.15)
        check("隐藏的选区可单独开始翻译而不影响其他选区",
              act2.running and all(not s.running for s in regs2[1:]) and act2.region_hidden)
        row(act2.sid)["hide"].click()
        pump(0.15)
        check("再次点「显示」恢复该选区界面与状态",
              (not act2.region_hidden) and act2.running)
        act2.set_running(False)
        pump(0.1)

    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        failures.append(f"exception: {exc}")
    finally:
        try:
            ctrl.set_running(False, announce=False)
        except Exception:
            pass
        try:
            ctrl.close_all_regions()
        except Exception:
            pass
        pump(0.8)
        try:
            ctrl.quit()
        except Exception:
            pass
        pump(0.5)

    print("===== 汇总 =====")
    if failures:
        print(f"  FAIL ({len(failures)}): {failures}")
        return 1
    print("  PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())