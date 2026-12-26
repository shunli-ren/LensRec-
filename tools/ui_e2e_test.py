"""端到端 UI 测试：用合成鼠标/键盘走真实入口（热键→框选→翻译→热键切交互）。"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from ctypes import wintypes as wt

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mss  # noqa: E402
import numpy as np  # noqa: E402

from app import win32util  # noqa: E402

u32 = ctypes.windll.user32
VK_CONTROL, VK_SHIFT, VK_MENU, VK_R = 0x11, 0x10, 0x12, 0x52
KEYEVENTF_KEYUP = 0x2
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x2, 0x4


def key(vk: int, up: bool = False) -> None:
    u32.keybd_event(vk, 0, KEYEVENTF_KEYUP if up else 0, 0)


def combo(keys) -> None:
    for k in keys:
        key(k)
        time.sleep(0.03)
    for k in reversed(keys):
        key(k, True)
        time.sleep(0.03)


def drag(x1: int, y1: int, x2: int, y2: int) -> None:
    u32.SetCursorPos(x1, y1)
    time.sleep(0.15)
    u32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    steps = 24
    for i in range(1, steps + 1):
        u32.SetCursorPos(x1 + (x2 - x1) * i // steps, y1 + (y2 - y1) * i // steps)
        time.sleep(0.02)
    time.sleep(0.1)
    u32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


def find_notepad(title_kw: str) -> int:
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        if not u32.IsWindowVisible(hwnd):
            return True
        n = u32.GetWindowTextLengthW(hwnd)
        if n:
            buf = ctypes.create_unicode_buffer(n + 1)
            u32.GetWindowTextW(hwnd, buf, n + 1)
            if title_kw in buf.value:
                found.append(hwnd)
        return True

    u32.EnumWindows(cb, 0)
    return found[0] if found else 0


def shot(rect, path):
    with mss.mss() as sct:
        img = np.array(sct.grab({"left": rect[0], "top": rect[1], "width": rect[2], "height": rect[3]}))
    import cv2
    cv2.imwrite(path, img)


def main() -> int:
    hwnd = find_notepad("demo_text")
    if not hwnd:
        print("notepad not found")
        return 1
    u32.SetWindowPos(wt.HWND(hwnd), wt.HWND(0), 200, 200, 1000, 600, 0x0004)
    u32.SetForegroundWindow(wt.HWND(hwnd))
    time.sleep(0.8)
    rect = win32util.get_client_rect_screen(hwnd)
    print("client rect:", rect)
    x, y, w, h = rect

    # 热键 Ctrl+Shift+R 打开框选
    combo([VK_CONTROL, VK_SHIFT, VK_R])
    time.sleep(1.2)
    shot((x, y, w, h), r"cache\step1_selector.png")
    # 在客户区内拖拽
    drag(x + 20, y + 70, x + w - 30, y + h - 30)
    print("dragged, waiting translation ...")
    time.sleep(12.0)
    shot((x, y, w, h), r"cache\step2_translated.png")
    # Alt+Q 切交互
    combo([VK_MENU, 0x51])
    time.sleep(1.5)
    shot((x, y, w, h), r"cache\step3_interactive.png")
    # 再切回穿透
    combo([VK_MENU, 0x51])
    time.sleep(0.8)
    print("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
