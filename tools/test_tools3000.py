"""Tools3000 集成功能自检脚本（录屏 / 框选动作条 / 截图翻译 / 工具箱）。

用法：
    .venv\\Scripts\\python.exe tools\\test_tools3000.py [--only recorder,snapshot,toolbox,region]

会在屏幕上短暂显示一个彩色测试窗口并录制它的局部区域，结束后自动关闭。
"""

from __future__ import annotations

import argparse
import ctypes
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import numpy as np
from PySide6.QtCore import QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from app import win32util
from app.config import Config
from app.recorder import RecorderThread, RecordSettings, _FrameComposer, anim_output_size, output_size
from app.snapshot import SnapshotThread, compose_translated_image

TEST_RECT = [160, 160, 640, 360]


class DemoWindow(QWidget):
    """置顶动画窗口：画面持续变化，并提供英文文字给 OCR。"""

    def __init__(self):
        super().__init__(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
        self.setGeometry(*TEST_RECT)
        self._tick = 0
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._step)
        self._timer.start(40)

    def _step(self):
        self._tick += 1
        self.update()

    def paintEvent(self, e):  # noqa: N802
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(18 + (self._tick * 3) % 60, 34, 72))
        p.setPen(QColor("#FFFFFF"))
        f = QFont("Segoe UI")
        f.setPixelSize(40)
        f.setBold(True)
        p.setFont(f)
        p.drawText(QRect(30, 30, 580, 60), Qt.AlignmentFlag.AlignLeft, "Network Settings")
        f2 = QFont("Segoe UI")
        f2.setPixelSize(26)
        p.setFont(f2)
        p.setPen(QColor("#CFE4FF"))
        p.drawText(QRect(30, 110, 580, 40), Qt.AlignmentFlag.AlignLeft, "Proxy Server 127.0.0.1:7890")
        p.drawText(QRect(30, 165, 580, 40), Qt.AlignmentFlag.AlignLeft, "Connection timeout 30 seconds")
        p.drawText(QRect(30, 220, 580, 40), Qt.AlignmentFlag.AlignLeft, "Save Changes")
        # 一个移动的进度块，保证画面有持续变化
        x = 30 + (self._tick * 9) % 520
        p.fillRect(x, 290, 90, 26, QColor("#4FB3FF"))
        p.end()


def _wait(app: QApplication, cond, timeout: float) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    app.processEvents()
    return bool(cond())


def _native_validate(path: str) -> tuple[bool, str, dict]:
    """用进程内解码库校验自研录屏引擎输出（MP4/WebM: OpenCV 逐帧读；GIF/WebP: Pillow 检查动画帧）。"""
    meta: dict = {}
    if not os.path.exists(path):
        return False, "文件不存在", meta
    size = os.path.getsize(path)
    meta["size"] = size
    if size <= 512:
        return False, f"文件过小（{size} 字节）", meta
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    if ext in ("mp4", "webm"):
        import cv2
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            cap.release()
            return False, "OpenCV 无法打开视频文件", meta
        n, w, h = 0, 0, 0
        while n < 30000:
            ok, fr = cap.read()
            if not ok or fr is None:
                break
            n += 1
            h, w = fr.shape[:2]
        cap.release()
        meta.update({"frames": n, "width": w, "height": h})
        valid = n > 0 and w > 0 and h > 0
        return valid, f"自研校验={'OK' if valid else 'FAIL'} frames={n} {w}x{h} {size/1024:.1f}KB", meta
    try:
        from PIL import Image
        with Image.open(path) as im:
            n = int(getattr(im, "n_frames", 1) or 1)
            anim = bool(getattr(im, "is_animated", n > 1))
            fmt_name = im.format
        meta.update({"frames": n, "animated": anim, "width": 0, "height": 0})
        valid = n > 1 and anim
        return valid, f"自研校验={'OK' if valid else 'FAIL'} {fmt_name} frames={n} animated={anim} {size/1024:.1f}KB", meta
    except Exception as exc:  # noqa: BLE001
        return False, f"Pillow 打开失败：{exc}", meta


def _audio_validate(path: str) -> tuple[bool, str, dict]:
    """用 PyAV 解码校验音轨：流信息、采样率、可解码样本数、峰值（确认不是空静音轨）。"""
    meta: dict = {"streams": [], "audio_codec": "", "sample_rate": 0, "samples": 0, "peak": 0.0}
    try:
        import av
    except Exception as exc:  # noqa: BLE001
        return False, f"PyAV 不可用：{exc}", meta
    c = None
    try:
        c = av.open(path)
        meta["streams"] = [(s.type, s.codec_context.name) for s in c.streams]
        if not c.streams.audio:
            return False, f"没有音轨（streams={meta['streams']}）", meta
        ast = c.streams.audio[0]
        meta["audio_codec"] = ast.codec_context.name
        meta["sample_rate"] = int(ast.codec_context.sample_rate or 0)
        peak = 0.0
        samples = 0
        for fr in c.decode(ast):
            arr = fr.to_ndarray()
            if arr.size:
                samples += int(fr.samples or 0)
                peak = max(peak, float(np.abs(arr).max()))
        meta["samples"] = samples
        meta["peak"] = round(peak, 4)
        valid = samples > 0 and meta["sample_rate"] == 48000 and peak > 0.02
        return valid, (f"音轨={meta['audio_codec']} {meta['sample_rate']}Hz 样本={samples} "
                       f"峰值={peak:.3f} streams={meta['streams']}"), meta
    except Exception as exc:  # noqa: BLE001
        return False, f"音轨解码失败：{exc}", meta
    finally:
        if c is not None:
            try:
                c.close()
            except Exception:
                pass


