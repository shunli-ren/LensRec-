"""设置面板：语言 / OCR / 翻译服务 / 悬浮窗外观 / 快捷键 / 日志。"""

from __future__ import annotations

import copy
import os
import threading
import time
from typing import Optional

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (QCheckBox, QColorDialog, QComboBox, QDialog,
                               QDoubleSpinBox, QFileDialog, QFontComboBox,
                               QFormLayout, QFrame, QGroupBox, QHBoxLayout, QLabel,
                               QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar,
                               QPushButton, QScrollArea, QSlider, QSpinBox,
                               QTabWidget, QVBoxLayout, QWidget)

from . import theme
from .audio_capture import list_audio_devices
from .config import LOG_DIR
from .logging_setup import log_bus, recent_log_text
from .ocr import probe_engines
from .translate import PROVIDER_NOTES, provider_items, test_translation

# 离线语对下载常用语种（Argos 代码）
OFFLINE_LANGS = [
    ("简体中文（zh）", "zh"), ("繁体中文（zt）", "zt"), ("日语（ja）", "ja"),
    ("韩语（ko）", "ko"), ("法语（fr）", "fr"), ("德语（de）", "de"),
    ("西班牙语（es）", "es"), ("俄语（ru）", "ru"), ("意大利语（it）", "it"),
    ("葡萄牙语（pt）", "pt"), ("阿拉伯语（ar）", "ar"), ("印地语（hi）", "hi"),
    ("泰语（th）", "th"), ("越南语（vi）", "vi"), ("印尼语（id）", "id"),
    ("土耳其语（tr）", "tr"), ("荷兰语（nl）", "nl"), ("波兰语（pl）", "pl"),
]

LANG_ITEMS = [
    ("自动检测", "auto"), ("简体中文", "zh-CN"), ("繁体中文", "zh-TW"),
    ("英语", "en"), ("日语", "ja"), ("韩语", "ko"), ("法语", "fr"),
    ("德语", "de"), ("俄语", "ru"), ("西班牙语", "es"), ("意大利语", "it"),
    ("葡萄牙语", "pt"), ("阿拉伯语", "ar"), ("泰语", "th"), ("越南语", "vi"),
]
OCR_ITEMS = [
    ("RapidOCR（离线推荐）", "rapidocr"),
    ("Windows OCR（系统自带）", "windows"),
    ("Tesseract（需安装）", "tesseract"),
    ("PaddleOCR（高精度）", "paddle"),
]
PROVIDER_ITEMS = provider_items()
BACKEND_ITEMS = [
    ("自动（窗口模式优先 WGC）", "auto"),
    ("mss（普通截图，通用）", "mss"),
    ("Windows Graphics Capture（游戏/DirectX）", "wgc"),
    ("PrintWindow（按窗口抓取）", "printwindow"),
]
REC_FORMAT_ITEMS = [
    ("MP4（H.264，通用视频）", "mp4"),
    ("WebM（VP8，体积小）", "webm"),
    ("GIF 动图（聊天/文档友好）", "gif"),
    ("WebP 动图（高压缩）", "webp"),
]
REC_OUTW_ITEMS = [
    ("原画（不缩放）", 0),
    ("2560 px 宽（2K）", 2560),
    ("1920 px 宽（1080p）", 1920),
    ("1280 px 宽（720p）", 1280),
    ("854 px 宽（480p）", 854),
]


class _TestThread(QThread):
    done = Signal(bool, str)

    def __init__(self, cfg: dict):
        super().__init__()
        self._cfg = copy.deepcopy(cfg)

    def run(self) -> None:
        try:
            out, info = test_translation(self._cfg)
            self.done.emit(True, f"{out}    （{info}）")
        except Exception as exc:  # noqa: BLE001
            self.done.emit(False, f"{exc}")


class _OfflineThread(QThread):
    """后台下载离线模型：jobs 为 [("nllb",), ("pair", src, tgt), ("all",)]。"""
    progress = Signal(int, int, str)
    done = Signal(bool, str)

    def __init__(self, cfg: dict, jobs: list):
        super().__init__()
        self._cfg = copy.deepcopy(cfg)
        # v1.6.3：取消事件在构造时就创建，避免线程尚未真正 run() 时点「取消」无效（竞态）
        self._cancel = threading.Event()
        self._jobs = jobs

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        from .offline import ArgosManager, download_nllb
        ok_n, fail_n = 0, 0
        fails = []
        try:
            mgr = ArgosManager(self._cfg.get("translate", {}))
            total_jobs = len(self._jobs)
            for idx, job in enumerate(self._jobs, 1):
                kind = job[0]
                try:
                    if self._cancel.is_set():
                        raise RuntimeError("已取消")
                    if kind == "nllb":
                        download_nllb(
                            self._cfg.get("translate", {}),
                            progress=lambda d, t, m, i=idx, n=total_jobs:
                                self.progress.emit(d, t, f"[{i}/{n}] {m}"),
                            cancel=self._cancel)
                    elif kind == "pair":
                        _, src, tgt = job
                        mgr.download_pair(
                            src, tgt,
                            progress=lambda d, t, m, i=idx, n=total_jobs:
                                self.progress.emit(d, t, f"[{i}/{n}] {m}"),
                            cancel=self._cancel)
                    elif kind == "all":
                        index = mgr.fetch_index()
                        pairs = {(p["from_code"], p["to_code"]): p for p in index}
                        all_jobs = list(pairs.values())
                        for j, pkg in enumerate(all_jobs, 1):
                            if self._cancel.is_set():
                                raise RuntimeError("已取消")
                            try:
                                mgr.install_package(
                                    pkg,
                                    progress=lambda d, t, m, jj=j, nn=len(all_jobs):
                                        self.progress.emit(d, t, f"[{jj}/{nn}] {m}"),
                                    cancel=self._cancel)
                                ok_n += 1
                            except Exception as exc:  # noqa: BLE001
                                fail_n += 1
                                fails.append(f"{pkg.get('code')}: {exc}")
                        continue
                    ok_n += 1
                except Exception as exc:  # noqa: BLE001
                    if "取消" in str(exc):
                        self.done.emit(False, "已取消下载")
                        return
                    fail_n += 1
                    fails.append(str(exc))
            msg = f"完成 {ok_n} 项" + (f"，失败 {fail_n} 项" if fail_n else "")
            if fails:
                msg += "；" + "；".join(fails[-2:])
            self.done.emit(fail_n == 0, msg)
        except Exception as exc:  # noqa: BLE001
            self.done.emit(False, f"下载失败：{exc}")


