"""画面捕获：mss（GDI）/ PrintWindow（按窗口）/ Windows Graphics Capture（DirectX、游戏）。

统一输出 BGR numpy 数组，尺寸不受缩放影响（物理像素）。
"""

from __future__ import annotations

import ctypes
import threading
import time
from typing import Optional, Tuple

import numpy as np

from . import win32util
from .logging_setup import get_logger

log = get_logger("capture")

Rect = Tuple[int, int, int, int]  # left, top, width, height (物理像素)


# ---------------------------------------------------------------------
# mss / 全进程共享截屏中心（v1.8.2）
# ---------------------------------------------------------------------
class _ScreenCaptureHub:
    """全进程共享的屏幕抓取中心（v1.8.2）。

    背景：多个选区同时录制/翻译时，每个线程各自调用 mss（GDI BitBlt）会互相争抢
    桌面锁，实测 12 路录制时单次抓屏从 ~3ms 飙到 200~500ms，界面明显卡顿、成片掉帧。
    这里改成：全进程只有一个后台线程、只创建一个 mss 实例；它按所有活跃「租约」
    （选区矩形 + 期望帧间隔）的并集一次抓下整块区域缓存；各调用方从共享帧裁剪拷贝。
    这样 N 个选区每帧只做一次抓屏，多开时的抓屏耗时、GDI 争用和 GIL 占用大幅下降。
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        # lid -> (rect, interval, expire_ts)
        self._leases: dict[int, Tuple[Rect, float, float]] = {}
        # lid -> 该租约最近一次拿到的帧时间戳（fresh=True 时保证每帧不重复）
        self._last_ts: dict[int, float] = {}
        self._next_lid = 1
        self._frame: Optional[np.ndarray] = None
        self._origin: Tuple[int, int] = (0, 0)
        self._frame_ts = 0.0
        self._thread: Optional[threading.Thread] = None
        self._urgent = False
        self._closing = False

    # ---- 租约管理 ----
    def new_lease(self) -> int:
        with self._cond:
            lid = self._next_lid
            self._next_lid += 1
            return lid

    def release(self, lid: int) -> None:
        with self._cond:
            self._leases.pop(lid, None)
            self._last_ts.pop(lid, None)
            self._cond.notify_all()

    def _ensure_thread_locked(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="ScreenCaptureHub", daemon=True)
            self._thread.start()

    def _crop_locked(self, rect: Rect) -> Optional[np.ndarray]:
        frame = self._frame
        if frame is None:
            return None
        left, top, width, height = rect
        fx, fy = self._origin
        x0 = left - fx
        y0 = top - fy
        fh, fw = frame.shape[:2]
        if x0 < 0 or y0 < 0 or x0 + width > fw or y0 + height > fh:
            return None
        # 必须拷贝：调用方（录制合成）会在帧上画鼠标/点击波纹，不能改动共享帧
        return frame[y0:y0 + height, x0:x0 + width].copy()

    @staticmethod
    def _union(rects) -> Tuple[int, int, int, int]:  # noqa: ANN001
        left = min(r[0] for r in rects)
        top = min(r[1] for r in rects)
        right = max(r[0] + r[2] for r in rects)
        bottom = max(r[1] + r[3] for r in rects)
        return (left, top, right - left, bottom - top)

    # ---- 调用方接口 ----
    def grab(self, lid: int, rect: Rect, interval: float = 0.05,
             fresh: bool = False, max_age: Optional[float] = None) -> Optional[np.ndarray]:
        """取一帧 rect 区域（BGR 独立拷贝）。失败返回 None。

        interval: 期望的刷新间隔（秒）。共享中心会按最活跃租约的最小间隔持续抓帧；
                  录制传 1/target_fps，翻译/单次截图可传 0.3~0.05。
        fresh:    True 表示要求返回「本租约没拿过的新帧」（录制用，避免重复帧）；
                  False 表示缓存帧不超过 max_age 即可复用（翻译/截图用）。
        """
        try:
            left, top, width, height = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        except Exception:  # noqa: BLE001
            return None
        if width <= 0 or height <= 0:
            return None
        rect4: Rect = (left, top, width, height)
        interval = max(0.015, min(2.0, float(interval or 0.05)))
        if max_age is None:
            max_age = max(0.05, interval * 1.6)
        deadline = time.perf_counter() + max(0.5, interval * 3.0)
        with self._cond:
            self._ensure_thread_locked()
            now = time.perf_counter()
            old = self._leases.get(lid)
            self._leases[lid] = (rect4, interval, now + max(0.9, interval * 3.5))
            if old is None or old[0] != rect4 or abs(old[1] - interval) > 1e-3:
                self._urgent = True
            last = self._last_ts.get(lid, 0.0)
            self._cond.notify_all()
            while True:
                now = time.perf_counter()
                if self._frame is not None and (now - self._frame_ts) <= max_age:
                    if (not fresh) or self._frame_ts > last + 1e-6:
                        crop = self._crop_locked(rect4)
                        if crop is not None:
                            self._last_ts[lid] = self._frame_ts
                            return crop
                remain = deadline - now
                if remain <= 0:
                    return None
                self._cond.wait(min(remain, 0.2))

    # ---- 后台抓帧线程 ----
    def _run(self) -> None:
        try:
            import mss
            sct = mss.mss()
        except Exception as exc:  # noqa: BLE001
            log.warning("共享截屏中心初始化 mss 失败: %s", exc)
            sct = None
        next_t = 0.0
        last_err = ""
        while True:
            with self._cond:
                if self._closing:
                    break
                now = time.perf_counter()
                # 清理过期租约（暂停/停止后的选区不再占用抓屏资源）
                expired = [lid for lid, (_r, _iv, exp) in self._leases.items() if exp <= now]
                for lid in expired:
                    self._leases.pop(lid, None)
                    self._last_ts.pop(lid, None)
                if not self._leases:
                    self._cond.wait(0.5)
                    continue
                if self._urgent:
                    self._urgent = False
                    next_t = 0.0
                interval = max(0.015, min(iv for (_r, iv, _exp) in self._leases.values()))
                if next_t > now:
                    self._cond.wait(min(next_t - now, 0.2))
                    continue
                union = self._union([r for (r, _iv, _exp) in self._leases.values()])
            arr = None
            if sct is not None:
                ux, uy, uw, uh = union
                try:
                    shot = sct.grab({"left": ux, "top": uy, "width": uw, "height": uh})
                    # mss 的 ScreenShot.bgra 是 4 通道字节串，reshape 后取前 3 通道即 BGR
                    arr = np.frombuffer(shot.bgra, dtype=np.uint8).reshape(
                        shot.height, shot.width, 4)[:, :, :3].copy()
                except Exception as exc:  # noqa: BLE001
                    msg = str(exc)
                    if msg != last_err:
                        log.warning("共享截屏中心抓屏失败: %s", exc)
                        last_err = msg
                    try:
                        sct.close()
                    except Exception:
                        pass
                    try:
                        import mss
                        sct = mss.mss()
                    except Exception:  # noqa: BLE001
                        sct = None
            finished = time.perf_counter()
            with self._cond:
                if arr is not None:
                    self._frame = arr
                    self._origin = (union[0], union[1])
                    self._frame_ts = finished
                    last_err = ""
                    self._cond.notify_all()
            next_t = next_t + interval if next_t > 0 else finished + interval
            if next_t < finished - interval:
                next_t = finished + interval
        try:
            if sct is not None:
                sct.close()
        except Exception:  # noqa: BLE001
            pass


_HUB = _ScreenCaptureHub()


class MssGrabber:
    """mss 截屏统一入口（v1.8.2 起由全进程共享的 _ScreenCaptureHub 实际抓屏）。

    保留原有构造/ grab(rect) / close() 用法；多个选区、录制、翻译、截图共用同一份抓屏。
    """

    def __init__(self) -> None:
        self._lease = _HUB.new_lease()

    def grab(self, rect: Rect, min_interval: float = 0.05, fresh: bool = False,
             max_age: Optional[float] = None) -> Optional[np.ndarray]:
        return _HUB.grab(self._lease, rect, interval=min_interval, fresh=fresh, max_age=max_age)

    def close(self) -> None:
        _HUB.release(self._lease)


# ---------------------------------------------------------------------
# PrintWindow（窗口内容，不含覆盖其上的悬浮窗）
# ---------------------------------------------------------------------
class PrintWindowGrabber:
    def grab_window(self, hwnd: int, rect: Rect) -> Optional[np.ndarray]:
        _, _, width, height = rect
        raw = win32util.print_window_bgra(hwnd, width, height)
        if raw is None:
            return None
        arr = np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 4)
        bgr = arr[:, :, :3].copy()
        if bgr.mean() < 1.0:  # 全黑通常说明该窗口不支持 PrintWindow
            return None
        return bgr


# ---------------------------------------------------------------------
# Windows Graphics Capture（可选依赖 windows-capture）
# ---------------------------------------------------------------------
class WGCGrabber:
    """用 Windows.Graphics.Capture 抓取显示器或窗口，可抓 DirectX / 全屏游戏。

    依赖：pip install windows-capture（Win10 1903+）。不可用时 is_available() 返回 False。
    实现上在后台线程持续回调最新帧，grab() 只取缓存并裁剪，天然做了「取最新帧」。
    """

    def __init__(self, target: str = "monitor", monitor_index: int = 1, window_hwnd: int = 0):
        from windows_capture import WindowsCapture  # type: ignore

        self._latest: Optional[np.ndarray] = None
        self._lock = threading.Lock()
        self._frame_event = threading.Event()
        self._target = target
        self._hwnd = window_hwnd
        self._monitor_index = monitor_index

        kwargs = dict(cursor_capture=False, draw_border=False)
        if target == "window" and window_hwnd:
            self._cap = WindowsCapture(window_name=None, **kwargs)
        else:
            self._cap = WindowsCapture(monitor_index=monitor_index, **kwargs)

        @self._cap.event
        def on_frame_arrived(frame, capture_control):  # noqa: ANN001, ANN202
            try:
                buf = np.asarray(frame.frame_buffer)
                if buf.ndim == 3 and buf.shape[2] == 4:
                    buf = buf[:, :, :3]
                with self._lock:
                    self._latest = buf.copy()
                self._frame_event.set()
            except Exception as exc:  # noqa: BLE001
                log.debug("WGC 帧处理失败: %s", exc)

        @self._cap.event
        def on_closed():  # noqa: ANN202
            log.info("WGC 采集会话已关闭")

        self._thread = threading.Thread(target=self._run, name="wgc", daemon=True)

    def _run(self) -> None:
        try:
            self._cap.start_free_threaded()
        except Exception as exc:  # noqa: BLE001
            log.error("WGC 启动失败: %s", exc)

    def start(self) -> "WGCGrabber":
        self._thread.start()
        self._frame_event.wait(timeout=5)
        return self

    @staticmethod
    def is_available() -> bool:
        try:
            import windows_capture  # noqa: F401
            return True
        except Exception:
            return False

    def grab(self, rect: Rect) -> Optional[np.ndarray]:
        with self._lock:
            frame = None if self._latest is None else self._latest.copy()
        if frame is None:
            return None
        # 显示器帧是整块屏幕，需要按区域裁剪：用物理坐标减去显示器原点
        mon = win32util.monitor_for_rect(rect)
        if mon is None:
            return frame
        left, top, width, height = rect
        x0 = max(0, left - mon.left)
        y0 = max(0, top - mon.top)
        crop = frame[y0:y0 + height, x0:x0 + width]
        if crop.size == 0:
            return None
        return crop

    def close(self) -> None:
        try:
            self._cap.stop()
        except Exception:
            pass


# ---------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------
def resolve_backend(configured: str, target_mode: str) -> str:
    """auto：窗口模式且装了 windows-capture 时用 WGC，其余用 mss。"""
    if configured in ("mss", "wgc", "printwindow"):
        return configured
    if target_mode == "window" and WGCGrabber.is_available():
        return "wgc"
    return "mss"


def grab_once(rect: Rect, backend: str = "mss", hwnd: int = 0) -> Optional[np.ndarray]:
    """一次性截图（框选预览、截图保存、测试用）。"""
    if backend == "printwindow" and hwnd:
        return PrintWindowGrabber().grab_window(hwnd, rect)
    grabber = MssGrabber()
    try:
        return grabber.grab(rect, min_interval=0.05, max_age=0.08)
    finally:
        grabber.close()


# ---------------------------------------------------------------------
# 画面变化检测
# ---------------------------------------------------------------------
def to_gray_small(bgr: np.ndarray, step: int = 4) -> np.ndarray:
    small = bgr[::step, ::step]
    # BGR -> 灰度
    return (0.114 * small[:, :, 0] + 0.587 * small[:, :, 1] + 0.299 * small[:, :, 2]).astype(np.float32)


def frame_changed(prev: Optional[np.ndarray], cur: np.ndarray, threshold: float = 3.0) -> Tuple[bool, float]:
    """比较两帧：整体平均差 + 局部块最大差，避免小范围文字变化被平均值稀释。"""
    if prev is None or prev.shape != cur.shape:
        return True, 99.0
    a = to_gray_small(prev)
    b = to_gray_small(cur)
    diff = np.abs(a - b)
    mean_diff = float(diff.mean())
    if mean_diff >= threshold:
        return True, mean_diff
    # 分块：任何一块变化明显都算变化（文字只在局部出现）
    h, w = diff.shape
    if h >= 8 and w >= 8:
        bh, bw = max(1, h // 8), max(1, w // 8)
        blocks = diff[:h - h % bh, :w - w % bw].reshape(h // bh, bh, w // bw, bw)
        cell_mean = blocks.mean(axis=(1, 3))
        if float(cell_mean.max()) >= threshold * 2.2:
            return True, float(cell_mean.max())
    return False, mean_diff


_CV2 = None


def _cv2():
    global _CV2
    if _CV2 is None:
        import cv2
        _CV2 = cv2
    return _CV2


def changed_regions(
    prev: Optional[np.ndarray],
    cur: np.ndarray,
    threshold: float = 3.0,
    step: int = 8,
    max_regions: int = 4,
    max_cover: float = 0.55,
) -> Tuple[bool, float, list, float]:
    """v1.8.0 增量识别用：返回画面是否变化，以及「哪些矩形区域发生了变化」。

    同时用两路信号定位变化，避免漏掉「单个数字/字母变化」这种很小的改动：
      1) 强变化像素计数：全分辨率灰度绝对差 >= max(12, 3×threshold) 的像素，按 step(8px)
         网格统计数量，>=2 个强变化像素的格子记为变化格。数字 2→3 这种变化虽然整格均值
         正负抵消（平均差可能不到 2），但会有几十个强变化像素，能稳定检出；
         压缩噪声/亮度微抖（差值 <12）不会被误判为变化。
      2) 低对比度区域均值：8px 网格灰度均值的绝对差 >= 1.8×threshold 也记为变化格，
         用来兜底局部渐变、阴影、图片缓慢变化。
    变化格按 4 格（约 32px）膨胀合并成连通块并映射回像素坐标；整帧平均差 >= threshold、
    变化碎片过多或变化总面积占比 > max_cover 时退化为整帧。
    返回 (changed, diff_score, regions, cover)：regions 为 [(x, y, w, h)]（当前缩放帧坐标）。
    """
    if cur is None or cur.size == 0:
        return False, 0.0, [], 0.0
    h, w = cur.shape[:2]
    if prev is None or prev.shape != cur.shape:
        return True, 99.0, [(0, 0, w, h)], 1.0

    cv2 = _cv2()
    step = max(8, int(step))
    gh, gw = h // step, w // step
    if gh < 4 or gw < 4:
        ok, d = frame_changed(prev, cur, threshold)
        return ok, d, ([(0, 0, w, h)] if ok else []), (1.0 if ok else 0.0)

    try:
        ga8 = cv2.cvtColor(prev, cv2.COLOR_BGR2GRAY)
        gb8 = cv2.cvtColor(cur, cv2.COLOR_BGR2GRAY)
        diff = cv2.absdiff(ga8, gb8).astype(np.float32)
        mean_diff = float(diff.mean())
        if mean_diff >= threshold:
            # 整屏平均变化已经很大（切换页面/视频等）：直接整帧识别，避免切太多碎块
            return True, mean_diff, [(0, 0, w, h)], 1.0

        # 信号 1：强变化像素计数（全分辨率比对，不会因网格内正负抵消而漏检小字变化）
        pix_thr = max(12.0, float(threshold) * 5.0)
        strong = (diff >= pix_thr).astype(np.float32)
        counts = cv2.resize(strong, (gw, gh), interpolation=cv2.INTER_AREA) * float(step * step)
        strong_cells = counts >= 2.0
        # 信号 2：网格均值差（低对比度/渐变兜底）
        ga_small = cv2.resize(ga8, (gw, gh), interpolation=cv2.INTER_AREA).astype(np.float32)
        gb_small = cv2.resize(gb8, (gw, gh), interpolation=cv2.INTER_AREA).astype(np.float32)
        coarse = np.abs(ga_small - gb_small)
        coarse_cells = coarse >= max(4.0, float(threshold) * 1.8)
        mask = strong_cells | coarse_cells
    except Exception:
        ok, d = frame_changed(prev, cur, threshold)
        return ok, d, ([(0, 0, w, h)] if ok else []), (1.0 if ok else 0.0)

    if not mask.any():
        return False, mean_diff, [], 0.0

    dil = max(2, int(round(32.0 / step)))  # 外扩约 32px，让同一行的相邻词、相邻两行合并成一个区域
    kernel = np.ones((2 * dil + 1, 2 * dil + 1), dtype=np.uint8)
    grown = cv2.dilate(mask.astype(np.uint8), kernel, iterations=1) > 0

    # 连通域（网格很小，直接 BFS，简单可靠）
    seen = np.zeros_like(grown, dtype=bool)
    comps = []
    for sy in range(gh):
        for sx in range(gw):
            if not grown[sy, sx] or seen[sy, sx]:
                continue
            stack = [(sy, sx)]
            seen[sy, sx] = True
            x0 = x1 = sx
            y0 = y1 = sy
            n = 0
            while stack:
                cy, cx = stack.pop()
                n += 1
                if cx < x0: x0 = cx
                if cx > x1: x1 = cx
                if cy < y0: y0 = cy
                if cy > y1: y1 = cy
                # 4 邻域
                for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                    if 0 <= ny < gh and 0 <= nx < gw and grown[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
            # 网格坐标映射回像素坐标（cv2.resize 是全图均匀映射，取整即可）
            px0 = int(round(x0 * w / gw))
            py0 = int(round(y0 * h / gh))
            px1 = int(round((x1 + 1) * w / gw))
            py1 = int(round((y1 + 1) * h / gh))
            px0, py0 = max(0, px0), max(0, py0)
            px1, py1 = min(w, px1), min(h, py1)
            if px1 - px0 >= 4 and py1 - py0 >= 4:
                comps.append((px0, py0, px1 - px0, py1 - py0, n))

    if not comps:
        return False, mean_diff, [], 0.0

    comps.sort(key=lambda c: c[4], reverse=True)
    if len(comps) > max_regions:
        # 变化碎片太多：用一个外接大框一次识别，避免多次调用 OCR 的固定开销
        mx = min(c[0] for c in comps)
        my = min(c[1] for c in comps)
        mx1 = max(c[0] + c[2] for c in comps)
        my1 = max(c[1] + c[3] for c in comps)
        regions = [(mx, my, mx1 - mx, my1 - my)]
    else:
        regions = [(c[0], c[1], c[2], c[3]) for c in comps]

    cover = sum(r[2] * r[3] for r in regions) / float(max(1, w * h))
    score = max(mean_diff, float(coarse.max()), float(counts.max()) / float(step * step) * 20.0)
    if cover > max_cover:
        return True, score, [(0, 0, w, h)], 1.0
    return True, score, regions, cover
