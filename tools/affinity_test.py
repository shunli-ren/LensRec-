"""验证：① 穿透样式位切换 ② 悬浮窗是否真的从截图中排除（防自我识别）。"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from ctypes import wintypes as wt

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402
from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import capture, win32util  # noqa: E402
from app.config import Config  # noqa: E402
from app.overlay import OverlayWindow  # noqa: E402

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x20
WS_EX_LAYERED = 0x80000
RECT = (200, 150, 600, 300)


def ex_style(hwnd: int) -> int:
    fn = getattr(ctypes.windll.user32, "GetWindowLongPtrW", ctypes.windll.user32.GetWindowLongW)
    return int(fn(wt.HWND(hwnd), GWL_EXSTYLE))


def red_ratio(frame) -> float:
    b, g, r = frame[:, :, 0].astype(int), frame[:, :, 1].astype(int), frame[:, :, 2].astype(int)
    mask = (r > 180) & (g < 80) & (b < 80)
    return float(mask.mean())


def main() -> int:
    win32util.enable_dpi_awareness()
    app = QApplication(sys.argv)
    cfg = Config().data
    cfg["display"]["bg_color"] = "#FF0000"
    cfg["display"]["bg_alpha"] = 255
    cfg["display"]["text_color"] = "#FF0000"
    cfg["display"]["outline"] = False

    ov = OverlayWindow(cfg)
    ov._scale = 1.0
    ov.place(RECT)
    ov.set_blocks([{"text": "X", "translation": "测试红色块", "x": 10, "y": 10, "w": 400, "h": 200}])
    ov.set_passthrough(True)
    ov.show()
    print("passthrough=True  style has TRANSPARENT:", bool(ex_style(int(ov.winId())) & WS_EX_TRANSPARENT))

    def checks():
        ov.set_passthrough(False)
        print("passthrough=False style has TRANSPARENT:", bool(ex_style(int(ov.winId())) & WS_EX_TRANSPARENT))
        print("layered:", bool(ex_style(int(ov.winId())) & WS_EX_LAYERED))
        app.processEvents()
        time.sleep(0.4)
        # 1) 排除开启时：截图里不应有红色
        f1 = capture.MssGrabber().grab(RECT)
        print("excluded  red ratio:", round(red_ratio(f1), 4), "(应为 0)")
        # 2) 主动取消排除：应能看到红色
        ctypes.windll.user32.SetWindowDisplayAffinity(wt.HWND(int(ov.winId())), 0)
        time.sleep(0.4)
        f2 = capture.MssGrabber().grab(RECT)
        print("capturable red ratio:", round(red_ratio(f2), 4), "(应 > 0)")
        app.quit()

    QTimer.singleShot(1200, checks)
    app.exec()
    return 0


if __name__ == "__main__":
    sys.exit(main())
