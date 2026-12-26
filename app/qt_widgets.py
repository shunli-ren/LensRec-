"""通用小控件：统一按钮点击交互，避免双击触发两次动作。"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QPushButton


class SingleClickButton(QPushButton):
    """忽略双击的第二下：双击只算一次点击。

    Qt 的 QPushButton 默认在双击时会发出两次 clicked（按下+抬起、双击+抬起），
    对「开始/暂停翻译」「暂停/继续录制」「隐藏/显示译文」这类开关按钮来说，
    双击会连续切换两次，看起来像“点了没反应/按钮失灵”。这里吞掉双击事件，
    让一次双击与一次单击效果一致。
    """

    def mouseDoubleClickEvent(self, e: QMouseEvent) -> None:  # noqa: N802
        # 不调用基类：避免双击事件继续触发第二次 clicked；第一次单击已经生效
        e.accept()