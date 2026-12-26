"""日志：文件轮转 + 内存环形缓冲 + 通过 Qt 信号推给日志面板。"""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from collections import deque

from PySide6.QtCore import QObject, Signal

from .config import LOG_DIR


class LogBus(QObject):
    """把日志文本广播给界面（线程安全：Qt 信号跨线程自动排队）。"""
    message = Signal(str)


log_bus = LogBus()
_recent = deque(maxlen=600)


class _BusHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = self.format(record)
        except Exception:
            return
        _recent.append(text)
        log_bus.message.emit(text)


def setup_logging(level: int = logging.INFO) -> logging.Logger:
    os.makedirs(LOG_DIR, exist_ok=True)
    logger = logging.getLogger("screentranslator")
    if logger.handlers:
        return logger
    logger.setLevel(level)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")

    fh = logging.handlers.RotatingFileHandler(
        os.path.join(LOG_DIR, "app.log"), maxBytes=2 * 1024 * 1024,
        backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    fh.setLevel(logging.DEBUG)

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    sh.setLevel(level)

    bh = _BusHandler()
    bh.setFormatter(fmt)
    bh.setLevel(logging.DEBUG)

    logger.addHandler(fh)
    logger.addHandler(sh)
    logger.addHandler(bh)
    logger.propagate = False
    return logger


def recent_log_text() -> str:
    return "\n".join(list(_recent))


def get_logger(name: str = "") -> logging.Logger:
    return logging.getLogger("screentranslator" + (f".{name}" if name else ""))