class SettingsDialog(QDialog):
    config_changed = Signal()
    # 多区域 tab 的一键开启 / 全部关闭请求（由 AppController 执行）
    request_open_regions = Signal(int)
    request_close_all_regions = Signal()

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._test_thread: Optional[_TestThread] = None
        self._offline_thread: Optional[_OfflineThread] = None
        self._offline_buttons: list = []
        self._log_connected = False
        # v1.8.3：四边框 / 外围边框文字颜色（可在本面板改任意颜色）
        self._theme_colors = {
            "border_color": theme.DEFAULT_BORDER_COLOR,
            "record_border_color": theme.DEFAULT_RECORD_BORDER_COLOR,
            "bar_text_color": theme.DEFAULT_BAR_TEXT_COLOR,
        }
        self._theme_color_buttons: dict = {}
        self.setWindowTitle("屏幕翻译 · 设置")
        self.setMinimumWidth(640)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self._build()
        self._load_from_cfg()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        self.tabs = QTabWidget(self)
        root.addWidget(self.tabs, 1)

        self.tabs.addTab(self._tab_general(), "语言 / OCR")
        self.tabs.addTab(self._tab_translate(), "翻译服务")
        self.tabs.addTab(self._tab_keys(), "更多翻译源")
        self.tabs.addTab(self._tab_offline(), "离线模型 / 语言包")
        self.tabs.addTab(self._tab_display(), "悬浮窗")
        self.tabs.addTab(self._tab_multi(), "多区域（多开）")
        self.tabs.addTab(self._tab_record(), "录屏 / 工具箱")
        self.tabs.addTab(self._tab_advanced(), "快捷键 / 日志")
        self.tabs.addTab(self._tab_help(), "使用说明")
        self._tab_keys = ["general", "translate", "keys", "offline",
                          "display", "multi", "record", "advanced", "help"]

        btns = QHBoxLayout()
        self.lbl_status = QLabel("")
        self.lbl_status.setStyleSheet("color:#7A8BA0;")
        btns.addWidget(self.lbl_status, 1)
        b_reset = QPushButton("恢复默认")
        b_reset.clicked.connect(self._reset)
        b_apply = QPushButton("应用")
        b_apply.setDefault(True)
        b_apply.clicked.connect(self._apply)
        b_close = QPushButton("关闭")
        b_close.clicked.connect(self.close)
        btns.addWidget(b_reset)
        btns.addWidget(b_apply)
        btns.addWidget(b_close)
        root.addLayout(btns)

    # ---------- 语言 / OCR ----------
    def _tab_general(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)

        box = QGroupBox("语言方向")
        f = QFormLayout(box)
        self.cmb_src = QComboBox()
        self.cmb_tgt = QComboBox()
        for label, code in LANG_ITEMS:
            self.cmb_src.addItem(label, code)
            if code != "auto":
                self.cmb_tgt.addItem(label, code)
        f.addRow("源语言", self.cmb_src)
        f.addRow("目标语言", self.cmb_tgt)
        v.addWidget(box)

        box2 = QGroupBox("OCR 文字识别")
        f2 = QFormLayout(box2)
        self.cmb_ocr = QComboBox()
        for label, code in OCR_ITEMS:
            self.cmb_ocr.addItem(label, code)
        f2.addRow("识别引擎", self.cmb_ocr)
        self.lbl_ocr_probe = QLabel("")
        self.lbl_ocr_probe.setWordWrap(True)
        self.lbl_ocr_probe.setStyleSheet("color:#6C7C90;font-size:11px;")
        f2.addRow("", self.lbl_ocr_probe)
        btn_probe = QPushButton("检测本机可用引擎")
        btn_probe.clicked.connect(self._probe)
        f2.addRow("", btn_probe)

        self.spin_conf = QDoubleSpinBox()
        self.spin_conf.setRange(0.0, 1.0)
        self.spin_conf.setSingleStep(0.05)
        self.spin_conf.setDecimals(2)
        f2.addRow("最低置信度", self.spin_conf)

        self.chk_merge = QCheckBox("把相邻行合并成段落再翻译（减少翻译条数，更省 CPU/网络）")
        f2.addRow("", self.chk_merge)

        self.chk_incremental = QCheckBox("智能局部识别（只重新识别变化的区域，整屏翻译更快、不闪烁）")
        self.chk_incremental.setToolTip(
            "开启后，画面只有局部变化时只对变化区域重新做 OCR，其余文字复用上次结果；\n"
            "整屏切换/滚动或到达强制刷新时间时自动回退为全屏识别。推荐保持开启。")
        f2.addRow("", self.chk_incremental)

        self.spin_ocr_width = QSpinBox()
        self.spin_ocr_width.setRange(480, 1920)
        self.spin_ocr_width.setSingleStep(64)
        self.spin_ocr_width.setSuffix(" px")
        self.spin_ocr_width.setToolTip("识别前把截图缩小到此宽度以内；越小越快，默认 1024")
        f2.addRow("OCR 最大宽度", self.spin_ocr_width)

        self.spin_ocr_limit = QSpinBox()
        self.spin_ocr_limit.setRange(600, 1280)
        self.spin_ocr_limit.setSingleStep(32)
        self.spin_ocr_limit.setSuffix(" px")
        self.spin_ocr_limit.setToolTip("文字检测网络输入长边上限（limit_type=max）；越小越快，默认 768（整屏小字更全）")
        f2.addRow("OCR 检测长边上限", self.spin_ocr_limit)

        self.spin_ocr_threads = QSpinBox()
        self.spin_ocr_threads.setRange(1, 16)
        self.spin_ocr_threads.setSuffix(" 线程")
        self.spin_ocr_threads.setToolTip("限制 OCR 推理占用 CPU 的线程数，默认 3；电脑卡顿时可降到 2")
        f2.addRow("OCR 运算线程", self.spin_ocr_threads)

        lbl_perf = QLabel("性能提示：建议保持「智能局部识别」开启；整屏小字很多时可把 OCR 最大宽度提到 1280、"
                          "检测长边提到 960（更清晰但首次全屏识别会慢约 1 秒）。觉得电脑仍卡可把线程降到 2。")
        lbl_perf.setWordWrap(True)
        lbl_perf.setStyleSheet("color:#6C7C90;font-size:11px;")
        f2.addRow("", lbl_perf)

        row = QHBoxLayout()
        self.edit_tess = QLineEdit()
        self.edit_tess.setPlaceholderText(r"例如 C:\Program Files\Tesseract-OCR\tesseract.exe")
        b = QPushButton("浏览")
        b.clicked.connect(self._pick_tesseract)
        row.addWidget(self.edit_tess, 1)
        row.addWidget(b)
        f2.addRow("Tesseract 路径", row)
        v.addWidget(box2)
        v.addStretch(1)
        return w

    # ---------- 翻译 ----------
    def _tab_translate(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)

        box = QGroupBox("翻译服务")
        f = QFormLayout(box)
        self.cmb_provider = QComboBox()
        for label, code in PROVIDER_ITEMS:
            self.cmb_provider.addItem(label, code)
        self.cmb_provider.currentIndexChanged.connect(self._update_provider_note)
        f.addRow("服务", self.cmb_provider)

        self.lbl_provider_note = QLabel("")
        self.lbl_provider_note.setWordWrap(True)
        self.lbl_provider_note.setStyleSheet("color:#6C7C90;")
        f.addRow("", self.lbl_provider_note)

        self.chk_fallback = QCheckBox("主服务失败时自动换其他源（指数退避冷却，推荐）")
        f.addRow("", self.chk_fallback)

        self.edit_base = QLineEdit()
        self.edit_base.setPlaceholderText("https://api.openai.com/v1 或 https://api.deepseek.com/v1")
        self.edit_llm_key = QLineEdit()
        self.edit_llm_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_llm_model = QLineEdit()
        self.edit_llm_model.setPlaceholderText("gpt-4o-mini / deepseek-chat / qwen-plus")
        f.addRow("大模型 base_url", self.edit_base)
        f.addRow("大模型 API Key", self.edit_llm_key)
        f.addRow("大模型 model", self.edit_llm_model)

        self.edit_deepl = QLineEdit()
        self.edit_deepl.setEchoMode(QLineEdit.EchoMode.Password)
        self.chk_deepl_free = QCheckBox("使用 DeepL Free 端点（api-free.deepl.com）")
        f.addRow("DeepL API Key", self.edit_deepl)
        f.addRow("", self.chk_deepl_free)

        self.spin_timeout = QSpinBox()
        self.spin_timeout.setRange(3, 120)
        self.spin_timeout.setSuffix(" 秒")
        self.spin_timeout.setToolTip("在线免费源单次请求实际最多等待 6 秒；大模型/Ollama 按这里设置的值")
        f.addRow("请求超时", self.spin_timeout)

        self.spin_attempts = QSpinBox()
        self.spin_attempts.setRange(1, 6)
        self.spin_attempts.setSuffix(" 个")
        self.spin_attempts.setToolTip("自动模式下同一帧最多尝试几个翻译源，避免逐个试错拖慢翻译")
        f.addRow("单帧最多尝试源数", self.spin_attempts)

        self.chk_cache = QCheckBox("相同原文使用缓存，不重复请求 API")
        f.addRow("", self.chk_cache)
        v.addWidget(box)

        test_box = QGroupBox("连通性测试")
        h = QHBoxLayout(test_box)
        self.btn_test = QPushButton("测试翻译")
        self.btn_test.clicked.connect(self._test)
        self.lbl_test = QLabel("把 “Hello, world!” 翻成目标语言，并显示实际使用的引擎与耗时")
        self.lbl_test.setWordWrap(True)
        h.addWidget(self.btn_test)
        h.addWidget(self.lbl_test, 1)
        v.addWidget(test_box)

        cache_box = QGroupBox("缓存")
        h2 = QHBoxLayout(cache_box)
        self.lbl_cache = QLabel("缓存按「原文 + 语言方向」保存，换引擎也能命中")
        self.lbl_cache.setStyleSheet("color:#6C7C90;")
        b_clear_cache = QPushButton("清空翻译缓存")
        b_clear_cache.clicked.connect(self._clear_cache)
        h2.addWidget(self.lbl_cache, 1)
        h2.addWidget(b_clear_cache)
        v.addWidget(cache_box)

        tip = QLabel("提示：默认「自动选择」会优先用免 Key 的谷歌/Reverso/MyMemory，"
                     "失败自动换源并冷却坏接口；需要更高质量时在「更多翻译源」里填一个大模型 Key。")
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#6C7C90;")
        v.addWidget(tip)
        v.addStretch(1)
        return w

    def _update_provider_note(self) -> None:
        pid = self.cmb_provider.currentData()
        self.lbl_provider_note.setText(PROVIDER_NOTES.get(pid, ""))

    # ---------- 更多翻译源（Key / 自建地址） ----------
    def _tab_keys(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)

        box = QGroupBox("免 Key 源的自建地址（可选）")
        f = QFormLayout(box)
        self.edit_libre_url = QLineEdit()
        self.edit_libre_url.setPlaceholderText("https://libretranslate.com 或自建实例地址")
        self.edit_libre_key = QLineEdit()
        self.edit_libre_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_libre_key.setPlaceholderText("公共实例通常要 Key，自建可留空")
        self.edit_lingva_url = QLineEdit()
        self.edit_lingva_url.setPlaceholderText("https://lingva.ml 或自建实例地址")
        f.addRow("LibreTranslate 地址", self.edit_libre_url)
        f.addRow("LibreTranslate Key", self.edit_libre_key)
        f.addRow("Lingva 地址", self.edit_lingva_url)
        v.addWidget(box)

        box2 = QGroupBox("带免费额度的云服务（填了才参与自动兜底）")
        f2 = QFormLayout(box2)
        self.edit_baidu_id = QLineEdit()
        self.edit_baidu_key = QLineEdit()
        self.edit_baidu_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_youdao_id = QLineEdit()
        self.edit_youdao_secret = QLineEdit()
        self.edit_youdao_secret.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_tc_id = QLineEdit()
        self.edit_tc_key = QLineEdit()
        self.edit_tc_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_tc_region = QLineEdit()
        self.edit_tc_region.setPlaceholderText("ap-beijing / ap-guangzhou / ap-shanghai")
        self.edit_caiyun = QLineEdit()
        self.edit_caiyun.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_papago_id = QLineEdit()
        self.edit_papago_secret = QLineEdit()
        self.edit_papago_secret.setEchoMode(QLineEdit.EchoMode.Password)
        f2.addRow("百度 appid", self.edit_baidu_id)
        f2.addRow("百度 密钥", self.edit_baidu_key)
        f2.addRow("有道 应用 ID", self.edit_youdao_id)
        f2.addRow("有道 应用密钥", self.edit_youdao_secret)
        f2.addRow("腾讯云 SecretId", self.edit_tc_id)
        f2.addRow("腾讯云 SecretKey", self.edit_tc_key)
        f2.addRow("腾讯云 地域", self.edit_tc_region)
        f2.addRow("彩云小译 token", self.edit_caiyun)
        f2.addRow("Papago Client ID", self.edit_papago_id)
        f2.addRow("Papago Secret", self.edit_papago_secret)
        v.addWidget(box2)

        box3 = QGroupBox("本地大模型（Ollama，离线）")
        f3 = QFormLayout(box3)
        self.edit_ollama_url = QLineEdit()
        self.edit_ollama_url.setPlaceholderText("http://127.0.0.1:11434/v1")
        self.edit_ollama_model = QLineEdit()
        self.edit_ollama_model.setPlaceholderText("qwen2.5:7b / llama3.1:8b")
        f3.addRow("Ollama 地址", self.edit_ollama_url)
        f3.addRow("模型名", self.edit_ollama_model)
        v.addWidget(box3)

        tip = QLabel("以上都留空也没关系：默认的免费源就能用。填 Key 后可在「翻译服务」里直接选中，"
                     "或保留「自动选择」让它在免费源失败时兜底。")
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#6C7C90;")
        v.addWidget(tip)
        v.addStretch(1)
        return w

    # ---------- 离线模型 / 语言包 ----------
    def _tab_offline(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)

        # NLLB 多语大模型
        box = QGroupBox("NLLB 离线大模型（一个模型约 200 个语种，推荐）")
        bv = QVBoxLayout(box)
        self.lbl_nllb_status = QLabel("检测中…")
        self.lbl_nllb_status.setWordWrap(True)
        bv.addWidget(self.lbl_nllb_status)
        row = QHBoxLayout()
        self.btn_nllb_dl = QPushButton("下载 / 修复 NLLB 模型（约 650MB）")
        self.btn_nllb_dl.clicked.connect(lambda: self._offline_start([("nllb",)]))
        self.btn_offline_cancel = QPushButton("取消")
        self.btn_offline_cancel.setEnabled(False)
        self.btn_offline_cancel.clicked.connect(self._offline_cancel)
        row.addWidget(self.btn_nllb_dl)
        row.addWidget(self.btn_offline_cancel)
        row.addStretch(1)
        bv.addLayout(row)
        self.bar_nllb = QProgressBar()
        self.bar_nllb.setRange(0, 100)
        self.lbl_nllb_msg = QLabel("")
        self.lbl_nllb_msg.setStyleSheet("color:#7A8BA0;")
        bv.addWidget(self.bar_nllb)
        bv.addWidget(self.lbl_nllb_msg)
        v.addWidget(box)

        # Argos 语对包
        box2 = QGroupBox("Argos 轻量语对包（中英方向更快，可经英语枢转）")
        f = QFormLayout(box2)
        self.lbl_argos_status = QLabel("检测中…")
        self.lbl_argos_status.setWordWrap(True)
        f.addRow("已安装", self.lbl_argos_status)

        self.cmb_argos_lang = QComboBox()
        for label, code in OFFLINE_LANGS:
            self.cmb_argos_lang.addItem(label, code)
        self.cmb_argos_lang.setEditable(True)
        self.cmb_argos_lang.setToolTip("也可直接输入 Argos 语言代码，如 ja、ko、fr")
        f.addRow("语言", self.cmb_argos_lang)

        row2 = QHBoxLayout()
        btn_pair = QPushButton("下载 en↔所选语言 双向包")
        btn_pair.clicked.connect(self._download_selected_pairs)
        btn_zh = QPushButton("只下载中英双向")
        btn_zh.clicked.connect(
            lambda: self._offline_start([("pair", "en", "zh"), ("pair", "zh", "en")]))
        btn_common = QPushButton("常用 18 语种双向（约 2GB）")
        btn_common.clicked.connect(self._download_common_pairs)
        btn_all = QPushButton("全部语对（数 GB）")
        btn_all.clicked.connect(lambda: self._offline_start([("all",)]))
        for b in (btn_pair, btn_zh, btn_common, btn_all):
            row2.addWidget(b)
        # v1.6.3：下载期间统一禁用全部下载按钮（之前重复点击没有反馈，像卡死一样）
        self._offline_buttons = [self.btn_nllb_dl, btn_pair, btn_zh, btn_common, btn_all]
        row2.addStretch(1)
        f.addRow(row2)

        self.chk_pivot = QCheckBox("缺少直连语对时，自动经英语枢转（src→en→目标语）")
        f.addRow("", self.chk_pivot)

        self.bar_argos = QProgressBar()
        self.bar_argos.setRange(0, 100)
        self.lbl_argos_msg = QLabel("")
        self.lbl_argos_msg.setStyleSheet("color:#7A8BA0;")
        f.addRow("进度", self.bar_argos)
        f.addRow("", self.lbl_argos_msg)
        v.addWidget(box2)

        # 模型目录
        box3 = QGroupBox("模型存放位置")
        f3 = QFormLayout(box3)
        dir_row = QHBoxLayout()
        self.edit_models_dir = QLineEdit()
        self.edit_models_dir.setPlaceholderText("留空 = 程序目录下 models 文件夹")
        btn_browse = QPushButton("浏览…")
        btn_browse.clicked.connect(self._pick_models_dir)
        dir_row.addWidget(self.edit_models_dir, 1)
        dir_row.addWidget(btn_browse)
        f3.addRow("目录", dir_row)
        tip = QLabel("模型文件不打进单文件 exe；目录版会自带 models 文件夹。修改目录后需重启程序。"
                     "离线引擎可在「翻译服务」里手动选择，或由自动模式在在线源失败后兜底。")
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#6C7C90;")
        f3.addRow(tip)
        v.addWidget(box3)
        v.addStretch(1)

        self._refresh_offline_status()
        return w

    def _pick_models_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择模型目录")
        if path:
            self.edit_models_dir.setText(path)

    def _refresh_offline_status(self) -> None:
        try:
            from .offline import ArgosManager, NllbEngine
            tr_cfg = self.cfg.get("translate", {})
            nllb = NllbEngine(tr_cfg)
            ok, msg = nllb.available()
            if ok:
                self.lbl_nllb_status.setText(
                    f"✅ 已安装（约 {nllb.model_size_mb()} MB）：{nllb._dir}")
                self.lbl_nllb_status.setStyleSheet("color:#3FA45B;")
                self.btn_nllb_dl.setText("重新下载 / 修复 NLLB 模型")
            else:
                self.lbl_nllb_status.setText("❌ " + msg)
                self.lbl_nllb_status.setStyleSheet("color:#C9A227;")
            mgr = ArgosManager(tr_cfg)
            pairs = mgr.installed_pairs()
            if pairs:
                names = "、".join(f"{a}→{b}" for a, b, _ in pairs[:20])
                more = f" 等 {len(pairs)} 个" if len(pairs) > 20 else ""
                self.lbl_argos_status.setText(
                    f"✅ {names}{more}（共约 {mgr.installed_size_mb()} MB）")
                self.lbl_argos_status.setStyleSheet("color:#3FA45B;")
            else:
                self.lbl_argos_status.setText("未安装语对包（中英双向约 145MB）")
                self.lbl_argos_status.setStyleSheet("color:#C9A227;")
        except Exception as exc:  # noqa: BLE001
            self.lbl_nllb_status.setText(f"检测失败：{exc}")

    def _download_selected_pairs(self) -> None:
        code = self.cmb_argos_lang.currentData() or self.cmb_argos_lang.currentText().strip()
        code = str(code).split("（")[0].strip().lower()
        if not code:
            return
        if code == "en":
            self._offline_start([("pair", "en", "zh"), ("pair", "zh", "en")])
        else:
            self._offline_start([("pair", "en", code), ("pair", code, "en")])

    def _download_common_pairs(self) -> None:
        from .offline import COMMON_CODES
        jobs = []
        for c in COMMON_CODES:
            if c == "zh":
                jobs += [("pair", "en", "zh"), ("pair", "zh", "en")]
            elif c == "zt":
                jobs += [("pair", "en", "zt"), ("pair", "zt", "en")]
            else:
                jobs += [("pair", "en", c), ("pair", c, "en")]
        self._offline_start(jobs)

    def _set_offline_busy(self, busy: bool) -> None:
        """v1.6.3：下载中禁用全部离线包下载按钮，只保留「取消」可用，交互状态一目了然。"""
        for b in self._offline_buttons:
            b.setEnabled(not busy)
        self.btn_offline_cancel.setEnabled(bool(busy))

    def _offline_start(self, jobs: list) -> None:
        if self._offline_thread is not None and self._offline_thread.isRunning():
            self.lbl_nllb_msg.setText("正在下载中，请先等待完成或点击「取消」后再切换其它离线包")
            self.lbl_nllb_msg.setStyleSheet("color:#C9A227;")
            return
        self.bar_nllb.setValue(0)
        self.bar_argos.setValue(0)
        self.lbl_nllb_msg.setStyleSheet("")
        self.lbl_argos_msg.setStyleSheet("")
        self.lbl_nllb_msg.setText("开始下载…")
        self.lbl_argos_msg.setText("开始下载…")
        self._set_offline_busy(True)
        self._offline_thread = _OfflineThread(self.collect(), jobs)
        self._offline_thread.progress.connect(self._on_offline_progress)
        self._offline_thread.done.connect(self._on_offline_done)
        self._offline_thread.start()

    def _offline_cancel(self) -> None:
        th = self._offline_thread
        if th is not None and th.isRunning():
            th.cancel()
            self.btn_offline_cancel.setEnabled(False)
            self.lbl_nllb_msg.setText("正在取消下载…")
            self.lbl_argos_msg.setText("正在取消下载…")
            self.lbl_nllb_msg.setStyleSheet("color:#C9A227;")
            self.lbl_argos_msg.setStyleSheet("color:#C9A227;")

    def _on_offline_progress(self, done: int, total: int, msg: str) -> None:
        self.lbl_nllb_msg.setText(msg)
        self.lbl_argos_msg.setText(msg)
        if total > 0:
            pct = int(done * 100 / total)
            self.bar_nllb.setValue(pct)
            self.bar_argos.setValue(pct)

    def _on_offline_done(self, ok: bool, msg: str) -> None:
        self._set_offline_busy(False)
        self.bar_nllb.setValue(100 if ok else self.bar_nllb.value())
        self.bar_argos.setValue(100 if ok else self.bar_argos.value())
        cancelled = ("取消" in msg or "cancel" in msg.lower())
        color = "#3FA45B" if ok else ("#C9A227" if cancelled else "#D9534F")
        self.lbl_nllb_msg.setStyleSheet(f"color:{color};")
        self.lbl_argos_msg.setStyleSheet(f"color:{color};")
        self._refresh_offline_status()
        # 状态刷新只改「已安装」标签；下载结果/取消提示保留在进度标签里
        self.lbl_nllb_msg.setText(msg)
        self.lbl_nllb_msg.setStyleSheet(f"color:{color};")
        self.lbl_argos_msg.setText(msg)
        self.lbl_argos_msg.setStyleSheet(f"color:{color};")

    # ---------- 悬浮窗 ----------
    def _tab_display(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)

        box = QGroupBox("截图与刷新")
        f = QFormLayout(box)
        self.spin_interval = QSpinBox()
        self.spin_interval.setRange(200, 3000)
        self.spin_interval.setSingleStep(50)
        self.spin_interval.setSuffix(" ms")
        f.addRow("截图间隔", self.spin_interval)
        self.cmb_backend = QComboBox()
        for label, code in BACKEND_ITEMS:
            self.cmb_backend.addItem(label, code)
        f.addRow("截图方式", self.cmb_backend)
        self.spin_threshold = QDoubleSpinBox()
        self.spin_threshold.setRange(0.5, 40.0)
        self.spin_threshold.setSingleStep(0.5)
        f.addRow("变化检测阈值", self.spin_threshold)
        self.spin_force = QDoubleSpinBox()
        self.spin_force.setRange(1.0, 60.0)
        self.spin_force.setSingleStep(1.0)
        self.spin_force.setSuffix(" 秒")
        f.addRow("无变化时强制刷新", self.spin_force)
        v.addWidget(box)

        box2 = QGroupBox("译文外观")
        f2 = QFormLayout(box2)
        self.cmb_mode = QComboBox()
        self.cmb_mode.addItem("仅译文", "translation")
        self.cmb_mode.addItem("原文 + 译文", "both")
        f2.addRow("显示模式", self.cmb_mode)

        self.slider_alpha = QSlider(Qt.Orientation.Horizontal)
        self.slider_alpha.setRange(0, 255)
        self.lbl_alpha = QLabel("180")
        row = QHBoxLayout()
        row.addWidget(self.slider_alpha, 1)
        row.addWidget(self.lbl_alpha)
        self.slider_alpha.valueChanged.connect(lambda v: self.lbl_alpha.setText(str(v)))
        f2.addRow("底框不透明度", row)

        self.btn_color = QPushButton("选择文字颜色")
        self.btn_color.clicked.connect(self._pick_color)
        f2.addRow("文字颜色", self.btn_color)
        self.chk_outline = QCheckBox("文字描边（在浅色背景上更清晰）")
        f2.addRow("", self.chk_outline)

        self.chk_show_border = QCheckBox("显示选区四边框（翻译选区蓝框 / 录制选区红框；取消勾选则隐藏四边框）")
        self.chk_show_border.setToolTip("关闭后翻译区域和录制区域四周不再绘制任何边框，画面更干净；交互模式下的虚线框也一并隐藏")
        f2.addRow("选区边框", self.chk_show_border)

        # v1.8.1：悬浮框一键控制显示 / 隐藏开关
        self.chk_show_master_bar = QCheckBox("显示悬浮框一键控制（批量控制所有选区的翻译 / 录制 / 截图 / 隐藏选区 / 收起）")
        self.chk_show_master_bar.setToolTip(
            "勾选：屏幕上显示「悬浮框一键控制」，可一键控制全部选区，也可逐个选区单独开始/暂停翻译、"
            "开始/停止录制、暂停录屏、截图、隐藏选区和收起控制条；取消勾选：隐藏悬浮框（之后可在此处或托盘菜单重新显示）")
        f2.addRow("悬浮框一键控制", self.chk_show_master_bar)

        self.cmb_font = QFontComboBox()
        f2.addRow("字体", self.cmb_font)

        self.spin_font_scale = QDoubleSpinBox()
        self.spin_font_scale.setRange(0.5, 2.5)
        self.spin_font_scale.setSingleStep(0.05)
        f2.addRow("字号缩放", self.spin_font_scale)
        self.spin_max_px = QSpinBox()
        self.spin_max_px.setRange(12, 80)
        f2.addRow("最大字号 (px)", self.spin_max_px)
        self.spin_min_px = QSpinBox()
        self.spin_min_px.setRange(6, 30)
        f2.addRow("最小字号 (px)", self.spin_min_px)
        v.addWidget(box2)

        # v1.8.3：四边框 + 外围边框文字颜色（任意颜色）
        box_theme = QGroupBox("边框与外围文字颜色（四边框 + 选区下边框外围控制条文字）")
        ft = QFormLayout(box_theme)
        ft.addRow("选区四边框", self._make_theme_color_btn(
            "border_color", "选择选区四边框颜色",
            "翻译/待机时的选区虚线四边框、边框拖拽手柄、「✥ 移动」标签以及框选/调整选区预览框"))
        ft.addRow("录制边框", self._make_theme_color_btn(
            "record_border_color", "选择录制边框颜色",
            "录制中的选区四边框（虚线）颜色"))
        ft.addRow("控制条文字", self._make_theme_color_btn(
            "bar_text_color", "选择外围控制条文字颜色",
            "选区下边框外围控制条所有按钮文字、分组标签（翻译/录屏等）、折叠/展开按钮，以及录制指示条文字"))
        theme_tip = QLabel("点击色块可打开系统颜色选择器，选择任意颜色；应用后立即生效并保存到配置。"
                           "控制条背景保持透明，状态通过文字变化与粗体区分。")
        theme_tip.setWordWrap(True)
        theme_tip.setStyleSheet("color:#6C7C90;font-size:11px;")
        ft.addRow("", theme_tip)
        btn_theme_reset = QPushButton("恢复默认颜色")
        btn_theme_reset.setToolTip("选区四边框 #5AA0FF · 录制边框 #FF5246 · 控制条文字 #EAF3FF")
        btn_theme_reset.clicked.connect(self._reset_theme_colors)
        ft.addRow("", btn_theme_reset)
        v.addWidget(box_theme)
        v.addStretch(1)
        return w

    # ---------- v1.8.3：颜色选择辅助 ----------
    def _make_theme_color_btn(self, key: str, dialog_title: str, tip: str) -> QPushButton:
        btn = QPushButton()
        btn.setMinimumWidth(190)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(tip + "\n点击打开颜色选择器，可自由选择任意颜色")
        btn.clicked.connect(lambda checked=False, k=key, t=dialog_title: self._pick_theme_color(k, t))
        self._theme_color_buttons[key] = btn
        self._refresh_theme_color_btn(key)
        return btn

    def _refresh_theme_color_btn(self, key: str) -> None:
        btn = self._theme_color_buttons.get(key)
        if btn is None:
            return
        color = self._theme_colors.get(key, "#FFFFFF")
        c = QColor(color)
        lum = 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
        fg = "#111111" if lum >= 150 else "#FFFFFF"
        btn.setText(f"■ {color}  （点击改色）")
        btn.setStyleSheet(
            f"QPushButton{{background:{color};color:{fg};border:1px solid #555;"
            "padding:4px 10px;border-radius:4px;font-weight:600;}"
            "QPushButton:hover{border:2px solid #1E6FE0;}"
            "QPushButton:pressed{border:2px solid #1557B8;}")

    def _pick_theme_color(self, key: str, title: str) -> None:
        current = self._theme_colors.get(key, "#FFFFFF")
        c = QColorDialog.getColor(QColor(current), self, title)
        if not c.isValid():
            return
        default = {
            "border_color": theme.DEFAULT_BORDER_COLOR,
            "record_border_color": theme.DEFAULT_RECORD_BORDER_COLOR,
            "bar_text_color": theme.DEFAULT_BAR_TEXT_COLOR,
        }.get(key, "#FFFFFF")
        self._theme_colors[key] = theme.normalize_hex(c.name(), default)
        self._refresh_theme_color_btn(key)

    def _reset_theme_colors(self) -> None:
        self._theme_colors = {
            "border_color": theme.DEFAULT_BORDER_COLOR,
            "record_border_color": theme.DEFAULT_RECORD_BORDER_COLOR,
            "bar_text_color": theme.DEFAULT_BAR_TEXT_COLOR,
        }
        for k in list(self._theme_color_buttons):
            self._refresh_theme_color_btn(k)

    # ---------- 多区域（多开）----------
    def _tab_multi(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)

        box = QGroupBox("一键开启框选区域（多选区各自独立运行）")
        outer = QVBoxLayout(box)
        self.lbl_region_count = QLabel("当前已打开 0 个选区")
        self.lbl_region_count.setStyleSheet("color:#1E6FE0;font-weight:700;")
        outer.addWidget(self.lbl_region_count)

        hint = QLabel(
            "点击下面按钮会按屏幕网格自动分屏，一次创建多个独立的框选区域（也可点托盘 → 多区域一键开启）。\n"
            "每个选区都有自己独立的翻译线程、译文悬浮窗、控制条、录屏器、截图与右上角红色「✕」退出按钮；\n"
            "暂停/继续翻译、隐藏译文、开始/停止录制、截图、保存位置、调整选区、退出选区都互不影响。")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#6C7C90;")
        outer.addWidget(hint)

        quick = QHBoxLayout()
        self.btn_multi_3 = QPushButton("一键开启 3 个区域")
        self.btn_multi_5 = QPushButton("一键开启 5 个区域")
        self.btn_multi_6 = QPushButton("一键开启 6 个区域")
        style = ("QPushButton{background:#1E6FE0;color:#FFFFFF;font-weight:700;"
                 "padding:8px 12px;border-radius:5px;}"
                 "QPushButton:hover{background:#2B80F5;}"
                 "QPushButton:pressed{background:#1557B8;}")
        for b, n in ((self.btn_multi_3, 3), (self.btn_multi_5, 5), (self.btn_multi_6, 6)):
            b.setMinimumHeight(36)
            b.setStyleSheet(style)
            b.setToolTip(f"一键在屏幕可用区自动分屏开启 {n} 个独立框选区域（已有选区时自动补足到 {n} 个）")
            b.clicked.connect(lambda checked=False, k=n: self._oneclick_regions(k))
            quick.addWidget(b)
        outer.addLayout(quick)

        row = QHBoxLayout()
        row.addWidget(QLabel("自定义数量"))
        self.spin_multi_count = QSpinBox()
        self.spin_multi_count.setRange(1, 12)
        self.spin_multi_count.setSuffix(" 个")
        self.spin_multi_count.setToolTip("一键开启的选区数量（1~12 个）")
        row.addWidget(self.spin_multi_count)
        self.btn_multi_custom = QPushButton("一键开启自定义数量")
        self.btn_multi_custom.clicked.connect(
            lambda checked=False: self._oneclick_regions(int(self.spin_multi_count.value())))
        row.addWidget(self.btn_multi_custom, 1)
        outer.addLayout(row)

        # v1.6.1：一键开启的选区默认全部保持暂停，不再自动开始翻译
        self.lbl_multi_paused = QLabel(
            "一键开启后所有选区默认保持暂停（不会自动开始翻译）；需要时点各选区控制条的「开始翻译」或按 Alt+S。")
        self.lbl_multi_paused.setWordWrap(True)
        self.lbl_multi_paused.setStyleSheet("color:#6C7C90;")
        outer.addWidget(self.lbl_multi_paused)

        self.btn_close_all_regions = QPushButton("关闭当前全部选区（只保留托盘程序，可再框选）")
        self.btn_close_all_regions.clicked.connect(self._close_all_regions_clicked)
        outer.addWidget(self.btn_close_all_regions)

        note = QLabel(
            "说明：\n"
            "· 新增区域会尽量避开已有选区，按 3 列 / 2 行等网格排布，并给顶部「✥ 移动」、右上角「✕」和底部控制条留出空间；\n"
            "· 每个选区打开后都可以直接拖边框移动/缩放（支持跨屏），底部控制条与右上角 ✕ 只作用于它自己；\n"
            "· 每个选区控制条的「收起」互相独立，收起/展开一个不会影响其他选区；\n"
            "· 控制条为透明背景，并带「隐藏边框 / 显示边框」按钮（虚线四边框，只影响当前选区）；\n"
            "· 录制不受选区数量限制：可以给 3/5/6 个选区分别点「● 录制」，各自保存成独立文件；\n"
            "· 多选区共用同一个 OCR 引擎池（最多 2 份并行）与翻译缓存，避免重复占内存和重复请求 API。")
        note.setWordWrap(True)
        note.setStyleSheet("color:#6C7C90;")
        outer.addWidget(note)

        v.addWidget(box)
        v.addStretch(1)
        return w

    def _oneclick_regions(self, n: int) -> None:
        """保存设置并请求主控制器一键开启 N 个独立选区，然后收起设置窗让用户看到选区。"""
        n = max(1, min(12, int(n)))
        self.spin_multi_count.setValue(n)
        self._apply()
        self.request_open_regions.emit(n)
        self.hide()

    def _close_all_regions_clicked(self) -> None:
        self.request_close_all_regions.emit()
        self.hide()

    def set_master_bar_checked(self, checked: bool) -> None:
        """v1.8.1：托盘菜单切换悬浮框显示状态时，同步设置面板里的复选框（不触发额外信号）。"""
        if not hasattr(self, "chk_show_master_bar"):
            return
        self.chk_show_master_bar.blockSignals(True)
        self.chk_show_master_bar.setChecked(bool(checked))
        self.chk_show_master_bar.blockSignals(False)

    def set_region_count(self, count: int) -> None:
        try:
            self.lbl_region_count.setText(f"当前已打开 {int(count)} 个选区")
        except Exception:
            pass

    def select_tab(self, key: str) -> None:
        keys = getattr(self, "_tab_keys", [])
        if key in keys:
            self.tabs.setCurrentIndex(keys.index(key))

    # ---------- 录屏 / 工具箱（自研录屏引擎 + Tools3000 风格功能）----------
    def _tab_record(self) -> QWidget:
        outer = QWidget()
        ov = QVBoxLayout(outer)
        ov.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        w = QWidget()
        v = QVBoxLayout(w)

        box = QGroupBox("屏幕录制（自研录屏引擎 · 与翻译同一框选区域）")
        f = QFormLayout(box)
        self.cmb_rec_format = QComboBox()
        for label, code in REC_FORMAT_ITEMS:
            self.cmb_rec_format.addItem(label, code)
        self.cmb_rec_format.setToolTip("MP4/WebM 为通用视频格式；GIF/WebP 为动图，适合聊天、文档与教程插图")
        f.addRow("录制格式", self.cmb_rec_format)

        # ---- v1.7.1：录屏音频（系统声音回环 / 麦克风）----
        self.chk_rec_audio_sys = QCheckBox("录制系统声音（Windows 内部播放的声音，MP4/WebM 有效）")
        self.chk_rec_audio_sys.setToolTip("通过 WASAPI 回环采集当前默认扬声器/耳机正在播放的声音（不含麦克风）；"
                                          "暂停录制时音频同步静音，结束时封装进视频")
        f.addRow("系统声音", self.chk_rec_audio_sys)
        self.cmb_rec_sys_dev = QComboBox()
        self.cmb_rec_sys_dev.setToolTip("选择要采集的播放设备；默认跟随 Windows 当前默认输出设备（插入耳机后自动用耳机）")
        self.btn_rec_audio_refresh = QPushButton("刷新设备")
        self.btn_rec_audio_refresh.setToolTip("重新扫描当前可用的系统声音回环设备与麦克风（插拔耳机/麦克风后点这里）")
        act_sys = QHBoxLayout()
        act_sys.addWidget(self.cmb_rec_sys_dev, 1)
        act_sys.addWidget(self.btn_rec_audio_refresh)
        f.addRow("系统声音设备", act_sys)

        self.chk_rec_audio_mic = QCheckBox("同时录制麦克风（讲解语音 / 环境音，会与系统声音混合）")
        self.chk_rec_audio_mic.setToolTip("麦克风与系统声音各自采集后在保存时混合；只开麦克风也可以；默认关闭避免录进环境噪音")
        f.addRow("麦克风", self.chk_rec_audio_mic)
        self.cmb_rec_mic_dev = QComboBox()
        self.cmb_rec_mic_dev.setToolTip("选择要采集的麦克风设备；默认跟随 Windows 当前默认输入设备")
        f.addRow("麦克风设备", self.cmb_rec_mic_dev)

        self._reload_audio_devices()
        self.btn_rec_audio_refresh.clicked.connect(self._reload_audio_devices)
        self.chk_rec_audio_sys.toggled.connect(self.cmb_rec_sys_dev.setEnabled)
        self.chk_rec_audio_mic.toggled.connect(self.cmb_rec_mic_dev.setEnabled)
        self.cmb_rec_sys_dev.setEnabled(self.chk_rec_audio_sys.isChecked())
        self.cmb_rec_mic_dev.setEnabled(self.chk_rec_audio_mic.isChecked())

        self.spin_rec_fps = QSpinBox()
        self.spin_rec_fps.setRange(5, 60)
        self.spin_rec_fps.setSuffix(" fps")
        self.spin_rec_fps.setToolTip("GIF/WebP 动图最高按 15fps 抓帧；超大选区在开启自动降帧时最高 20~24fps；"
                                     "多选区同时录制或 CPU 繁忙时会自动临时降帧，负载下降后自动恢复")
        f.addRow("帧率", self.spin_rec_fps)

        self.cmb_rec_outw = QComboBox()
        for label, width in REC_OUTW_ITEMS:
            self.cmb_rec_outw.addItem(label, width)
        self.cmb_rec_outw.setToolTip("视频（MP4/WebM）输出宽度上限：按比例缩放并保持画面比例，0=原画不缩放")
        f.addRow("输出分辨率", self.cmb_rec_outw)

        self.spin_rec_maxdur = QSpinBox()
        self.spin_rec_maxdur.setRange(0, 180)
        self.spin_rec_maxdur.setSuffix(" 分钟")
        self.spin_rec_maxdur.setSpecialValueText("不限")
        self.spin_rec_maxdur.setToolTip("达到设定时长后自动停止并保存文件；0 表示不限时长")
        f.addRow("最长录制时长", self.spin_rec_maxdur)

        self.chk_rec_throttle = QCheckBox("超大选区自动降到 24fps（约 1080p 以上；降低边翻译边录制时的卡顿，推荐）")
        f.addRow("", self.chk_rec_throttle)

        self.spin_rec_crf = QSpinBox()
        self.spin_rec_crf.setRange(10, 36)
        self.spin_rec_crf.setToolTip("用于 GIF / WebP 动图：数值越小画质越好、文件越大；18~22 适合录屏文字/演示")
        f.addRow("动图画质（GIF/WebP，越小越清晰）", self.spin_rec_crf)

        self.spin_rec_countdown = QSpinBox()
        self.spin_rec_countdown.setRange(0, 10)
        self.spin_rec_countdown.setSuffix(" 秒")
        f.addRow("开录前倒计时", self.spin_rec_countdown)

        self.chk_rec_wm_time = QCheckBox("画面右下角显示录制时间水印（年月日 时分秒）")
        f.addRow("时间水印", self.chk_rec_wm_time)
        self.edit_rec_wm_text = QLineEdit()
        self.edit_rec_wm_text.setMaxLength(60)
        self.edit_rec_wm_text.setPlaceholderText("可选，例如：课程录制 · 张三（支持中文，留空不显示）")
        self.edit_rec_wm_text.setToolTip("自定义水印会与时间水印一起显示在画面右下角，自动黑色描边，清晰不挡字")
        f.addRow("自定义水印文字", self.edit_rec_wm_text)

        self.chk_rec_zoom = QCheckBox("点击位置自动放大（Studio 自动缩放：平滑推近并短暂停留）")
        f.addRow("", self.chk_rec_zoom)
        self.spin_rec_zoom = QDoubleSpinBox()
        self.spin_rec_zoom.setRange(1.05, 2.2)
        self.spin_rec_zoom.setSingleStep(0.05)
        self.spin_rec_zoom.setDecimals(2)
        self.spin_rec_zoom.setSuffix(" ×")
        f.addRow("自动缩放倍数", self.spin_rec_zoom)

        self.chk_rec_ripple = QCheckBox("左键点击显示柔光波纹")
        f.addRow("", self.chk_rec_ripple)
        self.chk_rec_cursor = QCheckBox("录制鼠标指针")
        f.addRow("", self.chk_rec_cursor)

        self.spin_rec_gifw = QSpinBox()
        self.spin_rec_gifw.setRange(160, 1920)
        self.spin_rec_gifw.setSingleStep(40)
        self.spin_rec_gifw.setSuffix(" px")
        self.spin_rec_gifw.setToolTip("GIF / WebP 动图超过该宽度时自动等比缩小，兼顾清晰度与内存占用")
        f.addRow("GIF / WebP 最大宽度", self.spin_rec_gifw)

        row = QHBoxLayout()
        self.edit_rec_dir = QLineEdit()
        self.edit_rec_dir.setPlaceholderText("留空 = 程序目录下 recordings 文件夹")
        b = QPushButton("浏览…")
        b.clicked.connect(self._pick_record_dir)
        b_open = QPushButton("打开录像目录")
        b_open.clicked.connect(self._open_record_dir)
        row.addWidget(self.edit_rec_dir, 1)
        row.addWidget(b)
        row.addWidget(b_open)
        f.addRow("默认输出目录", row)

        self.chk_rec_ask = QCheckBox("每次录制前选择保存位置和文件名（弹出「另存为」，取消则不录制；翻译+录制时取消仍会继续翻译）")
        f.addRow("", self.chk_rec_ask)

        self.chk_rec_copy_path = QCheckBox("录制完成后把文件路径复制到剪贴板")
        f.addRow("完成后动作", self.chk_rec_copy_path)
        self.chk_rec_reveal = QCheckBox("录制完成后在资源管理器中定位该文件")
        f.addRow("", self.chk_rec_reveal)

        note = QLabel("v1.8.0 录屏为进程内自研引擎（不依赖任何外部编码程序）：MP4 使用 H.264、WebM 使用 VP8；"
                      "抓帧/合成与编码分离——专用编码线程异步写帧，队列满时只丢最旧帧不卡抓帧，多选区同时录制更流畅；"
                      "水印改为缓存贴片局部叠加，1080p 每帧水印开销从几十毫秒降到约 2 毫秒；"
                      "视频帧按真实录制时间写入，音频与画面同时起止、音轨精确对齐成片长度，播放不会音画不同步；"
                      "支持预倒计时、暂停/继续（暂停时段不进入成片）、最长时长自动保存、输出分辨率限制、时间/自定义文字水印、"
                      "鼠标指针、左键波纹与点击自动放大；按抓帧耗时、编码耗时和队列丢帧综合自适应降帧；"
                      "并可同时录制「系统声音（WASAPI 回环）」和「麦克风」，保存时混音封装进视频（MP4=AAC、WebM=Opus，"
                      "视频画面不重编码，速度快且无损画质）。GIF/WebP 动图不支持音轨，只录画面；所选的声卡设备不可用时会自动"
                      "回退到默认设备或只录画面并给出提示。"
                      "录制入口：Ctrl+Shift+R 框选后在动作条点「翻译 + 录制」（同一个框选区域边翻译边录屏，默认动作），"
                      "也可选「仅翻译 T」后按 F9 录制同一区域；或托盘「框选并录制…」。"
                      "开启「每次录制前选择保存位置」时，录制前会弹出另存为对话框，可自由选择文件夹和文件名，扩展名（mp4/webm/gif/webp）决定格式；"
                      "关闭后直接保存到上面的默认输出目录。录制成片为底层原始画面，译文悬浮层会被排除在录制之外。")
        note.setWordWrap(True)
        note.setStyleSheet("color:#6C7C90;")
        f.addRow("", note)
        v.addWidget(box)

        box2 = QGroupBox("工具箱（文本翻译 / 剪贴板历史 / 截图翻译）")
        f2 = QFormLayout(box2)
        self.chk_clip_enabled = QCheckBox("监听剪贴板文本并保存历史（重启后仍在）")
        f2.addRow("", self.chk_clip_enabled)
        self.spin_clip_max = QSpinBox()
        self.spin_clip_max.setRange(10, 1000)
        self.spin_clip_max.setSuffix(" 条")
        f2.addRow("剪贴板历史上限", self.spin_clip_max)
        snap_note = QLabel("截图翻译成图（F1）、区域 OCR 复制文字、文本翻译（Alt+Shift+T）都在托盘 → 「工具箱（Tools3000）」。")
        snap_note.setWordWrap(True)
        snap_note.setStyleSheet("color:#6C7C90;")
        f2.addRow("", snap_note)
        v.addWidget(box2)
        v.addStretch(1)
        scroll.setWidget(w)
        ov.addWidget(scroll)
        return outer

    def _set_audio_combo_items(self, combo: QComboBox, items) -> None:
        """替换下拉项并尽量保留当前选择（刷新设备时不丢用户已选设备）。"""
        cur = combo.currentData() if combo.count() else ""
        combo.blockSignals(True)
        combo.clear()
        for label, data in items:
            combo.addItem(label, data)
        idx = combo.findData(cur)
        if idx >= 0:
            combo.setCurrentIndex(idx)
        combo.blockSignals(False)

    def _reload_audio_devices(self) -> None:
        """枚举 WASAPI 系统声音回环设备与麦克风；失败时只保留「默认设备」选项，不弹错误。"""
        try:
            loops, mics = list_audio_devices()
        except Exception:  # noqa: BLE001
            loops, mics = [], []
        sys_items = [("默认输出设备（跟随系统）", "")] + [(n, n) for n in loops]
        mic_items = [("默认麦克风（跟随系统）", "")] + [(n, n) for n in mics]
        self._set_audio_combo_items(self.cmb_rec_sys_dev, sys_items)
        self._set_audio_combo_items(self.cmb_rec_mic_dev, mic_items)

    def _select_audio_device(self, combo: QComboBox, value: str) -> None:
        """按配置值选中设备；若设备当前不在列表（拔出/禁用），补一条「当前不可用」保留配置不丢。"""
        value = str(value or "")
        idx = combo.findData(value)
        if idx < 0 and value:
            combo.addItem(f"{value}（当前不可用）", value)
            idx = combo.count() - 1
        combo.setCurrentIndex(idx if idx >= 0 else 0)

    def _pick_record_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择录像输出目录", self.edit_rec_dir.text().strip() or "")
        if d:
            self.edit_rec_dir.setText(d)

    def _open_record_dir(self) -> None:
        """打开录像/截图保存目录；目录不存在会自动创建，失败时给出可理解的提示而不是静默无反应。"""
        from .recorder import default_output_dir
        try:
            d = default_output_dir({"output_dir": self.edit_rec_dir.text().strip()})
            os.startfile(d)  # noqa: SIM115
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "无法打开录像目录", f"打开录像/截图保存目录失败：\n{exc}")

    def _open_log_dir(self) -> None:
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            os.startfile(LOG_DIR)  # noqa: SIM115
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "无法打开日志目录", f"打开日志目录失败：\n{LOG_DIR}\n\n{exc}")

    # ---------- 日志面板 ----------
    def _connect_log(self) -> None:
        if self._log_connected:
            return
        log_bus.message.connect(self._append_log)
        self._log_connected = True

    # ---------- 快捷键 / 日志 ----------
    def _tab_advanced(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        box = QGroupBox("全局快捷键")
        f = QFormLayout(box)
        self.chk_hotkeys = QCheckBox("启用全局快捷键")
        f.addRow("", self.chk_hotkeys)
        self.edit_hk_pass = QLineEdit()
        self.edit_hk_run = QLineEdit()
        self.edit_hk_region = QLineEdit()
        self.edit_hk_hide = QLineEdit()
        self.edit_hk_settings = QLineEdit()
        self.edit_hk_record = QLineEdit()
        self.edit_hk_toolbox = QLineEdit()
        self.edit_hk_clipboard = QLineEdit()
        self.edit_hk_snapshot = QLineEdit()
        f.addRow("切换 穿透/交互", self.edit_hk_pass)
        f.addRow("开始/暂停翻译", self.edit_hk_run)
        f.addRow("重新框选区域", self.edit_hk_region)
        f.addRow("显示/隐藏译文", self.edit_hk_hide)
        f.addRow("打开设置", self.edit_hk_settings)
        f.addRow("开始/停止录制（Tools3000 录屏）", self.edit_hk_record)
        f.addRow("工具箱 · 文本翻译", self.edit_hk_toolbox)
        f.addRow("工具箱 · 剪贴板历史", self.edit_hk_clipboard)
        f.addRow("框选截图翻译成图", self.edit_hk_snapshot)
        hint = QLabel("格式如 Alt+Q、Ctrl+Shift+F2、F9；若与其它软件冲突，注册会失败并写入日志。")
        hint.setStyleSheet("color:#6C7C90;")
        f.addRow("", hint)
        v.addWidget(box)

        box2 = QGroupBox("运行日志")
        v2 = QVBoxLayout(box2)
        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setMaximumBlockCount(2000)
        self.txt_log.setFont(QFont("Consolas", 9))
        self.txt_log.setPlainText(recent_log_text())
        v2.addWidget(self.txt_log, 1)
        h = QHBoxLayout()
        b_open = QPushButton("打开日志目录")
        b_open.clicked.connect(self._open_log_dir)
        b_clear = QPushButton("清空显示")
        b_clear.clicked.connect(self.txt_log.clear)
        h.addStretch(1)
        h.addWidget(b_open)
        h.addWidget(b_clear)
        v2.addLayout(h)
        v.addWidget(box2, 1)

        self._connect_log()
        return w

    # ---------- 说明 ----------
    def _tab_help(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        txt = QPlainTextEdit()
        txt.setReadOnly(True)
        txt.setPlainText(
            "基本用法\n"
            "1) 启动后程序常驻托盘，默认暂停。\n"
            "2) 按 Ctrl+Shift+R（默认）框选屏幕区域，松开后在动作条选择：\n"
            "   · 翻译 + 录制（回车，默认）——先选保存位置（另存为），同一个框选区域同时开始实时翻译和录屏，边翻译边录制；\n"
            "   · 仅翻译（T）——只设为实时翻译区域（之后按 F9 仍可录制这同一个区域）；\n"
            "   · 仅录制（R）——只录制该区域（点击自动缩放/波纹/指针，可暂停）；\n"
            "   · 截图翻译（S）——生成 1:1 原位译文的 PNG 并可钉在桌面；\n"
            "   · OCR 复制（O）——只识别文字并复制到剪贴板。\n"
            "3) 默认是「鼠标穿透」模式，点击/滚动/键盘都直接作用于底层软件。\n"
            "   选区下边框外侧有选区控制条（宽度不超过选区左右边框，自动换行）：\n"
            "   「开始/暂停翻译」「隐藏/显示译文」「● 录制/■ 停止」「暂停/继续」「截图」「保存位置…」\n"
            "   「调整选区」「收起 ▾」；点「收起 ▾」后只保留右下角「展开 ▸」小按钮。\n"
            "   直接拖选区边框/四角即可改大小；拖上边框外侧的「✥ 移动」标签即可移动选区（右键可取消）。\n"
            "   选区可在整个虚拟桌面上拖动/缩放：直接拖到第二块显示器，或把边拉到另一块屏幕（v1.5.1）。\n"
            "   截图与录制保存到同一文件夹（保存位置… 可统一修改）；也可点「调整选区」全屏精调（同样可跨屏）。\n"
            "   倒计时时控制条按钮显示「■ 取消」且暂停禁用；保存中显示「保存中…」；折叠后录制中显示红色「● 展开 ▸」。\n"
            "4) 按 Alt+Q 切到「交互模式」，悬浮窗右上角出现「框选 / 译文 / 穿透 / 设置 / 退出」按钮；\n"
            "   点「穿透」或再按 Alt+Q 即可切回鼠标穿透。\n"
            "5) 按 Alt+S 暂停/继续；Ctrl+Alt+Z 临时隐藏译文；Alt+X 打开设置。\n"
            "   想显示/隐藏选区四边框：设置 → 悬浮窗 → 「显示选区四边框」勾选或取消（即时生效）。\n"
            "6) Tools3000 风格工具：F9 开始/停止录制；F1 框选并截图翻译；\n"
            "   Alt+Shift+T 打开文本翻译工具箱（自动带入剪贴板）；Alt+V 剪贴板历史。\n"
            "   录像输出到 recordings\\（可配置），截图译文保存到 snapshots\\。\n\n"
            "关于翻译源\n"
            "- 默认「自动选择」：谷歌免费接口（批量并发）→ Reverso → MyMemory → 必应 → … 失败自动换源，\n"
            "  并把失败的接口冷却一段时间，避免反复卡在同一处；单帧最多尝试几个源可在设置里调整（默认 3）。\n"
            "- 免 Key 源：谷歌、Reverso、MyMemory、必应、DeepL 网页版、有道/搜狗/腾讯交互、\n"
            "  LibreTranslate、Lingva（后两个可填自建地址）。\n"
            "- 有免费额度的 Key 源：百度、有道智云、腾讯云、彩云、Papago、DeepL、大模型。\n"
            "- 离线：NLLB-200（一个模型约 200 语种，约 650MB）、Argos 语对包（中英等方向，"
            "可经英语枢转）、Ollama（本地大模型）。在「离线模型 / 语言包」页下载。\n\n"
            "关于截图受限\n"
            "- 普通窗口、浏览器、办公软件：mss 即可。\n"
            "- 全屏游戏 / DirectX / 硬件加速播放器：请在设置里把截图方式改为 "
            "Windows Graphics Capture（需 pip install windows-capture），失败会自动回退。\n"
            "- 部分带 DRM 的播放器（Netflix 等）任何截图都会黑屏，这是系统保护，无法绕过。\n\n"
            "关于翻译质量\n"
            "- 谷歌免费接口：免 Key，支持批量并发，速度最快，适合日常。\n"
            "- 大模型 API：上下文更准，可填任意 OpenAI 兼容 base_url。\n"
            "- Argos：纯离线，需先安装语言包，质量有限但断网可用。\n\n"
            "跨屏与按键交互（v1.5.1）\n"
            "- 修复副屏坐标映射：选区边框、控制条、悬浮窗、录制边框/指示条均可在第二块显示器上正确定位。\n"
            "- 拖「✥ 移动」/拖边角缩放/「调整选区」/重新框选都可跨屏；框选会同时在两块屏幕上显示选区。\n"
            "- 所有开关按钮防双击；倒计时/保存阶段按钮状态与提示一致；全局热键防长按重复触发。\n\n"
            "多选区独立运行（v1.6.0）\n"
            "- 一个软件可以同时打开多个框选区域：每次按 Ctrl+Shift+R 框选会「新增」一个独立选区，不会替换旧选区；\n"
            "  每个选区各自独立翻译、录制、截图、隐藏/暂停、调整位置大小，互不影响，录屏也可以多个同时进行。\n"
            "- 设置 → 「多区域（多开）」里有「一键开启 3 / 5 / 6 个区域」和自定义数量按钮；\n"
            "  点击后自动按屏幕网格创建 N 个独立选区（已有选区时补足到 N 个），并默认立即开始翻译；托盘 → 多区域一键开启 同样可用。\n"
            "- 每个打开的选区右上角都有红色「✕」按钮（独立置顶可点击，鼠标穿透模式下也能点）：\n"
            "  点它只退出当前这一个选区（若正在录制会先自动停止并保存），其他选区继续运行，程序继续驻留托盘。\n"
            "- 交互模式悬浮窗工具栏的「退出」也是只关当前选区；要退出整个程序请用托盘菜单 →「退出程序」。\n"
            "- 托盘 → 「已打开的选区（独立运行）」可查看每个选区的状态，切换当前选区、全屏调整或单独退出。\n"
            "- F9 / Alt+S 等全局快捷键只对「当前选区」或全部选区做统一操作；每个选区底部控制条只控制自己。\n"
            "- 性能：多选区共享 OCR 引擎池（最多 2 份并行识别）和同一份翻译缓存，避免多份模型抢 CPU 与重复请求 API。\n\n"
            "性能与防卡顿（v1.5.0）\n"
            "- OCR 检测网络已限制长边（默认 640）且只占 3 个线程；画面只缩放一次到 1024 宽以内。\n"
            "- 整屏翻译改为批量 + 并发请求：60 行文本从约 6 秒降到 1 秒内；静态画面不重复 OCR/翻译/重绘。\n"
            "- 录屏：FFmpeg 编码默认 2 线程，超大选区自动降到 24fps；暂停时不空转，停止/暂停立即响应。\n"
            "- 如电脑配置较低仍觉得卡：设置 → OCR 把「最大宽度」降到 800、「检测长边上限」保持 640、"
            "「运算线程」降到 2；设置 → 录屏把 FFmpeg 线程保持 2。")
        txt.setStyleSheet("QPlainTextEdit{border:1px solid #2A3442;}")
        v.addWidget(txt)
        return w

    # ------------------------------------------------------------------
    # 数据绑定
    # ------------------------------------------------------------------
    def _load_from_cfg(self) -> None:
        lang = self.cfg.get("language", {})
        self._select(self.cmb_src, lang.get("source", "auto"))
        self._select(self.cmb_tgt, lang.get("target", "zh-CN"))
        ocr = self.cfg.get("ocr", {})
        self._select(self.cmb_ocr, ocr.get("engine", "rapidocr"))
        self.spin_conf.setValue(float(ocr.get("min_confidence", 0.55)))
        self.chk_merge.setChecked(bool(ocr.get("merge_lines", False)))
        self.chk_incremental.setChecked(bool(ocr.get("incremental", True)))
        self.spin_ocr_width.setValue(int(ocr.get("max_width", 1024) or 1024))
        self.spin_ocr_limit.setValue(int(ocr.get("rapid_limit_side_len", 768) or 768))
        self.spin_ocr_threads.setValue(int(ocr.get("rapid_threads", 3) or 3))
        self.edit_tess.setText(ocr.get("tesseract_cmd", ""))

        tr = self.cfg.get("translate", {})
        self._select(self.cmb_provider, tr.get("provider", "auto"))
        self._update_provider_note()
        self.chk_fallback.setChecked(bool(tr.get("fallback_online", True)))
        self.edit_base.setText(tr.get("llm", {}).get("base_url", ""))
        self.edit_llm_key.setText(tr.get("llm", {}).get("api_key", ""))
        self.edit_llm_model.setText(tr.get("llm", {}).get("model", ""))
        self.edit_deepl.setText(tr.get("deepl", {}).get("api_key", ""))
        self.chk_deepl_free.setChecked(bool(tr.get("deepl", {}).get("free_api", True)))
        self.spin_timeout.setValue(int(tr.get("timeout", 8)))
        self.spin_attempts.setValue(int(tr.get("max_attempts", 3) or 3))
        self.chk_cache.setChecked(bool(tr.get("cache_enabled", True)))

        self.edit_libre_url.setText(tr.get("libre", {}).get("url", ""))
        self.edit_libre_key.setText(tr.get("libre", {}).get("api_key", ""))
        self.edit_lingva_url.setText(tr.get("lingva", {}).get("url", ""))
        self.edit_baidu_id.setText(tr.get("baidu", {}).get("appid", ""))
        self.edit_baidu_key.setText(tr.get("baidu", {}).get("key", ""))
        self.edit_youdao_id.setText(tr.get("youdao", {}).get("app_key", ""))
        self.edit_youdao_secret.setText(tr.get("youdao", {}).get("app_secret", ""))
        self.edit_tc_id.setText(tr.get("tencent", {}).get("secret_id", ""))
        self.edit_tc_key.setText(tr.get("tencent", {}).get("secret_key", ""))
        self.edit_tc_region.setText(tr.get("tencent", {}).get("region", "ap-beijing"))
        self.edit_caiyun.setText(tr.get("caiyun", {}).get("token", ""))
        self.edit_papago_id.setText(tr.get("papago", {}).get("client_id", ""))
        self.edit_papago_secret.setText(tr.get("papago", {}).get("client_secret", ""))
        self.edit_ollama_url.setText(tr.get("ollama", {}).get("base_url", ""))
        self.edit_ollama_model.setText(tr.get("ollama", {}).get("model", ""))

        off = tr.get("offline", {})
        self.chk_pivot.setChecked(bool(off.get("argos_pivot_en", True)))
        self.edit_models_dir.setText(off.get("models_dir", ""))

        cap = self.cfg.get("capture", {})
        self.spin_interval.setValue(int(cap.get("interval_ms", 600)))
        self._select(self.cmb_backend, cap.get("backend", "auto"))
        self.spin_threshold.setValue(float(cap.get("change_threshold", 3.0)))
        self.spin_force.setValue(float(cap.get("force_refresh_s", 6.0)))

        d = self.cfg.get("display", {})
        self._select(self.cmb_mode, d.get("mode", "translation"))
        self.slider_alpha.setValue(int(d.get("bg_alpha", 180)))
        self.lbl_alpha.setText(str(d.get("bg_alpha", 180)))
        self._text_color = str(d.get("text_color", "#FFFFFF"))
        self._update_color_btn()
        self.chk_outline.setChecked(bool(d.get("outline", True)))
        self.chk_show_border.setChecked(bool(d.get("show_border", True)))
        self.chk_show_master_bar.setChecked(bool(d.get("show_master_bar", True)))
        self._theme_colors["border_color"] = theme.normalize_hex(
            d.get("border_color", theme.DEFAULT_BORDER_COLOR), theme.DEFAULT_BORDER_COLOR)
        self._theme_colors["record_border_color"] = theme.normalize_hex(
            d.get("record_border_color", theme.DEFAULT_RECORD_BORDER_COLOR),
            theme.DEFAULT_RECORD_BORDER_COLOR)
        self._theme_colors["bar_text_color"] = theme.normalize_hex(
            d.get("bar_text_color", theme.DEFAULT_BAR_TEXT_COLOR), theme.DEFAULT_BAR_TEXT_COLOR)
        for _k in list(self._theme_color_buttons):
            self._refresh_theme_color_btn(_k)
        self.cmb_font.setCurrentFont(QFont(str(d.get("font_family", "Microsoft YaHei UI"))))
        self.spin_font_scale.setValue(float(d.get("font_scale", 1.0)))
        self.spin_max_px.setValue(int(d.get("max_font_px", 40)))
        self.spin_min_px.setValue(int(d.get("min_font_px", 10)))

        rec = self.cfg.get("record", {}) or {}
        self._select(self.cmb_rec_format, rec.get("format", "mp4"))
        self.spin_rec_fps.setValue(int(rec.get("fps", 30)))
        self._select(self.cmb_rec_outw, int(rec.get("max_output_width", 0) or 0))
        self.spin_rec_maxdur.setValue(max(0, min(180, int(round(float(rec.get("max_duration_s", 0) or 0) / 60.0)))))
        self.chk_rec_throttle.setChecked(bool(rec.get("auto_throttle", True)))
        self.spin_rec_crf.setValue(int(rec.get("crf", 20)))
        self.spin_rec_countdown.setValue(int(rec.get("countdown_s", 3)))
        self.chk_rec_zoom.setChecked(bool(rec.get("auto_zoom", True)))
        self.spin_rec_zoom.setValue(float(rec.get("zoom_factor", 1.35)))
        self.chk_rec_ripple.setChecked(bool(rec.get("click_ripple", True)))
        self.chk_rec_cursor.setChecked(bool(rec.get("include_cursor", True)))
        self.chk_rec_wm_time.setChecked(bool(rec.get("watermark_time", False)))
        self.edit_rec_wm_text.setText(str(rec.get("watermark_text", "") or ""))
        self.spin_rec_gifw.setValue(int(rec.get("max_gif_width", 720)))
        self.edit_rec_dir.setText(str(rec.get("output_dir", "") or ""))
        self.chk_rec_ask.setChecked(bool(rec.get("ask_save_path", True)))
        self.chk_rec_copy_path.setChecked(bool(rec.get("copy_path_after_save", False)))
        self.chk_rec_reveal.setChecked(bool(rec.get("reveal_after_save", False)))
        # v1.7.1 录屏音频：系统声音默认开、麦克风默认关；设备为空表示跟随系统默认
        self.chk_rec_audio_sys.setChecked(bool(rec.get("audio_system", True)))
        self.chk_rec_audio_mic.setChecked(bool(rec.get("audio_mic", False)))
        self._select_audio_device(self.cmb_rec_sys_dev, str(rec.get("audio_system_device", "") or ""))
        self._select_audio_device(self.cmb_rec_mic_dev, str(rec.get("audio_mic_device", "") or ""))
        self.cmb_rec_sys_dev.setEnabled(self.chk_rec_audio_sys.isChecked())
        self.cmb_rec_mic_dev.setEnabled(self.chk_rec_audio_mic.isChecked())
        tb = self.cfg.get("toolbox", {}) or {}
        self.chk_clip_enabled.setChecked(bool(tb.get("clipboard_enabled", True)))
        self.spin_clip_max.setValue(int(tb.get("clipboard_max", 200)))

        mu = self.cfg.get("multi", {}) or {}
        self.spin_multi_count.setValue(max(1, min(12, int(mu.get("count", 3) or 3))))

        hk = self.cfg.get("hotkeys", {})
        self.chk_hotkeys.setChecked(bool(hk.get("enabled", True)))
        self.edit_hk_pass.setText(hk.get("toggle_passthrough", "Alt+Q"))
        self.edit_hk_run.setText(hk.get("toggle_translate", "Alt+S"))
        self.edit_hk_region.setText(hk.get("reselect", "Ctrl+Shift+R"))
        self.edit_hk_hide.setText(hk.get("toggle_hide", "Ctrl+Alt+Z"))
        self.edit_hk_settings.setText(hk.get("settings", "Alt+X"))
        self.edit_hk_record.setText(hk.get("toggle_record", "F9"))
        self.edit_hk_toolbox.setText(hk.get("toolbox", "Alt+Shift+T"))
        self.edit_hk_clipboard.setText(hk.get("clipboard", "Alt+V"))
        self.edit_hk_snapshot.setText(hk.get("snapshot_translate", "F1"))

    @staticmethod
    def _select(combo: QComboBox, value) -> None:
        idx = combo.findData(value)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    def collect(self) -> dict:
        data = copy.deepcopy(self.cfg.data)
        data.setdefault("language", {})["source"] = self.cmb_src.currentData()
        data["language"]["target"] = self.cmb_tgt.currentData()

        data.setdefault("ocr", {}).update({
            "engine": self.cmb_ocr.currentData(),
            "min_confidence": round(self.spin_conf.value(), 2),
            "merge_lines": self.chk_merge.isChecked(),
            "incremental": self.chk_incremental.isChecked(),
            "max_width": int(self.spin_ocr_width.value()),
            "rapid_limit_side_len": int(self.spin_ocr_limit.value()),
            "rapid_threads": int(self.spin_ocr_threads.value()),
            "tesseract_cmd": self.edit_tess.text().strip(),
        })

        data.setdefault("translate", {}).update({
            "provider": self.cmb_provider.currentData(),
            "fallback_online": self.chk_fallback.isChecked(),
            "timeout": int(self.spin_timeout.value()),
            "max_attempts": int(self.spin_attempts.value()),
            "cache_enabled": self.chk_cache.isChecked(),
        })
        data["translate"].setdefault("llm", {}).update({
            "base_url": self.edit_base.text().strip() or "https://api.openai.com/v1",
            "api_key": self.edit_llm_key.text().strip(),
            "model": self.edit_llm_model.text().strip() or "gpt-4o-mini",
        })
        data["translate"].setdefault("deepl", {}).update({
            "api_key": self.edit_deepl.text().strip(),
            "free_api": self.chk_deepl_free.isChecked(),
        })
        data["translate"].setdefault("libre", {}).update({
            "url": self.edit_libre_url.text().strip() or "https://libretranslate.com",
            "api_key": self.edit_libre_key.text().strip(),
        })
        data["translate"].setdefault("lingva", {}).update({
            "url": self.edit_lingva_url.text().strip() or "https://lingva.ml",
        })
        data["translate"].setdefault("baidu", {}).update({
            "appid": self.edit_baidu_id.text().strip(),
            "key": self.edit_baidu_key.text().strip(),
        })
        data["translate"].setdefault("youdao", {}).update({
            "app_key": self.edit_youdao_id.text().strip(),
            "app_secret": self.edit_youdao_secret.text().strip(),
        })
        data["translate"].setdefault("tencent", {}).update({
            "secret_id": self.edit_tc_id.text().strip(),
            "secret_key": self.edit_tc_key.text().strip(),
            "region": self.edit_tc_region.text().strip() or "ap-beijing",
            "project_id": data["translate"].get("tencent", {}).get("project_id", 0),
        })
        data["translate"].setdefault("caiyun", {}).update({
            "token": self.edit_caiyun.text().strip(),
        })
        data["translate"].setdefault("papago", {}).update({
            "client_id": self.edit_papago_id.text().strip(),
            "client_secret": self.edit_papago_secret.text().strip(),
        })
        data["translate"].setdefault("ollama", {}).update({
            "base_url": self.edit_ollama_url.text().strip() or "http://127.0.0.1:11434/v1",
            "model": self.edit_ollama_model.text().strip() or "qwen2.5:7b",
        })
        data["translate"].setdefault("offline", {}).update({
            "argos_pivot_en": self.chk_pivot.isChecked(),
            "models_dir": self.edit_models_dir.text().strip(),
        })

        data.setdefault("capture", {}).update({
            "interval_ms": int(self.spin_interval.value()),
            "backend": self.cmb_backend.currentData(),
            "change_threshold": round(self.spin_threshold.value(), 2),
            "force_refresh_s": round(self.spin_force.value(), 1),
        })

        data.setdefault("display", {}).update({
            "mode": self.cmb_mode.currentData(),
            "bg_alpha": int(self.slider_alpha.value()),
            "text_color": self._text_color,
            "outline": self.chk_outline.isChecked(),
            "show_border": self.chk_show_border.isChecked(),
            "show_master_bar": self.chk_show_master_bar.isChecked(),
            "border_color": self._theme_colors.get("border_color", theme.DEFAULT_BORDER_COLOR),
            "record_border_color": self._theme_colors.get("record_border_color",
                                                           theme.DEFAULT_RECORD_BORDER_COLOR),
            "bar_text_color": self._theme_colors.get("bar_text_color", theme.DEFAULT_BAR_TEXT_COLOR),
            "font_family": self.cmb_font.currentFont().family(),
            "font_scale": round(self.spin_font_scale.value(), 2),
            "max_font_px": int(self.spin_max_px.value()),
            "min_font_px": int(self.spin_min_px.value()),
        })

        rec_data = data.setdefault("record", {})
        rec_data.update({
            "format": self.cmb_rec_format.currentData(),
            "fps": int(self.spin_rec_fps.value()),
            "auto_throttle": self.chk_rec_throttle.isChecked(),
            "crf": int(self.spin_rec_crf.value()),
            "countdown_s": int(self.spin_rec_countdown.value()),
            "auto_zoom": self.chk_rec_zoom.isChecked(),
            "zoom_factor": round(self.spin_rec_zoom.value(), 2),
            "click_ripple": self.chk_rec_ripple.isChecked(),
            "include_cursor": self.chk_rec_cursor.isChecked(),
            "max_gif_width": int(self.spin_rec_gifw.value()),
            "max_output_width": int(self.cmb_rec_outw.currentData() or 0),
            "max_duration_s": int(self.spin_rec_maxdur.value()) * 60,
            "watermark_time": self.chk_rec_wm_time.isChecked(),
            "watermark_text": self.edit_rec_wm_text.text().strip(),
            "copy_path_after_save": self.chk_rec_copy_path.isChecked(),
            "reveal_after_save": self.chk_rec_reveal.isChecked(),
            "audio_system": self.chk_rec_audio_sys.isChecked(),
            "audio_mic": self.chk_rec_audio_mic.isChecked(),
            "audio_system_device": str(self.cmb_rec_sys_dev.currentData() or ""),
            "audio_mic_device": str(self.cmb_rec_mic_dev.currentData() or ""),
            "output_dir": self.edit_rec_dir.text().strip(),
            "ask_save_path": self.chk_rec_ask.isChecked(),
        })
        # 旧版外部编码线程配置已废弃，应用设置时顺手清理
        rec_data.pop("ffmpeg_threads", None)
        data.setdefault("toolbox", {}).update({
            "clipboard_enabled": self.chk_clip_enabled.isChecked(),
            "clipboard_max": int(self.spin_clip_max.value()),
        })
        data.setdefault("multi", {}).update({
            "count": int(self.spin_multi_count.value()),
            # v1.6.1：一键开启后不自动翻译，固定为 False
            "start_translate": False,
        })

        data.setdefault("hotkeys", {}).update({
            "enabled": self.chk_hotkeys.isChecked(),
            "toggle_passthrough": self.edit_hk_pass.text().strip(),
            "toggle_translate": self.edit_hk_run.text().strip(),
            "reselect": self.edit_hk_region.text().strip(),
            "toggle_hide": self.edit_hk_hide.text().strip(),
            "settings": self.edit_hk_settings.text().strip(),
            "toggle_record": self.edit_hk_record.text().strip(),
            "toolbox": self.edit_hk_toolbox.text().strip(),
            "clipboard": self.edit_hk_clipboard.text().strip(),
            "snapshot_translate": self.edit_hk_snapshot.text().strip(),
        })
        return data

    # ------------------------------------------------------------------
    # 交互
    # ------------------------------------------------------------------
    def _apply(self) -> None:
        self.cfg.data = self.collect()
        self.cfg.save()
        self.config_changed.emit()
        self.lbl_status.setText("已应用并保存")
        self.lbl_status.setStyleSheet("color:#3FA45B;")

    def _reset(self) -> None:
        from .config import DEFAULTS
        self.cfg.data = copy.deepcopy(DEFAULTS)
        self._load_from_cfg()
        self.cfg.save()
        self.config_changed.emit()
        self.lbl_status.setText("已恢复默认配置")
        self.lbl_status.setStyleSheet("color:#C9A227;")

    def _pick_tesseract(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "选择 tesseract.exe", "", "可执行文件 (*.exe)")
        if path:
            self.edit_tess.setText(path)

    def _pick_color(self) -> None:
        c = QColorDialog.getColor(QColor(self._text_color), self, "选择译文颜色")
        if c.isValid():
            self._text_color = c.name().upper()
            self._update_color_btn()

    def _update_color_btn(self) -> None:
        self.btn_color.setStyleSheet(
            f"QPushButton{{background:{self._text_color};color:#111;border:1px solid #555;"
            f"padding:3px 8px;border-radius:3px;}}")
        self.btn_color.setText(self._text_color)

    def _probe(self) -> None:
        info = probe_engines()
        parts = [f"{k}: {'✅' if v[0] else '❌'} {v[1]}" for k, v in info.items()]
        self.lbl_ocr_probe.setText(" ｜ ".join(parts))

    def _test(self) -> None:
        if self._test_thread is not None and self._test_thread.isRunning():
            return
        self.btn_test.setEnabled(False)
        self.lbl_test.setText("正在请求翻译服务…")
        self.lbl_test.setStyleSheet("color:#7A8BA0;")
        self._test_thread = _TestThread(self.collect())
        self._test_thread.done.connect(self._on_test_done)
        self._test_thread.start()

    def _on_test_done(self, ok: bool, text: str) -> None:
        self.btn_test.setEnabled(True)
        if ok:
            self.lbl_test.setText(f"✅ {text}")
            self.lbl_test.setStyleSheet("color:#3FA45B;")
        else:
            self.lbl_test.setText(f"❌ {text}")
            self.lbl_test.setStyleSheet("color:#D9534F;")

    def _clear_cache(self) -> None:
        """清空磁盘缓存，并让工作线程重建翻译服务（清掉内存里的旧结果）。"""
        from .translate import TranslationCache
        try:
            TranslationCache().clear()
            self.cfg.set("translate.cache_epoch", time.time())
            self.cfg.save()
            self.config_changed.emit()
            self.lbl_cache.setText("已清空翻译缓存（下一帧会重新请求）")
            self.lbl_cache.setStyleSheet("color:#3FA45B;")
        except Exception as exc:  # noqa: BLE001
            self.lbl_cache.setText(f"清空失败：{exc}")
            self.lbl_cache.setStyleSheet("color:#D9534F;")

    def _append_log(self, text: str) -> None:
        self.txt_log.appendPlainText(text)

    def showEvent(self, event) -> None:  # noqa: N802
        # v1.6.3：设置窗是隐藏复用的；每次重新打开都要恢复日志订阅并刷新日志内容，
        # 否则「关闭设置 → 再打开」后日志面板不再滚动，看起来像程序卡住。
        super().showEvent(event)
        self._connect_log()
        if hasattr(self, "txt_log"):
            self.txt_log.setPlainText(recent_log_text())

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._log_connected:
            try:
                log_bus.message.disconnect(self._append_log)
            except Exception:
                pass
            self._log_connected = False
        super().closeEvent(event)
