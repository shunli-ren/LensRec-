"""v1.8.3 专项测试：四边框/外围边框文字自定义颜色 + 翻译准确率优化。

覆盖：
  1. 配置默认值 / 非法颜色回退 / 设置面板颜色加载-保存-重载-恢复默认；
  2. 选区控制条文字、悬浮窗四边框、边框拖拽手柄/移动标签、录制边框、录制指示条按设置着色；
  3. 设置面板改色后 apply_config 实时刷新且不破坏各选区独立边框/折叠状态；
  4. detect_source 多语种识别、_already_target 不误跳过日文/中英混排；
  5. Google/MyMemory/Bing/TencentFree/LLM 自动检测透传与提示词/解析；
  6. 按引擎隔离缓存、同帧去重、输出清理、失败兜底与缓存命中；
  7. 真实绘制像素检查（离屏渲染验证颜色确实画到界面上）。

运行：.venv\\Scripts\\python.exe tools\\test_v183_theme_translate.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from app import theme
from app.border_grips import BorderGripOverlay
from app.config import Config, DEFAULTS
from app.overlay import OverlayWindow
from app.recorder_ui import RecordBorder, RecordingIndicator
from app.region_bar import RegionControlBar
from app.session import RegionSession
from app.settings_dialog import SettingsDialog
from app.translate import (LLMTranslator, MyMemoryTranslator, GoogleFreeTranslator,
                           TencentFreeTranslator, BingFreeTranslator, TranslationCache,
                           TranslationError, TranslationService, _clean_output,
                           detect_source)

APP = QApplication.instance() or QApplication(sys.argv)
PASS = 0
FAIL = 0


def check(cond, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {msg}")
    else:
        FAIL += 1
        print(f"  [FAIL] {msg}")


def temp_json() -> str:
    fd, path = tempfile.mkstemp(suffix=".json", prefix="st_v183_")
    os.close(fd)
    os.unlink(path)
    return path


def render_img(widget, size) -> QImage:
    widget.resize(*size)
    widget.show()
    APP.processEvents()
    img = QImage(size[0], size[1], QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    widget.render(img)
    return img


def near(c: QColor, target: str, tol: int = 70, min_alpha: int = 100) -> bool:
    t = QColor(target)
    return (c.alpha() >= min_alpha and abs(c.red() - t.red()) <= tol
            and abs(c.green() - t.green()) <= tol and abs(c.blue() - t.blue()) <= tol)


def count_color(img: QImage, target: str, tol: int = 70, step: int = 1) -> int:
    n = 0
    for y in range(0, img.height(), step):
        for x in range(0, img.width(), step):
            if near(img.pixelColor(x, y), target, tol):
                n += 1
    return n


# ======================================================================
print("===== 1. 配置与设置面板颜色 =====")
d = DEFAULTS["display"]
check(d["border_color"] == "#5AA0FF" and d["record_border_color"] == "#FF5246"
      and d["bar_text_color"] == "#EAF3FF", "display 默认颜色键齐全且值为默认色")
check(theme.normalize_hex("bad-color", "#123456") == "#123456", "非法颜色回退默认色")
check(theme.normalize_hex("#abc", "#000000") == "#AABBCC", "短格式颜色规范化为 #RRGGBB")

path = temp_json()
cfg = Config(path)
dlg = SettingsDialog(cfg)
out = dlg.collect()
check(out["display"]["border_color"] == "#5AA0FF"
      and out["display"]["record_border_color"] == "#FF5246"
      and out["display"]["bar_text_color"] == "#EAF3FF", "设置面板默认收集三种默认颜色")
dlg._theme_colors.update({"border_color": "#00C853", "record_border_color": "#FF3366",
                          "bar_text_color": "#FFD400"})
for k in list(dlg._theme_color_buttons):
    dlg._refresh_theme_color_btn(k)
out = dlg.collect()
check(out["display"]["border_color"] == "#00C853"
      and out["display"]["record_border_color"] == "#FF3366"
      and out["display"]["bar_text_color"] == "#FFD400", "设置面板收集自定义三色")
check("#00C853" in dlg._theme_color_buttons["border_color"].styleSheet()
      and "#FFD400" in dlg._theme_color_buttons["bar_text_color"].styleSheet(),
      "颜色按钮显示所选色块")
cfg.data = out
cfg.save()
dlg.close()
cfg2 = Config(path)
dlg2 = SettingsDialog(cfg2)
check(dlg2._theme_colors == {"border_color": "#00C853", "record_border_color": "#FF3366",
                             "bar_text_color": "#FFD400"}, "保存后重载设置面板保留自定义色")
dlg2._reset_theme_colors()
check(dlg2.collect()["display"]["border_color"] == "#5AA0FF"
      and dlg2.collect()["display"]["record_border_color"] == "#FF5246"
      and dlg2.collect()["display"]["bar_text_color"] == "#EAF3FF", "恢复默认颜色按钮生效")
dlg2.close()
os.unlink(path)

# ======================================================================
print("===== 2. 控制条 / 悬浮窗 / 手柄 / 录制界面着色 =====")
bar = RegionControlBar()
bar.set_text_color("#FFD400", force=True)
check(bar.text_color == "#FFD400" and "rgba(255,212,0,255)" in bar.btn_translate.styleSheet(),
      "控制条按钮文字使用自定义颜色")
check("rgba(255,212,0," in bar._labels[0].styleSheet()
      and "rgba(255,212,0," in bar._seps[0].styleSheet(),
      "控制条分组标签/分隔线使用自定义颜色")
bar.set_record_state(True, False, "recording")
check("rgba(255,212,0,255)" in bar.btn_record.styleSheet()
      and "font-weight:600" in bar.btn_record.styleSheet() and bar.btn_record.text() == "■ 停止",
      "录制中按钮文字仍为主题色并用粗体区分状态")
bar.set_record_state(False)
bar.set_translate_state(True)
check("rgba(255,212,0,255)" in bar.btn_translate.styleSheet()
      and "font-weight:600" in bar.btn_translate.styleSheet(), "翻译运行态文字仍为主题色")
bar.set_translate_state(False)
bar.set_collapsed(True)
check("rgba(255,212,0,255)" in bar.btn_fold.styleSheet() and "展开" in bar.btn_fold.text(),
      "折叠/展开按钮跟随主题色")
bar.set_collapsed(False)
img_bar = render_img(bar, (620, 96))
yel = count_color(img_bar, "#FFD400", tol=95)
check(yel > 30, f"控制条真实绘制像素包含自定义黄色文字（命中 {yel} 像素）")
bar.close()

ov_cfg = {"display": {"border_color": "#00C853", "show_border": True}, "translate": {}}
ov = OverlayWindow(ov_cfg)
ov._show_border = True
check(ov.border_color().name().upper() == "#00C853", "悬浮窗读取自定义四边框颜色")
img_ov = render_img(ov, (300, 160))
grn = count_color(img_ov, "#00C853", tol=90)
check(grn > 10, f"悬浮窗四边框真实绘制为自定义绿色（命中 {grn} 像素）")
# 更新配置后立即换色
ov.update_config({"display": {"border_color": "#FF00AA", "show_border": True}, "translate": {}})
check(ov.border_color().name().upper() == "#FF00AA", "update_config 后悬浮窗边框颜色即时更新")
ov.close()

grips = BorderGripOverlay()
grips.set_theme("#00C853", "#FFD400")
check(grips.border_color == "#00C853" and grips.text_color == "#FFD400"
      and grips._preview._border_color == "#00C853" and grips._preview._text_color == "#FFD400",
      "边框拖拽层与拖动预览同步主题色")
grips.dispose()

rb = RecordBorder()
rb.set_color("#FF3366")
check(rb._color_hex == "#FF3366", "录制四边框读取自定义录制边框颜色")
img_rb = render_img(rb, (260, 140))
pink = count_color(img_rb, "#FF3366", tol=95)
check(pink > 10, f"录制四边框真实绘制为自定义色（命中 {pink} 像素）")
rb.close()

ind = RecordingIndicator()
ind.set_theme("#FFD400")
check(ind._text_color == "#FFD400" and "#FFD400" in ind.lbl_text.styleSheet()
      and "#FFD400" in ind.btn_stop.styleSheet(), "录制指示条文字/按钮跟随外围文字颜色")
ind.close()

# ======================================================================
print("===== 3. RegionSession 联动与实时应用 =====")
path = temp_json()
cfg = Config(path)
cfg.set("record.output_dir", os.path.join(tempfile.gettempdir(), "st_v183_rec"))
cfg.set("display.border_color", "#00C853")
cfg.set("display.record_border_color", "#FF3366")
cfg.set("display.bar_text_color", "#FFD400")
s = RegionSession(cfg, "v183", rect=(120, 120, 420, 240), passthrough=True)
check(s.bar.text_color == "#FFD400" and "rgba(255,212,0,255)" in s.bar.btn_translate.styleSheet(),
      "会话初始化：控制条使用自定义文字颜色")
check(s.overlay.border_color().name().upper() == "#00C853"
      and s.grips.border_color == "#00C853" and s.grips.text_color == "#FFD400",
      "会话初始化：悬浮窗/手柄使用自定义边框与文字色")
check(s.recorder.border._color_hex == "#FF3366"
      and s.recorder.indicator._text_color == "#FFD400",
      "会话初始化：录制红框/指示条使用自定义颜色")
# 保持本选区独立隐藏边框/折叠状态
s.set_border_visible(False)
s.bar.set_collapsed(True, emit=False)
cfg2 = Config(path)
cfg2.data = cfg.data
cfg2.set("display.border_color", "#7C4DFF")
cfg2.set("display.record_border_color", "#00B0FF")
cfg2.set("display.bar_text_color", "#FFAB00")
cfg2.set("display.show_border", True)
s.cfg = cfg2
s.overlay.update_config(cfg2.data)
s.apply_config()
check(s.bar.text_color == "#FFAB00" and "rgba(255,171,0,255)" in s.bar.btn_translate.styleSheet(),
      "apply_config 后控制条颜色实时刷新")
check(s.overlay.border_color().name().upper() == "#7C4DFF"
      and s.grips.border_color == "#7C4DFF"
      and s.recorder.border._color_hex == "#00B0FF"
      and s.recorder.indicator._text_color == "#FFAB00",
      "apply_config 后悬浮窗/手柄/录制颜色同步刷新")
check(s.border_visible is False and s.bar._collapsed is True,
      "apply_config 改色不破坏本选区独立的隐藏边框/折叠状态")
s.dispose()
try:
    os.unlink(path)
except OSError:
    pass

# ======================================================================
print("===== 4. 语种识别与跳过判断 =====")
cases = {
    "Hello world": "en", "設定を開く": "ja", "안녕하세요": "ko", "打开文件": "zh-CN",
    "Open 打开文件": "zh-CN", "Bonjour le monde": "fr",
    "Guten Morgen, wie geht es Ihnen?": "de", "Hola, ¿cómo estás?": "es",
    "Olá, tudo bem?": "pt", "Ciao, come stai?": "it", "Hallo, hoe gaat het?": "nl",
    "Merhaba, nasılsın?": "tr", "Halo, apa kabar?": "id",
    "Xin chào, bạn khỏe không?": "vi", "Привет мир": "ru",
    "مرحبا بالعالم": "ar", "สวัสดีชาวโลก": "th",
}
bad = {t: (detect_source([t]), want) for t, want in cases.items() if detect_source([t]) != want}
check(not bad, f"detect_source 16 种语种识别正确（错误：{bad}）")

A = TranslationService._already_target
check(not A("設定を開く", "zh-CN", "auto"), "日文含假名不再因汉字数量被误判为中文而跳过")
check(A("打开文件", "zh-CN", "auto"), "纯中文在目标中文时跳过")
check(A("OK 确定", "zh-CN", "auto"), "中文为主夹少量英文缩写时跳过")
check(not A("Open 打开文件", "zh-CN", "auto"), "中英混排且英文较多时送翻译，避免整句漏翻")
check(not A("Bonjour le monde", "en", "auto"), "目标英语时拉丁文本不误判为已是英语")
check(A("Hello", "en", "en"), "显式源语言=目标语言时跳过")
check(not A("設定", "zh-CN", "ja"), "显式日文→中文不跳过")
check(not A("設定", "zh-TW", "zh-CN"), "简繁转换不当作同语言跳过")
check(A("設定を開く", "ja", "auto") and A("안녕하세요", "ko", "auto"), "日文/韩文目标语言正确跳过")
check(not TranslationService._skip_text("Привет, как дела?")
      and not TranslationService._skip_text("مرحبا بالعالم")
      and not TranslationService._skip_text("สวัสดีชาวโลก")
      and TranslationService._skip_text("https://example.com/a")
      and TranslationService._skip_text("--- 123 ---"),
      "_skip_text 支持俄文/阿拉伯文/泰文等 Unicode 文字，仍跳过 URL/纯符号")

# ======================================================================
print("===== 5. 引擎自动检测透传 / 提示词 / 解析 =====")
class FakeResp:
    def __init__(self, data):
        self._data = data
        self.status_code = 200

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def get(self, url, params=None, timeout=None, headers=None):
        self.calls.append(params)
        return FakeResp(self.data)

    def post(self, url, json=None, data=None, timeout=None, headers=None):
        self.calls.append(data if data is not None else json)
        return FakeResp(self.data)


def fake_google_auto():
    tr = GoogleFreeTranslator({"timeout": 5})
    tr._session = FakeSession([["你好", "fr"]])
    out = tr.translate_batch(["Bonjour"], "auto", "zh-CN")
    params = dict(tr._session.calls[0])
    return out, params.get("sl")


out, sl = fake_google_auto()
check(out == ["你好"] and sl == "auto", "Google 自动源透传 sl=auto 且能解析嵌套自动检测结果")
tr_g = GoogleFreeTranslator({"timeout": 5})
tr_g._session = FakeSession([["你好", "fr"], ["早上好", "de"]])
out = tr_g.translate_batch(["Bonjour", "Guten Morgen"], "auto", "zh-CN")
check(out == ["你好", "早上好"], "Google 多条自动检测结果解析正确")


mm = MyMemoryTranslator({"timeout": 5})
mm._session = FakeSession({"responseStatus": 200,
                           "responseData": {"translatedText": "你好世界"}})
out = mm.translate_batch(["Bonjour le monde"], "auto", "zh-CN")
check(out == ["你好世界"] and dict(mm._session.calls[0]).get("langpair") == "autodetect|zh-CN",
      "MyMemory 自动源使用 autodetect 而非猜测成英语")

bing = BingFreeTranslator({"timeout": 5})
seen = []
bing._one = lambda text, src, tgt: (seen.append(src) or "你好")
out = bing.translate_batch(["Bonjour"], "auto", "zh-CN")
check(out == ["你好"] and seen == ["auto"], "Bing 自动源透传 auto（映射为 auto-detect）")

tc = TencentFreeTranslator({"timeout": 5})
tc._session = FakeSession({"errcode": 0, "auto_translation": ["早上好"]})
out = tc.translate_batch(["Guten Morgen"], "auto", "zh-CN")
sent = tc._session.calls[0]
check(out == ["早上好"] and sent["source"]["lang"] == "auto" and sent["target"]["lang"] == "zh",
      "腾讯交互翻译自动源透传 auto 且目标语言为 zh")


class FakeLLM(LLMTranslator):
    def __init__(self, reply):
        self._base = "http://x"
        self._key = "k"
        self._model = "m"
        self._timeout = 5
        self.reply = reply
        self.calls = 0

    def _chat(self, messages, temperature=0.2):
        self.calls += 1
        self.last_system = messages[0]["content"]
        self.last_user = messages[1]["content"]
        self.last_temp = temperature
        return self.reply


fl = FakeLLM('```json\n{"translations": ["你好世界", "打开 {name}"]}\n```')
out = fl.translate_batch(["Hello world", "Open {name}"], "auto", "zh-CN")
check(out == ["你好世界", "打开 {name}"] and fl.calls == 1 and fl.last_temp == 0.1,
      "LLM 提示词：低温 + 解析 ```json 对象包装的 translations 数组")
check("忠实准确" in fl.last_system and "自动识别" in fl.last_system
      and "占位符" in fl.last_system, "LLM 提示词强化忠实完整、自动识别与占位符保留")
fl2 = FakeLLM('Here you go:\n["早上好", "设置"]')
out = fl2.translate_batch(["Guten Morgen", "Settings"], "de", "zh-CN")
check(out == ["早上好", "设置"], "LLM 返回前后带说明文字时也能提取数组")

cl = _clean_output("x", "你好 世界 ， 这是 测试 ！", "zh-CN")
check(cl == "你好世界，这是测试！", "_clean_output 清理中文字间/标点前后多余空格")
check(_clean_output("x", "A &amp; B", "zh-CN") == "A & B", "_clean_output 反转义 HTML 实体")
check(_clean_output("原文", "", "zh-CN") == "原文", "_clean_output 空译文回退原文")

# ======================================================================
print("===== 6. 缓存隔离 / 去重 / 兜底 =====")
cpath = temp_json()
c = TranslationCache(path=cpath, enabled=True)
c.put("en", "zh-CN", "Hello", "你好", provider="google_free")
check(c.get("en", "zh-CN", "Hello", provider="google_free") == "你好",
      "同一引擎缓存命中")
check(c.get("en", "zh-CN", "Hello", provider="llm") is None,
      "不同引擎不共用同一条缓存（切到更好引擎会重新翻译）")
c.clear()
c.put("en", "zh-CN", "Hello", "你好", provider="google_free")
c.put("en", "zh-CN", "Bonjour", "你好(b)", provider="llm")
check(c.get("en", "zh-CN", "Hello", provider="google_free") == "你好"
      and c.get("en", "zh-CN", "Bonjour", provider="llm") == "你好(b)",
      "多引擎缓存键互不覆盖")
c.clear()
os.unlink(cpath)


class FakeTr:
    def __init__(self, name, fn):
        self.name = name
        self.fn = fn
        self.batches = []

    def translate_batch(self, texts, src, tgt):
        self.batches.append(list(texts))
        return self.fn(texts)


def make_svc(cache_path, provider, chain, auto_order=None):
    svc = TranslationService({"source_lang": "auto", "target_lang": "zh-CN",
                              "provider": provider, "cache_enabled": True,
                              "timeout": 5, "fallback_online": True})
    # 使用独立临时缓存文件，避免污染真实缓存（同一路径的 TranslationCache 在进程内共享仓库）
    svc.cache = TranslationCache(path=cache_path, enabled=True)
    svc._candidates = lambda: list(chain)
    return svc


cp = temp_json()
fa = FakeTr("a", lambda ts: [f"A:{t}" for t in ts])
fb = FakeTr("b", lambda ts: [f"B:{t}" for t in ts])
svc_a = make_svc(cp, "a", [fa, fb])
out1 = svc_a.translate(["Hello", "Hello", "打开文件"])
check(out1 == ["A:Hello", "A:Hello", "打开文件"] and fa.batches == [["Hello"]],
      "同一帧重复原文去重（只请求一次并回填全部位置），中文原文不送翻译")
out2 = svc_a.translate(["Hello"])
check(out2 == ["A:Hello"] and len(fa.batches) == 1 and svc_a.stats["hits"] >= 1
      and svc_a.last_provider == "a", "同引擎第二次命中缓存不重复请求")
svc_b = make_svc(cp, "b", [fb])
out3 = svc_b.translate(["Hello"])
check(out3 == ["B:Hello"] and fb.batches == [["Hello"]],
      "切换引擎后不复用旧引擎缓存，重新请求当前引擎")
svc_a2 = make_svc(cp, "a", [fa, fb])
out4 = svc_a2.translate(["Hello"])
check(out4 == ["A:Hello"] and len(fa.batches) == 1 and svc_a2.stats["hits"] >= 1,
      "切回原引擎仍命中它自己的缓存")

# 清理结果缓存 + 兜底
cp2 = temp_json()
f_clean = FakeTr("clean", lambda ts: ["你 好 ， 世界" for _ in ts])
svc_c = make_svc(cp2, "clean", [f_clean])
out5 = svc_c.translate(["Hello"])
check(out5 == ["你好，世界"], "引擎译文统一经过 _clean_output 后处理")
svc_c.translate(["Hello"])
check(len(f_clean.batches) == 1, "清理后的译文写入缓存并可命中")


def fail(ts):
    raise TranslationError("模拟失败")


f_fail = FakeTr("fail", fail)
f_ok = FakeTr("ok", lambda ts: [f"OK:{t}" for t in ts])
cp3 = temp_json()
svc_f = make_svc(cp3, "fail", [f_fail, f_ok])
out6 = svc_f.translate(["Guten Morgen"])
check(out6 == ["OK:Guten Morgen"] and svc_f.last_provider == "ok"
      and "fail" in svc_f.last_fallback and svc_f.last_error == "",
      "主引擎失败自动兜底并记录 last_fallback")
svc_f.translate(["Guten Morgen"])
check(len(f_ok.batches) == 1 and len(f_fail.batches) == 1,
      "兜底引擎已有缓存时不再重复请求")

# 自动模式：优先取候选链第一个有缓存的引擎，且缓存不足部分仍由该引擎补齐（风格一致）
cp4 = temp_json()
ca = FakeTr("ca", lambda ts: [f"CA:{t}" for t in ts])
cb = FakeTr("cb", lambda ts: [f"CB:{t}" for t in ts])
c_store = TranslationCache(path=cp4, enabled=True)
c_store.put("auto", "zh-CN", "Hello", "缓存A", provider="ca")
c_store.put("auto", "zh-CN", "World", "缓存B", provider="cb")
# 注意：自动模式翻译 Google 等引擎时 src 仍是 auto；这里直接调用 translate(..., "auto", "zh-CN")
svc_auto = make_svc(cp4, "auto", [ca, cb])
out7 = svc_auto.translate(["Hello", "World"], "auto", "zh-CN")
check(out7 == ["缓存A", "CA:World"] and ca.batches == [["World"]] and not cb.batches,
      "自动模式优先复用候选链首个引擎缓存，缺失项由同一引擎补齐保持风格一致")
for p in (cp, cp2, cp3, cp4):
    try:
        os.unlink(p)
    except OSError:
        pass

# ======================================================================
print(f"\n===== v1.8.3 专项测试：{PASS} PASS / {FAIL} FAIL =====")
sys.exit(1 if FAIL else 0)