def _media_timings(path: str) -> dict:
    """读取视频/音频流时长、视频帧 PTS 与最大帧间隔（用于 v1.7.2 音画同步与卡顿回归测试）。

    注意：同一个 PyAV 容器里先后 decode 视频和音频可能拿不到音频帧，这里分别打开容器，
    视频用 demux 读包时间戳（无需解码，快且拿到 VFR 真实时间轴），音频按解码样本数折算时长。
    """
    out = {"vdur": None, "adur": None, "frames": 0, "pts": [], "max_gap": 0.0,
           "vcodec": "", "acodec": ""}
    try:
        import av
    except Exception:
        return out
    with av.open(path) as c:
        v = c.streams.video[0]
        out["vcodec"] = v.codec_context.name
        pts = []
        last_end = 0.0
        for pkt in c.demux(v):
            if pkt.pts is None or pkt.dts is None:
                continue
            t = float(pkt.pts * pkt.time_base)
            pts.append(t)
            d = float(pkt.duration * pkt.time_base) if pkt.duration else 0.0
            last_end = max(last_end, t + d)
        out["pts"] = pts
        out["frames"] = len(pts)
        if v.duration:
            out["vdur"] = float(v.duration * v.time_base)
        else:
            out["vdur"] = last_end if last_end > 0 else (max(pts) if pts else None)
        if len(pts) >= 2:
            out["max_gap"] = max(pts[i] - pts[i - 1] for i in range(1, len(pts)))
        if c.streams.audio:
            out["acodec"] = c.streams.audio[0].codec_context.name
    if out["acodec"]:
        try:
            import av
            with av.open(path) as c:
                a = c.streams.audio[0]
                if a.duration:
                    out["adur"] = float(a.duration * a.time_base)
                else:
                    n = 0
                    for fr in c.decode(a):
                        n += int(fr.samples or 0)
                    out["adur"] = n / float(a.codec_context.sample_rate or 48000)
        except Exception:
            pass
    if out["adur"] is None and out["acodec"]:
        pass
    return out


