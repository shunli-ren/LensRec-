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
# mss
# ---------------------------------------------------------------------
class MssGrabber:
    """mss 只能在创建它的线程里使用，因此每个工作线程各建一个实例。"""

    def __init__(self) -> None:
        import mss  # 延迟导入，避免影响启动速度
        self._sct = mss.mss()

    def grab(self, rect: Rect) -> Optional[np.ndarray]:
        left, top, width, height = rect
        if width <= 0 or height <= 0:
            return None
        try:
            shot = self._sct.grab({"left": left, "top": top,
                                   "width": width, "height": height})
            # mss 的 ScreenShot.bgra 是 4 通道字节串，reshape 后取前 3 通道即 BGR
            arr = np.frombuffer(shot.bgra, dtype=np.uint8).reshape(shot.height, shot.width, 4)
            return arr[:, :, :3].copy()
        except Exception as exc:  # noqa: BLE001
            log.warning("mss 截图失败: %s", exc)
            return None

    def close(self) -> None:
        try:
            self._sct.close()
        except Exception:
            pass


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
    """一次性截图（框选预览、测试用）。"""
    if backend == "printwindow" and hwnd:
        return PrintWindowGrabber().grab_window(hwnd, rect)
    return MssGrabber().grab(rect)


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
