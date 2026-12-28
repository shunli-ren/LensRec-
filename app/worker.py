"""后台工作线程：截图 → 变化检测（含局部变化区域）→ 增量 OCR → 翻译 → 通知界面。

v1.8.0：整屏/大选区默认开启「智能局部识别（增量 ROI OCR）」——只对画面中发生变化的
矩形区域重新识别，其余文字直接复用上次 OCR 结果（并按位置合并去重），整屏文字局部更新
时单帧识别从约 1~2 秒降到约 0.1~0.3 秒，未变化文字也不会因整帧重识别而抖动/重译；
整屏切换、滚动超过 55% 面积、首次识别或到达强制刷新时间时自动回退整帧识别。

所有耗时操作（截图、OCR、网络请求）都在这里执行，保证 UI 不卡顿。
工作线程不直接碰 Qt 控件，只发信号。
"""

from __future__ import annotations

import json
import re
import threading
import time
from typing import List, Optional, Tuple

from PySide6.QtCore import QThread, Signal

from . import capture, ocr, win32util
from .logging_setup import get_logger
from .translate import TranslationService, warmup

log = get_logger("worker")

# 数字之间的多余空格： "127. 0. 0. 1:7890" → "127.0.0.1:7890"
_NUM_WS = re.compile(r"(?<=\d)\s*([.:])\s*(?=\d)")
_CV2 = None


def _cv2():
    """只导入一次 OpenCV，避免每个识别周期重复 import。"""
    global _CV2
    if _CV2 is None:
        import cv2
        try:
            cv2.setNumThreads(1)
        except Exception:
            pass
        _CV2 = cv2
    return _CV2