# ---------------------------------------------------------------------
# 1. 录屏引擎（v1.7.2 自研进程内引擎 + 系统声音/麦克风音频 + 墙钟时间轴同步）
# ---------------------------------------------------------------------
def test_recorder(app: QApplication) -> bool:
    print("\n=== 1. 自研录屏引擎：MP4 / WebM / GIF / WebP + 缩放/时长/水印 + 自动缩放 + 点击 + 音频 ===")
    ok_all = True

    # 1a. 尺寸计算 / 水印 / 音频下混与重采样 / 去外部编码依赖 单元验证
    from app import audio_capture as ac_mod
    x8 = np.zeros((480, 8), dtype=np.int16)
    x8[:, 0] = 10000
    x8[:, 1] = -10000
    x8[:, 2] = 5000  # 中置声道应混入左右声道
    st = ac_mod.downmix_to_stereo(x8, 8)
    dm_ok = (st.shape == (480, 2) and st.dtype == np.float32 and float(st[0, 0]) > 0.4
             and float(st[0, 1]) < -0.1)
    rs = ac_mod.resample_audio(st, 44100, 48000)
    rs_ok = (rs.shape == (int(round(480 * 48000 / 44100.0)), 2))
    print(f"  音频单元验证：8 声道下混={'OK' if dm_ok else 'FAIL'}（峰值 {float(np.abs(st).max()):.3f}）"
          f" 44.1k→48k 重采样 {'OK' if rs_ok else 'FAIL'}（{st.shape[0]}→{rs.shape[0]} 帧）")
    if not (dm_ok and rs_ok):
        print("  [FAIL] 音频下混/重采样单元验证失败")
        ok_all = False
    loops, mics = ac_mod.list_audio_devices()
    print(f"  WASAPI 设备枚举：回环 {len(loops)} 个，麦克风 {len(mics)} 个")
    if not loops:
        print("  [WARN] 当前机器未枚举到系统声音回环设备（音频端到端测试可能只录画面）")
    assert output_size(640, 360, 320) == (320, 180)
    assert output_size(641, 361, 0) == (640, 360)
    assert anim_output_size(1280, 720, 720) == (720, 405)
    s = RecordSettings(rect=tuple(TEST_RECT), auto_zoom=True, zoom_factor=1.4, zoom_hold_ms=400,
                       click_ripple=True, include_cursor=True)
    comp = _FrameComposer(s, 200, 120)
    comp.on_click(100, 60, 0.0)
    zmax = 0.0
    for i in range(1, 15):
        frame = np.zeros((120, 200, 3), dtype=np.uint8)
        out = comp.compose(frame, i * 0.03, (100, 60))
        assert out.shape == (120, 200, 3)
        zmax = max(zmax, comp.zoom)
    print(f"  自动缩放峰值 zoom={zmax:.3f}（目标 {s.zoom_factor}）")
    if not (zmax > 1.15):
        print("  [FAIL] 自动缩放未生效")
        ok_all = False
    # 等待缩放回落
    for i in range(15, 80):
        comp.compose(np.zeros((120, 200, 3), dtype=np.uint8), i * 0.03, None)
    print(f"  回落后 zoom={comp.zoom:.3f}")
    if comp.zoom > 1.02:
        print("  [FAIL] 自动缩放未回落")
        ok_all = False

    # 水印绘制单元验证：时间水印 + 中文自定义水印应在纯黑画面上留下亮像素
    s_wm = RecordSettings(rect=(0, 0, 200, 120), fmt="mp4", auto_zoom=False, click_ripple=False,
                          include_cursor=False, watermark_time=True, watermark_text="测试水印")
    comp_wm = _FrameComposer(s_wm, 200, 120)
    plain = np.zeros((120, 200, 3), dtype=np.uint8)
    marked = comp_wm.compose(plain.copy(), 0.0, None)
    wm_pixels = int((marked.max(axis=2) > 80).sum())
    print(f"  水印单元验证：亮点像素={wm_pixels}（时间水印 + 自定义文字“测试水印”）")
    if wm_pixels < 30:
        print("  [FAIL] 水印未绘制")
        ok_all = False
    import app.recorder as rec_mod
    if any(hasattr(rec_mod, n) for n in ("find_ffmpeg", "build_ffmpeg_args")):
        print("  [FAIL] 仍保留旧外部编码接口")
        ok_all = False
    else:
        print("  自研引擎校验=OK（进程内编码，无外部编码程序依赖）")

    # 1b. 实际逐格式录制（用 RecorderController，走完整 UI 指示条/边框链路）
    from app.recorder_ui import RecorderController
    out_dir = os.path.join(ROOT, "cache", "test_recordings")
    os.makedirs(out_dir, exist_ok=True)
    user32 = ctypes.windll.user32

    for fmt, usec in (("mp4", 1_800_000), ("webm", 1_400_000), ("gif", 1_600_000), ("webp", 1_600_000)):
        cfg = Config(path=os.path.join(out_dir, f"test_cfg_{fmt}.json"))
        cfg.set("record.format", fmt)
        cfg.set("record.fps", 15)
        cfg.set("record.crf", 30)
        cfg.set("record.countdown_s", 1)
        cfg.set("record.auto_zoom", True)
        cfg.set("record.zoom_factor", 1.35)
        cfg.set("record.zoom_hold_ms", 700)
        cfg.set("record.click_ripple", True)
        cfg.set("record.include_cursor", True)
        cfg.set("record.output_dir", out_dir)
        cfg.set("record.max_output_width", 0)
        cfg.set("record.max_duration_s", 0)
        cfg.set("record.watermark_time", False)
        cfg.set("record.watermark_text", "")
        cfg.set("record.copy_path_after_save", False)
        cfg.set("record.reveal_after_save", False)
        cfg.set("record.audio_system", True)
        cfg.set("record.audio_mic", False)
        cfg.save()
        rc = RecorderController(cfg)
        finished = []
        notes = []
        rc.finished.connect(lambda ok, msg, f=fmt: finished.append((ok, msg)))
        rc.notify.connect(lambda msg, err, f=fmt, ns=notes: (ns.append((msg, err)), print(f"  [{f}] notify({err}): {msg}")))
        started = rc.start(tuple(TEST_RECT))
        if not started:
            print(f"  [FAIL] {fmt}: start() 返回 False")
            ok_all = False
            continue
        # 等倒计时结束进入录制，然后模拟一次左键点击 + 等 1.4 秒后停止
        t0 = time.time()
        clicked = False
        while not finished and time.time() - t0 < 12:
            app.processEvents()
            dt = time.time() - t0
            if not clicked and dt > 1.6:
                user32.SetCursorPos(TEST_RECT[0] + 330, TEST_RECT[1] + 190)
                time.sleep(0.05)
                user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
                time.sleep(0.06)
                user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
                clicked = True
            if dt > 1.0 + usec / 1e6:
                rc.stop()
            time.sleep(0.02)
        app.processEvents()
        if not finished:
            print(f"  [FAIL] {fmt}: 等待录制结束超时")
            rc.shutdown()
            ok_all = False
            continue
        ok, msg = finished[0]
        if not ok:
            print(f"  [FAIL] {fmt}: {msg}")
            ok_all = False
            continue
        valid, vinfo, _meta = _native_validate(msg)
        size = os.path.getsize(msg)
        print(f"  [{'PASS' if valid else 'FAIL'}] {fmt}: {os.path.basename(msg)}  {size/1024:.1f} KB  {vinfo}")
        if not valid:
            ok_all = False
        if fmt in ("gif", "webp"):
            hint_ok = any("不支持音频" in m for m, _ in notes)
            print(f"  [{'PASS' if hint_ok else 'FAIL'}] {fmt}: 动图不支持音频的提示={'OK' if hint_ok else '缺失'}")
            if not hint_ok:
                ok_all = False
        else:
            expect_codec = "aac" if fmt == "mp4" else "opus"
            _a_ok, a_info, a_meta = _audio_validate(msg)
            has_track = (a_meta.get("audio_codec") == expect_codec and int(a_meta.get("samples", 0)) > 0)
            print(f"  [{'PASS' if has_track else 'FAIL'}] {fmt}: 音轨校验（期望 {expect_codec}）{a_info}")
            if not has_track:
                ok_all = False
        try:
            rc.indicator.close()
            rc.border.close()
            rc.deleteLater()
        except Exception:
            pass

    # 1c. 新功能端到端：输出宽度缩放到 320 + 最长录制 1 秒自动停止（不调用 stop）+ 完成后复制路径到剪贴板
    cfg2 = Config(path=os.path.join(out_dir, "test_cfg_engine.json"))
    cfg2.set("record.format", "mp4")
    cfg2.set("record.fps", 12)
    cfg2.set("record.crf", 24)
    cfg2.set("record.countdown_s", 0)
    cfg2.set("record.auto_throttle", False)
    cfg2.set("record.auto_zoom", False)
    cfg2.set("record.click_ripple", False)
    cfg2.set("record.include_cursor", False)
    cfg2.set("record.max_output_width", 320)
    cfg2.set("record.max_duration_s", 1)
    cfg2.set("record.watermark_time", True)
    cfg2.set("record.watermark_text", "水印测试")
    cfg2.set("record.copy_path_after_save", True)
    cfg2.set("record.reveal_after_save", False)
    cfg2.set("record.ask_save_path", False)
    cfg2.set("record.output_dir", out_dir)
    cfg2.save()
    rc2 = RecorderController(cfg2)
    fin2 = []
    rc2.finished.connect(lambda ok, msg: fin2.append((ok, msg)))
    rc2.notify.connect(lambda msg, err: print(f"  [engine] notify({err}): {msg}"))
    t0 = time.time()
    if not rc2.start((TEST_RECT[0], TEST_RECT[1], 640, 360)):
        print("  [FAIL] 新功能录制 start() 返回 False")
        ok_all = False
    else:
        while not fin2 and time.time() - t0 < 9:
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()
        elapsed = time.time() - t0
        if not fin2:
            print("  [FAIL] 新功能录制：最长时长未自动停止（超时）")
            rc2.shutdown()
            ok_all = False
        else:
            ok2, msg2 = fin2[0]
            valid2, info2, meta2 = _native_validate(msg2) if ok2 else (False, msg2, {})
            clip_ok = QGuiApplication.clipboard().text() == msg2 if ok2 else False
            size_ok = (meta2.get("width") == 320 and meta2.get("height") == 180)
            time_ok = 0.6 <= elapsed <= 6.0
            # 缩放输出（320×180）上的水印也要清晰可见：读取首帧检查右下角亮色像素
            wm_px = 0
            if ok2 and os.path.exists(msg2):
                try:
                    import cv2
                    cap_w = cv2.VideoCapture(msg2)
                    okf, fr = cap_w.read()
                    cap_w.release()
                    if okf and fr is not None:
                        hh, ww = fr.shape[:2]
                        roi = fr[int(hh * 0.68):, int(ww * 0.30):]
                        wm_px = int((roi.max(axis=2) > 170).sum())
                except Exception:
                    wm_px = 0
            wm_ok = wm_px > 40
            passed = bool(ok2 and valid2 and size_ok and clip_ok and time_ok and wm_ok)
            print(f"  [{'PASS' if passed else 'FAIL'}] 自研引擎新功能：自动停止耗时={elapsed:.2f}s（设定 1s）"
                  f" 分辨率={meta2.get('width')}x{meta2.get('height')}（设定 320x180）"
                  f" 水印亮点={wm_px} 剪贴板路径={'OK' if clip_ok else 'FAIL'} {info2}")
            if not passed:
                ok_all = False
            try:
                rc2.indicator.close()
                rc2.border.close()
                rc2.deleteLater()
            except Exception:
                pass

    # 1d. v1.7.1 音频端到端：播放 440Hz 测试音 → 系统声音回环 / 系统声音+麦克风 录制 → 校验封装后的音轨
    print("  --- v1.7.1 音频录屏端到端（播放 440Hz 测试音，验证捕获的音轨非空）---")
    import math
    import wave
    import winsound
    tone_path = os.path.join(out_dir, "audio_test_tone.wav")
    sr_t = 48000
    n_t = int(sr_t * 5.0)
    tt = np.arange(n_t, dtype=np.float32) / float(sr_t)
    sig_t = (np.sin(2 * math.pi * 440.0 * tt) * 0.35 * 32767.0).astype("<i2")
    stereo_t = np.stack([sig_t, sig_t], axis=1).reshape(-1)
    with wave.open(tone_path, "wb") as wf_t:
        wf_t.setnchannels(2)
        wf_t.setsampwidth(2)
        wf_t.setframerate(sr_t)
        wf_t.writeframes(stereo_t.tobytes())

    audio_tmp_root = os.path.join(ROOT, "cache", "audio_tmp")
    before_tmp = set(os.listdir(audio_tmp_root)) if os.path.isdir(audio_tmp_root) else set()

    def _run_audio_case(name: str, fmt: str, secs: int, mic: bool, expect_codec: str) -> bool:
        cfgp = os.path.join(out_dir, f"test_cfg_audio_{name}.json")
        c = Config(path=cfgp)
        settings = {
            "record.format": fmt, "record.fps": 15, "record.crf": 28, "record.countdown_s": 0,
            "record.auto_throttle": False, "record.auto_zoom": False, "record.click_ripple": False,
            "record.include_cursor": False, "record.max_output_width": 320,
            "record.max_duration_s": secs, "record.watermark_time": False, "record.watermark_text": "",
            "record.ask_save_path": False, "record.copy_path_after_save": False,
            "record.reveal_after_save": False, "record.output_dir": out_dir,
            "record.audio_system": True, "record.audio_mic": bool(mic),
            "record.audio_system_device": "", "record.audio_mic_device": "",
        }
        for k, v in settings.items():
            c.set(k, v)
        c.save()
        rc_a = RecorderController(c)
        fin_a = []
        notes_a = []
        rc_a.finished.connect(lambda ok, msg: fin_a.append((ok, msg)))
        rc_a.notify.connect(lambda msg, err: (notes_a.append((msg, err)), print(f"  [{name}] notify({err}): {msg}")))
        started = False
        try:
            winsound.PlaySound(tone_path, winsound.SND_FILENAME | winsound.SND_ASYNC)
            time.sleep(0.25)
            t0 = time.time()
            started = rc_a.start(tuple(TEST_RECT))
            if not started:
                print(f"  [FAIL] {name}: start() 返回 False")
                return False
            while not fin_a and time.time() - t0 < 16:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()
        finally:
            try:
                winsound.PlaySound(None, 0)
            except Exception:
                pass
        if not fin_a:
            print(f"  [FAIL] {name}: 录制超时未结束")
            rc_a.shutdown()
            return False
        ok_a, msg_a = fin_a[0]
        try:
            rc_a.indicator.close()
            rc_a.border.close()
            rc_a.deleteLater()
        except Exception:
            pass
        if not ok_a:
            print(f"  [FAIL] {name}: {msg_a}")
            return False
        video_ok, video_info, _vmeta = _native_validate(msg_a)
        _a_ok, audio_info, audio_meta = _audio_validate(msg_a)
        tim = _media_timings(msg_a)
        av_diff = (abs(float(tim["vdur"]) - float(tim["adur"]))
                   if tim["vdur"] is not None and tim["adur"] is not None else 99.0)
        checks = {
            "video": video_ok,
            "codec": audio_meta.get("audio_codec") == expect_codec,
            "sample_rate": int(audio_meta.get("sample_rate", 0)) == 48000,
            "samples": int(audio_meta.get("samples", 0)) >= 48000,  # 至少 1 秒解码样本（录制 2 秒）
            "peak": float(audio_meta.get("peak", 0.0)) > 0.02,       # 确实录到了 440Hz 测试音而非空静音轨
            "sync": av_diff <= 0.12,                                 # v1.7.2 音画时长对齐（含 AAC 帧粒度）
        }
        passed = all(checks.values())
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}: {os.path.basename(msg_a)} "
              f"{os.path.getsize(msg_a)/1024:.1f}KB 视频[{video_info}] 音频[{audio_info}] "
              f"时长(v/a={tim['vdur']:.3f}/{tim['adur']:.3f}s, 差={av_diff*1000:.0f}ms) "
              f"checks={checks} 提示={[m for m, _ in notes_a]}")
        return passed

    if not loops:
        print("  [SKIP] 没有可用的系统声音回环设备，跳过音频端到端测试")
    else:
        if not _run_audio_case("mp4系统声音", "mp4", 2, False, "aac"):
            ok_all = False
        if not _run_audio_case("webm系统+麦克风", "webm", 2, True, "opus"):
            ok_all = False

    # 1e. v1.7.2 音画同步回归：用稀疏帧时间戳模拟“抓帧掉帧”，视频时长必须按真实墙钟时间走，
    #     不能按 帧数/帧率 缩短（旧版 OpenCV 引擎会把 0.875s 压成 0.417s，导致画面提前结束/音画错位）
    print("  --- v1.7.2 音画同步回归（稀疏时间戳模拟掉帧 + 音频时长对齐）---")
    from app.recorder import _VideoEncoder
    sync_dir = os.path.join(out_dir, "sync_test")
    shutil.rmtree(sync_dir, ignore_errors=True)
    os.makedirs(sync_dir, exist_ok=True)
    sp_video = os.path.join(sync_dir, "sparse_silent.mp4")
    sp_wav = os.path.join(sync_dir, "sparse.wav")
    ticks = [0, 1, 2, 4, 6, 8, 10, 12, 15, 20]  # 24fps 下最后时间戳 20 → 期望时长 21/24=0.875s
    want_dur = (ticks[-1] + 1) / 24.0
    try:
        s_v = RecordSettings(rect=(0, 0, 320, 180), fmt="mp4", fps=24, crf=23,
                             auto_zoom=False, click_ripple=False, include_cursor=False,
                             watermark_time=False, watermark_text="")
        enc_sp = _VideoEncoder(s_v, 320, 180, sp_video, 320, 180)
        for i, tk in enumerate(ticks):
            fr_sp = np.full((180, 320, 3), (i * 23) % 255, dtype=np.uint8)
            fr_sp[30:110, 30:220] = (255 - i * 15, 200, 80)
            enc_sp.write(fr_sp, pts_tick=tk)
        enc_sp.close()
        n_sp = int(round(want_dur * 48000))
        t_sp = np.arange(n_sp, dtype=np.float32) / 48000.0
        sig_sp = (np.sin(2 * math.pi * 440.0 * t_sp) * 0.3 * 32767.0).astype("<i2")
        with wave.open(sp_wav, "wb") as w_sp:
            w_sp.setnchannels(2); w_sp.setsampwidth(2); w_sp.setframerate(48000)
            w_sp.writeframes(np.stack([sig_sp, sig_sp], axis=1).reshape(-1).tobytes())
        ac_mod.mux_audio_to_video(sp_video, sp_wav, "mp4")
        tm_sp = _media_timings(sp_video)
        old_dur = len(ticks) / 24.0
        sp_sync = (tm_sp["vdur"] is not None and tm_sp["adur"] is not None
                   and abs(tm_sp["vdur"] - want_dur) <= 0.06
                   and abs(tm_sp["vdur"] - tm_sp["adur"]) <= 0.08
                   and tm_sp["frames"] == len(ticks)
                   and tm_sp["vcodec"] == "h264" and tm_sp["acodec"] == "aac")
        print(f"  [{'PASS' if sp_sync else 'FAIL'}] 稀疏时间戳视频：{tm_sp['frames']} 帧 → 视频 {tm_sp['vdur']:.3f}s "
              f"（期望 {want_dur:.3f}s；旧算法只有 {old_dur:.3f}s） 音频 {tm_sp['adur']:.3f}s "
              f"codec={tm_sp['vcodec']}/{tm_sp['acodec']}")
        if not sp_sync:
            ok_all = False
    except Exception as exc:  # noqa: BLE001
        print(f"  [FAIL] 稀疏时间戳同步测试异常：{exc}")
        ok_all = False

    # 1f. v1.7.2 多选区并发录制端到端：选区1开录 1.2s 后再开选区2，选区1 先停、选区2 继续录完。
    #     校验：两路都成功、音画时长对齐、两路都有声音、后开的选区不会让第一路画面卡住。
    print("  --- v1.7.2 双选区并发录制（错峰开录/独立停止/音画同步/画面不卡住）---")
    sound_on = bool(loops)
    dual_dir = os.path.join(out_dir, "dual_test")
    os.makedirs(dual_dir, exist_ok=True)
    tone_dual = os.path.join(dual_dir, "tone_dual.wav")
    try:
        import math as _math
        sr_d = 48000; n_d = int(sr_d * 6.0)
        td = np.arange(n_d, dtype=np.float32) / float(sr_d)
        sig_d = (np.sin(2 * _math.pi * 440.0 * td) * 0.30 * 32767.0).astype("<i2")
        with wave.open(tone_dual, "wb") as w_d:
            w_d.setnchannels(2); w_d.setsampwidth(2); w_d.setframerate(sr_d)
            w_d.writeframes(np.stack([sig_d, sig_d], axis=1).reshape(-1).tobytes())
        cfg_d1 = Config(path=os.path.join(dual_dir, "cfg_dual1.json"))
        cfg_d2 = Config(path=os.path.join(dual_dir, "cfg_dual2.json"))
        for cd in (cfg_d1, cfg_d2):
            for k, v in {
                "record.format": "mp4", "record.fps": 30, "record.crf": 24, "record.countdown_s": 0,
                "record.auto_throttle": False, "record.auto_zoom": False, "record.click_ripple": False,
                "record.include_cursor": False, "record.max_output_width": 320, "record.max_duration_s": 0,
                "record.watermark_time": False, "record.watermark_text": "",
                "record.ask_save_path": False, "record.copy_path_after_save": False,
                "record.reveal_after_save": False, "record.output_dir": dual_dir,
                "record.audio_system": True, "record.audio_mic": False,
                "record.audio_system_device": "", "record.audio_mic_device": "",
            }.items():
                cd.set(k, v)
            cd.save()
        rc_d1 = RecorderController(cfg_d1); rc_d2 = RecorderController(cfg_d2)
        fin_d1 = []; fin_d2 = []
        rc_d1.finished.connect(lambda ok, msg: fin_d1.append((ok, msg)))
        rc_d2.finished.connect(lambda ok, msg: fin_d2.append((ok, msg)))
        rc_d1.notify.connect(lambda msg, err: print(f"  [dual1] notify({err}): {msg}") if "GIF" not in msg else None)
        rc_d2.notify.connect(lambda msg, err: print(f"  [dual2] notify({err}): {msg}") if "GIF" not in msg else None)
        r_d1 = tuple(TEST_RECT)
        r_d2 = (TEST_RECT[0] + 80, TEST_RECT[1] + 40, 480, 300)
        start_ok = False
        try:
            if sound_on:
                winsound.PlaySound(tone_dual, winsound.SND_FILENAME | winsound.SND_ASYNC)
                time.sleep(0.25)
            t0_d = time.time()
            start_ok = rc_d1.start(r_d1)
            started2 = stopped1 = stopped2 = False
            while time.time() - t0_d < 14:
                app.processEvents(); time.sleep(0.02)
                el = time.time() - t0_d
                if not started2 and el >= 1.4 and start_ok:
                    started2 = rc_d2.start(r_d2)
                    print(f"  [dual] 第二选区开录={started2}（第 {el:.2f}s）")
                if not stopped1 and el >= 3.0 and start_ok:
                    rc_d1.stop(); stopped1 = True
                if not stopped2 and el >= 4.2 and started2:
                    rc_d2.stop(); stopped2 = True
                if fin_d1 and fin_d2:
                    break
        finally:
            try:
                winsound.PlaySound(None, 0)
            except Exception:
                pass
        app.processEvents()
        for rc_d in (rc_d1, rc_d2):
            try:
                rc_d.indicator.close(); rc_d.border.close(); rc_d.deleteLater()
            except Exception:
                pass
        dual_ok = bool(start_ok and fin_d1 and fin_d2 and fin_d1[0][0] and fin_d2[0][0])
        if not dual_ok:
            print(f"  [FAIL] 双选区并发录制失败：start={start_ok} fin1={fin_d1} fin2={fin_d2}")
            ok_all = False
        else:
            p1_d = fin_d1[0][1]; p2_d = fin_d2[0][1]
            tm1 = _media_timings(p1_d); tm2 = _media_timings(p2_d)
            diff1 = abs(tm1["vdur"] - tm1["adur"]) if (tm1["vdur"] and tm1["adur"]) else 99.0
            diff2 = abs(tm2["vdur"] - tm2["adur"]) if (tm2["vdur"] and tm2["adur"]) else 99.0
            peak1 = peak2 = 0.0
            if sound_on:
                _, _, am1 = _audio_validate(p1_d); _, _, am2 = _audio_validate(p2_d)
                peak1 = float(am1.get("peak", 0.0)); peak2 = float(am2.get("peak", 0.0))
            checks_d = {
                "dual1_ok": fin_d1[0][0], "dual2_ok": fin_d2[0][0],
                "h264": tm1["vcodec"] == "h264" and tm2["vcodec"] == "h264",
                "sync1": diff1 <= 0.12, "sync2": diff2 <= 0.12,
                "audio1": (not sound_on) or peak1 > 0.02, "audio2": (not sound_on) or peak2 > 0.02,
                # 画面不卡住：第一路在后开的选区录制期间仍保持足够帧数，且任意两帧间隔不超过 0.40s
                "no_freeze": (tm1["frames"] >= 45 and tm1["max_gap"] <= 0.40
                              and tm2["frames"] >= 50 and tm2["max_gap"] <= 0.40),
            }
            dual_pass = all(checks_d.values())
            print(f"  [{'PASS' if dual_pass else 'FAIL'}] 双选区并发：选区1 {tm1['frames']}帧 v/a={tm1['vdur']:.3f}/{tm1['adur']:.3f}s "
                  f"最大帧间隔={tm1['max_gap']*1000:.0f}ms peak={peak1:.2f} | 选区2 {tm2['frames']}帧 "
                  f"v/a={tm2['vdur']:.3f}/{tm2['adur']:.3f}s 最大帧间隔={tm2['max_gap']*1000:.0f}ms peak={peak2:.2f} "
                  f"checks={checks_d}")
            if not dual_pass:
                ok_all = False
    except Exception as exc:  # noqa: BLE001
        print(f"  [FAIL] 双选区并发录制测试异常：{exc}")
        ok_all = False

    # 1g. v1.7.2 暂停/继续回归：录制中暂停 1.2s 再继续，暂停时段不进入成片，音画时长仍一致
    print("  --- v1.7.2 暂停/继续（暂停时段剔除 + 音画同步）---")
    pause_dir = os.path.join(out_dir, "pause_test")
    os.makedirs(pause_dir, exist_ok=True)
    try:
        cfg_p = Config(path=os.path.join(pause_dir, "cfg_pause.json"))
        for k, v in {
            "record.format": "mp4", "record.fps": 15, "record.crf": 26, "record.countdown_s": 0,
            "record.auto_throttle": False, "record.auto_zoom": False, "record.click_ripple": False,
            "record.include_cursor": False, "record.max_output_width": 320, "record.max_duration_s": 2,
            "record.watermark_time": False, "record.watermark_text": "",
            "record.ask_save_path": False, "record.copy_path_after_save": False,
            "record.reveal_after_save": False, "record.output_dir": pause_dir,
            "record.audio_system": True, "record.audio_mic": False,
            "record.audio_system_device": "", "record.audio_mic_device": "",
        }.items():
            cfg_p.set(k, v)
        cfg_p.save()
        rc_p = RecorderController(cfg_p)
        fin_p = []
        rc_p.finished.connect(lambda ok, msg: fin_p.append((ok, msg)))
        rc_p.notify.connect(lambda msg, err: print(f"  [pause] notify({err}): {msg}"))
        pause_ok = False
        try:
            if sound_on:
                winsound.PlaySound(tone_dual, winsound.SND_FILENAME | winsound.SND_ASYNC)
                time.sleep(0.25)
            t0_p = time.time()
            started_p = rc_p.start(tuple(TEST_RECT))
            paused_at = resumed_at = None
            saw_paused = False
            while time.time() - t0_p < 14:
                app.processEvents(); time.sleep(0.02)
                el = time.time() - t0_p
                if paused_at is None and el >= 1.1:
                    rc_p.toggle_pause(); paused_at = time.time()
                elif paused_at is not None and resumed_at is None and time.time() - paused_at >= 1.2:
                    if rc_p.paused is True:
                        saw_paused = True
                    rc_p.toggle_pause(); resumed_at = time.time()
                if fin_p:
                    break
        finally:
            try:
                winsound.PlaySound(None, 0)
            except Exception:
                pass
        app.processEvents()
        try:
            rc_p.indicator.close(); rc_p.border.close(); rc_p.deleteLater()
        except Exception:
            pass
        if not started_p or not fin_p or not fin_p[0][0]:
            print(f"  [FAIL] 暂停/继续录制失败：start={started_p} fin={fin_p}")
            ok_all = False
        else:
            p_path = fin_p[0][1]
            tm_p = _media_timings(p_path)
            diff_p = abs(tm_p["vdur"] - tm_p["adur"]) if (tm_p["vdur"] and tm_p["adur"]) else 99.0
            peak_p = 0.0
            if sound_on:
                _, _, am_p = _audio_validate(p_path)
                peak_p = float(am_p.get("peak", 0.0))
            total_wall = (resumed_at - t0_p) if resumed_at else 0.0
            checks_p = {
                "saw_paused": saw_paused,
                "duration": tm_p["vdur"] is not None and 1.85 <= tm_p["vdur"] <= 2.20,
                "sync": diff_p <= 0.12,
                "no_pause_gap": tm_p["max_gap"] <= 0.40,
                "audio": (not sound_on) or peak_p > 0.02,
            }
            pause_pass = all(checks_p.values())
            print(f"  [{'PASS' if pause_pass else 'FAIL'}] 暂停/继续：墙钟总时长={total_wall:.2f}s（含暂停1.2s） "
                  f"成片 v/a={tm_p['vdur']:.3f}/{tm_p['adur']:.3f}s 帧={tm_p['frames']} "
                  f"最大帧间隔={tm_p['max_gap']*1000:.0f}ms peak={peak_p:.2f} checks={checks_p}")
            if not pause_pass:
                ok_all = False
    except Exception as exc:  # noqa: BLE001
        print(f"  [FAIL] 暂停/继续测试异常：{exc}")
        ok_all = False

    after_tmp = set(os.listdir(audio_tmp_root)) if os.path.isdir(audio_tmp_root) else set()
    leaked = sorted(after_tmp - before_tmp)
    if leaked:
        print(f"  [FAIL] 音频临时目录未清理：{leaked}")
        ok_all = False
    else:
        print("  音频临时目录清理=OK（无残留临时 WAV 目录）")
    return ok_all


