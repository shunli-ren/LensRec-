"""退出流程自检：跑一会儿翻译后调用 controller.quit()，检查能否干净退出（无 0xC0000409）。"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import win32util  # noqa: E402
from app.config import Config  # noqa: E402
from app.controller import AppController  # noqa: E402


def main() -> int:
    win32util.enable_dpi_awareness()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    cfg = Config()
    rect = cfg.get("target.rect")
    print("target:", rect)
    ctrl = AppController(app, cfg)
    QTimer.singleShot(9000, ctrl.quit)
    code = app.exec()
    print("app.exec ->", code)
    return code


if __name__ == "__main__":
    sys.exit(main())
