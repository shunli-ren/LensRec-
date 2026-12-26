"""OCR 引擎封装：RapidOCR（推荐，离线自带中英模型）/ Windows OCR / Tesseract / PaddleOCR。

统一输出「行」级结果，再由 group_lines() 合并成「段落」，减少翻译请求数并让
译文块更接近原文的阅读单元。
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np

from .logging_setup import get_logger

log = get_logger("ocr")

CJK = r"\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af\u3000-\u303f\uff00-\uffef"


@dataclass
class OcrLine:
    text: str
    x: int
    y: int
    w: int
    h: int
    conf: float = 1.0

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2


@dataclass
class OcrBlock:
    text: str
    x: int
    y: int
    w: int
    h: int
    conf: float = 1.0


def _poly_to_box(poly) -> Tuple[int, int, int, int]:
    xs = [float(p[0]) for p in poly]
    ys = [float(p[1]) for p in poly]
    x, y = int(min(xs)), int(min(ys))
    return x, y, int(max(xs)) - x, int(max(ys)) - y


class BaseOCREngine:
    name = "base"
    display_name = "未知"

    def recognize(self, bgr: np.ndarray) -> List[OcrLine]:
        raise NotImplementedError

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------
# RapidOCR（默认，离线、自带中英文模型、pip 可装）
# ---------------------------------------------------------------------
class RapidOCREngine(BaseOCREngine):
    name = "rapidocr"
    display_name = "RapidOCR（离线，中英日韩）"

    def __init__(self, cfg: dict):
        self.min_conf = float(cfg.get("min_confidence", 0.55))
        self._api = ""
        # 优先使用新版 rapidocr（PP-OCRv6 模型，英文词间空格保留得更好）
        try:
            from rapidocr import RapidOCR  # type: ignore
            # limit_side_len 限制检测网络输入的长边（limit_type=max），大区域不会再按原尺寸检测；
            # 线程数限制在 2~4，避免 OCR 抢占所有 CPU 核导致整个电脑卡顿。
            det_limit = max(600, min(1280, int(cfg.get("rapid_limit_side_len", 640) or 640)))
            cpu_n = os.cpu_count() or 4
            threads = max(1, min(int(cfg.get("rapid_threads", 3) or 3), cpu_n))
            params = {
                "Global.use_cls": bool(cfg.get("rapid_use_cls", False)),
                "Det.limit_side_len": det_limit,
                "Det.limit_type": "max",
                "EngineConfig.onnxruntime.intra_op_num_threads": threads,
                "EngineConfig.onnxruntime.inter_op_num_threads": 1,
                "Global.log_level": "error",
            }
            self._engine = RapidOCR(params=params)
            self._api = "v2"
            log.info("RapidOCR(v6) 初始化完成，limit_side_len=%s(max)，线程=%s",
                     det_limit, threads)
        except Exception:
            # 老包 rapidocr_onnxruntime：engine() -> (result, elapse)
            from rapidocr_onnxruntime import RapidOCR  # type: ignore
            self._engine = RapidOCR()
            self._api = "v1"
            log.info("RapidOCR(v4) 初始化完成")

    def recognize(self, bgr: np.ndarray) -> List[OcrLine]:
        lines: List[OcrLine] = []
        if self._api == "v1":
            result, _ = self._engine(bgr)
            for item in result or []:
                box, text, score = item[0], item[1], float(item[2])
                if not str(text).strip() or score < self.min_conf:
                    continue
                x, y, w, h = _poly_to_box(box)
                lines.append(OcrLine(str(text), x, y, w, h, score))
        else:
            out = self._engine(bgr)
            if out is None:
                return lines
            boxes = getattr(out, "boxes", None)
            txts = getattr(out, "txts", None) or ()
            scores = getattr(out, "scores", None) or ()
            if boxes is None:
                return lines
            for i, box in enumerate(boxes):
                text = str(txts[i]) if i < len(txts) else ""
                score = float(scores[i]) if i < len(scores) else 1.0
                if not text.strip() or score < self.min_conf:
                    continue
                x, y, w, h = _poly_to_box([[p[0], p[1]] for p in box])
                lines.append(OcrLine(text, x, y, w, h, score))
        return lines


# ---------------------------------------------------------------------
# Windows 自带 OCR（winocr，无需额外模型，语言取决于系统已装语言包）
# ---------------------------------------------------------------------
WIN_OCR_LANG = {
    "auto": "zh-Hans",
    "zh-CN": "zh-Hans", "zh-TW": "zh-Hant", "zh": "zh-Hans",
    "en": "en-US", "ja": "ja", "ko": "ko", "fr": "fr", "de": "de",
    "es": "es", "ru": "ru", "it": "it", "pt": "pt",
}


class WindowsOCREngine(BaseOCREngine):
    name = "windows"
    display_name = "Windows OCR（系统自带）"

    def __init__(self, cfg: dict):
        try:
            from winocr import recognize_cv2_sync  # type: ignore
        except ImportError:
            from winocr import recognize_cv2  # 旧版本只有异步接口
            recognize_cv2_sync = lambda img, lang="en": __import__("asyncio").run(  # noqa: E731
                recognize_cv2(img, lang=lang))

        self._recognize = recognize_cv2_sync
        self._lang = WIN_OCR_LANG.get(cfg.get("source_lang", "auto"), "zh-Hans")
        self.min_conf = 0.0  # Windows OCR 不返回置信度

    def recognize(self, bgr: np.ndarray) -> List[OcrLine]:
        try:
            res = self._recognize(bgr, lang=self._lang)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"Windows OCR 语言包不可用（{self._lang}）：{exc}") from exc
        lines: List[OcrLine] = []
        for ld in (res or {}).get("lines", []):
            text = str(ld.get("text", "")).strip()
            if not text:
                continue
            box = self._line_box(ld, bgr.shape)
            lines.append(OcrLine(text, *box, 1.0))
        return lines

    @staticmethod
    def _line_box(ld: dict, shape) -> Tuple[int, int, int, int]:
        rect = ld.get("bounding_rect") or ld.get("boundingRect")
        if isinstance(rect, dict) and "width" in rect:
            return int(rect.get("x", 0)), int(rect.get("y", 0)), int(rect["width"]), int(rect["height"])
        words = ld.get("words") or []
        rects = []
        for w in words:
            r = w.get("bounding_rect") or w.get("boundingRect")
            if isinstance(r, dict) and r.get("width"):
                rects.append(r)
        if rects:
            x0 = min(int(r.get("x", 0)) for r in rects)
            y0 = min(int(r.get("y", 0)) for r in rects)
            x1 = max(int(r.get("x", 0)) + int(r["width"]) for r in rects)
            y1 = max(int(r.get("y", 0)) + int(r["height"]) for r in rects)
            return x0, y0, x1 - x0, y1 - y0
        # 实在拿不到坐标时，按行序估算（保证还能显示，只是位置略粗）
        h_img, w_img = shape[0], shape[1]
        return 8, 8, w_img - 16, max(18, int(h_img * 0.9))


# ---------------------------------------------------------------------
# Tesseract（需要本机安装 tesseract.exe）
# ---------------------------------------------------------------------
TS_LANG = {"auto": "eng+chi_sim", "zh-CN": "chi_sim", "zh-TW": "chi_tra", "zh": "chi_sim",
           "en": "eng", "ja": "jpn", "ko": "kor", "fr": "fra", "de": "deu", "ru": "rus"}


class TesseractOCREngine(BaseOCREngine):
    name = "tesseract"
    display_name = "Tesseract（本地，需单独安装）"

    def __init__(self, cfg: dict):
        import pytesseract  # type: ignore
        from PIL import Image  # noqa: F401

        self._pt = pytesseract
        cmd = (cfg.get("tesseract_cmd") or "").strip()
        if cmd:
            pytesseract.pytesseract.tesseract_cmd = cmd
        self._lang = TS_LANG.get(cfg.get("source_lang", "auto"), "eng+chi_sim")
        self.min_conf = float(cfg.get("min_confidence", 0.55))
        try:
            pytesseract.get_tesseract_version()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                "找不到 tesseract.exe，请安装 Tesseract 或在设置里指定 tesseract_cmd 路径") from exc

    def recognize(self, bgr: np.ndarray) -> List[OcrLine]:
        from PIL import Image

        img = Image.fromarray(bgr[:, :, ::-1])  # BGR -> RGB
        data = self._pt.image_to_data(img, lang=self._lang, config="--psm 6",
                                      output_type=self._pt.Output.DICT)
        groups: dict = {}
        n = len(data["text"])
        for i in range(n):
            text = (data["text"][i] or "").strip()
            try:
                conf = float(data["conf"][i])
            except Exception:
                conf = -1
            if not text or conf < 0:
                continue
            key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
            item = groups.setdefault(key, {"texts": [], "x0": 1e9, "y0": 1e9,
                                           "x1": -1, "y1": -1, "conf": 0.0})
            item["texts"].append(text)
            item["x0"] = min(item["x0"], data["left"][i])
            item["y0"] = min(item["y0"], data["top"][i])
            item["x1"] = max(item["x1"], data["left"][i] + data["width"][i])
            item["y1"] = max(item["y1"], data["top"][i] + data["height"][i])
            item["conf"] = max(item["conf"], conf)
        out = []
        for item in groups.values():
            if item["conf"] < self.min_conf * 100:
                continue
            x0, y0 = int(item["x0"]), int(item["y0"])
            out.append(OcrLine(" ".join(item["texts"]), x0, y0,
                               int(item["x1"]) - x0, int(item["y1"]) - y0,
                               item["conf"] / 100.0))
        return out


# ---------------------------------------------------------------------
# PaddleOCR（精度好但体积大、CPU 慢；可选）
# ---------------------------------------------------------------------
PADDLE_LANG = {"auto": "ch", "zh-CN": "ch", "zh-TW": "chinese_cht", "zh": "ch",
               "en": "en", "ja": "japan", "ko": "korean", "fr": "fr", "de": "german",
               "ru": "ru", "es": "es", "it": "it", "pt": "pt"}


class PaddleOCREngine(BaseOCREngine):
    name = "paddle"
    display_name = "PaddleOCR（精度优先）"

    def __init__(self, cfg: dict):
        from paddleocr import PaddleOCR  # type: ignore

        lang = cfg.get("paddle_lang") or PADDLE_LANG.get(cfg.get("source_lang", "auto"), "ch")
        try:
            self._engine = PaddleOCR(use_angle_cls=True, lang=lang, show_log=False)
        except TypeError:
            # PaddleOCR 3.x 去掉了 use_angle_cls / show_log
            self._engine = PaddleOCR(lang=lang)
        self.min_conf = float(cfg.get("min_confidence", 0.55))
        self._api = "v2"

    def recognize(self, bgr: np.ndarray) -> List[OcrLine]:
        lines: List[OcrLine] = []
        try:
            res = self._engine.ocr(bgr, cls=True)
            for page in res or []:
                for item in page or []:
                    box, (text, score) = item[0], item[1]
                    if score < self.min_conf or not str(text).strip():
                        continue
                    x, y, w, h = _poly_to_box(box)
                    lines.append(OcrLine(str(text), x, y, w, h, float(score)))
        except Exception:
            # PaddleOCR 3.x: predict() 返回 dict 列表
            res = self._engine.predict(bgr)
            for page in res or []:
                texts = page.get("rec_texts") or []
                scores = page.get("rec_scores") or []
                polys = page.get("rec_polys") or page.get("dt_polys") or []
                for text, score, poly in zip(texts, scores, polys):
                    if float(score) < self.min_conf:
                        continue
                    x, y, w, h = _poly_to_box(poly)
                    lines.append(OcrLine(str(text), x, y, w, h, float(score)))
        return lines


# ---------------------------------------------------------------------
# 工厂 & 可用性检测
# ---------------------------------------------------------------------
ENGINE_CLASSES = {
    "rapidocr": RapidOCREngine,
    "windows": WindowsOCREngine,
    "tesseract": TesseractOCREngine,
    "paddle": PaddleOCREngine,
}


def create_engine(name: str, cfg: dict) -> BaseOCREngine:
    cls = ENGINE_CLASSES.get(name) or RapidOCREngine
    try:
        return cls(cfg)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"{cls.display_name} 初始化失败：{exc}") from exc


# ---------------------------------------------------------------------
# 多选区共享 OCR 引擎池（v1.6.0）
# ---------------------------------------------------------------------
# 多开 3/5/6 个选区时，如果每个工作线程都各自 new 一个 RapidOCR，会重复占几份模型内存，
# 并且多份推理线程一起抢 CPU，电脑容易卡顿。这里按「引擎名 + 参数签名」维护一个进程内
# 引擎池：最多同时保留 2 份引擎实例（可用 2 个选区并行 OCR，其余排队几毫秒），
# 选区暂停/退出只释放自己的使用权，不影响其他选区，也绝不关闭共享引擎。
_POOL_MAX_ENGINES = 2
_pool_guard = threading.Lock()
_pool_entries: dict = {}


class _SharedOCREngine(BaseOCREngine):
    """共享 OCR 引擎的调用句柄：recognize 期间独占一个实例，close 不销毁共享实例。"""

    def __init__(self, pool: "_OCREnginePool"):
        self._pool = pool
        self.name = pool.engine_name
        self.display_name = f"{pool.engine_name}（共享池）"

    def recognize(self, bgr: np.ndarray) -> List[OcrLine]:
        return self._pool.recognize(bgr)

    def close(self) -> None:
        # 共享引擎归进程所有：单个选区/工作线程退出时不能关闭它；程序退出自然释放
        pass


class _OCREnginePool:
    """最多 N 个实例的 OCR 引擎池（按需创建，减少多选区时的内存与 CPU 峰值）。"""

    def __init__(self, engine_name: str, cfg: dict, max_engines: int = _POOL_MAX_ENGINES):
        self.engine_name = engine_name
        self._cfg = dict(cfg)
        self._max = max(1, int(max_engines))
        self._guard = threading.Lock()
        self._sem = threading.Semaphore(self._max)
        self._idle: list = []
        self._created = 0

    def _acquire(self):
        self._sem.acquire()
        with self._guard:
            if self._idle:
                return self._idle.pop()
            if self._created < self._max:
                # 在锁内创建，避免多个线程同时各建一份导致实例超过上限
                try:
                    eng = create_engine(self.engine_name, self._cfg)
                except Exception:
                    self._sem.release()
                    raise
                self._created += 1
                log.info("OCR 共享池创建引擎 %s（%d/%d）",
                         self.engine_name, self._created, self._max)
                return eng
        # 理论上不会走到这里（信号量保证有可用槽位）；兜底等待空闲实例
        eng = create_engine(self.engine_name, self._cfg)
        with self._guard:
            self._created += 1
        return eng

    def _release(self, eng) -> None:
        with self._guard:
            self._idle.append(eng)
        self._sem.release()

    def recognize(self, bgr: np.ndarray) -> List[OcrLine]:
        eng = self._acquire()
        try:
            return eng.recognize(bgr)
        finally:
            self._release(eng)

    def close(self) -> None:
        with self._guard:
            engines = list(self._idle)
            self._idle.clear()
        for eng in engines:
            try:
                eng.close()
            except Exception:
                pass


def shared_engine(engine_name: str, cfg: dict) -> BaseOCREngine:
    """获取按配置共享的 OCR 引擎池句柄（多选区共用，避免重复初始化与 CPU 抢占）。"""
    sig_cfg = {k: v for k, v in (cfg or {}).items() if k != "tesseract_cmd"}
    sig = json.dumps({"engine": engine_name, "cfg": sig_cfg}, sort_keys=True, ensure_ascii=False)
    with _pool_guard:
        entry = _pool_entries.get(sig)
        if entry is None:
            # 配置变了：保留最近 3 个签名即可，避免旧池无限累积
            if len(_pool_entries) >= 3:
                old_key = next(iter(_pool_entries))
                old = _pool_entries.pop(old_key, None)
                if old is not None:
                    old.close()
            entry = _OCREnginePool(engine_name, sig_cfg)
            _pool_entries[sig] = entry
        return _SharedOCREngine(entry)


def probe_engines() -> dict:
    """给设置面板显示各引擎是否可用。"""
    info = {}
    info["rapidocr"] = _probe_import(("rapidocr_onnxruntime", "rapidocr"))
    info["windows"] = _probe_import(("winocr",))
    t = None
    try:
        import pytesseract
        pytesseract.get_tesseract_version()
        t = (True, "已安装")
    except Exception as exc:  # noqa: BLE001
        t = (False, f"不可用：{exc}")
    info["tesseract"] = t
    info["paddle"] = _probe_import(("paddleocr",))
    return info


def _probe_import(modules) -> tuple:
    for m in modules:
        try:
            __import__(m)
            return True, "已安装"
        except Exception:
            continue
    return False, "未安装（pip install 后可用）"


# ---------------------------------------------------------------------
# 行 -> 段落 合并
# ---------------------------------------------------------------------
def _join_text(a: str, b: str) -> str:
    if not a:
        return b
    if a.endswith("-") and not a.endswith("--"):
        return a[:-1] + b
    if re.search(f"[{CJK}]$", a) or re.match(f"[{CJK}]", b):
        return a + b
    return a + " " + b


def _script_kind(text: str) -> str:
    """粗略判断一行以中文为主还是以拉丁字母为主，用于避免把两种文字硬合并。"""
    compact = re.sub(r"\s", "", text)
    if not compact:
        return "latin"
    cjk = len(re.findall(f"[{CJK}]", compact))
    return "cjk" if cjk / len(compact) > 0.3 else "latin"


def group_lines(lines: List[OcrLine]) -> List[OcrBlock]:
    """把同一自然段内的相邻行合并成一个块（顺序扫描，避免整屏糊成一块）。

    判定同一段：下一行紧跟上一次（行间距 < 0.55 倍行高）、水平区间有重叠、
    行高相近、文字体系一致；段与段之间一般会留出更大的空隙。
    """
    if not lines:
        return []
    rows = sorted(lines, key=lambda l: (l.y, l.x))
    blocks: List[OcrBlock] = []
    members: List[OcrLine] = [rows[0]]

    def flush() -> None:
        text = ""
        for m in members:
            text = _join_text(text, m.text.strip())
        x0 = min(m.x for m in members)
        y0 = min(m.y for m in members)
        x1 = max(m.x + m.w for m in members)
        y1 = max(m.y + m.h for m in members)
        blocks.append(OcrBlock(text, x0, y0, x1 - x0, y1 - y0,
                               min(m.conf for m in members)))

    for line in rows[1:]:
        last = members[-1]
        bottom = max(m.y + m.h for m in members)
        block_left = min(m.x for m in members)
        block_right = max(m.x + m.w for m in members)
        gap = line.y - bottom
        tolerance = max(last.h, line.h) * 0.75
        overlap = min(line.x + line.w, block_right) - max(line.x, block_left)
        same_height = (min(line.h, last.h) / max(line.h, last.h, 1)) > 0.62
        same_script = _script_kind(line.text) == _script_kind(members[0].text)
        if -last.h * 0.5 <= gap <= tolerance and same_height and same_script \
                and overlap >= min(line.w, block_right - block_left) * 0.22:
            members.append(line)
        else:
            flush()
            members = [line]
    flush()
    return blocks
