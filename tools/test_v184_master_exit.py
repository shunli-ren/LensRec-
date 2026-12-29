# -*- coding: utf-8 -*-
"""v1.8.4 悬浮框一键控制 · 逐选区行末退出键专项回归（tools/test_v184_master_exit.py）。

覆盖：
- 每个选区行末尾存在独立「✕ 退出」键，位于行内最右端且不越界；
- 退出非当前活动选区（含隐藏状态）：只移除该选区，其他选区翻译/界面不受影响；
- 退出当前活动选区：自动切换活动选区，其他选区不受影响；
- 退出最后一个选区：回到空状态，悬浮框显示暂无选区、全局按钮禁用，程序不退出；
- 正在录制的选区点行末退出：先收尾保存 MP4 再退出，其他选区正常；
- 一键录制错峰队列中退出尚未启动的选区：只移除它的排队项，其余选区继续启动/录制并各自保存；
- 队列中某选区手动点本行录制：先移出队列并按手动录制启动，不重复处理。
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
    win32util.enable_dpi_awareness()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    os.makedirs(os.path.join(ROOT, "cache"), exist_ok=True)
    cfg_path = os.path.join(ROOT, "cache", "test_v184_master_exit_cfg.json")
    if os.path.exists(cfg_path):
        os.remove(cfg_path)
    out_dir = os.path.join(ROOT, "cache", "test_recordings_v184")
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
    cfg.set("display.show_master_bar", True)
    cfg.set("display.master_pos", [40, 40])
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

    def wait_until(fn, timeout: float = 8.0) -> bool:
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

    def row_count() -> int:
        return len([r for r in ctrl.master_bar._rows.values() if r.get("row") is not None])

    def new_files(before: set, ext: str) -> list:
        return sorted(f for f in (set(os.listdir(out_dir)) - before) if f.lower().endswith(ext))

    def bar_geom_ok(n: int) -> bool:
        """v1.8.4 修复回归：行数变化后悬浮框高度/行布局必须同步更新（不残留旧高度、退出键在窗口内）。

        展开态高度 = 上下边距 14 + 标题 24 + 间距 4 + 全局行 25 + 间距 4 + 滚动区(2 + 26*min(n,6))；
        n=0 时滚动区固定 26 高显示空状态提示。
        """
        exp_h = 97 if n <= 0 else 73 + 26 * min(n, 6)
        rows = list(mb._rows.values())
        if len(rows) != n or mb.width() != 560 or mb.height() != exp_h:
            return False
        bx, by = mb.x(), mb.y()
        for i, rr in enumerate(rows):
            g = rr["row"].geometry()
            if g.x() != 0 or g.y() != i * 26 or g.height() != 24:
                return False
            w = rr["exit"]
            tl = w.mapToGlobal(w.rect().topLeft())
            cx, cy = tl.x() + w.width() // 2, tl.y() + w.height() // 2
            if not (bx <= cx <= bx + mb.width() and by <= cy <= by + mb.height()):
                return False
        return True

    def wait_closed(expected: int, timeout: float = 15.0) -> bool:
        return wait_until(lambda: ctrl.session_count() == expected and not ctrl._closing_sessions, timeout)

    mb = ctrl.master_bar
    try:
        # ---------- 1. 行末退出键存在且布局不越界 ----------
        ctrl.open_multiple_regions(3)
        pump(0.3)
        regs = ctrl._region_sessions()
        sA, sB, sC = regs[0], regs[1], regs[2]
        layout_ok = True
        layout_detail = []
        for s in regs:
            r = row(s.sid)
            be = r.get("exit")
            row_w = r["row"].width()
            if be is None:
                layout_ok = False
                layout_detail.append(f"{s.sid}:missing")
                continue
            g = be.geometry()
            inside = g.left() >= 0 and g.right() <= row_w - 1
            rightmost = all(g.left() >= r[k].geometry().right() for k in ("translate", "record", "pause", "shot", "hide", "fold"))
            same_h = g.top() == r["fold"].geometry().top() and g.height() == r["fold"].geometry().height()
            ok_row = bool(be.isVisible() and be.isEnabled() and be.text() == "✕ 退出" and inside and rightmost and same_h)
            layout_ok = layout_ok and ok_row
            layout_detail.append(f"{s.sid}:x={g.left()} right={g.right()} row={row_w}")
        check("3 个选区每行末尾均有「✕ 退出」键，位于行内最右端且不越界",
              layout_ok and row_count() == 3 and bar_geom_ok(3)
              and all(row(s.sid)["exit"].toolTip() == "只退出本选区（不影响其他选区）" for s in regs),
              "; ".join(layout_detail))

        # ---------- 2. 退出非活动 + 隐藏状态的选区 B：A/C 翻译/界面不受影响 ----------
        row(sA.sid)["translate"].click()  # A 开始翻译（并成为活动）
        pump(0.15)
        row(sC.sid)["translate"].click()  # C 开始翻译（并成为活动）
        pump(0.15)
        row(sB.sid)["hide"].click()       # B 隐藏（非活动、未翻译）
        pump(0.15)
        check("准备：A/C 翻译运行、活动为 C，B 已隐藏",
              sA.running and sC.running and ctrl._active_sid == sC.sid and sB.region_hidden
              and not sB.overlay.isVisible() and not sB.exit_btn.isVisible())
        row(sB.sid)["exit"].click()
        b_gone = wait_closed(2)
        pump(0.25)
        check("行末退出非活动且隐藏的 B：只移除 B，A/C 继续翻译且界面正常",
              b_gone and sB.closed and ctrl._region_sessions() == [sA, sC]
              and sA.running and sC.running and sA.overlay.isVisible() and sA.bar.isVisible()
              and sC.overlay.isVisible() and sC.bar.isVisible() and sC.exit_btn.isVisible()
              and ctrl.master_bar.row_buttons(sB.sid) is None
              and row_count() == 2 and "2 个选区" in mb.lbl_title.text()
              and mb.btn_all_translate.text() == "暂停全部翻译"
              and ctrl._active_sid == sC.sid and bar_geom_ok(2),
              f"count={ctrl.session_count()} active={ctrl._active_sid} A.run={sA.running} C.run={sC.running} bar={(mb.width(), mb.height())}")

        # ---------- 3. 退出当前活动选区 A：自动切换活动到 C，C 不受影响 ----------
        ctrl._activate_session(sA.sid)
        pump(0.1)
        row(sA.sid)["exit"].click()
        a_gone = wait_closed(1)
        pump(0.25)
        check("行末退出当前活动选区 A：自动切换活动到 C，C 继续翻译且界面正常",
              a_gone and ((not sA.has_region) or sA.closed)
              and not sA.overlay.isVisible() and not sA.bar.isVisible()
              and ctrl._region_sessions() == [sC]
              and ctrl._active_sid == sC.sid and sC.running
              and sC.overlay.isVisible() and sC.bar.isVisible() and sC.exit_btn.isVisible()
              and row_count() == 1 and "1 个选区" in mb.lbl_title.text()
              and mb.btn_all_translate.text() == "暂停全部翻译" and bar_geom_ok(1),
              f"count={ctrl.session_count()} active={ctrl._active_sid} C.run={sC.running} A.has_region={sA.has_region} bar={(mb.width(), mb.height())}")

        # ---------- 4. 退出最后一个选区 C：空状态 / 程序仍在 ----------
        row(sC.sid)["exit"].click()
        c_gone = wait_closed(0)
        pump(0.25)
        check("行末退出最后一个选区：悬浮框回到暂无选区、全局按钮禁用、程序仍在托盘",
              c_gone and ctrl.session_count() == 0 and sC.closed
              and row_count() == 0 and "暂无选区" in mb.lbl_title.text()
              and not mb.btn_all_translate.isEnabled() and not mb.btn_all_record.isEnabled()
              and not mb.btn_all_shot.isEnabled() and not mb.btn_all_hide.isEnabled()
              and not mb.btn_all_collapse.isEnabled() and not mb.btn_all_pause.isEnabled()
              and bar_geom_ok(0),
              f"count={ctrl.session_count()} title={mb.lbl_title.text()} bar={(mb.width(), mb.height())}")

        # ---------- 5. 录制中的选区点行末退出：先保存 MP4 再退出，其他选区不受影响 ----------
        ctrl.open_multiple_regions(3)
        pump(0.3)
        regs = ctrl._region_sessions()
        sA, sB, sC = regs[0], regs[1], regs[2]
        before = set(os.listdir(out_dir))
        row(sB.sid)["record"].click()
        rec_b = wait_until(lambda: sB.recorder.is_active and sB.recorder.phase == "recording", 6.0)
        pump(0.6)
        check("准备：B 正在录制，A/C 保持暂停", rec_b and not sA.recorder.is_active and not sC.recorder.is_active
              and row(sB.sid)["exit"].toolTip() == "停止并保存本选区录制后退出本选区（不影响其他选区）")
        row(sB.sid)["exit"].click()
        b_rec_gone = wait_until(lambda: ctrl.session_count() == 2 and not ctrl._closing_sessions
                                and len(new_files(before, ".mp4")) >= 1, 18.0)
        pump(0.4)
        files_b = new_files(before, ".mp4")
        check("录制中行末退出 B：自动收尾保存 MP4 并移除 B，A/C 不受影响",
              b_rec_gone and not sB.recorder.is_active and sB.closed
              and ctrl._region_sessions() == [sA, sC]
              and sA.overlay.isVisible() and sC.overlay.isVisible() and sC.bar.isVisible()
              and row_count() == 2 and mb.row_buttons(sB.sid) is None and bar_geom_ok(2)
              and len(files_b) == 1 and os.path.getsize(os.path.join(out_dir, files_b[0])) > 10_000,
              f"files={files_b} sizes={[os.path.getsize(os.path.join(out_dir, f)) for f in files_b]} bar={(mb.width(), mb.height())}")

        # ---------- 6. 一键录制错峰队列中退出尚未启动的选区：其余选区继续启动并各自保存 ----------
        ctrl.close_all_regions()
        wait_closed(0)
        ctrl.open_multiple_regions(5)
        pump(0.3)
        regs5 = ctrl._region_sessions()
        check("准备：一键开启 5 个选区", len(regs5) == 5 and row_count() == 5)
        before_q = set(os.listdir(out_dir))
        mb.btn_all_record.click()  # 首路立即启动，其余 4 路进入 45ms 错峰队列
        pump(0.02)
        queued_sids = [sid for sid, _p in list(ctrl._master_record_queue)]
        check("准备：点击全部录制后存在排队中的选区", len(queued_sids) >= 1, f"queued={queued_sids}")
        q_sid = queued_sids[-1]
        q_sess = ctrl._session_by_id(q_sid)
        q_row = row(q_sid)
        q_tip_ok = "取消本选区排队录制并退出" in q_row["exit"].toolTip()
        q_row["exit"].click()
        pump(0.05)
        check("退出排队中的选区：仅移除它的排队项，其他排队项保留（退出键提示同步）",
              q_tip_ok and q_sid not in [sid for sid, _p in ctrl._master_record_queue]
              and ctrl._session_by_id(q_sid) is None and q_sess is not None and q_sess.closed,
              f"queue={[sid for sid, _p in ctrl._master_record_queue]} tip_ok={q_tip_ok}")
        rest = [s for s in regs5 if s.sid != q_sid]
        all_started = wait_until(lambda: not ctrl._master_record_queue
                                 and all(s.recorder.is_active and s.recorder.phase == "recording" for s in rest), 10.0)
        pump(0.45)
        check("其余 4 个选区继续错峰启动并全部进入录制，悬浮框状态正确",
              all_started and len(rest) == 4 and ctrl.session_count() == 4
              and row_count() == 4 and ctrl.master_bar.row_buttons(q_sid) is None and bar_geom_ok(4)
              and mb.btn_all_record.text() == "停止全部录制" and mb.btn_all_pause.isEnabled(),
              f"phases={[s.recorder.phase for s in rest]} bar={(mb.width(), mb.height())}")
        mb.btn_all_record.click()  # 停止全部
        all_stopped = wait_until(lambda: all(not s.recorder.is_active for s in rest)
                                 and not ctrl._closing_sessions, 18.0)
        pump(0.5)
        files_q = new_files(before_q, ".mp4")
        check("停止全部后 4 个剩余选区各保存 1 个非空 MP4（被退出排队项不产生文件）",
              all_stopped and len(files_q) == 4
              and all(os.path.getsize(os.path.join(out_dir, f)) > 10_000 for f in files_q)
              and mb.btn_all_record.text() == "开始全部录制",
              f"files={files_q}")

        # ---------- 7. 队列中的选区手动点本行「● 录制」：移出队列并手动启动 ----------
        ctrl.close_all_regions()
        wait_closed(0)
        ctrl.open_multiple_regions(5)
        pump(0.3)
        regs5 = ctrl._region_sessions()
        before_m = set(os.listdir(out_dir))
        mb.btn_all_record.click()
        pump(0.02)
        queued_sids = [sid for sid, _p in list(ctrl._master_record_queue)]
        if queued_sids:
            m_sid = queued_sids[-1]
            m_sess = ctrl._session_by_id(m_sid)
            # 悬浮框行内此时为「■ 取消」：按设计只取消排队，不启动录制
            row(m_sid)["record"].click()
            pump(0.05)
            check("行内「■ 取消」只取消排队不启动录制（保持原设计）",
                  (not m_sess.recorder.is_active) and m_sid not in [sid for sid, _p in ctrl._master_record_queue])
            # 再补测 _toggle_record_for：新开一轮，选一个排队项模拟 F9/控制条录制
            mb.btn_all_record.click()
            wait_until(lambda: all(not s.recorder.is_active for s in ctrl._region_sessions()), 15.0)
            ctrl.close_all_regions()
            wait_closed(0)
            ctrl.open_multiple_regions(5)
            pump(0.3)
            regs5 = ctrl._region_sessions()
            before_m2 = set(os.listdir(out_dir))
            mb.btn_all_record.click()
            pump(0.02)
            qs2 = [sid for sid, _p in list(ctrl._master_record_queue)]
            if qs2:
                t_sid = qs2[-1]
                t_sess = ctrl._session_by_id(t_sid)
                ctrl._toggle_record_for(t_sess)  # F9 / 选区控制条「录制」入口
                pump(0.05)
                check("排队中的选区用 F9/控制条手动录制：先移出队列并按手动录制启动",
                      t_sid not in [sid for sid, _p in ctrl._master_record_queue]
                      and t_sess.recorder.is_active)
                wait_until(lambda: not ctrl._master_record_queue
                           and all(s.recorder.is_active for s in ctrl._region_sessions() if s is not t_sess), 10.0)
                mb.btn_all_record.click()
                wait_until(lambda: all(not s.recorder.is_active for s in ctrl._region_sessions()), 18.0)
                pump(0.4)
                files_m = new_files(before_m2, ".mp4")
                check("手动介入后其余选区和手动选区都正常保存 5 个 MP4",
                      len(files_m) == 5 and all(os.path.getsize(os.path.join(out_dir, f)) > 10_000 for f in files_m),
                      f"files={files_m}")
            else:
                check("排队中的选区用 F9/控制条手动录制", False, "没有排队项")
        else:
            check("存在排队中的选区", False)

    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        check("v1.8.4 悬浮框行末退出键测试未抛异常", False, str(exc))
    finally:
        try:
            for s in list(ctrl._region_sessions()):
                if s.recorder.is_active:
                    s.recorder.stop()
            pump(0.6)
            ctrl.close_all_regions()
            wait_closed(0)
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

    print("===== v1.8.4 悬浮框逐选区行末退出键 =====")
    print("  " + ("PASS" if not failures else "FAIL: " + ", ".join(failures)))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())