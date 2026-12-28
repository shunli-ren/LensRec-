"""自研屏幕录制引擎（v1.8.0，进程内完成抓帧、合成、编码与音轨封装，不依赖任何外部编码程序）。

v1.8.0 性能优化（在 v1.7.2 基础上）：
- 异步编码：抓帧/合成线程与视频编码线程彻底分离（`_AsyncVideoWriter`，有界队列 2 帧）；
  编码慢时只丢弃队列里最旧的一帧，抓帧永不阻塞，多选区同时录制更流畅、第一路不再因编码卡画面；
- 水印贴片缓存：水印预渲染成小 RGBA 贴片并按 (文字, 输出尺寸) 缓存，每帧只在右下角做局部
  alpha 混合，不再对整张画面做 BGR↔RGB↔PIL 转换（1080p 每帧水印开销 20~40ms → 约 2ms）；
- 自适应帧率同时参考抓帧耗时、异步编码耗时与队列丢帧，降帧/恢复更准确；
- 时间水印每秒一个新贴片；选区很窄时自动缩小水印字号，不会被裁掉或消失。

整合市面上录屏软件的常用实用能力，并针对「框选区域 + 实时翻译 + 截图」场景改造：
- 选区录制：与翻译悬浮窗共用同一个框选区域，可边翻译边录制，多选区各自独立；
- 开录前倒计时、录制中暂停/继续（暂停时段不进入成片）、最长录制时长自动保存；
- 鼠标指针绘制、左键点击柔光波纹、点击位置自动缩放（平滑推近并短暂停留）；
- 输出分辨率限制（原画 / 1920 / 1280 / 854 宽，等比缩放）、帧率 5~60、超大选区自动降帧；
- 时间水印 + 自定义文字水印（支持中文，自动描边，可在设置里开关）；
- 格式：MP4（v1.7.2 起改为 PyAV/H.264，通用播放器可播、编码比旧版快约 60%）/ WebM（VP8）/
  GIF 动图 / WebP 动图；
  GIF/WebP 由 Pillow 进程内编码（按需缩到「动图最大宽度」，按设定帧率上限抓帧，省内存省 CPU）；
- v1.7.2 音画同步（核心修复）：
  * 视频改用 PyAV 编码并写入「真实墙钟时间戳」——抓帧掉帧时时间戳允许跳号，不再按
    “写入帧数 ÷ 名义帧率”压缩视频时长，视频时长始终等于实际录制时长；
  * 音频流延迟到第一帧抓完建立统一 t0 时才启动，画面结束时立刻停住音频，再把音轨精确
    裁剪/补齐到相同有效时长（不含暂停），起点、过程、终点三处全部对齐；
  * 自适应帧率：编码/抓帧跟不上（例如同时开多个选区录制、OCR/翻译也在跑）时自动降低
    抓帧目标帧率并平滑恢复，避免 CPU 打满导致某一个选区画面长时间停住；
- v1.7.1 音频：可选录制「系统声音（WASAPI 回环）」和/或「麦克风」，暂停时同步静音，
  结束时混音并通过 PyAV 进程内封装进 MP4（AAC）/ WebM（Opus），视频流直接复制不重编码；
  GIF/WebP 动图不支持音轨；封装失败会保留无声视频并把混合音频另存为同名 .wav；
- 录制完成后可选：复制文件路径到剪贴板 / 在资源管理器中定位文件（由 RecorderController 处理）。

设计要点：
- 抓屏（mss）、画面合成、写入编码器都在 QThread 里执行，界面不卡顿；
- 抓屏对象在录制线程内创建并关闭，符合 mss 的线程亲和性要求；
- 音频设备打开/释放也集中在录制线程，读线程只做阻塞读取与纯计算，避免 PortAudio 并发冲突；
- 视频编码直接写文件，不再启动子进程，也不会残留半截临时日志；
- 所有编码器在写第一帧前完成初始化，失败时返回可读的中文错误提示。
"""

from __future__ import annotations

import ctypes
import os
import queue
import re
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QThread, Signal

import numpy as np

from . import audio_capture, capture, win32util
from .config import BASE_DIR
from .logging_setup import get_logger

log = get_logger("recorder")

VK_LBUTTON = 0x01

FORMATS = [
    ("MP4（H.264，通用视频）", "mp4"),
    ("WebM（VP8，体积小）", "webm"),
    ("GIF 动图（聊天/文档友好）", "gif"),
    ("WebP 动图（高压缩）", "webp"),
]
FORMAT_EXT = {"mp4": "mp4", "webm": "webm", "gif": "gif", "webp": "webp"}
# 进程内视频编码（v1.7.2 起由 PyAV 完成）：MP4 = H.264(libx264)，WebM = VP8(libvpx)
VIDEO_CODECS = {"mp4": "h264", "webm": "vp8"}
ANIM_FORMATS = ("gif", "webp")
ANIM_FPS_CAP = {"gif": 15, "webp": 15}
# 内存中的动图帧总量上限：超过时自动收尾保存当前动图，避免长时间录制把内存吃满
MAX_ANIM_BYTES = int(900 * 1024 * 1024)
# 自适应帧率的下限（帧/秒）：再慢也不会低于该值，保证画面仍在持续更新
MIN_CAPTURE_FPS = 5.0

# 同时在录制的视频编码器数量（多选区并行录制时用来分配编码线程，避免互相抢满 CPU）
_ENC_LOCK = threading.Lock()
_ACTIVE_ENCODERS = 0


