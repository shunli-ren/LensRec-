"""Tools3000 风格工具箱：独立文本翻译窗、持久化剪贴板历史、截图翻译/OCR 入口。

- 文本翻译：多段文本输入，在线/离线翻译源任意切换，Ctrl+Enter 翻译，译文可复制，保留最近记录；
- 剪贴板历史：后台监听系统剪贴板并持久化到 data/clipboard_history.json（重启仍在），
  支持搜索/复制回剪贴板/一键送去翻译/删除/清空；
- 截图翻译 / OCR：按钮转发给主控制器，走框选 → 截图 → OCR → 翻译/复制流程。
"""

from __future__ import annotations

import copy
import json
import os
import threading
import time
from datetime import datetime
from typing import List, Optional

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel,
                               QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton,
                               QSplitter, QTabWidget, QVBoxLayout, QWidget)

from .config import BASE_DIR
from .logging_setup import get_logger
from .snapshot import SNAPSHOT_DIR, SnapshotPreviewDialog  # noqa: F401  (re-export 方便调用)
from .translate import TranslationService, provider_items

log = get_logger("toolbox")

DATA_DIR = os.path.join(BASE_DIR, "data")
CLIPBOARD_PATH = os.path.join(DATA_DIR, "clipboard_history.json")
TRANS_HISTORY_PATH = os.path.join(DATA_DIR, "translate_history.json")

LANG_ITEMS = [
    ("自动检测", "auto"), ("简体中文", "zh-CN"), ("繁体中文", "zh-TW"),
    ("英语", "en"), ("日语", "ja"), ("韩语", "ko"), ("法语", "fr"),
    ("德语", "de"), ("俄语", "ru"), ("西班牙语", "es"), ("意大利语", "it"),
    ("葡萄牙语", "pt"), ("阿拉伯语", "ar"), ("泰语", "th"), ("越南语", "vi"),
]


# ---------------------------------------------------------------------
# 剪贴板历史持久化
# ---------------------------------------------------------------------
class ClipboardStore(QObject):
    """按时间倒序保存剪贴板文本，去重、限量、原子写盘。"""

    changed = Signal()

    def __init__(self, path: str = CLIPBOARD_PATH, max_items: int = 200):
        super().__init__()
        self.path = path
        self.max_items = max(10, int(max_items))
        self._lock = threading.Lock()
        self._items: List[dict] = []
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                self._items = [x for x in data if isinstance(x, dict) and x.get("text")][:self.max_items]
        except Exception:
            self._items = []

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._items, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except Exception as exc:  # noqa: BLE001
            log.debug("保存剪贴板历史失败: %s", exc)

    def items(self) -> List[dict]:
        with self._lock:
            return list(self._items)

    def add(self, text: str) -> bool:
        text = (text or "").strip()
        if not text or len(text) > 50000:
            return False
        with self._lock:
            if self._items and self._items[0].get("text") == text:
                return False
            self._items = [x for x in self._items if x.get("text") != text]
            self._items.insert(0, {"text": text, "ts": time.time()})
            self._items = self._items[:self.max_items]
            self._save()
        self.changed.emit()
        return True

    def remove(self, index: int) -> None:
        with self._lock:
            if 0 <= index < len(self._items):
                del self._items[index]
                self._save()
        self.changed.emit()

    def clear(self) -> None:
        with self._lock:
            self._items = []
            self._save()
        self.changed.emit()

    def set_max_items(self, n: int) -> None:
        with self._lock:
            self.max_items = max(10, int(n))
            if len(self._items) > self.max_items:
                self._items = self._items[:self.max_items]
                self._save()


class ClipboardWatcher(QObject):
    """监听系统剪贴板（仅文本），自动写入 ClipboardStore。"""

    def __init__(self, store: ClipboardStore, enabled: bool = True):
        super().__init__()
        self.store = store
        self._enabled = bool(enabled)
        self._last = ""
        cb = QGuiApplication.clipboard()
        if cb is not None:
            try:
                self._last = cb.text() or ""
            except Exception:
                self._last = ""
            cb.dataChanged.connect(self._on_changed)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _on_changed(self) -> None:
        if not self._enabled:
            return
        try:
            text = QGuiApplication.clipboard().text() or ""
        except Exception:
            return
        if not text or text == self._last:
            return
        self._last = text
        self.store.add(text)


