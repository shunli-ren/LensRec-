"""生成应用图标（assets/app.ico + app.png），供 exe 与快捷方式使用。"""

from __future__ import annotations

import os

from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "assets")


def main() -> None:
    os.makedirs(OUT, exist_ok=True)
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # 渐变底（逐行插值）
    for y in range(size):
        t = y / (size - 1)
        r = int(0x1B + (0x0E - 0x1B) * t)
        g = int(0x6F + (0x3C - 0x6F) * t)
        b = int(0xE0 + (0xA8 - 0xE0) * t)
        d.line([(0, y), (size, y)], fill=(r, g, b, 255))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle([8, 8, size - 8, size - 8], radius=52, fill=255)
    img.putalpha(mask)

    font = None
    for path in (r"C:\Windows\Fonts\msyhbd.ttc", r"C:\Windows\Fonts\msyh.ttc"):
        if os.path.exists(path):
            font = ImageFont.truetype(path, 150)
            break
    if font is None:
        font = ImageFont.load_default()
    text = "译"
    bbox = d.textbbox((0, 0), text, font=font)
    w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    d.text(((size - w) / 2 - bbox[0], (size - h) / 2 - bbox[1] - 6), text,
           font=font, fill=(255, 255, 255, 255))

    img.save(os.path.join(OUT, "app.png"))
    img.save(os.path.join(OUT, "app.ico"), sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
    print("icon written to", OUT)


if __name__ == "__main__":
    main()
