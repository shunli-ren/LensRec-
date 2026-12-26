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
