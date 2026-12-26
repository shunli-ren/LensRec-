"""验证：切换穿透样式后，悬浮窗是否还能正常显示（防止 SetWindowLong 破坏分层表面）。"""

from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2  # noqa: E402
import mss  # noqa: E402
import numpy as np  # noqa: E402
from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import win32util  # noqa: E402
from app.config import Config  # noqa: E402
from app.overlay import OverlayWindow  # noqa: E402

RECT = {"left": 200, "top": 150, "width": 600, "height": 300}


def grab():
    with mss.mss() as s:
        return np.array(s.grab(RECT))


def ratio(img):
    b, g, r = img[:, :, 0].astype(int), img[:, :, 1].astype(int), img[:, :, 2].astype(int)
    return float(((r > 180) & (g < 90) & (b < 90)).mean())


def main() -> int:
    win32util.enable_dpi_awareness()
    os.environ["ST_ALLOW_CAPTURE"] = "1"
    app = QApplication(sys.argv)
    cfg = Config().data
    cfg["display"].update({"bg_color": "#00AA00", "bg_alpha": 255,
                           "text_color": "#00FF00", "outline": False, "mode": "translation"})
    ov = OverlayWindow(cfg)
    ov._scale = 1.0
    ov.setGeometry(200, 150, 600, 300)
    ov.set_blocks([{"text": "x", "translation": "绿色块测试", "x": 10, "y": 10, "w": 500, "h": 200}])
    ov.show()

    results = []

    def step1():
        app.processEvents(); time.sleep(0.5)
        img = grab(); cv2.imwrite(r"cache\style_A_first_show.png", img)
        results.append(("first_show", ratio(img)))
        ov.set_passthrough(False)

    def step2():
        app.processEvents(); time.sleep(0.5)
        img = grab(); cv2.imwrite(r"cache\style_B_interactive.png", img)
        results.append(("interactive", ratio(img)))
        ov.set_passthrough(True)

    def step3():
        app.processEvents(); time.sleep(0.5)
        img = grab(); cv2.imwrite(r"cache\style_C_back_passthrough.png", img)
        results.append(("back_passthrough", ratio(img)))
        for name, r in results:
            print(name, round(r, 4))
        app.quit()

    for delay, fn in ((1200, step1), (2600, step2), (4000, step3)):
        QTimer.singleShot(delay, fn)
    app.exec()
    return 0


if __name__ == "__main__":
    sys.exit(main())
