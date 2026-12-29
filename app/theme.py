"""界面主题色工具（v1.8.3）：选区四边框 / 录制边框 / 外围控制条文字颜色。

所有颜色都允许用户在设置面板「悬浮窗 → 边框与外围文字颜色」里自定义，
配置项保存在 display.border_color / display.record_border_color / display.bar_text_color。
颜色解析失败或为空时一律回退到默认值，保证旧配置与损坏配置也能正常显示。
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtGui import QColor

DEFAULT_BORDER_COLOR = "#5AA0FF"         # 选区四边框（翻译/待机虚线框、手柄、框选预览）
DEFAULT_RECORD_BORDER_COLOR = "#FF5246"  # 录制选区四边框
DEFAULT_BAR_TEXT_COLOR = "#EAF3FF"       # 选区下边框外围控制条文字（按钮 + 分组标签）


def normalize_hex(value, default: str) -> str:
    """把任意颜色值规范成 #RRGGBB（大写）；非法值回退默认色。"""
    if isinstance(value, QColor):
        c = QColor(value)
        if c.isValid():
            return c.name().upper()
        return default.upper()
    s = str(value or "").strip()
    if not s:
        return default.upper()
    c = QColor(s)
    if not c.isValid():
        return default.upper()
    return c.name().upper()


def parse_color(value, default: str, alpha: Optional[int] = None) -> QColor:
    """解析颜色为 QColor，可选叠加透明度（0~255）。"""
    c = QColor(normalize_hex(value, default))
    if alpha is not None:
        try:
            c.setAlpha(max(0, min(255, int(alpha))))
        except Exception:
            pass
    return c


def rgba_css(color: QColor, alpha: int) -> str:
    """QColor -> Qt 样式表可用的 rgba(...) 字符串。"""
    a = max(0, min(255, int(alpha)))
    return f"rgba({color.red()},{color.green()},{color.blue()},{a})"