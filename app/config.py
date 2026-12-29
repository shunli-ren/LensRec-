"""配置管理：JSON 配置文件 + 默认值深合并。"""

from __future__ import annotations

import copy
import json
import os
import sys

# 程序根目录（源码运行时是仓库目录，PyInstaller 打包后是 exe 所在目录）
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
LOG_DIR = os.path.join(BASE_DIR, "logs")
CACHE_DIR = os.path.join(BASE_DIR, "cache")


def _ensure_runtime_dirs() -> None:
    """确保 cache 是目录；若历史版本/异常把它写成了同名文件，则迁移保留其内容。"""
    try:
        if os.path.isfile(CACHE_DIR):
            with open(CACHE_DIR, "rb") as f:
                legacy = f.read()
            os.remove(CACHE_DIR)
            os.makedirs(CACHE_DIR, exist_ok=True)
            target = os.path.join(CACHE_DIR, "translation_cache.json")
            if legacy and not os.path.exists(target):
                with open(target, "wb") as f:
                    f.write(legacy)
        else:
            os.makedirs(CACHE_DIR, exist_ok=True)
    except Exception:
        # 目录不可写等极端情况不应阻止程序启动；使用方会各自回退到临时目录
        pass


_ensure_runtime_dirs()

DEFAULTS = {
    # 语言：source 用 auto 时由 OCR/翻译服务自行判断；目标语言默认简体中文
    "language": {"source": "auto", "target": "zh-CN"},

    # OCR 引擎：rapidocr / windows / tesseract / paddle
    "ocr": {
        "engine": "rapidocr",
        "min_confidence": 0.55,
        "tesseract_cmd": "",       # 留空则自动在 PATH 中查找
        "paddle_lang": "ch",       # PaddleOCR 语言模型
        "merge_lines": False,      # 相邻行合并成段落后整段翻译（默认关闭：按行更贴合原文位置）
        "incremental": True,          # v1.8.0：只重识别变化的局部区域（增量 ROI OCR），整屏更快更稳
        "rapid_limit_side_len": 768,  # 检测网络输入长边上限（limit_type=max），768 能多识别约 1/3 小字且几乎不慢
        "rapid_use_cls": False,       # 屏幕文字基本不会整体倒置，关掉方向分类更快
        "rapid_threads": 3,           # OCR 推理线程数上限，避免占满所有 CPU 核导致电脑卡顿
        "max_width": 1024,            # 识别前把画面缩到此宽度以内，兼顾速度与精度
    },

    # 翻译服务：auto=自动挑可用源（推荐）；也可指定 google_free / reverso / mymemory
    # / bing_free / deepl_free / libre / lingva / baidu_api / youdao_api / tencent_api
    # / caiyun_api / papago_api / deepl / llm / ollama / argos
    "translate": {
        "provider": "auto",
        "timeout": 8,              # 单次在线请求超时（秒）；过大会让单帧延迟明显变长
        "max_attempts": 3,         # 同一帧最多尝试几个翻译源，避免自动模式下无限换源等待
        "cache_enabled": True,
        "fallback_online": True,   # 主服务失败时自动换下一个源
        "fallback_google": False,  # 兼容旧配置字段（新逻辑用 fallback_online）
        "auto_order": [            # 自动模式的尝试顺序（批量源在前，逐条请求的慢源靠后）
            "google_free", "reverso", "mymemory", "bing_free", "deepl_free",
            "libre", "llm", "lingva", "youdao_free", "sogou_free",
            "baidu_api", "youdao_api", "tencent_api", "caiyun_api",
            "papago_api", "deepl", "ollama", "argos", "nllb",
        ],
        "llm": {
            "base_url": "https://api.openai.com/v1",
            "api_key": "",
            "model": "gpt-4o-mini",
        },
        "ollama": {"base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5:7b", "timeout": 60},
        "deepl": {"api_key": "", "free_api": True},
        "baidu": {"appid": "", "key": ""},
        "youdao": {"app_key": "", "app_secret": ""},
        "tencent": {"secret_id": "", "secret_key": "", "region": "ap-beijing", "project_id": 0},
        "caiyun": {"token": ""},
        "papago": {"client_id": "", "client_secret": ""},
        "libre": {"url": "https://libretranslate.com", "api_key": ""},
        "lingva": {"url": "https://lingva.ml"},
        "argos": {"from_code": "en", "to_code": "zh"},
        # 离线模型（NLLB 多语大模型 / Argos 语对包）
        "offline": {
            "models_dir": "",          # 空 = 程序目录下 models/
            "device": "cpu",           # cpu / cuda
            "compute_type": "int8",   # int8 最省 CPU/内存
            "argos_pivot_en": True,   # 缺直连语对时经英语枢转
        },
    },

    # 截图
    "capture": {
        "interval_ms": 450,        # 300 ~ 800 之间比较合适；变化画面按「目标周期」调度不叠加耗时
        "backend": "auto",         # auto / mss / wgc / printwindow
        "change_threshold": 3.0,   # 画面平均差异阈值（0-255），越大越迟钝
        "force_refresh_s": 15.0,   # 无变化时也强制重新识别一次，防止漏译（静态画面不必太频繁）
    },

    # 译文显示
    "display": {
        "mode": "translation",     # translation=仅译文 / both=原文+译文
        "bg_alpha": 255,           # 译文底框不透明度 0-255（255=完全盖住原文，仅显示译文）
        "bg_color": "#0E1216",
        "text_color": "#FFFFFF",
        "outline": True,
        "outline_color": "#000000",
        "show_border": True,       # 选区四边框默认开关（新选区默认值；每个选区可用控制条按钮单独切换）
        # v1.8.3：四边框与外围边框文字颜色（设置面板「悬浮窗 → 边框与外围文字颜色」可改）
        "border_color": "#5AA0FF",         # 选区四边框（翻译/待机虚线框、拖拽手柄、框选/调整预览）
        "record_border_color": "#FF5246",  # 录制选区四边框
        "bar_text_color": "#EAF3FF",       # 选区下边框外围控制条文字（按钮 + 分组标签）+ 录制指示条文字
        "bar_collapsed": False,    # 兼容记录：最近一次控制条折叠值（每个选区独立折叠/展开，互不同步）
        "show_master_bar": True,   # v1.8.1：显示悬浮框一键控制（批量控制所有选区 + 单选区单独控制）
        "master_pos": None,        # v1.8.1：悬浮框一键控制上次拖动后的位置 [x, y]（Qt 逻辑坐标）
        "font_family": "Microsoft YaHei UI",
        "font_scale": 1.0,         # 全局字号缩放
        "max_font_px": 40,
        "min_font_px": 10,
    },

    # 全局快捷键（Alt+Q 等；如与其他软件冲突可在设置里关闭或改键）
    "hotkeys": {
        "enabled": True,
        "toggle_passthrough": "Alt+Q",   # 穿透 / 交互 切换
        "toggle_translate": "Alt+S",     # 开始 / 暂停
        "reselect": "Ctrl+Shift+R",      # 重新框选
        "toggle_hide": "Ctrl+Alt+Z",     # 显示 / 隐藏译文
        "settings": "Alt+X",             # 打开设置
        # ---- Tools3000 风格新增 ----
        "toggle_record": "F9",           # 开始 / 停止录制当前区域
        "toolbox": "Alt+Shift+T",        # 工具箱 · 文本翻译（同 Tools3000）
        "clipboard": "Alt+V",            # 工具箱 · 剪贴板历史（同 Tools3000）
        "snapshot_translate": "F1",      # 框选并截图翻译成图（同 Tools3000）
    },

    # 录屏（Tools3000 Screen Recorder & Auto-Zoom Studio 精简版）
    "record": {
        "format": "mp4",           # mp4 / webm / gif / webp（v1.7.0 起由进程内自研引擎编码）
        "fps": 30,                 # 5 ~ 60
        "crf": 20,                 # 10 ~ 36，GIF/WebP 动图画质：越小越清晰、文件越大
        "countdown_s": 3,          # 开始前倒计时秒数，0 = 立即开始
        "auto_zoom": True,         # 点击位置自动放大（Tools3000 Studio 招牌能力）
        "zoom_factor": 1.35,       # 自动缩放倍数
        "zoom_hold_ms": 1100,      # 点击后保持放大的时长
        "click_ripple": True,      # 左键点击柔光波纹
        "include_cursor": True,    # 录制鼠标指针
        "max_gif_width": 720,      # GIF / WebP 动图最大宽度（自动等比缩小）
        "auto_throttle": True,     # 超大选区自动限制帧率，降低录制时 CPU 占用
        "max_output_width": 0,     # 视频输出最大宽度：0=原画；1920/1280/854 等比缩放
        "max_duration_s": 0,       # 最长录制时长（秒），0=不限；到点自动保存
        "watermark_time": False,   # 画面右下角叠加录制时间水印
        "watermark_text": "",      # 自定义水印文字（支持中文，可留空）
        "copy_path_after_save": False,  # 录制完成后复制文件路径到剪贴板
        "reveal_after_save": False,     # 录制完成后在资源管理器中定位文件
        "audio_system": True,      # v1.7.1+：录制系统声音（WASAPI 回环，MP4/WebM 有效；v1.7.2 起与画面同起点/同终点对齐）
        "audio_mic": False,        # v1.7.1：同时录制麦克风
        "audio_system_device": "",  # 系统声音回环设备名，空=跟随默认输出设备
        "audio_mic_device": "",     # 麦克风设备名，空=跟随默认输入设备
        "output_dir": "",          # 空 = 程序目录下 recordings/
        "ask_save_path": True,     # 每次录制前弹「另存为」选择保存位置和文件名
        "last_dir": "",            # 上一次选择保存位置的目录
        "last_rect": None,         # 最近一次录制区域（物理像素）
    },

    # 工具箱（Tools3000 风格）
    "toolbox": {
        "clipboard_enabled": True,  # 监听剪贴板文本
        "clipboard_max": 200,       # 剪贴板历史条数上限
    },

    # 多选区（v1.6.0：多个框选区域各自独立翻译/录制/截图，互不影响）
    "multi": {
        "count": 3,                 # 设置里「自定义数量」最近一次选择
        "counts": [3, 5, 6],        # 一键开启快捷按钮数量
        "gap": 14,                  # 自动分屏时区域之间的间隙（物理像素）
        "margin": 18,               # 自动分屏距屏幕可用区边缘的留白（物理像素）
        "start_translate": False,   # v1.6.1：兼容保留；一键开启多选区后一律暂停，不再自动开始翻译
        "last_regions": [],         # 最近一次多选区矩形列表（仅记录，不自动恢复）
        "last_grid_rects": [],      # 最近一次「一键开启」自动网格的矩形（用于再次一键开启时识别并重排自动布局）
    },

    "start_paused": True,
    "target": {"mode": "region", "rect": None, "hwnd": 0},
}


