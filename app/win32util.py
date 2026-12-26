"""Win32 底层能力封装：DPI 感知、窗口样式（透明/穿透/置顶）、窗口枚举、
显示器信息、PrintWindow 截图、全局热键注册、光标物理坐标。

说明：本程序以「每显示器 DPI 感知 v2」运行，因此 Win32 坐标系与物理像素一致，
而 Qt 的窗口几何是逻辑像素（物理像素 / devicePixelRatio）。两套坐标在
overlay/region_select 中通过 scale 换算。
"""

from __future__ import annotations

import ctypes
import os
import threading
import time
from ctypes import wintypes as wt
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
try:
    dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
except OSError:  # pragma: no cover
    dwmapi = None
try:
    shcore = ctypes.WinDLL("shcore", use_last_error=True)
except OSError:  # pragma: no cover
    shcore = None

# ---- 常量 ----
GWL_EXSTYLE = -20
GWLP_HWNDPARENT = -8
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
WS_EX_APPWINDOW = 0x00040000

HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

WDA_EXCLUDEFROMCAPTURE = 0x00000011
DWMWA_EXTENDED_FRAME_BOUNDS = 9
PW_RENDERFULLCONTENT = 0x00000002

WM_HOTKEY = 0x0312
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN = 0x0001, 0x0002, 0x0004, 0x0008
MOD_NOREPEAT = 0x4000

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class POINT(wt.POINT):
    pass


class RECT(wt.RECT):
    pass


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wt.DWORD),
        ("szDevice", wt.WCHAR * 32),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


# =====================================================================
# DPI
# =====================================================================
def enable_dpi_awareness() -> None:
    """必须在创建任何窗口前调用，否则多显示器缩放下坐标会错位。"""
    try:
        # -4 = DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def _get_dpi_for_monitor(hmonitor) -> int:
    if shcore is None:
        return 96
    try:
        dx, dy = ctypes.c_uint(), ctypes.c_uint()
        shcore.GetDpiForMonitor(hmonitor, 0, ctypes.byref(dx), ctypes.byref(dy))
        return int(dx.value) or 96
    except Exception:
        return 96


# =====================================================================
# 显示器
# =====================================================================
@dataclass
class MonitorInfo:
    device: str
    left: int
    top: int
    width: int
    height: int
    scale: float  # dpi / 96

    @property
    def rect(self) -> Tuple[int, int, int, int]:
        return self.left, self.top, self.width, self.height


_MON_CACHE_LOCK = threading.Lock()
_MON_CACHE_AT = 0.0
_MON_CACHE: List[MonitorInfo] = []


def monitors(force: bool = False) -> List[MonitorInfo]:
    """枚举显示器（带 1 秒短缓存：OCR 工作线程/边框布局每帧都会查，避免反复调 Win32 API）。"""
    global _MON_CACHE_AT, _MON_CACHE
    now = time.monotonic()
    with _MON_CACHE_LOCK:
        if not force and _MON_CACHE and now - _MON_CACHE_AT < 1.0:
            return list(_MON_CACHE)
    result: List[MonitorInfo] = []
    MONITORENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC,
                                         ctypes.POINTER(RECT), wt.LPARAM)

    def _cb(hmon, hdc, lprc, data):  # noqa: ANN001
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(info)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            scale = _get_dpi_for_monitor(hmon) / 96.0
            r = info.rcMonitor
            result.append(MonitorInfo(
                device=str(info.szDevice),
                left=r.left, top=r.top,
                width=r.right - r.left, height=r.bottom - r.top,
                scale=round(scale, 3),
            ))
        return True

    user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_cb), 0)
    with _MON_CACHE_LOCK:
        _MON_CACHE = list(result)
        _MON_CACHE_AT = time.monotonic()
    return result


def monitor_for_point(x: int, y: int) -> Optional[MonitorInfo]:
    ms = monitors()
    for m in ms:
        if m.left <= x < m.left + m.width and m.top <= y < m.top + m.height:
            return m
    return ms[0] if ms else None


