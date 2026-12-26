"""截图翻译成图（Tools3000 的 1:1 in-place screenshot translation 精简版）。

流程：框选区域 → mss 抓图 → 本地 OCR → 翻译 → 按每个文字块在原图上的位置/大小自适应
绘制译文（自动换行、字号缩放、描边/半透明底框）→ 保存 PNG / 复制到剪贴板 / 钉在桌面预览。
全部在 QThread 中执行，不阻塞界面。
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import List, Optional, Tuple

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt, QThread, Signal
from PySide6.QtGui import (QColor, QFont, QFontMetricsF, QGuiApplication, QImage,
                           QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import (QCheckBox, QDialog, QFileDialog, QHBoxLayout, QLabel,
                               QMessageBox, QPushButton, QVBoxLayout)

from . import capture, ocr
from .config import BASE_DIR
from .logging_setup import get_logger
from .translate import TranslationService

log = get_logger("snapshot")

SNAPSHOT_DIR = os.path.join(BASE_DIR, "snapshots")

TOKEN_RE = re.compile(r"[A-Za-z0-9_@#$%^&*()\[\]{}<>+\-=/\\.,:;!?'\"|~`]+|\s+|.")
_NUM_WS = re.compile(r"(?<=\d)\s*([.:])\s*(?=\d)")


def _tidy(text: str) -> str:
    s = (text or "").strip()
    s = _NUM_WS.sub(r"\1", s)
    return re.sub(r"[ \t]{2,}", " ", s)


def wrap_text(text: str, fm: QFontMetricsF, max_w: float) -> List[str]:
    """中英混排换行：CJK 按字断行，拉丁按词断行，超长 token 按字符硬切。"""
    lines: List[str] = []
    cur = ""
    for token in TOKEN_RE.findall(text.replace("\r", "\n")):
        if token == "\n":
            lines.append(cur.strip())
            cur = ""
            continue
        if token.isspace():
            if cur and not cur.endswith(" "):
                cur += " "
            continue
        cand = cur + token
        if fm.horizontalAdvance(cand) <= max_w:
            cur = cand
            continue
        if cur.strip():
            lines.append(cur.rstrip())
            cur = ""
        if fm.horizontalAdvance(token) <= max_w:
            cur = token
        else:
            for ch in token:
                if fm.horizontalAdvance(cur + ch) > max_w and cur:
                    lines.append(cur)
                    cur = ch
                else:
                    cur += ch
    if cur.strip():
        lines.append(cur.strip())
    return lines or [text.strip()]


def _fit_font(text: str, box_w: float, box_h: float, family: str, max_px: int,
              min_px: int) -> Tuple[QFont, List[str], float]:
    """在给定框内找能完整放下的最大字号。"""
    min_px = max(6, int(min_px))
    size = max(min_px, int(max_px))
    while size >= min_px:
        font = QFont(family)
        font.setPixelSize(size)
        fm = QFontMetricsF(font)
        lines = wrap_text(text, fm, max(6.0, box_w))
        line_h = fm.height() * 1.12
        if len(lines) * line_h <= max(8.0, box_h) and all(
                fm.horizontalAdvance(l) <= max(6.0, box_w) for l in lines):
            return font, lines, line_h
        size -= 1
    font = QFont(family)
    font.setPixelSize(min_px)
    fm = QFontMetricsF(font)
    lines = wrap_text(text, fm, max(6.0, box_w))
    line_h = fm.height() * 1.12
    max_lines = max(1, int(max(8.0, box_h) // line_h))
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        while last and fm.horizontalAdvance(last + "…") > box_w:
            last = last[:-1]
        lines[-1] = last + "…"
    return font, lines, line_h


def compose_translated_image(frame_bgr: np.ndarray, blocks: List[dict],
                             display_cfg: Optional[dict] = None) -> QImage:
    """把译文块按原坐标绘制到截图上，返回 QImage（不依赖 Qt 界面，可单元测试）。"""
    display_cfg = display_cfg or {}
    h, w = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
    rgb = np.ascontiguousarray(frame_bgr[:, :, ::-1])
    img = QImage(rgb.data, w, h, 3 * w, QImage.Format.Format_RGB888).copy()

    p = QPainter(img)
    p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)

    family = str(display_cfg.get("font_family", "Microsoft YaHei UI") or "Microsoft YaHei UI")
    font_scale = float(display_cfg.get("font_scale", 1.0) or 1.0)
    mode = str(display_cfg.get("mode", "translation"))
    bg = QColor(str(display_cfg.get("bg_color", "#0E1216") or "#0E1216"))
    bg.setAlpha(max(130, int(display_cfg.get("bg_alpha", 235) or 235)))
    text_color = QColor(str(display_cfg.get("text_color", "#FFFFFF") or "#FFFFFF"))
    outline = bool(display_cfg.get("outline", True))
    outline_color = QColor(str(display_cfg.get("outline_color", "#000000") or "#000000"))
    min_px = int(display_cfg.get("min_font_px", 10) or 10)
    max_font_cfg = int(display_cfg.get("max_font_px", 40) or 40)

    for blk in blocks:
        text = (blk.get("translation") or "").strip()
        if not text:
            continue
        x, y = int(blk.get("x", 0)), int(blk.get("y", 0))
        bw, bh = int(blk.get("w", 0)), int(blk.get("h", 0))
        if bw < 6 or bh < 6:
            continue
        rect = QRectF(x, y, bw, bh)

        # 背景略微外扩一点，盖住原文边缘
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(rect.adjusted(-2, -1, 2, 1), 3, 3)

        show_original = mode == "both" and bh > 26
        if show_original:
            orig_h = bh * 0.32
            trans_rect = QRectF(x, y + orig_h, bw, bh - orig_h)
        else:
            trans_rect = rect

        pad_x, pad_y = 3.0, 1.5
        inner_w = max(6.0, trans_rect.width() - pad_x * 2)
        inner_h = max(8.0, trans_rect.height() - pad_y * 2)
        max_px = int(max(8, int(bh * (0.86 if not show_original else 0.62)) * font_scale))
        max_px = min(max_px, max(min_px, max_font_cfg * 2))
        font, lines, line_h = _fit_font(text, inner_w, inner_h, family, max_px, min_px)

        ty = trans_rect.y() + pad_y + line_h * 0.82
        for line in lines:
            path = QPainterPath()
            path.addText(QPointF(trans_rect.x() + pad_x, ty), font, line)
            if outline:
                p.setPen(QPen(outline_color, max(1.2, font.pixelSize() / 18.0)))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawPath(path)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(text_color)
            p.drawPath(path)
            ty += line_h

        if show_original:
            small = QFont(font)
            small.setPixelSize(max(7, int(font.pixelSize() * 0.62)))
            fm = QFontMetricsF(small)
            dim = QColor(text_color)
            dim.setAlpha(150)
            p.setFont(small)
            p.setPen(dim)
            orig_text = fm.elidedText((blk.get("text") or "").replace("\n", " "),
                                      Qt.TextElideMode.ElideRight, max(6.0, bw - pad_x * 2))
            p.drawText(QRectF(x + pad_x, y + 1, bw - pad_x * 2, orig_h),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, orig_text)
    p.end()
    return img


class SnapshotThread(QThread):
    """后台完成：抓图 → OCR → 翻译 → 合成译文图 → 保存 PNG。"""

    done = Signal(bool, str, object)   # ok, 消息/路径, QImage 或 None

    def __init__(self, cfg: dict, rect: Tuple[int, int, int, int], parent=None):
        super().__init__(parent)
        self._cfg = cfg
        self._rect = tuple(int(v) for v in rect)

    def run(self) -> None:  # noqa: D401
        try:
            rect = self._rect
            log.info("截图翻译成图：区域 %s", rect)
            grabber = capture.MssGrabber()
            try:
                frame = grabber.grab(rect)
            finally:
                try:
                    grabber.close()
                except Exception:
                    pass
            if frame is None or frame.size == 0:
                self.done.emit(False, "截图失败：目标区域不可见或受保护", None)
                return

            # ---- OCR ----
            ocr_cfg = dict(self._cfg.get("ocr", {}) or {})
            ocr_cfg["source_lang"] = self._cfg.get("language", {}).get("source", "auto")
            ocr_engine = None
            scale_back = 1.0
            work = frame
            max_w = int(ocr_cfg.get("max_width", 1280) or 1280)
            if frame.shape[1] > max_w:
                try:
                    import cv2
                    ratio = max_w / float(frame.shape[1])
                    work = cv2.resize(frame, (max_w, max(1, int(frame.shape[0] * ratio))),
                                      interpolation=cv2.INTER_AREA)
                    scale_back = float(frame.shape[1]) / float(work.shape[1])
                except Exception:
                    work, scale_back = frame, 1.0
            ocr_engine = ocr.create_engine(str(ocr_cfg.get("engine", "rapidocr")), ocr_cfg)
            try:
                lines = ocr_engine.recognize(work)
            finally:
                try:
                    ocr_engine.close()
                except Exception:
                    pass
            if not lines:
                self.done.emit(False, "未识别到文字", None)
                return

            if ocr_cfg.get("merge_lines", False):
                raw_blocks = ocr.group_lines(lines)
                blocks = [(b.text, b.x, b.y, b.w, b.h) for b in raw_blocks]
            else:
                blocks = [(l.text, l.x, l.y, l.w, l.h) for l in lines]

            texts = [_tidy(b[0]) for b in blocks]
            if not any(t for t in texts):
                self.done.emit(False, "未识别到有效文字", None)
                return

            # ---- 翻译 ----
            tr_cfg = dict(self._cfg.get("translate", {}) or {})
            tr_cfg["source_lang"] = self._cfg.get("language", {}).get("source", "auto")
            tr_cfg["target_lang"] = self._cfg.get("language", {}).get("target", "zh-CN")
            svc = TranslationService(tr_cfg)
            src_lang = tr_cfg["source_lang"]
            tgt_lang = tr_cfg["target_lang"]
            translations = svc.translate(texts, src_lang, tgt_lang)

            out_blocks = []
            for orig_block, tidied, tr in zip(blocks, texts, translations):
                if not tidied or not tr or tr.strip() == tidied:
                    continue
                _, bx, by, bw, bh = orig_block
                out_blocks.append({
                    "text": tidied, "translation": tr.strip(),
                    "x": int(round(bx * scale_back)), "y": int(round(by * scale_back)),
                    "w": int(round(bw * scale_back)), "h": int(round(bh * scale_back)),
                })
            if not out_blocks:
                reason = svc.last_error or "译文与原文相同（可能已是目标语言）"
                self.done.emit(False, f"没有需要覆盖的译文：{reason}", None)
                return

            # ---- 合成译文图 ----
            img = compose_translated_image(frame, out_blocks, self._cfg.get("display", {}))
            os.makedirs(SNAPSHOT_DIR, exist_ok=True)
            path = os.path.join(SNAPSHOT_DIR,
                                f"trans_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png")
            n = 1
            while os.path.exists(path):
                path = os.path.join(SNAPSHOT_DIR,
                                    f"trans_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{n}.png")
                n += 1
            if not img.save(path, "PNG"):
                self.done.emit(False, f"保存图片失败：{path}", None)
                return
            provider = svc.last_provider or "auto"
            log.info("截图翻译完成：%d 块，%s，保存到 %s", len(out_blocks), provider, path)
            self.done.emit(True, path, img)
        except Exception as exc:  # noqa: BLE001
            log.exception("截图翻译异常")
            self.done.emit(False, f"截图翻译失败：{exc}", None)


class SnapshotPreviewDialog(QDialog):
    """译文图预览窗：复制、另存为、钉在桌面（始终置顶）。"""

    def __init__(self, image: QImage, path: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("截图翻译结果 · 可钉在桌面")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self._image = image
        self._path = path
        self._img_w, self._img_h = image.width(), image.height()

        lay = QVBoxLayout(self)
        self.lbl = QLabel()
        self.lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl.setStyleSheet("background:#11151B;border-radius:6px;")
        pix = QPixmap.fromImage(image)
        screen = QGuiApplication.primaryScreen()
        max_w, max_h = 980, 640
        if screen is not None:
            g = screen.availableGeometry()
            max_w, max_h = int(g.width() * 0.72), int(g.height() * 0.72)
        if pix.width() > max_w or pix.height() > max_h:
            pix = pix.scaled(max_w, max_h, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
        self.lbl.setPixmap(pix)
        self.lbl.setFixedSize(pix.width() + 8, pix.height() + 8)
        lay.addWidget(self.lbl, 0, Qt.AlignmentFlag.AlignCenter)

        self._info = QLabel(f"已保存：{path}    （{image.width()} × {image.height()}）")
        self._info.setStyleSheet("color:#6C7C90;font-size:11px;")
        self._info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self._info)

        row = QHBoxLayout()
        self.chk_pin = QCheckBox("钉在桌面（始终置顶）")
        self.chk_pin.setChecked(True)
        self.chk_pin.toggled.connect(self._toggle_pin)
        row.addWidget(self.chk_pin)
        row.addStretch(1)
        b_copy = QPushButton("复制图片")
        b_copy.clicked.connect(self._copy)
        b_save = QPushButton("另存为…")
        b_save.clicked.connect(self._save_as)
        b_close = QPushButton("关闭")
        b_close.clicked.connect(self.close)
        row.addWidget(b_copy)
        row.addWidget(b_save)
        row.addWidget(b_close)
        lay.addLayout(row)

        if screen is not None:
            g = screen.availableGeometry()
            self.adjustSize()
            self.move(g.center().x() - self.width() // 2,
                      g.center().y() - self.height() // 2)

    def _toggle_pin(self, checked: bool) -> None:
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, bool(checked))
        self.show()
        if checked:
            self.raise_()

    def _copy(self) -> None:
        try:
            QGuiApplication.clipboard().setPixmap(QPixmap.fromImage(self._image))
            self.setWindowTitle("截图翻译结果 · 已复制到剪贴板")
        except Exception as exc:  # noqa: BLE001
            log.warning("复制图片失败: %s", exc)

    def _save_as(self) -> None:
        # v1.6.3：补全扩展名 + 保存成功/失败都给出明确反馈（以前失败时完全没反应）
        path, selected = QFileDialog.getSaveFileName(self, "保存译文图片", self._path,
                                                     "PNG 图片 (*.png);;JPEG 图片 (*.jpg)")
        if not path:
            return
        root, ext = os.path.splitext(path)
        if not ext:
            ext = ".jpg" if "JPEG" in (selected or "") else ".png"
            path = root + ext
        ok = False
        try:
            ok = bool(self._image.save(path))
        except Exception:  # noqa: BLE001
            ok = False
        if ok:
            self._path = path
            self.setWindowTitle("截图翻译结果 · 已保存")
            if hasattr(self, "_info"):
                self._info.setText(f"已保存：{path}    （{self._img_w} × {self._img_h}）")
        else:
            QMessageBox.warning(self, "保存失败", f"无法保存图片：\n{path}\n请检查目录是否存在或有写入权限。")


class OcrCopyThread(QThread):
    """框选区域 OCR，把识别到的文字复制到剪贴板。"""

    done = Signal(bool, str)

    def __init__(self, cfg: dict, rect: Tuple[int, int, int, int], parent=None):
        super().__init__(parent)
        self._cfg = cfg
        self._rect = tuple(int(v) for v in rect)

    def run(self) -> None:  # noqa: D401
        try:
            grabber = capture.MssGrabber()
            try:
                frame = grabber.grab(self._rect)
            finally:
                try:
                    grabber.close()
                except Exception:
                    pass
            if frame is None:
                self.done.emit(False, "截图失败")
                return
            ocr_cfg = dict(self._cfg.get("ocr", {}) or {})
            ocr_cfg["source_lang"] = self._cfg.get("language", {}).get("source", "auto")
            engine = ocr.create_engine(str(ocr_cfg.get("engine", "rapidocr")), ocr_cfg)
            try:
                lines = engine.recognize(frame)
            finally:
                try:
                    engine.close()
                except Exception:
                    pass
            text = "\n".join(_tidy(l.text) for l in lines if l.text.strip())
            if not text.strip():
                self.done.emit(False, "未识别到文字")
                return
            self.done.emit(True, text)
        except Exception as exc:  # noqa: BLE001
            log.exception("OCR 复制异常")
            self.done.emit(False, f"OCR 失败：{exc}")