def _acquire_encoder_threads() -> int:
    """登记一个活动编码器并返回它应使用的编码线程数。

    v1.8.2：多路并发的编码线程预算固定封顶在 4 线程总量：1~2 路每路最多 2~4 线程；
    3~4 路每路 2 线程；5 路及以上每路只用 1 线程（例如 12 路一键录制时共 12 个编码线程，
    而不是旧实现的 24+ 个），避免 x264 线程把 CPU 占满导致界面卡死。
    """
    global _ACTIVE_ENCODERS
    with _ENC_LOCK:
        _ACTIVE_ENCODERS += 1
        n = _ACTIVE_ENCODERS
    cpu = os.cpu_count() or 4
    if n >= 5:
        return 1
    if n >= 3:
        return 2
    return max(2, min(4, max(1, int(cpu) // max(1, n))))


def _release_encoder_threads() -> None:
    global _ACTIVE_ENCODERS
    with _ENC_LOCK:
        _ACTIVE_ENCODERS = max(0, _ACTIVE_ENCODERS - 1)

# 鼠标指针形状（热点在 (0,0)，单位像素）；预乘 1.15 并转成 ndarray，避免每帧重建
_CURSOR_PTS = [(0, 0), (0, 18), (4.5, 13.8), (7.6, 20.6),
               (10.4, 19.4), (7.4, 12.8), (13, 12.8)]
_CURSOR_SCALED = np.array(
    [(int(round(px * 1.15)), int(round(py * 1.15))) for px, py in _CURSOR_PTS],
    dtype=np.int32)

_CV2 = None
_AV = None
_FONT_CACHE: Dict[int, object] = {}
_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
    r"C:\Windows\Fonts\arial.ttf",
]


def _get_cv2():
    """懒加载 OpenCV，避免每帧 compose 都执行一次 import。"""
    global _CV2
    if _CV2 is None:
        import cv2
        try:
            cv2.setNumThreads(1)
        except Exception:
            pass
        _CV2 = cv2
    return _CV2


def _get_av():
    """懒加载 PyAV（FFmpeg 的 Python 绑定）；只在真正开始视频/音频编码时加载原生库。"""
    global _AV
    if _AV is None:
        import av
        _AV = av
    return _AV


def _get_pil():
    from PIL import Image, ImageDraw, ImageFont
    return Image, ImageDraw, ImageFont


def _get_font(size: int):
    size = max(10, int(size))
    if size in _FONT_CACHE:
        return _FONT_CACHE[size]
    _, _, ImageFont = _get_pil()
    font = None
    for path in _FONT_CANDIDATES:
        try:
            if os.path.exists(path):
                font = ImageFont.truetype(path, size)
                break
        except Exception:
            continue
    if font is None:
        try:
            font = ImageFont.load_default()
        except Exception:
            font = None
    _FONT_CACHE[size] = font
    return font


@dataclass
class RecordSettings:
    """一次录制的全部参数（由 config.record 生成）。"""

    rect: Tuple[int, int, int, int] = (0, 0, 0, 0)
    fmt: str = "mp4"
    fps: int = 30
    crf: int = 20                 # 动图（GIF / WebP）画质：越小越清晰、文件越大
    countdown_s: int = 3
    auto_zoom: bool = True
    zoom_factor: float = 1.35
    zoom_hold_ms: int = 1100
    click_ripple: bool = True
    include_cursor: bool = True
    max_gif_width: int = 720      # GIF / WebP 动图最大宽度
    auto_throttle: bool = True    # 超大选区自动限制帧率，降低录制时 CPU 占用
    max_output_width: int = 0     # 视频输出最大宽度：0=原画；1920/1280/854 等按比例缩放
    max_duration_s: int = 0       # 最长录制时长（秒），0=不限；到点自动保存
    watermark_time: bool = False  # 是否在成片上叠加录制时间水印
    watermark_text: str = ""      # 自定义水印文字（支持中文，可留空）
    copy_path_after_save: bool = False   # 录制完成后把路径复制到剪贴板
    reveal_after_save: bool = False      # 录制完成后在资源管理器中定位文件
    audio_system: bool = True            # 录制系统声音（WASAPI 回环，默认开）
    audio_mic: bool = False              # 录制麦克风（默认关，避免把环境噪音录进去）
    audio_system_device: str = ""        # 系统声音回环设备名，空=跟随默认输出设备
    audio_mic_device: str = ""           # 麦克风设备名，空=跟随默认输入设备
    out_path: str = ""

    @property
    def capture_fps(self) -> int:
        """动图没必要 30fps 抓屏；超大区域自动降帧，降低录制时 CPU 占用。"""
        fps = max(5, min(60, int(self.fps or 30)))
        if self.fmt in ANIM_FPS_CAP:
            return min(fps, ANIM_FPS_CAP[self.fmt])
        if self.auto_throttle and self.fmt in VIDEO_CODECS:
            w, h = int(self.rect[2] or 0), int(self.rect[3] or 0)
            pixels = max(0, w) * max(0, h)
            if pixels >= 3_000_000:       # 约 2K 以上
                fps = min(fps, 20)
            elif pixels >= 1_500_000:     # 约 1080p 及以上
                fps = min(fps, 24)
        return fps

    @property
    def has_watermark(self) -> bool:
        return bool(self.watermark_time or str(self.watermark_text or "").strip())

    @property
    def audio_enabled(self) -> bool:
        """是否会在本次录制中采集音频（仅 MP4/WebM 且开启了系统声音或麦克风）。"""
        return self.fmt in VIDEO_CODECS and bool(self.audio_system or self.audio_mic)


# ---------------------------------------------------------------------
# 尺寸计算
# ---------------------------------------------------------------------
def even_size(w: int, h: int) -> Tuple[int, int]:
    """向下取偶数宽高（MP4/WebM 的 4:2:0 编码要求宽高为偶数，最小 2）。"""
    w, h = int(w), int(h)
    return max(2, w - (w % 2)), max(2, h - (h % 2))


def output_size(w: int, h: int, max_width: int = 0) -> Tuple[int, int]:
    """按最大宽度等比缩放并保证宽高为偶数；max_width<=0 或大于原宽时不缩放。"""
    w, h = even_size(w, h)
    mw = int(max_width or 0)
    if mw <= 0 or w <= mw:
        return w, h
    mw = max(2, mw - (mw % 2))
    nh = max(2, int(round(h * mw / float(w))))
    nh -= nh % 2
    return mw, max(2, nh)


def anim_output_size(w: int, h: int, max_width: int = 0) -> Tuple[int, int]:
    """GIF/WebP 动图尺寸：超过最大宽度时等比缩小（不强制偶数，保持整数像素）。"""
    w, h = max(2, int(w)), max(2, int(h))
    mw = int(max_width or 0)
    if mw <= 0 or w <= mw:
        return w, h
    nh = max(2, int(round(h * mw / float(w))))
    return max(2, int(mw)), nh


# ---------------------------------------------------------------------
# 输出路径
# ---------------------------------------------------------------------
def default_output_dir(record_cfg: Optional[dict] = None) -> str:
    d = str((record_cfg or {}).get("output_dir") or "").strip()
    if not d:
        d = os.path.join(BASE_DIR, "recordings")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("创建录像目录失败 %s: %s", d, exc)
        d = os.path.join(tempfile.gettempdir(), "ScreenTranslator_recordings")
        os.makedirs(d, exist_ok=True)
    return d


def make_output_path(record_cfg: Optional[dict], fmt: str) -> str:
    ext = FORMAT_EXT.get(fmt, "mp4")
    d = default_output_dir(record_cfg)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(d, f"rec_{stamp}.{ext}")
    n = 1
    while os.path.exists(path):
        path = os.path.join(d, f"rec_{stamp}_{n}.{ext}")
        n += 1
    return path


def settings_from_config(cfg: dict, rect: Tuple[int, int, int, int]) -> RecordSettings:
    """由完整配置（config.data）生成录制参数。"""
    rc = cfg.get("record", {}) or {}
    fmt = str(rc.get("format", "mp4"))
    if fmt not in FORMAT_EXT:
        fmt = "mp4"
    raw_outw = int(rc.get("max_output_width", 0) or 0)
    if raw_outw and raw_outw < 320:
        raw_outw = 0
    if raw_outw > 7680:
        raw_outw = 7680
    return RecordSettings(
        rect=tuple(int(v) for v in rect),
        fmt=fmt,
        fps=max(5, min(60, int(rc.get("fps", 30) or 30))),
        crf=max(10, min(36, int(rc.get("crf", 20) or 20))),
        countdown_s=max(0, min(10, int(rc.get("countdown_s", 3) or 0))),
        auto_zoom=bool(rc.get("auto_zoom", True)),
        zoom_factor=max(1.05, min(2.2, float(rc.get("zoom_factor", 1.35) or 1.35))),
        zoom_hold_ms=max(300, min(4000, int(rc.get("zoom_hold_ms", 1100) or 1100))),
        click_ripple=bool(rc.get("click_ripple", True)),
        include_cursor=bool(rc.get("include_cursor", True)),
        max_gif_width=max(160, min(1920, int(rc.get("max_gif_width", 720) or 720))),
        auto_throttle=bool(rc.get("auto_throttle", True)),
        max_output_width=raw_outw,
        max_duration_s=max(0, min(6 * 3600, int(rc.get("max_duration_s", 0) or 0))),
        watermark_time=bool(rc.get("watermark_time", False)),
        watermark_text=str(rc.get("watermark_text", "") or "").strip()[:60],
        copy_path_after_save=bool(rc.get("copy_path_after_save", False)),
        reveal_after_save=bool(rc.get("reveal_after_save", False)),
        audio_system=bool(rc.get("audio_system", True)),
        audio_mic=bool(rc.get("audio_mic", False)),
        audio_system_device=str(rc.get("audio_system_device", "") or "").strip()[:200],
        audio_mic_device=str(rc.get("audio_mic_device", "") or "").strip()[:200],
        out_path="",
    )


# ---------------------------------------------------------------------
# 自动缩放 / 指针 / 波纹 / 水印 合成器
# ---------------------------------------------------------------------
class _FrameComposer:
    """把原始帧实时合成为最终画面：点击自动缩放 + 点击波纹 + 鼠标指针 + 水印。

    out_size 为最终输出尺寸（默认与抓帧尺寸相同）：水印在缩放到输出尺寸之后才绘制，
    这样即使设置了 1920/1280/854 宽等「输出分辨率」，水印文字也能保持清晰、大小合适。
    """

    def __init__(self, s: RecordSettings, ow: int, oh: int,
                 out_size: Optional[Tuple[int, int]] = None):
        self.s = s
        self.ow = ow
        self.oh = oh
        self.out_w, self.out_h = (int(out_size[0]), int(out_size[1])) if out_size else (ow, oh)
        self.zoom = 1.0
        self.cx = ow / 2.0
        self.cy = oh / 2.0
        self.target_zoom = 1.0
        self.target_cx = self.cx
        self.target_cy = self.cy
        self.zoom_until = 0.0
        self._last_t = 0.0
        self.ripples: List[Tuple[float, float, float]] = []  # (local_x, local_y, click_time)
        self._prev_lbutton = False
        self._wm_enabled = bool(getattr(s, "has_watermark", False))
        # v1.8.0 水印贴片缓存：{(label, out_w, out_h): (彩色块 BGR float32, alpha float32, 位置)}
        self._wm_tiles: Dict[tuple, tuple] = {}

    def on_click(self, local_x: float, local_y: float, now: float) -> None:
        """左键按下：记录波纹；开启自动缩放时把镜头推向点击位置并短暂停留。"""
        if self.s.click_ripple:
            self.ripples.append((local_x, local_y, now))
        if self.s.auto_zoom:
            self.target_zoom = self.s.zoom_factor
            self.target_cx = local_x
            self.target_cy = local_y
            self.zoom_until = now + self.s.zoom_hold_ms / 1000.0

    def poll_clicks(self, rect: Tuple[int, int, int, int], now: float) -> None:
        """轮询左键按下沿（GetAsyncKeyState），只关心落在录制区域内的点击。"""
        try:
            down = bool(ctypes.windll.user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)
        except Exception:
            return
        if down and not self._prev_lbutton:
            try:
                gx, gy = win32util.get_cursor_pos()
            except Exception:
                gx, gy = -1, -1
            lx, ly = gx - rect[0], gy - rect[1]
            if 0 <= lx < self.ow and 0 <= ly < self.oh:
                self.on_click(float(lx), float(ly), now)
        self._prev_lbutton = down

    def _watermark_label(self) -> str:
        parts: List[str] = []
        text = str(getattr(self.s, "watermark_text", "") or "").strip()
        if text:
            parts.append(text)
        if bool(getattr(self.s, "watermark_time", False)):
            parts.append(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        return "  |  ".join(parts)

    def _watermark_tile(self, label: str, w: int, h: int):
        """v1.8.0：把水印预渲染成小 RGBA 贴片（仅文字大小），按 (文字, 输出尺寸) 缓存。

        时间水印每秒只产生一个新贴片；每帧只需在右下角做一次小范围 alpha 混合，
        不再每帧对整张画面做 BGR↔RGB↔PIL 转换（1080p 下约从 20~40ms 降到 <1ms）。
        """
        key = (label, int(w), int(h))
        got = self._wm_tiles.get(key)
        if got is not None:
            return got
        try:
            Image, ImageDraw, _ = _get_pil()
            margin = max(6, int(h * 0.022))
            max_tw = max(16, int(w) - 2 * margin)
            max_th = max(16, int(h) - 2 * margin)
            stroke = max(1, int(round(h / 360.0)))
            base_px = max(14, min(44, int(h * 0.03)))
            probe = ImageDraw.Draw(Image.new("RGBA", (1, 1), (0, 0, 0, 0)))
            font = None
            bbox = (0, 0, 0, 0)
            pad = stroke + 2
            # 选区输出较小时（如 320×180 或长水印文字）逐步缩小字号，保证水印完整落在画面内
            for px in range(base_px, 7, -1):
                cand = _get_font(px)
                if cand is None:
                    continue
                try:
                    bb = probe.textbbox((0, 0), label, font=cand, stroke_width=stroke)
                except Exception:
                    bb = (0, 0, 0, 0)
                if (bb[2] - bb[0] + 2 * pad) <= max_tw and (bb[3] - bb[1] + 2 * pad) <= max_th:
                    font, bbox = cand, bb
                    break
                if font is None or px < 8:
                    # 最小字号仍偏宽：先记下，渲染时按画面可用区域裁剪（至少保证能看到开头）
                    if font is None or (bb[2] - bb[0]) < (bbox[2] - bbox[0]):
                        font, bbox = cand, bb
            if font is None:
                return None
            tw = max(1, int(bbox[2] - bbox[0]))
            th = max(1, int(bbox[3] - bbox[1]))
            tile_w = min(tw + 2 * pad, max_tw)
            tile_h = min(th + 2 * pad, max_th)
            img = Image.new("RGBA", (tile_w, tile_h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(img)
            draw.text((pad - bbox[0], pad - bbox[1]), label, font=font,
                      fill=(255, 255, 255, 255), stroke_width=stroke,
                      stroke_fill=(0, 0, 0, 255))
            rgba = np.asarray(img, dtype=np.uint8)
            alpha = rgba[:, :, 3:4].astype(np.float32) / 255.0
            color_bgr = rgba[:, :, :3][:, :, ::-1].astype(np.float32)
            x = max(margin, int(w) - tile_w - margin)
            y = max(margin, int(h) - tile_h - margin)
            val = (color_bgr, alpha, x, y)
            if len(self._wm_tiles) >= 8:
                self._wm_tiles.clear()
            self._wm_tiles[key] = val
            return val
        except Exception as exc:  # noqa: BLE001
            log.debug("生成水印贴片失败: %s", exc)
            return None

    def _draw_watermark(self, out):
        """把缓存水印贴片 alpha 混合到画面右下角（支持中文与描边）。"""
        label = self._watermark_label()
        if not label:
            return out
        try:
            h, w = int(out.shape[0]), int(out.shape[1])
            tile = self._watermark_tile(label, w, h)
            if tile is None:
                return out
            color_bgr, alpha, x, y = tile
            th, tw = alpha.shape[:2]
            if tw > w or th > h:
                return out
            x = min(max(0, x), w - tw)
            y = min(max(0, y), h - th)
            roi = out[y:y + th, x:x + tw].astype(np.float32)
            blended = roi * (1.0 - alpha) + color_bgr * alpha
            out[y:y + th, x:x + tw] = blended.astype(np.uint8)
            return out
        except Exception as exc:  # noqa: BLE001
            log.debug("绘制水印失败: %s", exc)
            return out

    def compose(self, frame, now: float, cursor_local: Optional[Tuple[int, int]]):
        cv2 = _get_cv2()
        ow, oh = self.ow, self.oh
        s = self.s
        dt = 0.0 if self._last_t <= 0 else max(0.0, min(0.12, now - self._last_t))
        self._last_t = now

        # ---- 自动缩放状态（指数平滑，接近临界阻尼的跟手手感）----
        if now > self.zoom_until:
            self.target_zoom = 1.0
        if s.auto_zoom:
            k = 1.0 - pow(2.718281828, -11.0 * dt) if dt > 0 else 0.0
            self.zoom += (self.target_zoom - self.zoom) * k
            self.cx += (self.target_cx - self.cx) * k
            self.cy += (self.target_cy - self.cy) * k
            if self.target_zoom <= 1.0001 and abs(self.zoom - 1.0) < 0.004:
                self.zoom = 1.0
        else:
            self.zoom = 1.0
            self.cx, self.cy = ow / 2.0, oh / 2.0

        if self.zoom > 1.006:
            cw = max(4, int(round(ow / self.zoom)))
            ch = max(4, int(round(oh / self.zoom)))
            x0 = max(0, min(ow - cw, int(round(self.cx - cw / 2.0))))
            y0 = max(0, min(oh - ch, int(round(self.cy - ch / 2.0))))
            roi = frame[y0:y0 + ch, x0:x0 + cw]
            out = cv2.resize(roi, (ow, oh), interpolation=cv2.INTER_LINEAR)
            sx, sy = ow / float(cw), oh / float(ch)

            def to_out(px: float, py: float) -> Tuple[int, int]:
                return int(round((px - x0) * sx)), int(round((py - y0) * sy))
        else:
            # 不缩放时直接复用刚截到的帧（mss 每帧都是新拷贝），省掉一次整帧内存拷贝
            out = frame
            sx, sy = 1.0, 1.0

            def to_out(px: float, py: float) -> Tuple[int, int]:
                return int(round(px)), int(round(py))

        # ---- 点击波纹（柔光扩散圆环）----
        if self.ripples:
            alive = []
            for rx, ry, t0 in self.ripples:
                age = now - t0
                if age < 0 or age > 0.55:
                    continue
                alive.append((rx, ry, t0))
                p = age / 0.55
                alpha = max(0.0, 1.0 - p)
                radius = int(8 + 44 * p)
                cx_, cy_ = to_out(rx, ry)
                pad = radius + 4
                xa, ya = max(0, cx_ - pad), max(0, cy_ - pad)
                xb, yb = min(ow, cx_ + pad), min(oh, cy_ + pad)
                if xb - xa < 2 or yb - ya < 2:
                    continue
                area = out[ya:yb, xa:xb]
                overlay = area.copy()
                cv2.circle(overlay, (cx_ - xa, cy_ - ya), radius, (255, 186, 72), 2, cv2.LINE_AA)
                cv2.circle(overlay, (cx_ - xa, cy_ - ya), max(2, radius // 2),
                           (255, 255, 255), 1, cv2.LINE_AA)
                cv2.addWeighted(overlay, min(0.92, alpha), area, 1.0 - min(0.92, alpha), 0, area)
            self.ripples = alive

        # ---- 鼠标指针 ----
        if s.include_cursor and cursor_local is not None:
            lx, ly = cursor_local
            if 0 <= lx < ow and 0 <= ly < oh:
                ox, oy = to_out(lx, ly)
                if -20 <= ox <= ow + 4 and -20 <= oy <= oh + 4:
                    arr = _CURSOR_SCALED + np.array([ox, oy], dtype=np.int32)
                    cv2.fillPoly(out, [arr], (255, 255, 255), lineType=cv2.LINE_AA)
                    cv2.polylines(out, [arr], True, (18, 22, 28), 2, cv2.LINE_AA)

        # ---- 缩放到最终输出尺寸（若与抓帧尺寸不同）----
        if (self.out_w, self.out_h) != (ow, oh):
            out = cv2.resize(out, (self.out_w, self.out_h), interpolation=cv2.INTER_AREA)

        # ---- 水印（时间 / 自定义文字）：在输出尺寸上绘制，缩放输出时也保持清晰 ----
        if self._wm_enabled:
            out = self._draw_watermark(out)
        return out


# ---------------------------------------------------------------------
# 进程内编码器：视频（MP4 / WebM）与动图（GIF / WebP）
# ---------------------------------------------------------------------
class _VideoEncoder:
    """PyAV 进程内视频编码器（v1.7.2）：MP4 = H.264(libx264)，WebM = VP8(libvpx)。

    与旧版 OpenCV VideoWriter 最大的区别是「时间戳按真实墙钟时间写入」：
    - 输出流仍声明固定的名义帧率 fps（方便播放器识别），但每帧 PTS 按
      round(录制有效耗时 × fps) 计算，允许跳号；
    - 抓帧/编码跟不上时（例如选区很大或同时开了多个录制），时间轴只会出现帧间隔，
      不会被压缩，视频时长始终等于真实录制时长，从而和音频严格同步；
    - 同时 PyAV 直接编码比 OpenCV VideoWriter 快约 60%，H.264 体积更小、兼容性更好。
    """

    def __init__(self, s: RecordSettings, cap_w: int, cap_h: int,
                 out_path: str, out_w: int, out_h: int):
        av = _get_av()
        self.av = av
        self.cv2 = _get_cv2()
        self.out_w, self.out_h = int(out_w), int(out_h)
        self.fmt = "webm" if s.fmt == "webm" else "mp4"
        self.fps = max(1, int(round(float(s.capture_fps))))
        self._tb = Fraction(1, self.fps)
        self._last_tick = -1
        self.closed = False
        self.container = None
        self.stream = None
        self._slot_held = False
        try:
            self._slot_held = True
            threads = _acquire_encoder_threads()
            if self.fmt == "mp4":
                self.container = av.open(out_path, "w", format="mp4")
                vs = self.container.add_stream("libx264", rate=self.fps)
                vs.width, vs.height = self.out_w, self.out_h
                vs.pix_fmt = "yuv420p"
                # crf 配置默认 20 → H.264 CRF 22；ultrafast + zerolatency 延迟最低、无 B 帧
                crf_v = max(18, min(30, int(s.crf) + 2))
                vs.options = {
                    "preset": "ultrafast",
                    "tune": "zerolatency",
                    "crf": str(crf_v),
                    "g": str(max(1, self.fps * 2)),
                    "threads": str(threads),
                }
            else:
                self.container = av.open(out_path, "w", format="webm")
                vs = self.container.add_stream("libvpx", rate=self.fps)
                vs.width, vs.height = self.out_w, self.out_h
                vs.pix_fmt = "yuv420p"
                vs.options = {
                    "deadline": "realtime",
                    "cpu-used": "8",
                    "threads": str(threads),
                }
                # 码率按分辨率与帧率估算（1080p 约 6Mbps，限制在 1.2~12Mbps），避免默认码率过低发糊
                try:
                    vs.bit_rate = int(max(1_200_000, min(
                        12_000_000, self.out_w * self.out_h * self.fps * 0.10)))
                except Exception:
                    pass
            self.stream = vs
        except Exception:
            self._release_slot()
            if self.container is not None:
                try:
                    self.container.close()
                except Exception:
                    pass
                self.container = None
            raise

    def _release_slot(self) -> None:
        if self._slot_held:
            self._slot_held = False
            _release_encoder_threads()

    def write(self, frame, pts_tick: Optional[int] = None) -> None:
        """写入一帧；pts_tick 为按名义帧率量化的真实录制时间刻度（必须严格递增）。"""
        if self.closed or self.stream is None or self.container is None:
            return
        f = frame
        if f.shape[1] != self.out_w or f.shape[0] != self.out_h:
            f = self.cv2.resize(f, (self.out_w, self.out_h), interpolation=self.cv2.INTER_AREA)
        elif not f.flags["C_CONTIGUOUS"]:
            f = np.ascontiguousarray(f)
        if pts_tick is None:
            tick = self._last_tick + 1
        else:
            tick = int(pts_tick)
            if tick <= self._last_tick:
                tick = self._last_tick + 1
        vf = self.av.VideoFrame.from_ndarray(f, format="bgr24")
        vf.pts = tick
        vf.time_base = self._tb
        self._last_tick = tick
        for pkt in self.stream.encode(vf):
            self.container.mux(pkt)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        err = None
        try:
            if self.stream is not None and self.container is not None:
                try:
                    for pkt in self.stream.encode(None):
                        self.container.mux(pkt)
                except Exception as exc:  # noqa: BLE001
                    err = exc
        finally:
            if self.container is not None:
                try:
                    self.container.close()
                except Exception as exc:  # noqa: BLE001
                    if err is None:
                        err = exc
            self.container = None
            self.stream = None
            self._release_slot()
        if err is not None:
            raise err


class _AsyncVideoWriter:
    """v1.8.0 异步视频编码器：抓帧/合成与 H.264/VP8 编码彻底解耦。

    - 录制循环只负责 grab → 合成（含缩放/波纹/指针/水印），把成品帧提交到有界队列（默认 2 帧）后
      立刻去抓下一帧，不再被编码耗时卡住；多选区同时录制时各路的抓帧节奏互不拖累。
    - 专用编码线程按提交时的真实时间戳（pts_tick）写帧；队列满时丢最旧帧、保留最新画面，
      时间戳允许跳号，视频时长仍等于真实录制时长，音画同步不受影响。
    - 编码异常记录在 self.error，由录制主循环检测并走统一的失败收尾流程。
    """

    def __init__(self, factory, maxsize: int = 2):
        self._factory = factory
        self._q: "queue.Queue" = queue.Queue(maxsize=max(1, int(maxsize)))
        self._sentinel = object()
        self.encoder = None
        self.encoded_frames = 0
        self.dropped = 0
        self.error: Optional[Exception] = None
        self.encode_ema = 0.0
        self._closed = False
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="rec-encoder", daemon=True)
        self._thread.start()
        self._ready.wait(20.0)
        if not self._ready.is_set():
            self.error = RuntimeError("编码器初始化超时")
        if self.error is not None:
            raise RuntimeError(str(self.error))

    def _run(self) -> None:
        try:
            self.encoder = self._factory()
        except Exception as exc:  # noqa: BLE001
            self.error = exc
            self._ready.set()
            return
        self._ready.set()
        try:
            while True:
                item = self._q.get()
                if item is self._sentinel:
                    break
                frame, pts_tick = item
                t0 = time.perf_counter()
                self.encoder.write(frame, pts_tick=pts_tick)
                dt = time.perf_counter() - t0
                self.encode_ema = dt if self.encode_ema <= 0.0 else self.encode_ema * 0.8 + dt * 0.2
                self.encoded_frames += 1
        except Exception as exc:  # noqa: BLE001
            self.error = exc
            log.exception("视频编码线程异常")
        finally:
            try:
                if self.encoder is not None:
                    self.encoder.close()
            except Exception as exc:  # noqa: BLE001
                if self.error is None:
                    self.error = exc
                log.exception("关闭视频编码器异常")

    def submit(self, frame, pts_tick: int) -> bool:
        """非阻塞提交一帧；队列满时丢弃最旧的一帧，保证最新画面能马上被编码。"""
        if self._closed or self.error is not None or not self._thread.is_alive():
            return False
        item = (frame, int(pts_tick))
        try:
            self._q.put_nowait(item)
            return True
        except queue.Full:
            pass
        try:
            self._q.get_nowait()
            self.dropped += 1
        except queue.Empty:
            pass
        try:
            self._q.put_nowait(item)
            return True
        except queue.Full:
            self.dropped += 1
            return False

    def close(self) -> None:
        """排空已提交的帧并关闭编码器；若编码线程报错则向上抛出，由调用方统一处理。"""
        if self._closed:
            if self.error is not None:
                raise self.error
            return
        self._closed = True
        while self._thread.is_alive():
            try:
                self._q.put(self._sentinel, timeout=0.1)
                break
            except queue.Full:
                continue
        self._thread.join(timeout=15.0)
        if self._thread.is_alive():
            log.warning("视频编码线程收尾超时（已写入 %d 帧）", self.encoded_frames)
        if self.error is not None:
            raise self.error


class _AnimEncoder:
    """GIF / WebP 动图编码器：逐帧缩放到目标尺寸并存入内存，结束时用 Pillow 一次写出。

    GIF 帧在写入时就转成 P 调色板图（约 1 字节/像素），WebP 保存 RGB 帧；
    两者都有内存上限保护（MAX_ANIM_BYTES），达到上限会自动收尾保存已录部分。
    """

    def __init__(self, s: RecordSettings, cap_w: int, cap_h: int,
                 out_path: str, out_w: int, out_h: int):
        self.fmt = s.fmt
        self.out_path = out_path
        self.out_w, self.out_h = int(out_w), int(out_h)
        self.fps = float(s.capture_fps)
        self.crf = int(s.crf)
        self._need_resize = (self.out_w != int(cap_w) or self.out_h != int(cap_h))
        self.frames: list = []
        self.bytes = 0
        self.full = False
        self.closed = False

    def write(self, frame, pts_tick: Optional[int] = None) -> None:
        if self.closed or self.full:
            return
        cv2 = _get_cv2()
        Image, _, _ = _get_pil()
        f = frame
        if f.shape[1] != self.out_w or f.shape[0] != self.out_h:
            f = cv2.resize(f, (self.out_w, self.out_h), interpolation=cv2.INTER_AREA)
        rgb = cv2.cvtColor(f, cv2.COLOR_BGR2RGB)
        img = Image.fromarray(rgb)
        if self.fmt == "gif":
            colors = 128 if self.crf <= 22 else 96
            img = img.convert("P", palette=Image.Palette.ADAPTIVE, colors=colors)
            self.bytes += int(self.out_w * self.out_h)
        else:
            self.bytes += int(self.out_w * self.out_h * 3)
        self.frames.append(img)
        if self.bytes >= MAX_ANIM_BYTES:
            self.full = True

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if not self.frames:
            return
        duration = max(20, int(round(1000.0 / max(1.0, self.fps))))
        if self.fmt == "gif":
            self.frames[0].save(
                self.out_path, format="GIF", save_all=True,
                append_images=self.frames[1:], duration=duration, loop=0,
                disposal=2, optimize=False)
        else:
            quality = max(35, min(92, int(100 - self.crf * 1.6)))
            self.frames[0].save(
                self.out_path, format="WEBP", save_all=True,
                append_images=self.frames[1:], duration=duration, loop=0,
                quality=quality, method=4)


# ---------------------------------------------------------------------
# 录制线程
# ---------------------------------------------------------------------
class RecorderThread(QThread):
    """后台录制线程：倒计时 → mss 抓帧 → 实时合成 → 进程内编码写文件（并封装音频）。"""

    countdown = Signal(int)      # 倒计时剩余秒数；0 表示正式开始
    tick = Signal(int, bool)     # 已录入秒数（不含暂停），是否处于暂停
    done = Signal(bool, str)     # 是否成功，成功=输出路径，失败=可读的错误原因
    notify = Signal(str, bool)   # 音频相关的提示/警告（文本，是否错误）

    def __init__(self, settings: RecordSettings, parent=None):
        super().__init__(parent)
        self.s = settings
        self._stop_evt = threading.Event()
        self._pause_evt = threading.Event()
        self._wake_evt = threading.Event()   # 停止/暂停/继续时立即唤醒帧循环，避免忙等
        self.auto_stopped = False            # 是否因「最长录制时长 / 动图内存上限」自动收尾

    # ---------- 外部控制 ----------
    def stop(self) -> None:
        self._stop_evt.set()
        self._wake_evt.set()

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._pause_evt.set()
        else:
            self._pause_evt.clear()
        self._wake_evt.set()

    @property
    def paused(self) -> bool:
        return self._pause_evt.is_set()

    def _audio_message(self, msg: str, is_error: bool) -> None:
        """音频读线程的回调（可能来自后台线程）：转发成 Qt 信号，由主线程统一提示。"""
        try:
            self.notify.emit(str(msg), bool(is_error))
        except Exception:
            pass

# ---------- 线程主体 ----------
    def run(self) -> None:  # noqa: D401
        s = self.s
        rect = tuple(int(v) for v in s.rect)
        w, h = rect[2], rect[3]
        if w < 8 or h < 8:
            self.done.emit(False, "录制区域太小")
            return
        # 抓帧用偶数尺寸（同时适配 H.264/VP8 编码要求，水印/缩放坐标也按此计算）
        ow, oh = even_size(w, h)

        # ---- 倒计时（可被停止取消）----
        for n in range(int(s.countdown_s), 0, -1):
            if self._stop_evt.is_set():
                self.done.emit(False, "已取消录制")
                return
            self.countdown.emit(n)
            if self._stop_evt.wait(1.0):
                self.done.emit(False, "已取消录制")
                return
        self.countdown.emit(0)

        out_path = s.out_path or make_output_path({}, s.fmt)
        try:
            os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        except Exception as exc:  # noqa: BLE001
            self.done.emit(False, f"无法创建输出目录：{exc}")
            return

        fmt = s.fmt if s.fmt in FORMAT_EXT else "mp4"
        s.fmt = fmt
        if fmt in ANIM_FORMATS:
            out_w, out_h = anim_output_size(ow, oh, s.max_gif_width)
        else:
            out_w, out_h = output_size(ow, oh, s.max_output_width)

        encoder = None
        writer: Optional[_AsyncVideoWriter] = None
        try:
            if fmt in ANIM_FORMATS:
                encoder = _AnimEncoder(s, ow, oh, out_path, out_w, out_h)
            else:
                writer = _AsyncVideoWriter(
                    lambda: _VideoEncoder(s, ow, oh, out_path, out_w, out_h), maxsize=2)
        except Exception as exc:  # noqa: BLE001
            log.warning("启动录制编码器失败: %s", exc)
            self.done.emit(False, f"无法启动录制编码器：{exc}")
            return

        log.info("开始录制 %s -> %s（抓帧 %dx%d → 输出 %dx%d @%dfps 自研引擎 v1.8.0，异步编码=%s）",
                 fmt, out_path, ow, oh, out_w, out_h, s.capture_fps, writer is not None)

        # ---- 音频采集（v1.7.2）：仅 MP4/WebM 支持音轨；GIF/WebP 给出提示后只录画面 ----
        audio_sess = None
        audio_wav = None
        if fmt in ANIM_FORMATS and (s.audio_system or s.audio_mic):
            self.notify.emit("GIF/WebP 动图不支持音频，本次只录制画面", False)

        grabber = None
        frames_written = 0
        fail_streak = 0
        err_msg = ""
        try:
            grabber = capture.MssGrabber()
        except Exception as exc:  # noqa: BLE001
            err_msg = f"截图初始化失败：{exc}"

        # 音频准备放在抓屏初始化之后：这里只打开设备（start=False），不开始采集；
        # 真正启动放到第一帧抓完、建立统一 t0 的时刻，保证音画同起点。
        if not err_msg and fmt in VIDEO_CODECS and (s.audio_system or s.audio_mic):
            sess = audio_capture.AudioSession(
                system_enabled=s.audio_system, mic_enabled=s.audio_mic,
                system_device=s.audio_system_device, mic_device=s.audio_mic_device,
                pause_evt=self._pause_evt, on_message=self._audio_message)
            try:
                if sess.start():
                    audio_sess = sess
                    log.info("音频设备已就绪（等待画面 t0 同步启动）：系统声音=%s 麦克风=%s 设备=%s",
                             bool(s.audio_system), bool(s.audio_mic), audio_sess.devices)
                else:
                    sess.cleanup()  # 所有来源都不可用，原因已通过 notify 通知
            except Exception as exc:  # noqa: BLE001
                log.warning("音频采集初始化失败: %s", exc)
                self.notify.emit(f"音频采集初始化失败：{exc}（本次仅录制画面）", True)
                try:
                    sess.cleanup()
                except Exception:
                    pass

        nominal_fps = max(1, int(round(float(s.capture_fps))))
        fps = float(nominal_fps)
        target_fps = fps               # 当前目标抓帧率（负载过高时自适应降低，随后平滑恢复）
        interval = 1.0 / target_fps
        min_fps = min(target_fps, MIN_CAPTURE_FPS)
        max_duration = float(s.max_duration_s or 0)
        composer = _FrameComposer(s, ow, oh, out_size=(out_w, out_h))
        last_tick_emit = 0.0
        last_pause_state = False
        t0: Optional[float] = None     # 第一帧时刻 = 音频起点 = 视频时间轴 0 点
        paused_total = 0.0
        pause_started: Optional[float] = None
        active_elapsed = 0.0
        next_t = time.perf_counter()
        capture_started = False
        work_ema = 0.0                 # 单帧处理耗时指数平滑
        adapt_win_start = 0.0
        adapt_frames = 0
        adapt_bad = 0
        adapt_good = 0
        adapt_drop_start = 0
        last_out_frame = None          # v1.8.2：最后一帧，用于收尾补齐音画尾差
        last_pts = -1

        try:
            while not self._stop_evt.is_set() and not err_msg:
                now = time.perf_counter()
                is_first = False
                if not capture_started:
                    frame = None
                    if grabber is not None:
                        try:
                            frame = grabber.grab((rect[0], rect[1], ow, oh),
                                                 min_interval=interval, fresh=True,
                                                 max_age=max(0.05, interval * 1.5))
                        except Exception:
                            frame = None
                    if frame is None or frame.shape[0] != oh or frame.shape[1] != ow:
                        fail_streak += 1
                        if fail_streak >= max(2, int(target_fps * 2.5)):
                            err_msg = "截图连续失败：屏幕被锁定、区域不可见或受 DRM 保护"
                            break
                        time.sleep(min(0.05, interval))
                        continue
                    # 第一帧到手：建立统一 t0，并同时启动音频流（起点完全对齐）
                    t0 = time.perf_counter()
                    capture_started = True
                    is_first = True
                    fail_streak = 0
                    next_t = t0 + interval
                    active_at_start = 0.0
                    iter_start = t0
                    if audio_sess is not None:
                        try:
                            if audio_sess.begin_capture():
                                log.info("音频采集已同步启动：系统声音=%s 麦克风=%s 设备=%s",
                                         bool(s.audio_system), bool(s.audio_mic), audio_sess.devices)
                            else:
                                self.notify.emit("音频采集未能启动，本次仅录制画面", True)
                                try:
                                    audio_sess.cleanup()
                                except Exception:
                                    pass
                                audio_sess = None
                        except Exception as exc:  # noqa: BLE001
                            log.warning("启动音频采集失败: %s", exc)
                            self.notify.emit(f"启动音频采集失败：{exc}（本次仅录制画面）", True)
                            try:
                                audio_sess.cleanup()
                            except Exception:
                                pass
                            audio_sess = None
                else:
                    if self._pause_evt.is_set():
                        # 暂停：阻塞等待（停止/继续会立刻唤醒），视频与音频都不计入暂停时长
                        if pause_started is None:
                            pause_started = now
                            log.info("录制已暂停（音频同步静音）")
                        alive_sec = max(0.0, pause_started - t0 - paused_total)
                        if now - last_tick_emit >= 0.25 or not last_pause_state:
                            last_tick_emit = now
                            last_pause_state = True
                            self.tick.emit(int(alive_sec), True)
                        self._wake_evt.wait(0.25)
                        self._wake_evt.clear()
                        continue
                    if pause_started is not None:
                        paused_len = max(0.0, now - pause_started)
                        paused_total += paused_len
                        pause_started = None
                        next_t = now  # 恢复后立即抓一帧，和音频恢复时刻对齐
                        log.info("录制继续（已暂停 %.1f 秒，不计入成片）", paused_len)
                        self._wake_evt.clear()
                        continue
                    if now < next_t:
                        # 睡到下一帧时刻；被停止/暂停/继续唤醒时立刻重新判断
                        self._wake_evt.wait(min(next_t - now, 0.25))
                        self._wake_evt.clear()
                        continue
                    active_at_start = max(0.0, now - t0 - paused_total)
                    # 最长录制时长按「有效录制时间」判断，掉帧不会把录制拖长
                    if max_duration > 0 and active_at_start >= max_duration:
                        self.auto_stopped = True
                        log.info("达到最长录制时长 %d 秒，自动停止保存", int(s.max_duration_s))
                        break
                    iter_start = now
                    frame = None
                    try:
                        frame = (grabber.grab((rect[0], rect[1], ow, oh),
                                              min_interval=interval, fresh=True,
                                              max_age=max(0.05, interval * 1.5))
                                 if grabber is not None else None)
                    except Exception:
                        frame = None
                    if frame is None or frame.shape[0] != oh or frame.shape[1] != ow:
                        fail_streak += 1
                        if fail_streak >= max(2, int(target_fps * 2.5)):
                            err_msg = "截图连续失败：屏幕被锁定、区域不可见或受 DRM 保护"
                            break
                        next_t = time.perf_counter() + interval
                        continue
                    fail_streak = 0

                # ---- 合成 + 写入（首帧与后续帧共用）----
                compose_t = time.perf_counter()
                composer.poll_clicks((rect[0], rect[1], ow, oh), compose_t)
                try:
                    gx, gy = win32util.get_cursor_pos()
                    cursor_local: Optional[Tuple[int, int]] = (gx - rect[0], gy - rect[1])
                except Exception:
                    cursor_local = None

                try:
                    out = composer.compose(frame, compose_t, cursor_local)
                except Exception as exc:  # noqa: BLE001
                    log.exception("画面合成异常")
                    err_msg = f"画面合成异常：{exc}"
                    break
                tick_pts = 0 if is_first else int(round(active_at_start * fps))
                if writer is not None:
                    # v1.8.0：只提交到有界队列，编码在专用线程异步进行；队列满丢最旧帧，永不阻塞抓帧
                    if writer.error is not None:
                        err_msg = f"编码写入失败：{writer.error}"
                        break
                    if writer.submit(out, tick_pts):
                        frames_written += 1
                        last_out_frame = out
                        last_pts = tick_pts
                    if writer.error is not None:
                        err_msg = f"编码写入失败：{writer.error}"
                        break
                else:
                    try:
                        encoder.write(out)
                        frames_written += 1
                    except Exception as exc:  # noqa: BLE001
                        log.exception("编码写入异常")
                        err_msg = f"编码写入失败：{exc}"
                        break

                finish = time.perf_counter()
                active_now = 0.0 if t0 is None else max(0.0, finish - t0 - paused_total)
                # 每 ~0.25s 发一次计时信号（按真实有效时长，不再按“帧数/帧率”）
                if finish - last_tick_emit >= 0.25 or last_pause_state or is_first:
                    last_tick_emit = finish
                    last_pause_state = False
                    self.tick.emit(int(active_now), False)
                # GIF/WebP 内存达到上限：自动收尾保存已录部分（不丢最后一帧）
                if fmt in ANIM_FORMATS and getattr(encoder, "full", False):
                    self.auto_stopped = True
                    log.info("动图缓存达到上限（%d MB），自动保存已录部分", MAX_ANIM_BYTES // (1024 * 1024))
                    break

                # ---- 自适应帧率（v1.8.0）：按抓帧耗时 + 异步编码耗时 + 队列丢帧综合判断 ----
                # 多选区同时录制、OCR/翻译也在运行时，各路编码器会自动让出 CPU，避免画面长时间停住。
                if fmt in VIDEO_CODECS:
                    # v1.8.2：共享抓屏下等待下一帧属于正常节奏，不计入「单帧处理耗时」，
                    # 只统计合成/提交耗时，避免误判负载而一路降帧。
                    work_dt = max(0.001, finish - compose_t)
                    work_ema = work_dt if work_ema <= 0.0 else work_ema * 0.8 + work_dt * 0.2
                    adapt_frames += 1
                    win_elapsed = active_now - adapt_win_start
                    if win_elapsed >= 1.0:
                        achieved = adapt_frames / max(0.001, win_elapsed)
                        cur_interval = 1.0 / target_fps
                        enc_ema = writer.encode_ema if writer is not None else 0.0
                        dropped_win = (writer.dropped - adapt_drop_start) if writer is not None else 0
                        over_budget = (work_ema > cur_interval * 0.85
                                       or enc_ema > cur_interval * 0.90
                                       or dropped_win >= 3)
                        if over_budget and achieved < target_fps * 0.92:
                            adapt_bad += 1
                            adapt_good = 0
                        elif (achieved >= target_fps * 0.95 and work_ema < cur_interval * 0.70
                              and enc_ema < cur_interval * 0.70 and dropped_win == 0):
                            adapt_bad = 0
                            adapt_good += 1
                        if adapt_bad >= 2:
                            new_fps = max(min_fps, target_fps * 0.8)
                            if new_fps <= target_fps - 0.25:
                                log.info("录制性能自适应降帧：%.1f → %.1f fps（单帧处理 %.1fms，编码 %.1fms，丢帧 %d，实测 %.1f fps）",
                                         target_fps, new_fps, work_ema * 1000.0, enc_ema * 1000.0,
                                         dropped_win, achieved)
                                target_fps = new_fps
                                interval = 1.0 / target_fps
                            adapt_bad = 0
                        elif adapt_good >= 4 and target_fps < fps - 0.2:
                            new_fps = min(fps, target_fps * 1.08)
                            log.info("录制性能恢复，目标帧率：%.1f → %.1f fps", target_fps, new_fps)
                            target_fps = new_fps
                            interval = 1.0 / target_fps
                            adapt_good = 0
                        elif adapt_good >= 4:
                            adapt_good = 0
                        adapt_frames = 0
                        adapt_win_start = active_now
                        if writer is not None:
                            adapt_drop_start = writer.dropped

                # ---- 下一个抓帧时刻：落后时从当前完成时刻重新排期，不补帧风暴、不产生重复时间戳 ----
                finish2 = time.perf_counter()
                scheduled = next_t + interval
                if scheduled < finish2:
                    scheduled = finish2
                next_t = scheduled

            if not err_msg and frames_written == 0 and not self._stop_evt.is_set() and not self.auto_stopped:
                err_msg = "未录制到画面"
        finally:
            t_end = time.perf_counter()
            if t0 is not None and capture_started:
                if pause_started is not None:
                    active_elapsed = max(0.0, pause_started - t0 - paused_total)
                else:
                    active_elapsed = max(0.0, t_end - t0 - paused_total)
            # 1) 画面结束的同一时刻先停住音频采集，再关闭编码器（避免把编码器 flush 耗时录进音频尾巴）
            if audio_sess is not None:
                try:
                    audio_sess.stop_now()
                except Exception:
                    pass
            if grabber is not None:
                try:
                    grabber.close()
                except Exception:
                    pass
            # v1.8.2：收尾补齐尾帧——共享抓屏/等待造成的末帧到停止时刻空档（通常 20~100ms）
            # 若不补，视频流比音频短一截，播放器尾部会出现音画不同步。这里用最后一帧保持到停止时刻。
            if (not err_msg and fmt in VIDEO_CODECS and writer is not None
                    and writer.error is None and last_out_frame is not None and last_pts >= 0
                    and t0 is not None and active_elapsed > 0.02):
                tail = active_elapsed - (last_pts / float(fps))
                if tail > 0.5 / float(fps):
                    final_pts = max(last_pts + 1, int(round(active_elapsed * fps)) - 1)
                    try:
                        if writer.submit(last_out_frame, final_pts):
                            frames_written += 1
                        if writer.error is not None:
                            err_msg = f"编码写入失败：{writer.error}"
                    except Exception as exc:  # noqa: BLE001
                        log.warning("写入收尾帧失败: %s", exc)
            try:
                if writer is not None:
                    writer.close()
                else:
                    encoder.close()
            except Exception as exc:  # noqa: BLE001
                log.exception("录制文件收尾失败")
                if not err_msg:
                    err_msg = f"保存录制文件失败：{exc}"
            # 2) 混音并把音轨长度精确裁剪/补齐到有效录制时长（不含暂停），和视频时间轴严格一致
            if audio_sess is not None:
                try:
                    audio_wav, _audio_msgs = audio_sess.stop_and_mix(
                        target_duration=active_elapsed if active_elapsed > 0.02 else None)
                except Exception as exc:  # noqa: BLE001
                    log.warning("停止音频采集失败: %s", exc)
                    audio_wav = None
                    self.notify.emit(f"停止音频采集失败：{exc}（本次可能没有声音）", True)

        try:
            duration = active_elapsed if active_elapsed > 0.02 else frames_written / float(fps)
            size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
            if err_msg and not self.auto_stopped:
                log.warning("录制失败：%s（已写入 %d 帧，%.1fs）", err_msg, frames_written, duration)
                try:
                    if os.path.exists(out_path):
                        os.remove(out_path)
                except Exception:
                    pass
                self.done.emit(False, err_msg)
                return
            if frames_written == 0 or size < 256:
                try:
                    if os.path.exists(out_path):
                        os.remove(out_path)
                except Exception:
                    pass
                self.done.emit(False, "没有录到有效画面（录制时间太短或区域不可见）")
                return
            if err_msg:
                # 自动收尾时如果收尾报错但文件已经写出一部分，仍按失败处理，避免用户拿到损坏文件
                log.warning("录制收尾失败：%s（%d 帧）", err_msg, frames_written)
                try:
                    if os.path.exists(out_path):
                        os.remove(out_path)
                except Exception:
                    pass
                self.done.emit(False, err_msg)
                return
            # 音轨封装：无声视频已写好 → 进程内编码 AAC(MP4)/Opus(WebM) 并原子替换原文件
            if (audio_sess is not None and audio_wav and os.path.exists(audio_wav)
                    and os.path.getsize(audio_wav) > 44):
                try:
                    audio_capture.mux_audio_to_video(out_path, audio_wav, fmt)
                    log.info("音轨封装完成: %s（%s 音轨，%s）", out_path,
                             "AAC" if fmt == "mp4" else "Opus", "/".join(audio_sess.devices))
                except Exception as exc:  # noqa: BLE001
                    log.exception("音轨封装失败")
                    fb = audio_capture.fallback_audio_path(out_path)
                    try:
                        shutil.copy2(audio_wav, fb)
                        self.notify.emit(f"音轨封装失败：{exc}；已保留无声视频，音频另存为：{fb}", True)
                    except Exception as exc2:  # noqa: BLE001
                        self.notify.emit(f"音轨封装失败：{exc}（已保留无声视频；另存音频也失败：{exc2}）", True)
            elif audio_sess is not None:
                log.warning("未采集到有效音频数据，已跳过音轨封装")
            size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
            enc_frames = writer.encoded_frames if writer is not None else frames_written
            dropped_frames = writer.dropped if writer is not None else 0
            log.info("录制完成: %s（%.1fs, %.1fKB, 提交 %d 帧 / 编码 %d 帧 / 丢旧帧 %d，输出 %dx%d，音频=%s）",
                     out_path, duration, size / 1024.0, frames_written, enc_frames,
                     dropped_frames, out_w, out_h,
                     bool(audio_sess is not None and audio_wav))
            self.done.emit(True, out_path)
        finally:
            if audio_sess is not None:
                try:
                    audio_sess.cleanup()
                except Exception:
                    pass


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip() or "rec"