# ---------------------------------------------------------------------
# 2. 截图翻译成图（合成 + 完整 OCR/离线翻译链路）
# ---------------------------------------------------------------------
def test_snapshot(app: QApplication, demo: DemoWindow) -> bool:
    print("\n=== 2. 截图翻译成图 ===")
    ok_all = True

    # 2a. 合成函数单元测试
    frame = np.full((220, 520, 3), 235, dtype=np.uint8)
    blocks = [{"text": "Network Settings", "translation": "网络设置",
               "x": 30, "y": 40, "w": 300, "h": 60}]
    disp = {"mode": "translation", "bg_color": "#0E1216", "bg_alpha": 255, "text_color": "#FFFFFF",
            "outline": True, "outline_color": "#000000", "font_family": "Microsoft YaHei UI",
            "font_scale": 1.0, "min_font_px": 10, "max_font_px": 40}
    img = compose_translated_image(frame, blocks, disp)
    out_png = os.path.join(ROOT, "cache", "snapshot_compose_test.png")
    saved = img.save(out_png, "PNG")
    changed = int(np.asarray(frame)[0:1, 0:1].mean())  # 仅用于占位
    print(f"  合成图 {img.width()}x{img.height()} 保存={'OK' if saved else 'FAIL'} -> {out_png}")
    if not saved or img.isNull() or img.width() != 520 or img.height() != 220:
        ok_all = False

    # 2b. 完整链路：抓屏 → RapidOCR → Argos 离线翻译 → 合成 PNG
    cfg = Config(path=os.path.join(ROOT, "cache", "test_snapshot_cfg.json"))
    cfg.set("translate.provider", "argos")
    cfg.set("translate.offline.models_dir", os.path.join(ROOT, "models"))
    cfg.set("language.source", "en")
    cfg.set("language.target", "zh-CN")
    cfg.set("ocr.engine", "rapidocr")
    cfg.set("ocr.merge_lines", False)
    cfg.set("display.mode", "translation")
    cfg.set("display.bg_alpha", 235)
    cfg.save()

    demo.raise_()
    demo.repaint()
    for _ in range(10):
        app.processEvents()
        time.sleep(0.03)

    res = []
    th = SnapshotThread(cfg.data, tuple(TEST_RECT), None)
    th.done.connect(lambda ok, msg, image: res.append((ok, msg, image)))
    th.start()
    _wait(app, lambda: bool(res), 60)
    if not res:
        print("  [FAIL] 截图翻译线程超时")
        return False
    ok, msg, image = res[0]
    if not ok or image is None:
        print(f"  [FAIL] {msg}")
        th.wait(1500)
        return False
    size = os.path.getsize(msg) if os.path.exists(msg) else 0
    print(f"  [{'PASS' if size > 5000 else 'FAIL'}] 完整截图翻译: {msg} ({size/1024:.1f} KB, {image.width()}x{image.height()})")
    if size <= 5000:
        ok_all = False
    th.wait(1000)
    return ok_all