# ---------------------------------------------------------------------
# 文本翻译线程
# ---------------------------------------------------------------------
class TextTranslateThread(QThread):
    done = Signal(bool, str, str)   # ok, 译文/错误, 信息（翻译源）

    def __init__(self, cfg: dict, text: str, src: str, tgt: str, provider: str, parent=None):
        super().__init__(parent)
        self._cfg = copy.deepcopy(cfg)
        self._text = text
        self._src = src
        self._tgt = tgt
        self._provider = provider

    def run(self) -> None:  # noqa: D401
        try:
            tr_cfg = copy.deepcopy(self._cfg.get("translate", {}) or {})
            tr_cfg["source_lang"] = self._src
            tr_cfg["target_lang"] = self._tgt
            if self._provider:
                tr_cfg["provider"] = self._provider
            svc = TranslationService(tr_cfg)
            lines = self._text.split("\n")
            idx = [i for i, l in enumerate(lines) if l.strip()]
            out_lines = list(lines)
            if idx:
                results = svc.translate([lines[i] for i in idx], self._src, self._tgt)
                for i, tr in zip(idx, results):
                    out_lines[i] = tr
            out = "\n".join(out_lines)
            info = svc.last_provider or "auto"
            if svc.last_error and out.strip() == self._text.strip():
                self.done.emit(False, f"翻译失败：{svc.last_error}", "")
                return
            if svc.last_error:
                info += f"（部分失败：{svc.last_error[:50]}）"
            self.done.emit(True, out, info)
        except Exception as exc:  # noqa: BLE001
            log.exception("工具箱文本翻译异常")
            self.done.emit(False, f"翻译异常：{exc}", "")


