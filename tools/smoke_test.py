"""开发自检脚本：验证 OCR / 翻译 / 绘制链路（不显示悬浮窗）。

用法（在 D:\\ScreenTranslator 下）：
    .venv\\Scripts\\python.exe tools\\smoke_test.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

from PySide6.QtGui import QFont  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import win32util  # noqa: E402
from app.config import Config  # noqa: E402
from app.ocr import create_engine, group_lines  # noqa: E402
from app.overlay import OverlayWindow  # noqa: E402
from app.translate import TranslationService  # noqa: E402

OUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cache")
FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
]


def _font(size: int) -> ImageFont.FreeTypeFont:
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def render_sample() -> Image.Image:
    """模拟一张「底层软件界面」：浅色背景 + 英文标题/正文 + 中文提示。"""
    img = Image.new("RGB", (900, 300), "#F4F6FA")
    d = ImageDraw.Draw(img)
    d.text((40, 28), "Network Settings", font=_font(30), fill="#16202C")
    d.text((40, 100), "Proxy server: 127.0.0.1:7890   Connection timeout: 30 seconds",
           font=_font(20), fill="#16202C")
    d.text((40, 150), "Automatic updates are enabled. Restart the application",
           font=_font(20), fill="#16202C")
    d.text((40, 180), "to apply changes.", font=_font(20), fill="#16202C")
    d.text((40, 230), "保存设置并立即生效", font=_font(22), fill="#2E7D32")
    return img


def main() -> int:
    win32util.enable_dpi_awareness()
    app = QApplication(sys.argv)  # 不显示窗口，只用于绘制校验
    cfg = Config()
    data = cfg.data
    os.makedirs(OUT_DIR, exist_ok=True)

    print("== 显示器 ==")
    for m in win32util.monitors():
        print(f"  {m.device} {m.width}x{m.height} @({m.left},{m.top}) scale={m.scale}")

    # 1) 用 Pillow 造图，验证 OCR
    pil = render_sample()
    pil.save(os.path.join(OUT_DIR, "sample.png"))
    bgr = np.asarray(pil)[:, :, ::-1].copy()

    ocr_cfg = dict(data["ocr"])
    ocr_cfg["source_lang"] = "auto"
    engine = create_engine(ocr_cfg.get("engine", "rapidocr"), ocr_cfg)
    lines = engine.recognize(bgr)
    print(f"== OCR == {len(lines)} 行")
    for l in lines:
        print(f"  [{l.conf:.2f}] ({l.x},{l.y},{l.w},{l.h}) {l.text}")
    blocks = group_lines(lines)
    print(f"== 段落合并 == {len(blocks)} 块")
    for b in blocks:
        print(f"  ({b.x},{b.y},{b.w},{b.h}) {b.text}")

    # 2) 翻译（默认 MyMemory，国内可直连）
    tr_cfg = dict(data["translate"])
    tr_cfg.update({"source_lang": data["language"]["source"],
                   "target_lang": data["language"]["target"]})
    svc = TranslationService(tr_cfg)
    texts = [b.text for b in blocks[:3]] or ["Network Settings"]
    outs = svc.translate(texts)
    print(f"== 翻译 == provider={svc.provider_name}")
    for src, dst in zip(texts, outs):
        print(f"  {src[:44]!r} -> {dst[:44]!r}")
    if svc.last_error:
        print("  last_error:", svc.last_error)

    # 3) 绘制校验：把识别到的真实块 + 译文画进透明窗口
    overlay = OverlayWindow(data)
    overlay._scale = 1.0
    overlay.setGeometry(0, 0, 900, 300)
    overlay.set_blocks([
        {"text": b.text, "translation": t, "x": b.x, "y": b.y, "w": b.w, "h": b.h}
        for b, t in zip(blocks, outs)] or [
        {"text": "Network Settings", "translation": "网络设置", "x": 40, "y": 28, "w": 300, "h": 34},
    ])
    pm = overlay.grab()
    pm.save(os.path.join(OUT_DIR, "overlay_preview.png"))
    print("== 绘制 == cache/overlay_preview.png", pm.size())
    print("字体可用性:", QFont("Microsoft YaHei UI").exactMatch())
    print("SMOKE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