# ---------------------------------------------------------------------
# 3. 工具箱（剪贴板历史 + 离线文本翻译）
# ---------------------------------------------------------------------
def test_toolbox(app: QApplication) -> bool:
    print("\n=== 3. 工具箱：剪贴板历史 / 文本翻译 ===")
    ok_all = True
    from app.toolbox import (ClipboardStore, ClipboardWatcher, TextTranslateThread,
                             ToolboxDialog, DATA_DIR)
    tmp = os.path.join(ROOT, "cache", "test_clip.json")
    if os.path.exists(tmp):
        os.remove(tmp)
    store = ClipboardStore(path=tmp, max_items=10)
    for i in range(12):
        store.add(f"item {i}")
    store.add("item 11")  # 去重（与首条相同）
    items = store.items()
    print(f"  剪贴板历史条数={len(items)}（上限10），首条={items[0]['text']!r}")
    if len(items) != 10 or items[0]["text"] != "item 11":
        print("  [FAIL] 剪贴板历史限量/去重异常")
        ok_all = False
    store.clear()
    if store.items():
        ok_all = False

    # 离线翻译线程
    cfg = Config(path=os.path.join(ROOT, "cache", "test_toolbox_cfg.json"))
    cfg.set("translate.provider", "argos")
    cfg.set("translate.offline.models_dir", os.path.join(ROOT, "models"))
    cfg.save()
    res = []
    th = TextTranslateThread(cfg.data, "Network Settings\nSave Changes", "en", "zh-CN", "argos", None)
    th.done.connect(lambda ok, out, info: res.append((ok, out, info)))
    th.start()
    _wait(app, lambda: bool(res), 45)
    if not res:
        print("  [FAIL] 工具箱翻译线程超时")
        return False
    ok, out, info = res[0]
    has_cjk = any('\u4e00' <= ch <= '\u9fff' for ch in out)
    print(f"  [{'PASS' if ok and has_cjk else 'FAIL'}] 离线翻译（{info}）: {out!r}")
    if not (ok and has_cjk):
        ok_all = False
    th.wait(1000)

    # 对话框创建与三页签
    watcher = ClipboardWatcher(store, enabled=True)
    dlg = ToolboxDialog(cfg, store, watcher, None)
    if dlg.tabs.count() != 3:
        print(f"  [FAIL] 工具箱页签数量={dlg.tabs.count()}")
        ok_all = False
    else:
        print("  [PASS] 工具箱对话框创建成功，页签：文本翻译 / 剪贴板历史 / 截图翻译")
    dlg.close()
    dlg.deleteLater()
    try:
        os.remove(tmp)
    except Exception:
        pass
    return ok_all


