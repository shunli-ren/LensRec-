"""程序入口：DPI 感知 → 单实例 → QApplication → 控制器。"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import traceback
from ctypes import wintypes as wt

# 保证以脚本方式运行时能找到 app 包
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from app import __version__  # noqa: E402
from app import win32util  # noqa: E402
from app.config import Config  # noqa: E402
from app.controller import AppController  # noqa: E402
from app.logging_setup import get_logger, setup_logging  # noqa: E402

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
ERROR_ALREADY_EXISTS = 183
_mutex_handle = None


def _single_instance() -> bool:
    """用命名互斥体避免重复启动（两个悬浮窗会互相干扰）。

    注意用 Local\ 命名空间：普通用户无法创建 Global\ 互斥体（会 ERROR_ACCESS_DENIED，
    上次就因此让单实例失效）；创建失败时退化为「允许启动」，不阻塞用户。
    """
    global _mutex_handle
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
    kernel32.CreateMutexW.restype = wt.HANDLE
    _mutex_handle = kernel32.CreateMutexW(None, False,
                                          "Local\\ScreenTranslatorOverlay_Main_v1")
    if not _mutex_handle:
        return True
    return ctypes.get_last_error() != ERROR_ALREADY_EXISTS


def main() -> int:
    # 必须在任何窗口创建之前设置，否则多显示器/缩放坐标会错
    win32util.enable_dpi_awareness()
    # OpenCV 只用来缩放/画指针等小操作，限制单线程避免和 OCR/录制抢 CPU
    try:
        import cv2
        cv2.setNumThreads(1)
    except Exception:
        pass
    level = logging.DEBUG if os.environ.get("ST_LOG_LEVEL", "").upper() == "DEBUG" else logging.INFO
    log = setup_logging(level)

    if not _single_instance():
        # 已有实例：直接退出，不弹模态框（托盘里已经有一个在等着用户）
        log.info("已有实例在运行，本次启动退出")
        return 0

    log.info("启动 实时屏幕翻译悬浮窗 v%s", __version__)

    cfg = Config()
    app = QApplication(sys.argv)
    app.setApplicationName("屏幕翻译")
    app.setApplicationDisplayName("屏幕翻译")
    app.setQuitOnLastWindowClosed(False)
    app.setStyle("Fusion")

    def _excepthook(exc_type, exc, tb):
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        get_logger("crash").error("未捕获异常:\n%s", text)
        try:
            QMessageBox.critical(None, "屏幕翻译 - 发生错误",
                                 f"{exc}\n\n详细信息已写入 logs/app.log")
        except Exception:
            pass

    sys.excepthook = _excepthook

    ctrl = AppController(app, cfg)  # noqa: F841 持有引用，防止被回收
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
