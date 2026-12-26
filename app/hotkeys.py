"""全局快捷键：RegisterHotKey + Qt 原生事件过滤器。

注意：注册时把热键绑到悬浮窗的 HWND 上（而不是 NULL），这样 WM_HOTKEY 会走窗口过程，
Qt 的 nativeEventFilter 才能收到。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
from typing import Callable, Dict, Optional

from PySide6.QtCore import QAbstractNativeEventFilter, QObject
from PySide6.QtWidgets import QApplication, QWidget

from . import win32util
from .logging_setup import get_logger

log = get_logger("hotkeys")


class _HotkeyFilter(QAbstractNativeEventFilter):
    def __init__(self, handlers: Dict[int, Callable[[], None]]):
        super().__init__()
        self.handlers = handlers

    def nativeEventFilter(self, event_type, message):  # noqa: N802, ANN001
        try:
            is_msg = event_type in ("windows_generic_MSG", b"windows_generic_MSG")
        except Exception:
            is_msg = False
        if not is_msg:
            return False, 0
        try:
            addr = int(message) if isinstance(message, int) else int(message.__int__())
            msg = wt.MSG.from_address(addr)
        except Exception:
            return False, 0
        if msg.message == win32util.WM_HOTKEY:
            cb = self.handlers.get(int(msg.wParam))
            if cb is not None:
                try:
                    cb()
                except Exception as exc:  # noqa: BLE001
                    log.error("热键回调异常: %s", exc)
                return True, 0
        return False, 0


class HotkeyManager(QObject):
    def __init__(self, host: QWidget, app: QApplication):
        super().__init__()
        self._host = host
        self._app = app
        self._handlers: Dict[int, Callable[[], None]] = {}
        self._registered: Dict[str, int] = {}
        self._next_id = 0x4000
        self._filter = _HotkeyFilter(self._handlers)
        app.installNativeEventFilter(self._filter)

    def bind(self, name: str, combo: str, callback: Callable[[], None]) -> bool:
        if not combo:
            return False
        parsed = win32util.parse_hotkey(combo)
        if parsed is None:
            log.warning("快捷键格式无法解析：%s=%s", name, combo)
            return False
        mods, vk = parsed
        hwnd = int(self._host.winId())  # 关键：强制创建原生窗口句柄
        hid = self._next_id
        self._next_id += 1
        if not win32util.register_hotkey(hwnd, hid, mods, vk):
            log.warning("注册全局快捷键失败（可能被其他软件占用）：%s %s", name, combo)
            return False
        self._handlers[hid] = callback
        self._registered[name] = hid
        log.info("已注册快捷键 %s = %s", name, combo)
        return True

    def unbind_all(self) -> None:
        hwnd = int(self._host.winId())
        for hid in list(self._handlers.keys()):
            win32util.unregister_hotkey(hwnd, hid)
        self._handlers.clear()
        self._registered.clear()

    @property
    def failed_names(self) -> list:
        return []