# ---------------------------------------------------------------------
# 4. 框选动作条（松开后出现动作条，确认后发出 chosen 信号）
# ---------------------------------------------------------------------
def test_region(app: QApplication) -> bool:
    print("\n=== 4. 框选动作条：确认录制 → chosen('record', rect) ===")
    from app.region_select import RegionSelector
    sel = RegionSelector()
    got = []
    sel.chosen.connect(lambda action, rect: got.append((action, rect)))
    sel.start()
    app.processEvents()
    time.sleep(0.15)
    app.processEvents()
    if not sel._windows:
        print("  [FAIL] 没有创建框选窗口")
        return False
    w = sel._windows[0]
    # 模拟一次拖拽（绕过真实鼠标移动，直接构造起点 + 移动真实光标后触发释放）
    w._p0 = QPoint(120, 120)
    w._p1 = QPoint(120, 120)
    w._phys0 = (200, 200)
    ctypes.windll.user32.SetCursorPos(760, 560)
    time.sleep(0.05)
    w._p1 = QPoint(680, 480)
    w._finish_from_points()
    app.processEvents()
    has_bar = bool(w._pending_rect is not None and w._bar.isVisible())
    labels = [b.text() for b in w._buttons]
    has_both = any("翻译 + 录制" in t for t in labels)
    print(f"  松开后动作条可见={has_bar}，按钮={labels}，待确认区域={w._pending_rect}")
    ok = has_bar and has_both and w._pending_rect is not None
    if not has_both:
        print("  [FAIL] 动作条缺少「翻译 + 录制」一体化按钮")
    if ok:
        w.confirm("record")
        app.processEvents()
        time.sleep(0.05)
        if got and got[0][0] == "record":
            print(f"  [PASS] chosen 信号收到: action={got[0][0]} rect={got[0][1]}")
        else:
            print(f"  [FAIL] chosen 信号异常: {got}")
            ok = False
    else:
        print("  [FAIL] 动作条未出现")
    # 清理
    try:
        if sel._windows:
            sel.cancel()
    except Exception:
        pass
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="recorder,snapshot,toolbox,region")
    args = ap.parse_args()
    only = {x.strip() for x in args.only.split(",") if x.strip()}

    app = QApplication(sys.argv)
    demo = DemoWindow()
    demo.show()
    for _ in range(15):
        app.processEvents()
        time.sleep(0.02)

    results = {}
    if "recorder" in only:
        results["recorder"] = test_recorder(app)
    if "snapshot" in only:
        results["snapshot"] = test_snapshot(app, demo)
    if "toolbox" in only:
        results["toolbox"] = test_toolbox(app)
    if "region" in only:
        results["region"] = test_region(app)

    demo.close()
    print("\n===== 汇总 =====")
    for k, v in results.items():
        print(f"  {k}: {'PASS' if v else 'FAIL'}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())