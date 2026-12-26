"""真实链路演示/自检：锁定一个记事本窗口，跑 OCR+翻译+悬浮窗，并截图留证。

用法：
    python tools/integration_demo.py "demo_text"
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctypes import wintypes as wt  # noqa: E402

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import capture, win32util  # noqa: E402
from app.config import Config  # noqa: E402
from app.logging_setup import setup_logging  # noqa: E402
from app.overlay import OverlayWindow  # noqa: E402
from app.worker import TranslationWorker  # noqa: E402

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cache")


def find_window(keyword: str):
    for w in win32util.enum_windows():
        if keyword.lower() in w.title.lower() or keyword.lower() in (w.process or "").lower():
            return w
    return None


def main() -> int:
    keyword = sys.argv[1] if len(sys.argv) > 1 else "demo_text"
    win = find_window(keyword)
    if win is None:
        print("找不到目标窗口:", keyword)
        return 1
    hwnd = win.hwnd
    print("目标窗口:", hwnd, win.title, win.process)

    # 摆到固定位置，便于截图对比
    user32 = ctypes.WinDLL("user32")
    user32.SetWindowPos(wt.HWND(hwnd), wt.HWND(0), 80, 60, 1040, 560, 0x0040)
    time.sleep(0.5)
    rect = win32util.get_window_rect(hwnd)
    print("区域(物理):", rect)

    win32util.enable_dpi_awareness()
    setup_logging(logging.DEBUG)
    app = QApplication(sys.argv)
    cfg = Config()
    overlay = OverlayWindow(cfg.data)
    worker = TranslationWorker(cfg.data)

    stats = {}

    def on_blocks(blocks):
        overlay.set_blocks(blocks)
        print(f"[blocks] {len(blocks)}")
        for b in blocks[:4]:
            print("   ", b["text"][:40], "->", b["translation"][:40])

    def on_stats(d):
        stats.update(d)
        print("[stats]", d)

    worker.blocks_ready.connect(on_blocks)
    worker.stats.connect(on_stats)
    worker.error.connect(lambda m: print("[error]", repr(m)))
    worker.finished.connect(lambda: print("[worker finished]"))

    overlay.place(rect)
    overlay.set_passthrough(True)
    worker.set_region(rect)
    worker.start()
    worker.set_active(True)

    def snap(name: str):
        try:
            # 为了截到自己，临时取消「截屏排除」（真实运行时保持排除）
            user32.SetWindowDisplayAffinity(wt.HWND(int(overlay.winId())), 0)
            time.sleep(0.3)
            frame = capture.MssGrabber().grab(rect)
            if frame is not None:
                from PIL import Image
                Image.fromarray(frame[:, :, ::-1]).save(os.path.join(OUT, name))
                print("saved", name)
        except Exception as exc:  # noqa: BLE001
            print("snap failed", exc)

    QTimer.singleShot(3000, lambda: print("[state]", "worker_running=", worker.isRunning(),
                                          "overlay_visible=", overlay.isVisible(),
                                          "geo=", overlay.geometry()))
    QTimer.singleShot(10000, lambda: snap("live_translation.png"))
    QTimer.singleShot(12000, lambda: overlay.set_passthrough(False))
    QTimer.singleShot(13500, lambda: snap("live_interactive.png"))

    def _shutdown():
        print("[shutdown] stopping worker")
        worker.stop()

    QTimer.singleShot(15000, _shutdown)
    worker.finished.connect(app.quit)
    rc = app.exec()
    print("done, stats:", stats)
    return rc


if __name__ == "__main__":
    sys.exit(main())