def monitor_for_rect(rect: Tuple[int, int, int, int]) -> Optional[MonitorInfo]:
    """返回与矩形重叠面积最大的显示器（跨屏选区按主重叠区归属，不再只看中心点）。"""
    ms = monitors()
    left, top, w, h = (int(v) for v in rect)
    right, bottom = left + w, top + h
    best = None
    best_area = 0
    for m in ms:
        ix = max(0, min(right, m.left + m.width) - max(left, m.left))
        iy = max(0, min(bottom, m.top + m.height) - max(top, m.top))
        area = ix * iy
        if area > best_area:
            best_area = area
            best = m
    if best is not None:
        return best
    return monitor_for_point(left + w // 2, top + h // 2)


def virtual_screen(force: bool = False) -> Tuple[int, int, int, int]:
    """所有显示器组成的虚拟桌面物理矩形 (left, top, width, height)：跨屏拖动/缩放的允许范围。"""
    ms = monitors(force)
    if not ms:
        return (0, 0, 1, 1)
    left = min(m.left for m in ms)
    top = min(m.top for m in ms)
    right = max(m.left + m.width for m in ms)
    bottom = max(m.top + m.height for m in ms)
    return (int(left), int(top), int(right - left), int(bottom - top))


def get_cursor_pos() -> Tuple[int, int]:
    """物理像素坐标。"""
    p = POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return int(p.x), int(p.y)


# =====================================================================
# 窗口样式 / 置顶 / 穿透
# =====================================================================
def _get_long(hwnd: int, index: int) -> int:
    fn = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
    return int(fn(wt.HWND(hwnd), index))


def _set_long(hwnd: int, index: int, value: int) -> None:
    fn = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
    fn(wt.HWND(hwnd), index, value)


def apply_overlay_style(hwnd: int, passthrough: bool) -> None:
    """改为分层、无任务栏、不抢焦点的工具窗口；passthrough 时叠加点击穿透。"""
    style = _get_long(hwnd, GWL_EXSTYLE)
    style |= WS_EX_LAYERED | WS_EX_TOOLWINDOW
    style &= ~WS_EX_APPWINDOW
    if passthrough:
        style |= WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
    else:
        style &= ~WS_EX_TRANSPARENT
        style &= ~WS_EX_NOACTIVATE
    _set_long(hwnd, GWL_EXSTYLE, style)


def set_clickable_tool(hwnd: int) -> None:
    """可点击、可置顶、不抢焦点的小工具窗口（用于选区边框的拖拽手柄）。

    与穿透窗口不同：不加 WS_EX_TRANSPARENT（否则鼠标会穿透），
    只保留 WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE。
    """
    style = _get_long(hwnd, GWL_EXSTYLE)
    style |= WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
    style &= ~WS_EX_APPWINDOW
    style &= ~WS_EX_TRANSPARENT
    _set_long(hwnd, GWL_EXSTYLE, style)


def is_topmost(hwnd: int) -> bool:
    try:
        return bool(_get_long(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)
    except Exception:
        return False


def set_topmost(hwnd: int) -> None:
    """已经处于置顶状态时直接跳过 SetWindowPos，减少每 2~4 秒对多个悬浮窗口的无效重排。"""
    if is_topmost(hwnd):
        return
    user32.SetWindowPos(wt.HWND(hwnd), wt.HWND(HWND_TOPMOST), 0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)


def exclude_from_capture(hwnd: int) -> bool:
    """让悬浮窗不出现在任何屏幕截图里，避免「自己截自己」的反馈循环。
    需要 Windows 10 2004+；失败返回 False，调用方回退为「截图前隐藏窗口」。
    自测：设置环境变量 ST_ALLOW_CAPTURE=1 可临时允许截图（用于录制效果图）。"""
    if os.environ.get("ST_ALLOW_CAPTURE") == "1":
        return True
    try:
        return bool(user32.SetWindowDisplayAffinity(wt.HWND(hwnd), WDA_EXCLUDEFROMCAPTURE))
    except Exception:
        return False


# =====================================================================
# 窗口枚举
# =====================================================================
WS_EX_APPWINDOW = 0x00040000


def _process_name(pid: int) -> str:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(handle)


@dataclass
class WindowInfo:
    hwnd: int
    title: str
    process: str
    pid: int
    left: int
    top: int
    width: int
    height: int


def get_window_rect(hwnd: int) -> Tuple[int, int, int, int]:
    """物理像素外框。优先 DWM 扩展边框（去掉 Win10 的透明阴影边距）。"""
    rect = RECT()
    if dwmapi is not None:
        try:
            if dwmapi.DwmGetWindowAttribute(wt.HWND(hwnd), DWMWA_EXTENDED_FRAME_BOUNDS,
                                            ctypes.byref(rect), ctypes.sizeof(rect)) == 0:
                return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
        except Exception:
            pass
    if user32.GetWindowRect(wt.HWND(hwnd), ctypes.byref(rect)):
        return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
    return 0, 0, 0, 0


def enum_windows(exclude_hwnds: Optional[List[int]] = None) -> List[WindowInfo]:
    """枚举当前可见、有标题的顶层窗口。"""
    exclude = set(exclude_hwnds or [])
    found: List[WindowInfo] = []
    pid_cache: Dict[int, str] = {}

    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _cb(hwnd, _lparam):  # noqa: ANN001
        try:
            h = int(hwnd)
            if h in exclude or not user32.IsWindowVisible(hwnd):
                return True
            ex = _get_long(h, GWL_EXSTYLE)
            if ex & WS_EX_TOOLWINDOW and not ex & WS_EX_APPWINDOW:
                return True
            if user32.GetWindowTextLengthW(hwnd) == 0:
                return True
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, buf, 512)
            title = buf.value.strip()
            if not title:
                return True
            pid = wt.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            p = int(pid.value)
            if p not in pid_cache:
                pid_cache[p] = _process_name(p)
            l, t, w, hh = get_window_rect(h)
            if w < 60 or hh < 40:
                return True
            found.append(WindowInfo(h, title, pid_cache[p], p, l, t, w, hh))
        except Exception:
            pass
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return found


# =====================================================================
# PrintWindow 截图（窗口模式；不包含覆盖在窗口上的其他窗口）
# =====================================================================
def print_window_bgra(hwnd: int, width: int, height: int) -> Optional[bytes]:
    if width <= 0 or height <= 0:
        return None
    hdc_win = user32.GetWindowDC(wt.HWND(hwnd))
    if not hdc_win:
        return None
    hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
    bmp = gdi32.CreateCompatibleBitmap(hdc_win, width, height)
    gdi32.SelectObject(hdc_mem, bmp)
    try:
        ok = user32.PrintWindow(wt.HWND(hwnd), hdc_mem, PW_RENDERFULLCONTENT)
        if not ok:
            return None
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # 负数 = 从上到下
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB
        buf = ctypes.create_string_buffer(width * height * 4)
        gdi32.GetDIBits(hdc_mem, bmp, 0, height, buf, ctypes.byref(bmi), 0)
        return buf.raw
    finally:
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(wt.HWND(hwnd), hdc_win)


# =====================================================================
# 全局热键
# =====================================================================
VK_EXTRA = {
    "F1": 0x70, "F2": 0x71, "F3": 0x72, "F4": 0x73, "F5": 0x74, "F6": 0x75,
    "F7": 0x76, "F8": 0x77, "F9": 0x78, "F10": 0x79, "F11": 0x7A, "F12": 0x7B,
    "SPACE": 0x20, "TAB": 0x09, "ESC": 0x1B, "PRINT": 0x2C,
}


def parse_hotkey(text: str) -> Optional[Tuple[int, int]]:
    """'Alt+Q' / 'Ctrl+Shift+F2' -> (modifiers, virtual_key)。"""
    if not text:
        return None
    mods = 0
    key = ""
    for part in [p.strip().upper() for p in text.split("+") if p.strip()]:
        if part == "ALT":
            mods |= MOD_ALT
        elif part in ("CTRL", "CONTROL"):
            mods |= MOD_CONTROL
        elif part == "SHIFT":
            mods |= MOD_SHIFT
        elif part in ("WIN", "META"):
            mods |= MOD_WIN
        else:
            key = part
    if not key:
        return None
    if len(key) == 1:
        vk = ord(key)
    elif key in VK_EXTRA:
        vk = VK_EXTRA[key]
    else:
        return None
    return mods | MOD_NOREPEAT, vk


def register_hotkey(hwnd: int, hotkey_id: int, mods: int, vk: int) -> bool:
    return bool(user32.RegisterHotKey(wt.HWND(hwnd), hotkey_id, mods, vk))


def unregister_hotkey(hwnd: int, hotkey_id: int) -> None:
    try:
        user32.UnregisterHotKey(wt.HWND(hwnd), hotkey_id)
    except Exception:
        pass


def is_window(hwnd: int) -> bool:
    try:
        return bool(user32.IsWindow(wt.HWND(hwnd)))
    except Exception:
        return False


def get_client_rect_screen(hwnd: int) -> Tuple[int, int, int, int]:
    """窗口客户区（不含标题栏/边框）在屏幕上的物理矩形。"""
    rect = RECT()
    if not user32.GetClientRect(wt.HWND(hwnd), ctypes.byref(rect)):
        return get_window_rect(hwnd)
    pt = POINT(0, 0)
    user32.ClientToScreen(wt.HWND(hwnd), ctypes.byref(pt))
    return int(pt.x), int(pt.y), int(rect.right), int(rect.bottom)


def get_window_title(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    try:
        user32.GetWindowTextW(wt.HWND(hwnd), buf, 512)
        return buf.value
    except Exception:
        return ""