# v1.4.0 及之前的默认自动翻译顺序：老配置里如果还是这份默认值，升级后自动换成更快的新顺序
_LEGACY_AUTO_ORDER = [
    "reverso", "mymemory", "google_free", "bing_free", "deepl_free",
    "libre", "lingva", "youdao_free", "sogou_free",
    "llm", "baidu_api", "youdao_api", "tencent_api", "caiyun_api",
    "papago_api", "deepl", "ollama", "argos", "nllb",
]


def _deep_merge(base: dict, override: dict) -> dict:
    """把 override 合并进 base 的副本，字典递归合并，其他类型直接覆盖。"""
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


class Config:
    """极简配置对象：cfg.data 是普通 dict，支持点路径读写。"""

    def __init__(self, path: str = CONFIG_PATH):
        self.path = path
        self.data = copy.deepcopy(DEFAULTS)
        self.load()

    # ---------- 读写 ----------
    def load(self) -> None:
        if not os.path.exists(self.path):
            self.save()
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                self.data = _deep_merge(DEFAULTS, json.load(f))
            if self._migrate_legacy_defaults():
                self.save()
        except Exception:
            # 配置文件损坏时不要让程序起不来
            self.data = copy.deepcopy(DEFAULTS)

    def _migrate_legacy_defaults(self) -> bool:
        """把旧版本遗留的「慢默认值」升级为 v1.5.0 的性能默认值（只改仍是旧默认值的项）。"""
        changed = False
        ocr = self.data.setdefault("ocr", {})
        if int(ocr.get("max_width", 0) or 0) == 1280:
            ocr["max_width"] = 1024
            changed = True
        if int(ocr.get("rapid_limit_side_len", 0) or 0) == 640:
            # v1.8.0：实测 640 会漏掉约 1/3 的小字，768 识别完整且耗时几乎相同，老默认值自动升级
            ocr["rapid_limit_side_len"] = 768
            changed = True
        tr = self.data.setdefault("translate", {})
        if int(tr.get("timeout", 0) or 0) == 12:
            tr["timeout"] = 8
            changed = True
        if tr.get("auto_order") == _LEGACY_AUTO_ORDER:
            tr["auto_order"] = copy.deepcopy(DEFAULTS["translate"]["auto_order"])
            changed = True
        cap = self.data.setdefault("capture", {})
        if int(cap.get("interval_ms", 0) or 0) == 600:
            cap["interval_ms"] = 450
            changed = True
        if abs(float(cap.get("force_refresh_s", 0) or 0) - 6.0) < 0.01:
            cap["force_refresh_s"] = 15.0
            changed = True
        # v1.7.0：录屏改用进程内自研引擎，清理旧版 FFmpeg 线程配置
        rec = self.data.setdefault("record", {})
        if "ffmpeg_threads" in rec:
            rec.pop("ffmpeg_threads", None)
            changed = True
        return changed

    def save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
        except Exception as exc:  # noqa: BLE001
            print(f"[config] 保存失败: {exc}")

    # ---------- 访问 ----------
    def get(self, path: str, default=None):
        node = self.data
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def set(self, path: str, value) -> None:
        parts = path.split(".")
        node = self.data
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