# ---------------------------------------------------------------------
# 工具箱窗口
# ---------------------------------------------------------------------
class ToolboxDialog(QDialog):
    sig_request_snapshot = Signal()
    sig_request_ocr = Signal()

    def __init__(self, cfg, store: ClipboardStore, watcher: ClipboardWatcher, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.store = store
        self.watcher = watcher
        self._thread: Optional[TextTranslateThread] = None
        self._history: List[dict] = []
        self.setWindowTitle("屏幕翻译 · 工具箱（Tools3000 风格）")
        self.setMinimumSize(860, 600)
        self._build()
        self._load_history()
        self.store.changed.connect(self._refresh_clipboard)
        self._refresh_clipboard()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        self.tabs = QTabWidget(self)
        root.addWidget(self.tabs, 1)
        self.tabs.addTab(self._tab_text(), "文本翻译")
        self.tabs.addTab(self._tab_clipboard(), "剪贴板历史")
        self.tabs.addTab(self._tab_snapshot(), "截图翻译 / OCR")

    def _tab_text(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)

        top = QHBoxLayout()
        top.addWidget(QLabel("源语言"))
        self.cmb_src = QComboBox()
        self.cmb_tgt = QComboBox()
        for label, code in LANG_ITEMS:
            self.cmb_src.addItem(label, code)
            if code != "auto":
                self.cmb_tgt.addItem(label, code)
        self.btn_swap = QPushButton("⇄")
        self.btn_swap.setFixedWidth(34)
        self.btn_swap.setToolTip("交换源语言和目标语言")
        self.btn_swap.clicked.connect(self._swap_langs)
        top.addWidget(self.cmb_src)
        top.addWidget(self.btn_swap)
        top.addWidget(QLabel("目标语言"))
        top.addWidget(self.cmb_tgt)
        top.addSpacing(12)
        top.addWidget(QLabel("翻译源"))
        self.cmb_provider = QComboBox()
        for label, pid in provider_items():
            self.cmb_provider.addItem(label, pid)
        top.addWidget(self.cmb_provider, 1)
        v.addLayout(top)

        split = QSplitter(Qt.Orientation.Horizontal)
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        self.txt_input = QPlainTextEdit()
        self.txt_input.setPlaceholderText("输入或粘贴要翻译的文本…（Ctrl+Enter 翻译）")
        lv.addWidget(self.txt_input, 1)
        lr = QHBoxLayout()
        b_paste = QPushButton("粘贴剪贴板")
        b_paste.clicked.connect(self._paste_input)
        b_clear = QPushButton("清空")
        b_clear.clicked.connect(self.txt_input.clear)
        self.btn_translate = QPushButton("翻译（Ctrl+Enter）")
        self.btn_translate.setDefault(True)
        self.btn_translate.clicked.connect(self._translate)
        lr.addWidget(b_paste)
        lr.addWidget(b_clear)
        lr.addStretch(1)
        lr.addWidget(self.btn_translate)
        lv.addLayout(lr)

        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        self.txt_result = QPlainTextEdit()
        self.txt_result.setReadOnly(True)
        self.txt_result.setPlaceholderText("译文显示在这里")
        rv.addWidget(self.txt_result, 1)
        rr = QHBoxLayout()
        self.lbl_status = QLabel("就绪")
        self.lbl_status.setStyleSheet("color:#6C7C90;")
        b_copy = QPushButton("复制译文")
        b_copy.clicked.connect(self._copy_result)
        b_use = QPushButton("译文再翻译 ⇄")
        b_use.setToolTip("把译文放回输入框并交换语言，再翻一次")
        b_use.clicked.connect(self._translate_result_back)
        rr.addWidget(self.lbl_status, 1)
        rr.addWidget(b_copy)
        rr.addWidget(b_use)
        rv.addLayout(rr)

        split.addWidget(left)
        split.addWidget(right)
        split.setSizes([420, 420])
        v.addWidget(split, 1)

        v.addWidget(QLabel("最近翻译（双击可恢复）"))
        self.list_hist = QListWidget()
        self.list_hist.setMaximumHeight(110)
        self.list_hist.itemDoubleClicked.connect(self._on_hist_double_click)
        v.addWidget(self.list_hist)

        sc = QShortcut(QKeySequence("Ctrl+Return"), self.txt_input)
        sc.activated.connect(self._translate)
        return w

    def _tab_clipboard(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        top = QHBoxLayout()
        hint = QLabel(f"自动记录复制的文本，持久化保存到 {CLIPBOARD_PATH}")
        hint.setStyleSheet("color:#6C7C90;")
        hint.setWordWrap(True)
        top.addWidget(hint, 1)
        self.chk_clip = QCheckBox("启用剪贴板监听")
        self.chk_clip.setChecked(self.watcher.enabled)
        self.chk_clip.toggled.connect(self._toggle_clip_listen)
        top.addWidget(self.chk_clip)
        v.addLayout(top)

        self.list_clip = QListWidget()
        v.addWidget(self.list_clip, 1)

        row = QHBoxLayout()
        b_tr = QPushButton("翻译所选")
        b_tr.clicked.connect(self._translate_selected_clip)
        b_copy = QPushButton("复制回剪贴板")
        b_copy.clicked.connect(self._copy_selected_clip)
        b_del = QPushButton("删除所选")
        b_del.clicked.connect(self._delete_selected_clip)
        b_refresh = QPushButton("刷新")
        b_refresh.clicked.connect(self._refresh_clipboard)
        b_clear = QPushButton("清空历史")
        b_clear.clicked.connect(self._clear_clipboard)
        row.addWidget(b_tr)
        row.addWidget(b_copy)
        row.addWidget(b_del)
        row.addStretch(1)
        row.addWidget(b_refresh)
        row.addWidget(b_clear)
        v.addLayout(row)
        return w

    def _tab_snapshot(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        info = QLabel(
            "截图翻译成图（Tools3000 的 1:1 原位翻译）\n"
            "框选一块屏幕区域后，自动 OCR 并把译文按原文位置/字号绘制回截图，\n"
            "生成 PNG 并弹出可置顶预览窗：可复制图片、另存为，或钉在桌面。\n"
            "绘制样式（字体、颜色、描边、底框透明度、仅译文/原文+译文）沿用「设置 → 悬浮窗」。\n\n"
            "区域 OCR 复制文字：只做文字识别，识别结果直接复制到剪贴板。"
        )
        info.setWordWrap(True)
        info.setStyleSheet("color:#33465C;line-height:150%;")
        v.addWidget(info)

        row = QHBoxLayout()
        b_snap = QPushButton("框选并截图翻译（F1）")
        b_snap.setMinimumHeight(36)
        b_snap.clicked.connect(self.sig_request_snapshot.emit)
        b_ocr = QPushButton("框选 OCR 复制文字")
        b_ocr.setMinimumHeight(36)
        b_ocr.clicked.connect(self.sig_request_ocr.emit)
        b_dir = QPushButton("打开截图目录")
        b_dir.clicked.connect(self._open_snapshot_dir)
        row.addWidget(b_snap)
        row.addWidget(b_ocr)
        row.addWidget(b_dir)
        row.addStretch(1)
        v.addLayout(row)
        v.addStretch(1)
        return w

    # ------------------------------------------------------------------
    # 文本翻译操作
    # ------------------------------------------------------------------
    def set_languages(self, src: str, tgt: str) -> None:
        for cmb, val in ((self.cmb_src, src), (self.cmb_tgt, tgt)):
            idx = cmb.findData(val)
            if idx >= 0:
                cmb.setCurrentIndex(idx)

    def sync_from_config(self) -> None:
        """v1.6.3：从当前配置同步语言、翻译源和剪贴板监听状态。"""
        self.set_languages(self.cfg.get("language.source", "auto"),
                           self.cfg.get("language.target", "zh-CN"))
        pid = self.cfg.get("translate.provider", "auto")
        idx = self.cmb_provider.findData(pid)
        if idx >= 0:
            self.cmb_provider.setCurrentIndex(idx)
        if hasattr(self, "chk_clip"):
            self.chk_clip.blockSignals(True)
            self.chk_clip.setChecked(bool(self.watcher.enabled))
            self.chk_clip.blockSignals(False)

    def open_with_text(self, text: Optional[str] = None, auto_translate: bool = False,
                       tab: int = 0) -> None:
        self.tabs.setCurrentIndex(tab)
        if text is not None:
            self.txt_input.setPlainText(text)
        self.show()
        self.raise_()
        self.activateWindow()
        if auto_translate and self.txt_input.toPlainText().strip():
            QTimer.singleShot(80, self._translate)

    def _paste_input(self) -> None:
        try:
            t = QGuiApplication.clipboard().text()
            if t:
                self.txt_input.setPlainText(t)
        except Exception:
            pass

    def _swap_langs(self) -> None:
        s, t = self.cmb_src.currentData(), self.cmb_tgt.currentData()
        if not s or not t:
            return
        if s == "auto":
            # v1.6.3：源语言是「自动检测」时不能再把目标语当成源和目标（会变成 zh→zh 同语种）。
            # 交换后改为：原目标语 → 若原目标是中文则译成英文，否则译成简体中文。
            new_src = t
            new_tgt = "en" if str(t).lower().startswith("zh") else "zh-CN"
        else:
            new_src, new_tgt = t, s
        self.set_languages(new_src, new_tgt)

    def _translate(self) -> None:
        if self._thread is not None and self._thread.isRunning():
            # 按钮已禁用，但 Ctrl+Enter 仍可能触发：给出明确提示而不是静默忽略
            self.lbl_status.setText("正在翻译中，请稍候…")
            return
        text = self.txt_input.toPlainText()
        if not text.strip():
            self.lbl_status.setText("请输入要翻译的文本")
            return
        src = self.cmb_src.currentData() or "auto"
        tgt = self.cmb_tgt.currentData() or "zh-CN"
        provider = self.cmb_provider.currentData() or "auto"
        self.btn_translate.setEnabled(False)
        self.lbl_status.setText("翻译中…")
        self.lbl_status.setStyleSheet("color:#1E6FE0;")
        self._last_req = (text, src, tgt)
        th = TextTranslateThread(self.cfg.data, text, src, tgt, provider, self)
        th.done.connect(self._on_translate_done)
        self._thread = th
        th.start()

    def _on_translate_done(self, ok: bool, out: str, info: str) -> None:
        self.btn_translate.setEnabled(True)
        th = self._thread
        if th is not None:
            th.wait(500)
            th.deleteLater()
            self._thread = None
        if not ok:
            self.lbl_status.setText(out)
            self.lbl_status.setStyleSheet("color:#C0554B;")
            return
        self.txt_result.setPlainText(out)
        self.lbl_status.setText(f"完成 · {info}")
        self.lbl_status.setStyleSheet("color:#3FA45B;")
        text, src, tgt = getattr(self, "_last_req", ("", "auto", "zh-CN"))
        self._add_history(text, out, src, tgt)

    def _copy_result(self) -> None:
        t = self.txt_result.toPlainText()
        try:
            QGuiApplication.clipboard().setText(t)
            self.lbl_status.setText("译文已复制到剪贴板")
            self.lbl_status.setStyleSheet("color:#3FA45B;")
        except Exception as exc:  # noqa: BLE001
            self.lbl_status.setText(f"复制失败：{exc}")

    def _translate_result_back(self) -> None:
        # v1.6.3：翻译尚未完成时不能先交换语言/清空结果——否则这次翻译跑完会把旧结果写回，
        # 界面看起来像「点了译文再翻译没反应/内容乱掉」。
        if self._thread is not None and self._thread.isRunning():
            self.lbl_status.setText("正在翻译中，请等待本次完成后再反译")
            self.lbl_status.setStyleSheet("color:#C9A227;")
            return
        res = self.txt_result.toPlainText().strip()
        if not res:
            self.lbl_status.setText("暂无可反译的译文")
            self.lbl_status.setStyleSheet("color:#C9A227;")
            return
        self._swap_langs()
        self.txt_input.setPlainText(res)
        self.txt_result.clear()
        # 交换后源语言已确定为原目标语言，可直接反向翻译
        self._translate()

    # ---------- 最近记录 ----------
    def _load_history(self) -> None:
        try:
            with open(TRANS_HISTORY_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                self._history = [x for x in data if isinstance(x, dict)][:30]
        except Exception:
            self._history = []
        self._refresh_history_list()

    def _save_history(self) -> None:
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(TRANS_HISTORY_PATH, "w", encoding="utf-8") as f:
                json.dump(self._history[:30], f, ensure_ascii=False, indent=1)
        except Exception as exc:  # noqa: BLE001
            log.debug("保存翻译历史失败: %s", exc)

    def _add_history(self, text: str, out: str, src: str, tgt: str) -> None:
        if not text.strip() or not out.strip():
            return
        self._history.insert(0, {"text": text[:4000], "translation": out[:4000],
                                 "src": src, "tgt": tgt, "ts": time.time()})
        self._history = self._history[:30]
        self._save_history()
        self._refresh_history_list()

    def _refresh_history_list(self) -> None:
        self.list_hist.clear()
        for item in self._history:
            a = item.get("text", "").replace("\n", " ")
            b = item.get("translation", "").replace("\n", " ")
            ts = datetime.fromtimestamp(float(item.get("ts", 0))).strftime("%H:%M")
            disp = f"[{ts}] {a[:34]}  →  {b[:40]}"
            li = QListWidgetItem(disp)
            li.setData(Qt.ItemDataRole.UserRole, item)
            li.setToolTip(f"{a[:200]}\n→ {b[:200]}")
            self.list_hist.addItem(li)

    def _on_hist_double_click(self, li: QListWidgetItem) -> None:
        item = li.data(Qt.ItemDataRole.UserRole) or {}
        self.txt_input.setPlainText(item.get("text", ""))
        self.txt_result.setPlainText(item.get("translation", ""))
        self.tabs.setCurrentIndex(0)

    # ------------------------------------------------------------------
    # 剪贴板历史操作
    # ------------------------------------------------------------------
    def _refresh_clipboard(self) -> None:
        if not hasattr(self, "list_clip"):
            return
        self.store.set_max_items(int(self.cfg.get("toolbox.clipboard_max", 200) or 200))
        cur = self.list_clip.currentRow()
        self.list_clip.clear()
        for it in self.store.items():
            text = it.get("text", "")
            first = text.replace("\n", " ⏎ ")[:80]
            ts = datetime.fromtimestamp(float(it.get("ts", 0))).strftime("%m-%d %H:%M")
            li = QListWidgetItem(f"[{ts}]  {first}")
            li.setData(Qt.ItemDataRole.UserRole, text)
            li.setToolTip(text[:500])
            self.list_clip.addItem(li)
        if 0 <= cur < self.list_clip.count():
            self.list_clip.setCurrentRow(cur)

    def _selected_clip_text(self) -> str:
        li = self.list_clip.currentItem()
        if li is None:
            return ""
        return str(li.data(Qt.ItemDataRole.UserRole) or "")

    def _translate_selected_clip(self) -> None:
        text = self._selected_clip_text()
        if not text:
            return
        self.tabs.setCurrentIndex(0)
        self.txt_input.setPlainText(text)
        self._translate()

    def _copy_selected_clip(self) -> None:
        text = self._selected_clip_text()
        if not text:
            return
        try:
            QGuiApplication.clipboard().setText(text)
        except Exception as exc:  # noqa: BLE001
            log.warning("写剪贴板失败: %s", exc)

    def _delete_selected_clip(self) -> None:
        row = self.list_clip.currentRow()
        if row >= 0:
            self.store.remove(row)

    def _clear_clipboard(self) -> None:
        self.store.clear()

    def _toggle_clip_listen(self, checked: bool) -> None:
        self.watcher.set_enabled(bool(checked))
        self.cfg.set("toolbox.clipboard_enabled", bool(checked))
        self.cfg.save()

    def _open_snapshot_dir(self) -> None:
        try:
            os.makedirs(SNAPSHOT_DIR, exist_ok=True)
            os.startfile(SNAPSHOT_DIR)  # noqa: SIM115
        except Exception as exc:  # noqa: BLE001
            log.warning("打开截图目录失败: %s", exc)

    def closeEvent(self, event) -> None:  # noqa: N802
        # 关闭工具窗不退出程序，只是隐藏
        event.accept()