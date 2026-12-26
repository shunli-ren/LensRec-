"""按窗口选择翻译目标：列出当前可见窗口（标题 / 进程名 / 尺寸），可按关键字过滤。"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QLineEdit,
                               QPushButton, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout)

from . import win32util


class WindowPickerDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("选择要翻译的窗口")
        self.resize(620, 460)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.selected_hwnd = 0

        v = QVBoxLayout(self)
        row = QHBoxLayout()
        row.addWidget(QLabel("过滤"))
        self.edit_filter = QLineEdit()
        self.edit_filter.setPlaceholderText("输入标题或进程名关键字，例如 chrome、notepad")
        self.edit_filter.textChanged.connect(self._filter)
        row.addWidget(self.edit_filter, 1)
        b_refresh = QPushButton("刷新")
        b_refresh.clicked.connect(self.reload)
        row.addWidget(b_refresh)
        v.addLayout(row)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["窗口标题", "进程", "尺寸", "位置"])
        self.tree.setColumnWidth(0, 300)
        self.tree.setRootIsDecorated(False)
        self.tree.itemDoubleClicked.connect(lambda *_: self._accept())
        v.addWidget(self.tree, 1)

        bottom = QHBoxLayout()
        self.lbl = QLabel("共 0 个窗口")
        self.lbl.setStyleSheet("color:#6C7C90;")
        bottom.addWidget(self.lbl, 1)
        b_cancel = QPushButton("取消")
        b_cancel.clicked.connect(self.reject)
        b_ok = QPushButton("确定")
        b_ok.setDefault(True)
        b_ok.clicked.connect(self._accept)
        bottom.addWidget(b_cancel)
        bottom.addWidget(b_ok)
        v.addLayout(bottom)

        self.reload()

    def reload(self) -> None:
        self.tree.clear()
        try:
            wins = win32util.enum_windows([int(self.winId())])
        except Exception:
            wins = []
        self._items = []
        for w in wins:
            item = QTreeWidgetItem([w.title, w.process or "", f"{w.width}×{w.height}",
                                    f"{w.left},{w.top}"])
            item.setData(0, Qt.ItemDataRole.UserRole, w.hwnd)
            self.tree.addTopLevelItem(item)
            self._items.append((item, w.title.lower(), w.process.lower()))
        self.lbl.setText(f"共 {len(wins)} 个窗口")

    def _filter(self, text: str) -> None:
        key = (text or "").strip().lower()
        visible = 0
        for item, title, proc in getattr(self, "_items", []):
            match = (not key) or key in title or key in proc
            item.setHidden(not match)
            visible += int(match)
        self.lbl.setText(f"{visible} 个窗口匹配")

    def _accept(self) -> None:
        item = self.tree.currentItem()
        if item is None:
            return
        self.selected_hwnd = int(item.data(0, Qt.ItemDataRole.UserRole) or 0)
        if self.selected_hwnd:
            self.accept()