def _tidy(text: str) -> str:
    """修补 OCR 常见的空格噪声（IP、端口、版本号、小数），不动普通单词间距。"""
    s = text.strip()
    if not s:
        return s
    s = _NUM_WS.sub(r"\1", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s


def _box_overlap(a, b) -> float:
    """两个框的重叠面积 / 较小框面积；用于判断 OCR 行是否重复。"""
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    small = max(1, min((ax1 - ax0) * (ay1 - ay0), (bx1 - bx0) * (by1 - by0)))
    return inter / float(small)


def _line_intersects_rect(line, rect, pad: int = 0) -> bool:
    rx, ry, rw, rh = rect
    return (line.x < rx + rw + pad and line.x + line.w + pad > rx
            and line.y < ry + rh + pad and line.y + line.h + pad > ry)


def _dedup_lines(lines: list) -> list:
    """合并增量识别后的行：位置严重重叠的只保留内容更完整/置信度更高的一条。"""
    ordered = sorted(lines, key=lambda l: (l.y, l.x))
    out: list = []
    for line in ordered:
        box = (line.x, line.y, line.x + line.w, line.y + line.h)
        dup_idx = -1
        for i, kept in enumerate(out):
            kbox = (kept.x, kept.y, kept.x + kept.w, kept.y + kept.h)
            if _box_overlap(box, kbox) >= 0.45:
                dup_idx = i
                break
        if dup_idx < 0:
            out.append(line)
            continue
        kept = out[dup_idx]
        # 内容更完整（更长）或置信度更高的保留；文本完全相同则留置信度高的
        if (len(line.text), line.conf) > (len(kept.text), kept.conf):
            out[dup_idx] = line
    return out


def _prepare_rois(regions: list, cached_lines: list, shape, pad: int = 8, max_regions: int = 4) -> list:
    """把变化框外扩、合并，并向外扩展到完整包住与它相交的缓存行，避免把一行文字切成两半。"""
    h, w = shape[:2]
    rects = []
    for rx, ry, rw, rh in regions:
        x0 = max(0, int(rx) - pad)
        y0 = max(0, int(ry) - pad)
        x1 = min(w, int(rx + rw) + pad)
        y1 = min(h, int(ry + rh) + pad)
        # 太小的裁剪块会让部分 OCR 引擎检测不到文字，向四周补到至少 32px
        if x1 - x0 < 32:
            cx = (x0 + x1) // 2
            x0, x1 = max(0, cx - 16), min(w, cx + 16)
        if y1 - y0 < 32:
            cy = (y0 + y1) // 2
            y0, y1 = max(0, cy - 16), min(h, cy + 16)
        if x1 > x0 and y1 > y0:
            rects.append([x0, y0, x1 - x0, y1 - y0])

    def _merge(rs):
        rs = [list(r) for r in rs]
        changed = True
        while changed:
            changed = False
            i = 0
            while i < len(rs):
                j = i + 1
                while j < len(rs):
                    a, b = rs[i], rs[j]
                    if (a[0] < b[0] + b[2] + 2 and a[0] + a[2] + 2 > b[0]
                            and a[1] < b[1] + b[3] + 2 and a[1] + a[3] + 2 > b[1]):
                        x0 = min(a[0], b[0])
                        y0 = min(a[1], b[1])
                        x1 = max(a[0] + a[2], b[0] + b[2])
                        y1 = max(a[1] + a[3], b[1] + b[3])
                        rs[i] = [x0, y0, x1 - x0, y1 - y0]
                        rs.pop(j)
                        changed = True
                    else:
                        j += 1
                i += 1
        return rs

    rects = _merge(rects)
    # 外扩到完整包含相交的缓存行（反复处理，因为扩框后可能又碰到更远的行）
    for _ in range(6):
        grew = False
        for r in rects:
            for ln in cached_lines or []:
                if _line_intersects_rect(ln, r, pad=4):
                    nx0 = min(r[0], ln.x)
                    ny0 = min(r[1], ln.y)
                    nx1 = max(r[0] + r[2], ln.x + ln.w)
                    ny1 = max(r[1] + r[3], ln.y + ln.h)
                    if (nx0, ny0, nx1, ny1) != (r[0], r[1], r[0] + r[2], r[1] + r[3]):
                        r[:] = [max(0, nx0), max(0, ny0), min(w, nx1) - max(0, nx0), min(h, ny1) - max(0, ny0)]
                        grew = True
        if not grew:
            break
        rects = _merge(rects)

    rects.sort(key=lambda r: r[2] * r[3], reverse=True)
    if len(rects) > max_regions:
        x0 = min(r[0] for r in rects)
        y0 = min(r[1] for r in rects)
        x1 = max(r[0] + r[2] for r in rects)
        y1 = max(r[1] + r[3] for r in rects)
        rects = [[x0, y0, x1 - x0, y1 - y0]]
    return [tuple(r) for r in rects]


class TranslationWorker(QThread):
    blocks_ready = Signal(list)                 # [块字典]，坐标是物理像素（相对区域）
    stats = Signal(dict)                        # {"ms":.., "blocks":.., "state":.., "detail":..}
    error = Signal(str)

    def __init__(self, cfg: dict):
        super().__init__()
        self._lock = threading.Lock()
        self._cfg = cfg
        self._region: Optional[Tuple[int, int, int, int]] = None
        self._target_hwnd = 0
        self._target_mode = "region"
        self._active = False
        self._stopping = False
        self._wake = threading.Event()

        self._ocr = None
        self._ocr_sig = ""
        self._svc: Optional[TranslationService] = None
        self._svc_sig = ""
        self._grabber = None
        self._grabber_sig = ""
        self._prev_frame = None
        self._last_force = 0.0
        self._cached_lines: Optional[List[ocr.OcrLine]] = None   # v1.8.0 增量 OCR 的上次识别结果
        self._cached_shape = None
        self._last_blocks: List[dict] = []
        self._last_text_key: tuple = ()
        self._last_tr_map: dict = {}
        self._last_emit_sig = None       # 上一帧真正发给界面的内容签名（相同就不重绘/不重复刷状态）
        self._fail_count = 0
        self._wgc_empty = 0
        self._last_err_notify = 0.0

    # ------------------------------------------------------------------
    # 外部调用（主线程）
    # ------------------------------------------------------------------
    def configure(self, cfg: dict, region=None, target_hwnd: int = 0,
                  target_mode: Optional[str] = None) -> None:
        with self._lock:
            self._cfg = cfg
            if region is not None:
                self._region = tuple(region)
            self._target_hwnd = target_hwnd
            # 每个选区独立记录自己的抓取模式（窗口/区域），互不影响
            self._target_mode = target_mode or ("window" if target_hwnd else "region")
            # 区域/窗口变化后强制重新识别一次
            self._prev_frame = None
            self._last_force = 0.0
            self._cached_lines = None
            self._cached_shape = None
            self._last_text_key = ()
            self._last_tr_map = {}
            self._last_emit_sig = None
        self._wake.set()

    def set_region(self, region) -> None:
        with self._lock:
            self._region = tuple(region) if region else None
            self._prev_frame = None
            self._cached_lines = None
            self._cached_shape = None
            self._last_text_key = ()
            self._last_tr_map = {}
            self._last_emit_sig = None
        self._wake.set()

    def set_active(self, active: bool) -> None:
        with self._lock:
            self._active = active
            self._prev_frame = None
            self._cached_lines = None
            self._cached_shape = None
            self._last_text_key = ()
            self._last_tr_map = {}
            self._last_emit_sig = None
        self._wake.set()

    def stop(self) -> None:
        """只发出停止信号（不阻塞 UI 线程）；真正的收尾在 run() 结束时完成。"""
        self._stopping = True
        self._wake.set()

    def wait_exit(self, ms: int = 15000) -> bool:
        return self.wait(ms)

    def snapshot(self) -> dict:
        with self._lock:
            return self._cfg

    # ------------------------------------------------------------------
    # 线程主体
    # ------------------------------------------------------------------
    def run(self) -> None:  # noqa: D401
        log.info("工作线程启动")
        while not self._stopping:
            with self._lock:
                active = self._active
                region = self._region
                cfg = self._cfg
            if not active or not region:
                self._wake.wait(0.25)
                self._wake.clear()
                continue
            tick_start = time.perf_counter()
            changed_tick = False
            try:
                changed_tick = bool(self._tick(cfg, region))
            except Exception as exc:  # noqa: BLE001
                log.exception("识别循环异常")
                self._fail_count += 1
                self.error.emit(f"识别出错：{exc}")
                time.sleep(min(3.0, 0.4 * self._fail_count))
            elapsed = time.perf_counter() - tick_start
            interval = max(0.2, float(cfg.get("capture", {}).get("interval_ms", 450)) / 1000.0)
            # 按目标周期扣减本帧耗时：慢帧后留一点喘息时间就立刻处理下一帧，
            # 不再「OCR/翻译 3 秒 + 再等间隔」导致延迟成倍叠加；静态帧则保持配置的截图间隔。
            # v1.8.0：画面仍在活跃变化时用更短节奏（约 0.55×间隔）跟手刷新，静止后自动回到配置间隔。
            if changed_tick:
                wait_s = max(0.10, min(interval * 0.55, 0.30) - elapsed)
            else:
                wait_s = max(0.12, interval - elapsed)
            self._wake.wait(wait_s)
            self._wake.clear()
        self._cleanup()
        log.info("工作线程退出")

    def _cleanup(self) -> None:
        for obj in (self._grabber, self._ocr):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        self._grabber = None
        self._ocr = None
        if self._svc is not None:
            self._svc.cache.save()

    # ------------------------------------------------------------------
    # 一帧的处理
    # ------------------------------------------------------------------
    def _tick(self, cfg: dict, region) -> bool:  # noqa: ANN001
        t0 = time.perf_counter()
        self._ensure_engines(cfg)

        frame = self._grab(region, cfg)
        if frame is None or frame.size == 0:
            return False
        log.debug("抓屏完成 %sx%s %.0fms", frame.shape[1], frame.shape[0],
                  (time.perf_counter() - t0) * 1000)

        # 超大分辨率先缩小再做 OCR：速度和精度都更稳，最后把框按比例还原
        scale_back = 1.0
        max_w = int(cfg.get("ocr", {}).get("max_width", 1024) or 1024)
        max_w = max(480, min(1920, max_w))
        if frame.shape[1] > max_w:
            try:
                cv2 = _cv2()
                ratio = max_w / float(frame.shape[1])
                new_h = max(1, int(frame.shape[0] * ratio))
                frame = cv2.resize(frame, (max_w, new_h), interpolation=cv2.INTER_AREA)
                scale_back = 1.0 / ratio
                log.debug("OCR 前缩放 %.2fx，输入 %sx%s", ratio, frame.shape[1], frame.shape[0])
            except Exception:
                scale_back = 1.0

        cap = cfg.get("capture", {})
        changed, diff, regions, cover = capture.changed_regions(
            self._prev_frame, frame, float(cap.get("change_threshold", 3.0)))
        now = time.time()
        force_every = float(cap.get("force_refresh_s", 15.0))
        force_full = False
        if not changed:
            if (now - self._last_force) < force_every:
                return False
            # 画面静止到强制刷新时间：整帧重识别一次，防止漏译/残留
            force_full = True

        # OCR：优先只识别发生变化的局部区域（增量 ROI），其余未变文字复用上次结果
        assert self._ocr is not None
        t_ocr = time.perf_counter()
        incremental = bool(cfg.get("ocr", {}).get("incremental", True))
        lines = None
        ocr_mode = "full"
        n_roi = 0
        if (incremental and not force_full and self._cached_lines is not None
                and self._cached_shape == frame.shape[:2] and regions):
            try:
                lines, rois, _roi_cover = self._recognize_roi(frame, regions)
                if lines is not None:
                    ocr_mode = "roi"
                    n_roi = len(rois)
            except Exception as exc:  # noqa: BLE001
                log.debug("局部识别失败，回退整帧 OCR：%s", exc)
                lines = None
        if lines is None:
            lines = self._ocr.recognize(frame)
            self._cached_lines = list(lines)
            self._cached_shape = frame.shape[:2]
            ocr_mode = "full"
        ocr_ms = (time.perf_counter() - t_ocr) * 1000
        log.debug("OCR 完成 %d 行 %.0fms（%s%s）", len(lines), ocr_ms, ocr_mode,
                  f"，{n_roi} 个变化区" if ocr_mode == "roi" else "")
        # OCR 成功后再更新基准帧和强制刷新时间：识别异常时下一轮仍会重试，不会 15 秒不重试
        self._prev_frame = frame
        self._last_force = now

        blocks = ocr.group_lines(lines) if cfg.get("ocr", {}).get("merge_lines", True) else [
            ocr.OcrBlock(l.text, l.x, l.y, l.w, l.h, l.conf) for l in lines
        ]
        if not blocks:
            if self._last_blocks or self._last_emit_sig != ("empty",):
                self._last_blocks = []
                self._last_emit_sig = ("empty",)
                self.blocks_ready.emit([])
                self.stats.emit({"state": "idle", "detail": "未识别到文字",
                                 "ms": int((time.perf_counter() - t0) * 1000), "blocks": 0,
                                 "ocr_ms": int(ocr_ms), "ocr_mode": ocr_mode, "roi": n_roi})
            return bool(changed)

        # OCR 常把 "127.0.0.1:7890" 识别成 "127. 0. 0. 1:7890"，翻译前先修补数字/小数/端口间的空格
        texts = [_tidy(b.text) for b in blocks]
        assert self._svc is not None
        t_tr = time.perf_counter()
        # 文本没变就复用上一次的译文：OCR 结果相同但画面有细微噪声时，省一次网络请求
        key = tuple(texts)
        if key == self._last_text_key and self._last_tr_map:
            translations = [self._last_tr_map.get(t, t) for t in texts]
            reused = True
        else:
            translations = self._svc.translate(texts)
            self._last_text_key = key
            self._last_tr_map = dict(zip(texts, translations))
            reused = False
        log.debug("翻译完成 %d 条 %.0fms%s", len(texts), (time.perf_counter() - t_tr) * 1000,
                  "（复用上次结果）" if reused else "")

        out = []
        for b, tr in zip(blocks, translations):
            if not tr or tr.strip() == b.text.strip():
                continue  # 译文与原文相同（无需翻译）时不覆盖原文
            out.append({
                "text": b.text, "translation": tr,
                "x": int(b.x * scale_back), "y": int(b.y * scale_back),
                "w": int(b.w * scale_back), "h": int(b.h * scale_back),
            })

        self._last_blocks = out
        self._fail_count = 0
        # 文本、译文、位置、翻译源都没变时，不重复让悬浮窗整窗重绘（静态画面零额外 UI 负载）
        emit_sig = (
            tuple((o["text"], o["translation"], o["x"], o["y"], o["w"], o["h"]) for o in out),
            self._svc.last_provider,
            (self._svc.last_error or "")[:60],
        )
        if emit_sig == self._last_emit_sig:
            return bool(changed)
        self._last_emit_sig = emit_sig
        self.blocks_ready.emit(out)

        detail = f"{len(out)} 个文本块"
        if self._svc.last_provider:
            detail += f" · {self._svc.last_provider}"
        if self._svc.last_error:
            detail += f" · 翻译异常：{self._svc.last_error[:60]}"
            # 所有源都失败时弹一次托盘提醒（30 秒内不重复）
            now_ts = time.time()
            if now_ts - self._last_err_notify > 30:
                self._last_err_notify = now_ts
                self.error.emit(f"翻译失败：{self._svc.last_error[:120]}")
        elif self._svc.last_fallback:
            detail += " · 已自动换源"
        self.stats.emit({"state": "running", "detail": detail,
                         "ms": int((time.perf_counter() - t0) * 1000),
                         "blocks": len(out), "diff": round(diff, 2),
                         "provider": self._svc.last_provider,
                         "ocr_ms": int(ocr_ms), "ocr_mode": ocr_mode, "roi": n_roi,
                         "cache_hits": self._svc.stats["hits"]})
        return bool(changed)

    def _recognize_roi(self, frame, regions: list):  # noqa: ANN001
        """增量识别：只裁剪变化区域做 OCR，再与未变化的缓存行合并。

        返回 (lines, rois, cover)；外扩后变化区接近整屏时返回 (None, rois, cover) 交由整帧识别。
        """
        h, w = frame.shape[:2]
        rois = _prepare_rois(regions, self._cached_lines or [], frame.shape)
        if not rois:
            return None, [], 1.0
        roi_cover = sum(r[2] * r[3] for r in rois) / float(max(1, w * h))
        if roi_cover > 0.72:
            return None, rois, roi_cover
        kept = [ln for ln in (self._cached_lines or [])
                if not any(_line_intersects_rect(ln, r, pad=4) for r in rois)]
        fresh = []
        for (rx, ry, rw, rh) in rois:
            crop = frame[ry:ry + rh, rx:rx + rw]
            if crop.size == 0:
                continue
            for ln in self._ocr.recognize(crop):
                fresh.append(ocr.OcrLine(ln.text, int(ln.x + rx), int(ln.y + ry),
                                         int(ln.w), int(ln.h), ln.conf))
        merged = _dedup_lines(kept + fresh)
        self._cached_lines = list(merged)
        self._cached_shape = (h, w)
        return merged, rois, roi_cover

    def _scale(self, region) -> float:
        # 保留兼容：缩放换算在界面层完成，工作线程不再访问 Qt 屏幕 API
        return 1.0

    # ------------------------------------------------------------------
    # 抓屏
    # ------------------------------------------------------------------
    def _ensure_grabber(self, cfg: dict, region) -> None:
        cap_cfg = cfg.get("capture", {})
        backend = capture.resolve_backend(cap_cfg.get("backend", "auto"),
                                          self._target_mode)
        mon = win32util.monitor_for_rect(region)
        if backend == "wgc" and mon is not None:
            # WGC 一次只抓一块显示器；选区跨屏时自动改用 mss，避免只截到一半画面
            rl, rt, rw, rh = (int(v) for v in region)
            if rl < mon.left or rt < mon.top or rl + rw > mon.left + mon.width \
                    or rt + rh > mon.top + mon.height:
                log.info("选区跨越多块显示器，WGC 仅支持单屏，自动改用 mss 抓屏")
                backend = "mss"
        mon_index = 1
        try:
            from .win32util import monitors
            devices = [m.device for m in monitors()]
            if mon is not None and mon.device in devices:
                mon_index = devices.index(mon.device) + 1
        except Exception:
            pass
        sig = f"{backend}|{mon_index}"
        self._mon_index = mon_index
        if self._grabber is not None and self._grabber_sig == sig:
            return
        # 切换后端时清理旧对象
        try:
            if self._grabber is not None:
                self._grabber.close()
        except Exception:
            pass
        self._grabber = None
        self._grabber_sig = sig
        self._wgc_empty = 0
        try:
            if backend == "wgc" and capture.WGCGrabber.is_available():
                self._grabber = capture.WGCGrabber(monitor_index=mon_index).start()
                log.info("使用 Windows Graphics Capture 抓屏（显示器 %s）", mon_index)
            elif backend == "printwindow" and self._target_hwnd:
                self._grabber = capture.PrintWindowGrabber()
                log.info("使用 PrintWindow 抓取窗口")
            else:
                self._grabber = capture.MssGrabber()
                log.info("使用 mss 抓屏")
        except Exception as exc:  # noqa: BLE001
            log.warning("抓屏后端 %s 初始化失败，回退 mss：%s", backend, exc)
            self._grabber = capture.MssGrabber()
            self._grabber_sig = f"mss|{mon_index}"

    def _grab(self, region, cfg: dict):  # noqa: ANN001
        self._ensure_grabber(cfg, region)
        target_hwnd = self._target_hwnd
        backend = self._grabber_sig.split("|")[0]
        try:
            if backend == "printwindow" and target_hwnd:
                frame = self._grabber.grab_window(target_hwnd, region)
            elif isinstance(self._grabber, capture.MssGrabber):
                # 共享截屏中心：翻译按 ~0.3s 节奏取帧，允许复用 0.75s 内的最新帧，避免空等
                frame = self._grabber.grab(region, min_interval=0.3, max_age=0.75)
            else:
                frame = self._grabber.grab(region)
        except Exception as exc:  # noqa: BLE001
            log.warning("抓屏失败：%s", exc)
            return None

        if frame is None:
            # WGC 偶尔首帧慢；连续失败则回退 mss
            if backend == "wgc":
                self._wgc_empty += 1
                if self._wgc_empty > 20:
                    log.warning("WGC 长时间无帧，回退到 mss")
                    try:
                        self._grabber.close()
                    except Exception:
                        pass
                    self._grabber = capture.MssGrabber()
                    self._grabber_sig = f"mss|{getattr(self, '_mon_index', 1)}"
            else:
                self.error.emit("截图失败：目标区域不可见或受 DRM 保护")
            return None
        return frame

    # ------------------------------------------------------------------
    # 引擎初始化（配置变化时重建）
    # ------------------------------------------------------------------
    def _ensure_engines(self, cfg: dict) -> None:
        ocr_cfg = dict(cfg.get("ocr", {}))
        ocr_cfg["source_lang"] = cfg.get("language", {}).get("source", "auto")
        # max_width / incremental 属于调度参数，不需要重建 OCR 模型（否则改设置会白等模型加载）
        ocr_sig = json.dumps({k: v for k, v in ocr_cfg.items()
                              if k not in ("tesseract_cmd", "max_width", "incremental")},
                             sort_keys=True, ensure_ascii=False)
        if self._ocr is None or ocr_sig != self._ocr_sig:
            try:
                # 多选区共享 OCR 引擎池：避免每个选区各建一份模型/推理线程把电脑拖卡
                self._ocr = ocr.shared_engine(ocr_cfg.get("engine", "rapidocr"), ocr_cfg)
                self._ocr_sig = ocr_sig
                # 换 OCR 引擎/参数后上一次文本缓存不再可信，强制重新识别与重绘
                self._cached_lines = None
                self._cached_shape = None
                self._last_text_key = ()
                self._last_tr_map = {}
                self._last_emit_sig = None
                self.error.emit("")
            except Exception as exc:  # noqa: BLE001
                self._ocr = None
                self._ocr_sig = ""
                self.error.emit(f"OCR 引擎不可用：{exc}")

        tr_cfg = dict(cfg.get("translate", {}))
        tr_cfg["source_lang"] = cfg.get("language", {}).get("source", "auto")
        tr_cfg["target_lang"] = cfg.get("language", {}).get("target", "zh-CN")
        svc_sig = json.dumps(tr_cfg, sort_keys=True, ensure_ascii=False)
        if self._svc is None or svc_sig != self._svc_sig:
            try:
                if self._svc is not None:
                    self._svc.cache.save()
                self._svc = TranslationService(tr_cfg)
                self._last_text_key = ()
                self._last_tr_map = {}
                self._last_emit_sig = None
                if self._svc.last_error:
                    self.error.emit(f"翻译服务不可用：{self._svc.last_error}")
                self._svc_sig = svc_sig
                warmup(tr_cfg)  # 后台把 DNS/TLS 握手做掉，首帧不至于等 5 秒
            except Exception as exc:  # noqa: BLE001
                self._svc = None
                self.error.emit(f"翻译服务初始化失败：{exc}")
