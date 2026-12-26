"""机器翻译：多引擎聚合 + 健康度冷却 + 结果缓存。

引擎清单（id 即配置里的 translate.provider）
------------------------------------------------
免 Key（网页/公开接口）
  google_free   谷歌翻译（clients5 接口，国内多数网络可直连，支持批量）
  reverso       Reverso（语种多、句子质量好）
  mymemory      MyMemory（免登录，日额度有限）
  bing_free     必应翻译（网页 token，偶发风控）
  deepl_free    DeepL 网页版（可能提示版本过旧）
  youdao_free   有道网页版（改版后多数网络需登录）
  sogou_free    搜狗网页版（签名校验，常被风控）
  tencent_free  腾讯交互翻译（transmart，部分网络不可达）
  libre         LibreTranslate（公共实例/自建，可填 URL 与 Key）
  lingva        Lingva（谷歌镜像，可自建）
需 Key（各家免费额度）
  baidu_api     百度翻译开放平台（appid + 密钥，免费额度）
  youdao_api    有道智云（应用 ID + 应用密钥，免费额度）
  tencent_api   腾讯云机器翻译（SecretId/SecretKey，每月免费额度）
  caiyun_api    彩云小译（token，免费额度）
  papago_api    Naver Papago（Client ID/Secret，免费额度）
  deepl         DeepL API（Free/Pro Key）
  llm           OpenAI 兼容大模型（DeepSeek/通义/智谱/OpenAI…）
离线
  ollama        本地 Ollama（OpenAI 兼容，无需联网）
  argos         Argos Translate（纯离线，需语言包）
聚合
  auto          自动：按顺序挑当下可用的源，失败冷却、成功粘住（默认）

设计要点
--------
1. 每个引擎只暴露 translate_batch(texts, src, tgt)，内部把统一语言码
   （zh-CN / en / ja …）翻译成自家代码，上层不用关心。
2. TranslationService 负责：缓存 → 候选链 → 指数冷却 → 结果回写缓存。
   provider=auto 时成功一次就“粘住”该引擎 2 分钟，避免每帧重复试错。
3. 所有网络异常统一包成 TranslationError，worker 只把 last_error 显示给用户。
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import random
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote_plus

import requests

from .config import CACHE_DIR
from .logging_setup import get_logger

log = get_logger("translate")

LANG_NAMES = {
    "auto": "自动检测", "zh-CN": "简体中文", "zh-TW": "繁体中文", "en": "英语",
    "ja": "日语", "ko": "韩语", "fr": "法语", "de": "德语", "ru": "俄语",
    "es": "西班牙语", "it": "意大利语", "pt": "葡萄牙语", "ar": "阿拉伯语",
    "th": "泰语", "vi": "越南语", "id": "印尼语", "tr": "土耳其语", "nl": "荷兰语",
}

CJK_CHARS = "\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


class TranslationError(RuntimeError):
    pass


# ---------------------------------------------------------------------
# 公共工具
# ---------------------------------------------------------------------
def detect_source(texts: List[str]) -> str:
    """粗略判断源语言：日文假名/韩文谚文优先，其余按 CJK 占比判断中英文。"""
    joined = re.sub(r"\s", "", "".join(texts))
    if not joined:
        return "en"
    if re.search(r"[\u3040-\u30ff]", joined):
        return "ja"
    if re.search(r"[\uac00-\ud7af]", joined):
        return "ko"
    cjk = len(re.findall(f"[{CJK_CHARS}]", joined))
    return "zh-CN" if cjk / max(1, len(joined)) > 0.5 else "en"


def _lang(mapping: Dict[str, str], code: str, default: Optional[str] = None) -> str:
    """把统一语言码映射成引擎代码；不支持时抛错（由上层换源）。"""
    if code in mapping:
        return mapping[code]
    base = code.split("-")[0].lower()
    for k, v in mapping.items():
        if k.split("-")[0].lower() == base:
            return v
    if default is not None:
        return default
    raise TranslationError(f"该翻译服务不支持语言：{LANG_NAMES.get(code, code)}")


def _chunk(texts: List[str], limit: int) -> List[List[int]]:
    """按字符数把下标切成若干批，避免一次请求过大。"""
    chunks, cur, size = [], [], 0
    for i, t in enumerate(texts):
        n = len(t) + 1
        if cur and size + n > limit:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(i)
        size += n
    if cur:
        chunks.append(cur)
    return chunks


def _chunk_encoded(texts: List[str], max_chars: int = 1800,
                   max_url_bytes: int = 5000) -> List[List[int]]:
    """按「字符数 + URL 编码后的长度」切批：谷歌 GET 批量接口一次能带更多文本，减少 RTT。"""
    chunks: List[List[int]] = []
    cur: List[int] = []
    chars = 0
    enc_bytes = 0
    for i, t in enumerate(texts):
        tt = t.replace("\n", " ")
        n_chars = len(tt) + 1
        n_bytes = len(quote_plus(tt)) + 4
        if cur and (chars + n_chars > max_chars or enc_bytes + n_bytes > max_url_bytes):
            chunks.append(cur)
            cur, chars, enc_bytes = [], 0, 0
        cur.append(i)
        chars += n_chars
        enc_bytes += n_bytes
    if cur:
        chunks.append(cur)
    return chunks


_SESSIONS: Dict[str, requests.Session] = {}


def _new_session(tag: str = "default") -> requests.Session:
    """按引擎复用同一个 Session：DNS/TLS 握手只做一次，首帧之后明显更快。"""
    s = _SESSIONS.get(tag)
    if s is None:
        s = requests.Session()
        s.headers.update({"User-Agent": UA, "Accept": "*/*",
                          "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
        _SESSIONS[tag] = s
    return s


# ---------------------------------------------------------------------
# 健康度：失败冷却，避免每帧都去撞同一个坏接口
# ---------------------------------------------------------------------
_HEALTH: Dict[str, Dict[str, float]] = {}
_HEALTH_LOCK = threading.Lock()


def _mark_ok(name: str) -> None:
    with _HEALTH_LOCK:
        h = _HEALTH.setdefault(name, {"fails": 0, "until": 0.0, "last_ok": 0.0})
        h["fails"] = 0
        h["until"] = 0.0
        h["last_ok"] = time.time()


def _mark_fail(name: str) -> None:
    with _HEALTH_LOCK:
        h = _HEALTH.setdefault(name, {"fails": 0, "until": 0.0, "last_ok": 0.0})
        h["fails"] = h.get("fails", 0) + 1
        # 20s 起步，指数退避，最长 10 分钟
        cooldown = min(600.0, 20.0 * (2 ** (h["fails"] - 1)))
        h["until"] = time.time() + cooldown


def _cooling(name: str) -> float:
    """返回剩余冷却秒数，0 表示可用。"""
    with _HEALTH_LOCK:
        h = _HEALTH.get(name)
        if not h:
            return 0.0
        return max(0.0, h.get("until", 0.0) - time.time())


def health_snapshot() -> Dict[str, dict]:
    with _HEALTH_LOCK:
        return {k: dict(v) for k, v in _HEALTH.items()}


def _cool(name: str, seconds: float) -> None:
    """把某个源直接冷却一段时间（预检发现端口不通时用）。"""
    with _HEALTH_LOCK:
        h = _HEALTH.setdefault(name, {"fails": 0, "until": 0.0, "last_ok": 0.0})
        h["fails"] = max(1, int(h.get("fails", 0)))
        h["until"] = max(h.get("until", 0.0), time.time() + seconds)


# ---------------------------------------------------------------------
# 引擎基类
# ---------------------------------------------------------------------
class BaseTranslator:
    name = "base"
    display_name = "未知"
    needs_key = False       # 需要用户填 Key
    offline = False
    experimental = False    # 稳定性一般，默认不参与自动链

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        raise NotImplementedError

    def translate(self, text: str, src: str, tgt: str) -> str:
        return self.translate_batch([text], src, tgt)[0]

    def available(self) -> Tuple[bool, str]:
        """构造后自检（Key/模型文件/依赖）。返回 (是否可用, 原因)。"""
        return True, ""

    def close(self) -> None:
        pass


# =====================================================================
# 1) 谷歌翻译（clients5 公开接口，免 Key，支持一次多 q 批量）
# =====================================================================
class GoogleFreeTranslator(BaseTranslator):
    name = "google_free"
    display_name = "谷歌翻译（免费，国内多数网络可直连）"

    HOSTS = ["https://clients5.google.com/translate_a/t",
             "https://translate.googleapis.com/translate_a/single"]

    def __init__(self, cfg: dict):
        self._timeout = float(cfg.get("timeout", 12))
        self._session = _new_session("google")
        self._host = 0

    def _request(self, texts: List[str], src: str, tgt: str) -> List[str]:
        """一次请求翻多个文本；返回与 texts 等长的列表。"""
        try:
            if self._host == 0:
                params = [("client", "dict-chrome-ex"), ("sl", src or "auto"), ("tl", tgt)]
                params += [("q", t) for t in texts]
                r = self._session.get(self.HOSTS[0], params=params,
                                      timeout=(min(2.5, self._timeout), self._timeout))
                if r.status_code != 200:
                    raise TranslationError(f"谷歌返回 {r.status_code}")
                data = r.json()
                if not isinstance(data, list):
                    raise TranslationError("谷歌返回格式异常")
                if len(data) == len(texts) and all(isinstance(x, str) for x in data):
                    return [str(x) for x in data]
                if len(texts) == 1 and all(isinstance(x, str) for x in data):
                    return ["".join(data)]
                raise TranslationError("谷歌批量结果数量不符")

            # 备用：translate_a/single（逐条）
            out = []
            for t in texts:
                r = self._session.get(self.HOSTS[1],
                                      params={"client": "gtx", "sl": src or "auto",
                                              "tl": tgt, "dt": "t", "q": t},
                                      timeout=(min(2.5, self._timeout), self._timeout))
                if r.status_code != 200:
                    raise TranslationError(f"谷歌返回 {r.status_code}")
                data = r.json()
                segs = data[0] if data and isinstance(data[0], list) else []
                out.append("".join(str(s[0]) for s in segs if s and s[0]))
            return out
        except requests.exceptions.RequestException as exc:
            raise TranslationError(f"谷歌连接失败：{type(exc).__name__}") from exc

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        if not texts:
            return []
        src_code = src if src != "auto" else detect_source(texts)
        out: List[Optional[str]] = [None] * len(texts)
        chunks = _chunk_encoded(texts, 1800, 5000)

        def _run_chunk(chunk: List[int]) -> List[str]:
            batch = [texts[i].replace("\n", " ") for i in chunk]
            try:
                got = self._request(batch, src_code, tgt)
            except TranslationError as exc:
                # 连接层失败说明整个谷歌域名不可达，换单条接口也没意义，直接交给下一个引擎
                if self._host == 0 and "连接失败" not in str(exc):
                    self._host = 1  # 仅 HTTP/解析类异常时切备用接口
                    log.debug("谷歌 clients5 异常，改用 translate_a/single：%s", exc)
                    got = self._request(batch, src_code, tgt)
                else:
                    raise
            except Exception as exc:  # noqa: BLE001
                raise TranslationError(f"谷歌翻译请求失败：{exc}") from exc
            return got

        # 多个分块并发请求：整屏 50~100 行文本通常 1~3 个并发请求就能返回，避免串行等待
        if len(chunks) == 1:
            results = [_run_chunk(chunks[0])]
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(chunks)),
                                    thread_name_prefix="tr-google") as ex:
                results = list(ex.map(_run_chunk, chunks))
        for chunk, got in zip(chunks, results):
            for i, val in zip(chunk, got):
                out[i] = val
        return [o if o is not None else texts[i] for i, o in enumerate(out)]


# =====================================================================
# 2) MyMemory（免登录，日额度有限，可换行批量）
# =====================================================================
class MyMemoryTranslator(BaseTranslator):
    name = "mymemory"
    display_name = "MyMemory（免费，日额度有限）"

    ENDPOINT = "https://api.mymemory.translated.net/get"

    def __init__(self, cfg: dict):
        self._timeout = float(cfg.get("timeout", 12))
        self._session = _new_session("mymemory")

    def _one(self, text: str, src: str, tgt: str) -> str:
        r = self._session.get(self.ENDPOINT,
                              params={"q": text[:500], "langpair": f"{src}|{tgt}"},
                              timeout=(min(2.5, self._timeout), self._timeout))
        if r.status_code == 429:
            raise TranslationError("MyMemory 今日额度已用完（429）")
        if r.status_code >= 400:
            raise TranslationError(f"MyMemory 返回 {r.status_code}")
        data = r.json()
        status = data.get("responseStatus")
        translated = (data.get("responseData") or {}).get("translatedText") or ""
        if status not in (200, "200") or not translated:
            raise TranslationError(f"MyMemory 失败：{data.get('responseDetails') or status}")
        if "MYMEMORY WARNING" in str(translated).upper():
            raise TranslationError("MyMemory 今日免费额度已用完")
        return html.unescape(str(translated))

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        src_code = src if src != "auto" else detect_source(texts)
        if src_code.split("-")[0] == tgt.split("-")[0]:
            return list(texts)
        out: List[Optional[str]] = [None] * len(texts)
        for chunk in _chunk(texts, 420):
            joined = "\n".join(texts[i].replace("\n", " ") for i in chunk)
            try:
                translated = self._one(joined, src_code, tgt)
                parts = translated.split("\n")
                if len(parts) == len(chunk):
                    for i, p in zip(chunk, parts):
                        out[i] = p.strip()
                    continue
            except TranslationError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise TranslationError(f"MyMemory 请求失败：{exc}") from exc
            for i in chunk:
                try:
                    out[i] = self._one(texts[i], src_code, tgt)
                except TranslationError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise TranslationError(f"MyMemory 请求失败：{exc}") from exc
        return [o if o is not None else texts[i] for i, o in enumerate(out)]


# =====================================================================
# 3) Reverso（公开接口，句子质量好，换行可批量）
# =====================================================================
class ReversoTranslator(BaseTranslator):
    name = "reverso"
    display_name = "Reverso（免费，句子质量好）"

    ENDPOINT = "https://api.reverso.net/translate/v1/translation"
    LANGS = {"zh-CN": "chi", "zh-TW": "chi", "en": "eng", "ja": "jpn", "ko": "kor",
             "fr": "fre", "de": "ger", "ru": "rus", "es": "spa", "it": "ita",
             "pt": "por", "ar": "ara", "th": "tha", "vi": "vie", "nl": "dut",
             "tr": "tur", "id": "ind"}

    def __init__(self, cfg: dict):
        self._timeout = float(cfg.get("timeout", 12))
        self._session = _new_session("reverso")
        self._session.headers.update({"Origin": "https://www.reverso.net",
                                      "Referer": "https://www.reverso.net/"})

    def _one(self, text: str, src: str, tgt: str) -> List[str]:
        body = {"format": "text", "from": _lang(self.LANGS, src), "to": _lang(self.LANGS, tgt),
                "input": text, "options": {"sentenceSplitter": True, "origin": "translation.web",
                                           "contextResults": False, "languageDetection": True}}
        r = self._session.post(self.ENDPOINT, json=body, timeout=(min(2.5, self._timeout), self._timeout))
        if r.status_code >= 400:
            raise TranslationError(f"Reverso 返回 {r.status_code}")
        return r.json().get("translation") or []

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        src_code = src if src != "auto" else detect_source(texts)
        out: List[Optional[str]] = [None] * len(texts)
        chunks = _chunk(texts, 2500)  # Reverso 单次可接受较长文本，减少请求次数

        def _run_chunk(chunk: List[int]) -> List[str]:
            joined = "\n".join(texts[i].replace("\n", " ") for i in chunk)
            try:
                parts = self._one(joined, src_code, tgt)
                if len(parts) == len(chunk):
                    return [p.strip() for p in parts]
            except TranslationError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise TranslationError(f"Reverso 请求失败：{exc}") from exc
            # 数量对不上（含换行被合并）时才逐条补发
            return [" ".join(self._one(texts[i], src_code, tgt)).strip() for i in chunk]

        if len(chunks) == 1:
            results = [_run_chunk(chunks[0])]
        else:
            with ThreadPoolExecutor(max_workers=min(3, len(chunks)),
                                    thread_name_prefix="tr-reverso") as ex:
                results = list(ex.map(_run_chunk, chunks))
        for chunk, got in zip(chunks, results):
            for i, val in zip(chunk, got):
                out[i] = val
        return [o if o is not None else texts[i] for i, o in enumerate(out)]


# =====================================================================
# 4) 必应翻译网页版（token 抓取，可能触发风控）
# =====================================================================
class BingFreeTranslator(BaseTranslator):
    name = "bing_free"
    display_name = "必应翻译（网页版，偶发风控）"
    experimental = True

    LANGS = {"zh-CN": "zh-Hans", "zh-TW": "zh-Hant", "en": "en", "ja": "ja", "ko": "ko",
             "fr": "fr", "de": "de", "ru": "ru", "es": "es", "it": "it", "pt": "pt",
             "ar": "ar", "th": "th", "vi": "vi"}

    def __init__(self, cfg: dict):
        self._timeout = float(cfg.get("timeout", 12))
        self._session = _new_session("bing")
        self._session.headers.update({"Referer": "https://www.bing.com/translator",
                                      "Origin": "https://www.bing.com"})
        self._token = ""
        self._ig = ""
        self._iid = ""
        self._token_at = 0.0

    def _refresh(self) -> None:
        page = self._session.get("https://www.bing.com/translator", timeout=(min(2.5, self._timeout), self._timeout))
        if page.status_code != 200 or len(page.text) < 5000:
            raise TranslationError("必应翻译页面不可访问")
        m_ig = re.search(r'IG:"([^"]+)"', page.text)
        m_iid = re.search(r'data-iid="([^"]+)"', page.text)
        m_ab = re.search(r'params_AbusePreventionHelper\s*=\s*\[([0-9]+),"([^"]+)"', page.text)
        if not (m_ig and m_iid and m_ab):
            raise TranslationError("必应翻译页面结构变化")
        self._ig, self._iid = m_ig.group(1), m_iid.group(1)
        self._key, self._token = m_ab.group(1), m_ab.group(2)
        self._token_at = time.time()

    def _one(self, text: str, src: str, tgt: str) -> str:
        if not self._token or time.time() - self._token_at > 480:
            self._refresh()
        url = (f"https://www.bing.com/ttranslatev3?isVertical=1&IG={self._ig}"
               f"&IID={self._iid}.{int(time.time() * 1000)}&SFX=1")
        r = self._session.post(url, data={"from": _lang(self.LANGS, src, "auto-detect"),
                                          "to": _lang(self.LANGS, tgt),
                                          "text": text, "token": self._token,
                                          "key": self._key},
                               timeout=(min(2.5, self._timeout), self._timeout))
        if r.status_code >= 400 or not r.content:
            self._token = ""
            raise TranslationError("必应翻译被风控（返回空），可改用其他源")
        data = r.json()
        try:
            return data[0]["translations"][0]["text"]
        except Exception as exc:  # noqa: BLE001
            raise TranslationError(f"必应返回格式异常：{str(data)[:80]}") from exc

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        src_code = src if src != "auto" else detect_source(texts)
        return [self._one(t, src_code, tgt) for t in texts]


# =====================================================================
# 5) DeepL 网页版（jsonrpc，免 Key；官方可能提示版本过旧）
# =====================================================================
class DeepLFreeTranslator(BaseTranslator):
    name = "deepl_free"
    display_name = "DeepL 网页版（免 Key，可能被限制）"
    experimental = True

    LANGS = {"zh-CN": "ZH", "zh-TW": "ZH", "en": "EN", "ja": "JA", "ko": "KO",
             "fr": "FR", "de": "DE", "ru": "RU", "es": "ES", "it": "IT", "pt": "PT",
             "ar": "AR", "tr": "TR", "nl": "NL"}

    def __init__(self, cfg: dict):
        self._timeout = float(cfg.get("timeout", 12))
        self._session = _new_session("deepl_free")
        self._session.headers.update({"Origin": "https://www.deepl.com",
                                      "Referer": "https://www.deepl.com/translator"})

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        tgt_code = _lang(self.LANGS, tgt)
        src_code = _lang(self.LANGS, src) if src != "auto" else _lang(
            self.LANGS, detect_source(texts))
        out: List[str] = []
        for chunk in _chunk(texts, 2000):
            payload = {
                "jsonrpc": "2.0", "method": "LMT_handle_texts",
                "params": {"texts": [{"text": texts[i], "requestAlternatives": 0} for i in chunk],
                           "splitting": "newlines",
                           "lang": {"source_lang_user_selected": src_code, "target_lang": tgt_code},
                           "timestamp": int(time.time() * 1000),
                           "commonJobParams": {"mode": "translate", "wasSpoken": False}},
                "id": random.randint(1000000, 9000000),
            }
            r = self._session.post("https://www2.deepl.com/jsonrpc", json=payload,
                                   timeout=(min(2.5, self._timeout), self._timeout))
            if r.status_code >= 400:
                raise TranslationError(f"DeepL 网页版返回 {r.status_code}")
            data = r.json()
            items = (((data or {}).get("result") or {}).get("texts")) or []
            got = [str(x.get("text", "")) for x in items]
            if any("older version of DeepL" in g for g in got):
                raise TranslationError("DeepL 网页版要求新版客户端，请改用 DeepL API Key")
            if len(got) != len(chunk):
                raise TranslationError("DeepL 网页版结果数量不符")
            out.extend(got)
        return out


# =====================================================================
# 6) 有道网页版（改版后多数网络需要登录）
# =====================================================================
class YoudaoFreeTranslator(BaseTranslator):
    name = "youdao_free"
    display_name = "有道网页版（免 Key，多数网络已需登录）"
    experimental = True

    def __init__(self, cfg: dict):
        self._timeout = float(cfg.get("timeout", 12))
        self._session = _new_session("youdao_free")

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        out = []
        for t in texts:
            r = self._session.get("https://fanyi.youdao.com/translate",
                                  params={"doctype": "json", "type": "AUTO", "i": t},
                                  timeout=(min(2.5, self._timeout), self._timeout),
                                  headers={"Referer": "https://fanyi.youdao.com/",
                                           "X-Requested-With": "XMLHttpRequest"})
            try:
                data = r.json()
            except Exception as exc:  # noqa: BLE001
                raise TranslationError("有道网页版已改版（需要登录），请用有道智云 API") from exc
            rows = data.get("translateResult") or []
            out.append("".join(seg.get("tgt", "") for row in rows for seg in row))
        return out


# =====================================================================
# 7) 搜狗网页版（签名校验，常被风控）
# =====================================================================
class SogouFreeTranslator(BaseTranslator):
    name = "sogou_free"
    display_name = "搜狗网页版（签名校验，常被风控）"
    experimental = True

    LANGS = {"zh-CN": "zh-CHS", "zh-TW": "zh-CHT", "en": "en", "ja": "ja", "ko": "ko",
             "fr": "fr", "de": "de", "ru": "ru", "es": "es", "it": "it", "pt": "pt",
             "ar": "ar", "th": "th", "vi": "vi"}

    def __init__(self, cfg: dict):
        self._timeout = float(cfg.get("timeout", 12))
        self._session = _new_session("sogou")
        self._session.headers.update({"Referer": "https://fanyi.sogou.com/text",
                                      "Origin": "https://fanyi.sogou.com"})

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        src_code = _lang(self.LANGS, src) if src != "auto" else "en"
        tgt_code = _lang(self.LANGS, tgt)
        out = []
        for t in texts:
            uid = str(uuid.uuid4())
            raw = f"{src_code}{tgt_code}{t}109984457{uid}"
            payload = {"from": src_code, "to": tgt_code, "text": t, "uuid": uid,
                       "s": hashlib.md5(raw.encode()).hexdigest(),
                       "client": "pc", "fr": "browser_pc"}
            r = self._session.post("https://fanyi.sogou.com/api/transpc/text/result",
                                   json=payload, timeout=(min(2.5, self._timeout), self._timeout))
            data = r.json()
            tr = (data.get("data") or {}).get("translate") or {}
            if tr.get("errorCode") or not tr.get("dit"):
                raise TranslationError("搜狗接口风控（签名校验失败），请改用其他源")
            out.append(str(tr.get("dit")))
        return out


# =====================================================================
# 8) 腾讯交互翻译 transmart（免 Key，部分网络不可达）
# =====================================================================
class TencentFreeTranslator(BaseTranslator):
    name = "tencent_free"
    display_name = "腾讯交互翻译（免 Key，部分网络不可达）"
    experimental = True

    def __init__(self, cfg: dict):
        self._timeout = float(cfg.get("timeout", 12))
        self._session = _new_session("tencent_free")
        self._session.headers.update({"Referer": "https://transmart.qq.com/",
                                      "Origin": "https://transmart.qq.com"})
        self._session.headers["Content-Type"] = "application/json"

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        out = []
        for t in texts:
            body = {"header": {"fn": "auto_translation",
                               "client_key": "browser-chrome-126.0.0-Windows_10-1.0.0"},
                    "type": "plain", "model_category": "normal",
                    "source": {"lang": src.split("-")[0], "text_list": [t]},
                    "target": {"lang": tgt.split("-")[0]}}
            r = self._session.post("https://transmart.qq.com/api/imt", json=body,
                                   timeout=(min(2.5, self._timeout), self._timeout))
            if r.status_code >= 400:
                raise TranslationError(f"腾讯交互翻译返回 {r.status_code}")
            data = r.json()
            if data.get("errcode") not in (0, "0", None):
                raise TranslationError(f"腾讯交互翻译失败：{data.get('errmsg')}")
            out.append(str((data.get("auto_translation") or [""])[0]))
        return out


# =====================================================================
# 9) LibreTranslate（公共实例或自建，可填 Key）
# =====================================================================
class LibreTranslator(BaseTranslator):
    name = "libre"
    display_name = "LibreTranslate（公共/自建实例）"

    LANGS = {"zh-CN": "zh", "zh-TW": "zt", "en": "en", "ja": "ja", "ko": "ko",
             "fr": "fr", "de": "de", "ru": "ru", "es": "es", "it": "it", "pt": "pt",
             "ar": "ar", "tr": "tr", "nl": "nl"}

    def __init__(self, cfg: dict):
        lc = cfg.get("libre", {})
        self._url = (lc.get("url") or "https://libretranslate.com").rstrip("/")
        self._key = (lc.get("api_key") or "").strip()
        self._timeout = float(cfg.get("timeout", 12))
        self._session = _new_session("libre")

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        src_code = _lang(self.LANGS, src) if src != "auto" else "auto"
        body = {"q": texts, "source": src_code, "target": _lang(self.LANGS, tgt), "format": "text"}
        if self._key:
            body["api_key"] = self._key
        r = self._session.post(f"{self._url}/translate", json=body, timeout=(min(2.5, self._timeout), self._timeout))
        if r.status_code >= 400:
            raise TranslationError(f"LibreTranslate 返回 {r.status_code}（公共实例常需自建或 Key）")
        data = r.json()
        got = data.get("translatedText")
        if isinstance(got, list):
            if len(got) != len(texts):
                raise TranslationError("LibreTranslate 结果数量不符")
            return [str(x) for x in got]
        if len(texts) == 1:
            return [str(got)]
        raise TranslationError("LibreTranslate 不支持批量，请改用其他源")


# =====================================================================
# 10) Lingva（谷歌镜像，可自建）
# =====================================================================
class LingvaTranslator(BaseTranslator):
    name = "lingva"
    display_name = "Lingva 谷歌镜像（公共/自建）"

    LANGS = {"zh-CN": "zh", "zh-TW": "zh_HANT", "en": "en", "ja": "ja", "ko": "ko",
             "fr": "fr", "de": "de", "ru": "ru", "es": "es", "it": "it", "pt": "pt",
             "ar": "ar", "tr": "tr", "nl": "nl"}

    def __init__(self, cfg: dict):
        vc = cfg.get("lingva", {})
        self._url = (vc.get("url") or "https://lingva.ml").rstrip("/")
        self._timeout = float(cfg.get("timeout", 12))
        self._session = _new_session("lingva")

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        from urllib.parse import quote
        src_code = _lang(self.LANGS, src) if src != "auto" else "auto"
        tgt_code = _lang(self.LANGS, tgt)
        out = []
        for t in texts:
            url = f"{self._url}/api/v1/{src_code}/{tgt_code}/{quote(t[:1200])}"
            r = self._session.get(url, timeout=(min(2.5, self._timeout), self._timeout))
            if r.status_code >= 400:
                raise TranslationError(f"Lingva 返回 {r.status_code}（公共实例可能已关闭）")
            out.append(str(r.json().get("translation", "")))
        return out


# =====================================================================
# 11) 百度翻译开放平台（appid + 密钥，有免费额度）
# =====================================================================
class BaiduTranslator(BaseTranslator):
    name = "baidu_api"
    display_name = "百度翻译开放平台（需 appid + 密钥）"
    needs_key = True

    ENDPOINT = "https://fanyi-api.baidu.com/api/trans/vip/translate"
    LANGS = {"zh-CN": "zh", "zh-TW": "cht", "en": "en", "ja": "jp", "ko": "kor",
             "fr": "fra", "de": "de", "ru": "ru", "es": "spa", "it": "it", "pt": "pt",
             "ar": "ara", "th": "th", "vi": "vie", "nl": "nl", "tr": "tr"}

    def __init__(self, cfg: dict):
        bc = cfg.get("baidu", {})
        self._appid = (bc.get("appid") or "").strip()
        self._key = (bc.get("key") or "").strip()
        self._timeout = float(cfg.get("timeout", 12))
        if not self._appid or not self._key:
            raise TranslationError("未配置百度翻译 appid / 密钥")

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        out: List[Optional[str]] = [None] * len(texts)
        for chunk in _chunk(texts, 1800):
            q = "\n".join(texts[i].replace("\n", " ") for i in chunk)
            salt = str(random.randint(32768, 65536))
            sign = hashlib.md5((self._appid + q + salt + self._key).encode()).hexdigest()
            r = requests.post(self.ENDPOINT, data={
                "q": q, "from": _lang(self.LANGS, src, "auto"), "to": _lang(self.LANGS, tgt),
                "appid": self._appid, "salt": salt, "sign": sign}, timeout=(min(2.5, self._timeout), self._timeout))
            data = r.json()
            if data.get("error_code"):
                raise TranslationError(f"百度翻译失败：{data.get('error_msg')}（{data['error_code']}）")
            rows = data.get("trans_result") or []
            got = [str(x.get("dst", "")) for x in rows]
            if len(got) == len(chunk):
                for i, v in zip(chunk, got):
                    out[i] = v
            elif len(got) == 1 and len(chunk) == 1:
                out[chunk[0]] = got[0]
            else:
                raise TranslationError("百度翻译结果数量不符")
        return [o if o is not None else texts[i] for i, o in enumerate(out)]


# =====================================================================
# 12) 有道智云（应用 ID + 应用密钥，有免费额度）
# =====================================================================
class YoudaoTranslator(BaseTranslator):
    name = "youdao_api"
    display_name = "有道智云（需应用 ID + 密钥）"
    needs_key = True

    ENDPOINT = "https://openapi.youdao.com/api"
    LANGS = {"zh-CN": "zh-CHS", "zh-TW": "zh-CHT", "en": "en", "ja": "ja", "ko": "ko",
             "fr": "fr", "de": "de", "ru": "ru", "es": "es", "it": "it", "pt": "pt",
             "ar": "ar", "th": "th", "vi": "vi"}

    def __init__(self, cfg: dict):
        yc = cfg.get("youdao", {})
        self._app_key = (yc.get("app_key") or "").strip()
        self._secret = (yc.get("app_secret") or "").strip()
        self._timeout = float(cfg.get("timeout", 12))
        if not self._app_key or not self._secret:
            raise TranslationError("未配置有道智云 app_key / app_secret")

    @staticmethod
    def _truncate(q: str) -> str:
        return q if len(q) <= 20 else q[:10] + str(len(q)) + q[-10:]

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        out: List[Optional[str]] = [None] * len(texts)
        for chunk in _chunk(texts, 1800):
            q = "\n".join(texts[i].replace("\n", " ") for i in chunk)
            salt = str(uuid.uuid4())
            curtime = str(int(time.time()))
            sign = hashlib.sha256(
                (self._app_key + self._truncate(q) + salt + curtime + self._secret).encode()
            ).hexdigest()
            r = requests.post(self.ENDPOINT, data={
                "q": q, "from": _lang(self.LANGS, src, "auto"), "to": _lang(self.LANGS, tgt),
                "appKey": self._app_key, "salt": salt, "sign": sign,
                "signType": "v3", "curtime": curtime}, timeout=(min(2.5, self._timeout), self._timeout))
            data = r.json()
            if str(data.get("errorCode")) not in ("0", "None"):
                raise TranslationError(f"有道智云失败：{data.get('errorCode')}")
            got = [str(x) for x in (data.get("translation") or [])]
            if len(got) == len(chunk):
                for i, v in zip(chunk, got):
                    out[i] = v
            elif len(got) == 1 and len(chunk) == 1:
                out[chunk[0]] = got[0]
            else:
                raise TranslationError("有道智云结果数量不符")
        return [o if o is not None else texts[i] for i, o in enumerate(out)]


# =====================================================================
# 13) 腾讯云机器翻译（SecretId/SecretKey，TC3 签名，每月免费额度）
# =====================================================================
class TencentTranslator(BaseTranslator):
    name = "tencent_api"
    display_name = "腾讯云机器翻译（需 SecretId/SecretKey）"
    needs_key = True

    HOST = "tmt.tencentcloudapi.com"
    SERVICE = "tmt"
    ACTION = "TextTranslate"
    VERSION = "2018-03-21"
    LANGS = {"zh-CN": "zh", "zh-TW": "zh-TW", "en": "en", "ja": "ja", "ko": "ko",
             "fr": "fr", "de": "de", "ru": "ru", "es": "es", "it": "it", "pt": "pt",
             "ar": "ar", "th": "th", "vi": "vi", "id": "id", "tr": "tr", "nl": "nl"}

    def __init__(self, cfg: dict):
        tc = cfg.get("tencent", {})
        self._sid = (tc.get("secret_id") or "").strip()
        self._skey = (tc.get("secret_key") or "").strip()
        self._region = (tc.get("region") or "ap-beijing").strip()
        self._project = int(tc.get("project_id", 0) or 0)
        self._timeout = float(cfg.get("timeout", 12))
        if not self._sid or not self._skey:
            raise TranslationError("未配置腾讯云 SecretId / SecretKey")

    def _call(self, text: str, src: str, tgt: str) -> str:
        payload = json.dumps({"SourceText": text, "Source": src, "Target": tgt,
                              "ProjectId": self._project}, ensure_ascii=False)
        ts = int(time.time())
        date = time.strftime("%Y-%m-%d", time.gmtime(ts))
        ct = "application/json; charset=utf-8"
        canonical_headers = f"content-type:{ct}\nhost:{self.HOST}\n"
        signed_headers = "content-type;host"
        canonical_request = (f"POST\n/\n\n{canonical_headers}\n{signed_headers}\n"
                             + hashlib.sha256(payload.encode("utf-8")).hexdigest())
        scope = f"{date}/{self.SERVICE}/tc3_request"
        string_to_sign = (f"TC3-HMAC-SHA256\n{ts}\n{scope}\n"
                          + hashlib.sha256(canonical_request.encode("utf-8")).hexdigest())

        def _hmac(key: bytes, msg: str) -> bytes:
            return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

        k_date = _hmac(("TC3" + self._skey).encode("utf-8"), date)
        k_service = _hmac(k_date, self.SERVICE)
        k_signing = _hmac(k_service, "tc3_request")
        signature = hmac.new(k_signing, string_to_sign.encode("utf-8"),
                             hashlib.sha256).hexdigest()
        auth = (f"TC3-HMAC-SHA256 Credential={self._sid}/{scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}")
        r = requests.post(f"https://{self.HOST}", data=payload.encode("utf-8"), timeout=(min(2.5, self._timeout), self._timeout),
                          headers={"Authorization": auth, "Content-Type": ct, "Host": self.HOST,
                                   "X-TC-Action": self.ACTION, "X-TC-Version": self.VERSION,
                                   "X-TC-Timestamp": str(ts), "X-TC-Region": self._region})
        data = r.json().get("Response") or {}
        if data.get("Error"):
            err = data["Error"]
            raise TranslationError(f"腾讯云失败：{err.get('Message')}（{err.get('Code')}）")
        return str(data.get("TargetText", ""))

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        src_code = _lang(self.LANGS, src) if src != "auto" else "auto"
        return [self._call(t, src_code, _lang(self.LANGS, tgt)) for t in texts]


# =====================================================================
# 14) 彩云小译（token，有免费额度）
# =====================================================================
class CaiyunTranslator(BaseTranslator):
    name = "caiyun_api"
    display_name = "彩云小译（需 token）"
    needs_key = True

    ENDPOINT = "https://api.interpreter.caiyunai.com/v1/translator"
    SUPPORTED = {"zh", "en", "ja"}

    def __init__(self, cfg: dict):
        cc = cfg.get("caiyun", {})
        self._token = (cc.get("token") or "").strip()
        self._timeout = float(cfg.get("timeout", 12))
        if not self._token:
            raise TranslationError("未配置彩云小译 token")

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        s = (src if src != "auto" else detect_source(texts)).split("-")[0]
        t = tgt.split("-")[0]
        if s not in self.SUPPORTED or t not in self.SUPPORTED:
            raise TranslationError("彩云小译仅支持 中/英/日 之间互译")
        r = requests.post(self.ENDPOINT, json={
            "source": texts, "trans_type": f"{s}2{t}",
            "request_id": uuid.uuid4().hex, "detect": True},
            timeout=(min(2.5, self._timeout), self._timeout),
            headers={"x-authorization": f"token {self._token}",
                     "content-type": "application/json", "User-Agent": UA})
        if r.status_code >= 400:
            raise TranslationError(f"彩云小译返回 {r.status_code}")
        data = r.json()
        got = data.get("target")
        if not isinstance(got, list) or len(got) != len(texts):
            raise TranslationError("彩云小译结果数量不符")
        return [str(x) for x in got]


# =====================================================================
# 15) Naver Papago（Client ID/Secret，免费额度）
# =====================================================================
class PapagoTranslator(BaseTranslator):
    name = "papago_api"
    display_name = "Papago（需 Client ID/Secret）"
    needs_key = True

    ENDPOINT = "https://openapi.naver.com/v1/papago/n2mt"
    LANGS = {"zh-CN": "zh-CN", "zh-TW": "zh-TW", "en": "en", "ja": "ja", "ko": "ko",
             "fr": "fr", "de": "de", "ru": "ru", "es": "es", "it": "it", "pt": "pt",
             "vi": "vi", "th": "th", "id": "id", "ar": "ar", "hi": "hi"}

    def __init__(self, cfg: dict):
        pc = cfg.get("papago", {})
        self._cid = (pc.get("client_id") or "").strip()
        self._secret = (pc.get("client_secret") or "").strip()
        self._timeout = float(cfg.get("timeout", 12))
        if not self._cid or not self._secret:
            raise TranslationError("未配置 Papago Client ID / Secret")

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        src_code = _lang(self.LANGS, src) if src != "auto" else "auto"
        out = []
        for t in texts:
            r = requests.post(self.ENDPOINT,
                              data={"source": src_code, "target": _lang(self.LANGS, tgt),
                                    "text": t},
                              timeout=(min(2.5, self._timeout), self._timeout),
                              headers={"X-Naver-Client-Id": self._cid,
                                       "X-Naver-Client-Secret": self._secret})
            if r.status_code >= 400:
                raise TranslationError(f"Papago 返回 {r.status_code}：{r.text[:100]}")
            out.append(str((r.json().get("message", {}).get("result", {})
                            .get("translatedText", ""))))
        return out


# =====================================================================
# 16) DeepL 官方 API（Free/Pro Key）
# =====================================================================
DEEPL_TARGET = {"zh-CN": "ZH", "zh-TW": "ZH-HANT", "en": "EN-US", "ja": "JA",
                "ko": "KO", "fr": "FR", "de": "DE", "ru": "RU", "es": "ES",
                "it": "IT", "pt": "PT-PT", "ar": "AR", "tr": "TR", "nl": "NL"}
DEEPL_SOURCE = {"zh-CN": "ZH", "zh-TW": "ZH", "en": "EN", "ja": "JA", "ko": "KO"}


class DeepLTranslator(BaseTranslator):
    name = "deepl"
    display_name = "DeepL API（需 Key）"
    needs_key = True

    def __init__(self, cfg: dict):
        d = cfg.get("deepl", {})
        self._key = (d.get("api_key") or "").strip()
        self._free = bool(d.get("free_api", True))
        self._timeout = float(cfg.get("timeout", 12))
        if not self._key:
            raise TranslationError("未配置 DeepL API Key")
        self._url = ("https://api-free.deepl.com/v2/translate" if self._free
                     else "https://api.deepl.com/v2/translate")

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        data = {"text": texts, "target_lang": _lang(DEEPL_TARGET, tgt, "ZH")}
        if src and src != "auto" and src in DEEPL_SOURCE:
            data["source_lang"] = DEEPL_SOURCE[src]
        r = requests.post(self._url, data=data,
                          headers={"Authorization": f"DeepL-Auth-Key {self._key}"},
                          timeout=(min(2.5, self._timeout), self._timeout))
        if r.status_code == 456:
            raise TranslationError("DeepL 额度已用完")
        if r.status_code >= 400:
            raise TranslationError(f"DeepL 返回 {r.status_code}: {r.text[:200]}")
        return [t.get("text", "") for t in r.json().get("translations", [])]


# =====================================================================
# 17) OpenAI 兼容大模型（DeepSeek / 通义 / 智谱 / OpenAI …）
# =====================================================================
class LLMTranslator(BaseTranslator):
    name = "llm"
    display_name = "大模型 API（OpenAI 兼容，质量最好）"
    needs_key = True

    def __init__(self, cfg: dict):
        llm = cfg.get("llm", {})
        self._base = (llm.get("base_url") or "https://api.openai.com/v1").rstrip("/")
        self._key = (llm.get("api_key") or "").strip()
        self._model = (llm.get("model") or "gpt-4o-mini").strip()
        self._timeout = float(cfg.get("timeout", 15))
        if not self._key:
            raise TranslationError("未配置大模型 API Key")

    def _chat(self, messages: list, temperature: float = 0.2) -> str:
        r = requests.post(
            f"{self._base}/chat/completions",
            headers={"Authorization": f"Bearer {self._key}",
                     "Content-Type": "application/json"},
            json={"model": self._model, "messages": messages,
                  "temperature": temperature, "stream": False},
            timeout=(min(2.5, self._timeout), self._timeout),
        )
        if r.status_code >= 400:
            raise TranslationError(f"大模型接口返回 {r.status_code}: {r.text[:200]}")
        return r.json()["choices"][0]["message"]["content"]

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        if not texts:
            return []
        src_name = LANG_NAMES.get(src, src)
        tgt_name = LANG_NAMES.get(tgt, tgt)
        system = (
            "你是专业的屏幕实时翻译引擎。要求：\n"
            "1) 只翻译用户给出的每个条目，保持条目数量与顺序完全一致；\n"
            "2) 保留专业术语、变量名、快捷键、数字与专有名词的准确性；\n"
            "3) 译文简洁自然，适合叠加在原文位置的狭小空间，不要添加解释；\n"
            "4) 严格只输出一个 JSON 字符串数组，不要输出任何其他文字。"
        )
        user = json.dumps({"source_language": src_name, "target_language": tgt_name,
                           "items": texts}, ensure_ascii=False)
        content = self._chat([{"role": "system", "content": system},
                              {"role": "user", "content": user}])
        content = re.sub(r"^```(?:json)?|```$", "", content.strip(), flags=re.MULTILINE).strip()
        try:
            arr = json.loads(content)
        except Exception as exc:  # noqa: BLE001
            raise TranslationError(f"大模型返回格式无法解析：{content[:120]}") from exc
        if not isinstance(arr, list):
            raise TranslationError("大模型返回不是数组")
        out = []
        for i, original in enumerate(texts):
            val = arr[i] if i < len(arr) else original
            out.append(str(val) if val is not None else original)
        return out


# =====================================================================
# 18) 本地 Ollama（OpenAI 兼容，无需联网、无需 Key）
# =====================================================================
class OllamaTranslator(LLMTranslator):
    name = "ollama"
    display_name = "本地 Ollama（离线，无需 Key）"
    needs_key = False
    offline = True

    def __init__(self, cfg: dict):
        oc = cfg.get("ollama", {})
        self._base = (oc.get("base_url") or "http://127.0.0.1:11434/v1").rstrip("/")
        self._key = "ollama"
        self._model = (oc.get("model") or "qwen2.5:7b").strip()
        self._timeout = float(oc.get("timeout", 60))


# =====================================================================
# 19) Argos Translate（纯离线，需语言包）
# =====================================================================
class NllbTranslator(BaseTranslator):
    """NLLB-200 本地多语模型（约 200 语种），模型在 models/nllb-600m-int8。"""
    name = "nllb"
    display_name = "NLLB 离线大模型（200 语种，需下载约 600MB）"
    offline = True

    def __init__(self, cfg: dict):
        from .offline import NllbEngine
        self._engine = NllbEngine(cfg)
        ok, msg = self._engine.available()
        if not ok:
            raise TranslationError(msg)

    def available(self) -> Tuple[bool, str]:
        return self._engine.available()

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        src_code = src if src != "auto" else detect_source(texts)
        try:
            return self._engine.translate_batch(texts, src_code, tgt)
        except TranslationError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TranslationError(f"NLLB 离线翻译失败：{type(exc).__name__}: {exc}") from exc


class ArgosTranslator(BaseTranslator):
    """Argos 轻量语对包；直连包缺失时经英语枢转。模型在 models/argos。"""
    name = "argos"
    display_name = "Argos 离线语对包（中英等常用方向，可经英语枢转）"
    offline = True

    def __init__(self, cfg: dict):
        from .offline import ArgosManager
        self._mgr = ArgosManager(cfg)
        self._pivot = bool((cfg.get("offline") or {}).get("argos_pivot_en", True))
        pairs = self._mgr.installed_pairs()
        if not pairs:
            raise TranslationError("未安装 Argos 语对包，可在设置「离线模型」页下载")

    def available(self) -> Tuple[bool, str]:
        pairs = self._mgr.installed_pairs()
        if not pairs:
            return False, "未安装 Argos 语对包"
        return True, f"已安装 {len(pairs)} 个语对"

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        src_code = src if src != "auto" else detect_source(texts)
        try:
            return self._mgr.translate_batch(
                texts, src_code, tgt, pivot_en=self._pivot)
        except TranslationError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TranslationError(f"Argos 离线翻译失败：{type(exc).__name__}: {exc}") from exc


# =====================================================================
# 注册表
# =====================================================================
PROVIDERS: Dict[str, type] = {
    "google_free": GoogleFreeTranslator,
    "reverso": ReversoTranslator,
    "mymemory": MyMemoryTranslator,
    "bing_free": BingFreeTranslator,
    "deepl_free": DeepLFreeTranslator,
    "youdao_free": YoudaoFreeTranslator,
    "sogou_free": SogouFreeTranslator,
    "tencent_free": TencentFreeTranslator,
    "libre": LibreTranslator,
    "lingva": LingvaTranslator,
    "baidu_api": BaiduTranslator,
    "youdao_api": YoudaoTranslator,
    "tencent_api": TencentTranslator,
    "caiyun_api": CaiyunTranslator,
    "papago_api": PapagoTranslator,
    "deepl": DeepLTranslator,
    "llm": LLMTranslator,
    "ollama": OllamaTranslator,
    "nllb": NllbTranslator,
    "argos": ArgosTranslator,
}

# 自动模式的默认顺序：优先「一次能翻多条」的批量源，把逐条请求的慢源排在后面。
# 谷歌免费接口支持一次多 q 批量且并发分块最快，实测 60 行约 0.6 秒；国内不通时预检会直接跳过。
DEFAULT_AUTO_ORDER = [
    "google_free", "reverso", "mymemory", "bing_free", "deepl_free",
    "libre", "llm", "lingva", "youdao_free", "sogou_free",
    "baidu_api", "youdao_api", "tencent_api", "caiyun_api",
    "papago_api", "deepl", "ollama", "argos", "nllb",
]

# 逐条发请求（逐行 N 次 RTT）的源：自动链中排在批量源之后，避免整屏翻译被拖慢
SLOW_PER_ITEM = {
    "bing_free", "youdao_free", "sogou_free", "tencent_free", "lingva",
    "tencent_api", "caiyun_api", "papago_api", "deepl",
}

PROVIDER_NOTES = {
    "auto": "自动挑一个当下可用的源：优先免费的谷歌/Reverso/MyMemory，失败自动换下一个，并指数退避冷却坏接口。推荐。",
    "google_free": "谷歌翻译公开接口（clients5 域名），免 Key、支持批量，国内多数网络可直连。",
    "reverso": "Reverso 公开接口，句子通顺，语种多；免 Key。",
    "mymemory": "MyMemory 免费接口，免登录；按天限额度，超了会返回 429。",
    "bing_free": "必应翻译网页版 token，免 Key；触发风控时返回空，会自动换源。",
    "deepl_free": "DeepL 网页版 jsonrpc，免 Key；官方常提示“客户端版本过旧”，不稳定。",
    "youdao_free": "有道网页版，改版后多数网络要求登录，基本不可用，仅作备用。",
    "sogou_free": "搜狗网页版需要签名校验，常被风控，仅作备用。",
    "tencent_free": "腾讯交互翻译 transmart，免 Key；部分地区网络不可达。",
    "libre": "LibreTranslate：公共实例多需 Key/自建，可在 microsoft 上自建后填 URL。",
    "lingva": "Lingva 是谷歌翻译镜像，公共实例常关停，建议自建后填 URL。",
    "baidu_api": "百度翻译开放平台：注册后填 appid 与密钥，标准版每月有免费字符额度。",
    "youdao_api": "有道智云：注册应用后填应用 ID 与应用密钥，有免费额度。",
    "tencent_api": "腾讯云机器翻译：填 SecretId/SecretKey，每月 500 万字符免费额度。",
    "caiyun_api": "彩云小译：填 token，仅支持中/英/日互译。",
    "papago_api": "Naver Papago：填 Client ID/Secret，每日有免费额度。",
    "deepl": "DeepL 官方 API：填 Key，Free 版走 api-free.deepl.com。",
    "llm": "任意 OpenAI 兼容大模型：DeepSeek、通义、智谱、Kimi、OpenAI 均可，质量最好。",
    "ollama": "本地 Ollama：先 ollama pull qwen2.5:7b，再填 http://127.0.0.1:11434/v1。",
    "nllb": "NLLB-200 离线大模型（CTranslate2 int8）：一个模型支持约 200 个语种，首次加载需几秒、占约 600MB 内存；在「离线模型」页下载。",
    "argos": "Argos 轻量离线语对包：中英方向体积小、速度快，缺直连包时自动经英语枢转；在「离线模型」页下载。",
}


def provider_items() -> List[Tuple[str, str]]:
    """给设置面板用的下拉项：标题带分组前缀，值是 provider id。"""
    items = [("★ 自动选择（推荐，失败自动换源）", "auto")]
    order = list(DEFAULT_AUTO_ORDER) + [p for p in PROVIDERS if p not in DEFAULT_AUTO_ORDER]
    for pid in order:
        cls = PROVIDERS[pid]
        if cls.needs_key:
            prefix = "Key · "
        elif cls.offline:
            prefix = "离线 · "
        else:
            prefix = "免费 · "
        items.append((prefix + cls.display_name, pid))
    return items


# ---------------------------------------------------------------------
# 缓存（按 src|tgt|text 存，换引擎也能命中；清空见 TranslationCache.clear）
# ---------------------------------------------------------------------
class _CacheStore:
    """进程内共享缓存仓库：多个选区共用同一份内存缓存，避免重复请求 API 和互相覆盖文件。"""

    __slots__ = ("data", "dirty", "lock", "io_lock", "loaded")

    def __init__(self):
        self.data: Dict[str, str] = {}
        self.dirty = False
        self.lock = threading.RLock()
        self.io_lock = threading.Lock()
        self.loaded = False


class TranslationCache:
    """按「src|tgt|text」存翻译结果；同一路径的实例在进程内共享数据（多选区共用）。"""

    _stores: Dict[str, _CacheStore] = {}
    _stores_guard = threading.Lock()

    def __init__(self, path: str = os.path.join(CACHE_DIR, "translation_cache.json"),
                 max_entries: int = 8000, enabled: bool = True):
        self.path = os.path.abspath(path)
        self.max_entries = int(max_entries)
        self.enabled = bool(enabled)
        with TranslationCache._stores_guard:
            store = TranslationCache._stores.get(self.path)
            if store is None:
                store = _CacheStore()
                TranslationCache._stores[self.path] = store
        self._store = store
        self._lock = store.lock
        with self._lock:
            # 只从磁盘加载一次；之后各选区/设置面板都读写同一份内存数据
            if not store.loaded:
                store.loaded = True
                self._load_locked()

    def _load_locked(self) -> None:
        self._store.data = {}
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                self._store.data = {str(k): str(v) for k, v in raw.items()}
        except Exception:
            self._store.data = {}

    @staticmethod
    def _key(src: str, tgt: str, text: str) -> str:
        return hashlib.sha1(f"{src}|{tgt}|{text}".encode("utf-8")).hexdigest()

    def get(self, src: str, tgt: str, text: str) -> Optional[str]:
        if not self.enabled:
            return None
        with self._lock:
            return self._store.data.get(self._key(src, tgt, text))

    def put(self, src: str, tgt: str, text: str, translated: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            data = self._store.data
            if len(data) >= self.max_entries:
                for k in list(data.keys())[: max(1, self.max_entries // 10)]:
                    data.pop(k, None)
            data[self._key(src, tgt, text)] = translated
            self._store.dirty = True

    def clear(self) -> None:
        with self._lock:
            self._store.data.clear()
            self._store.dirty = True
        self.save()

    def save(self) -> None:
        if not self.enabled:
            return
        store = self._store
        # 先拿 IO 锁再取最新快照：多个选区同时保存时，最后一个写入的包含全部最新条目
        with store.io_lock:
            with self._lock:
                if not store.dirty:
                    return
                snapshot = dict(store.data)
                store.dirty = False
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                tmp = f"{self.path}.{os.getpid()}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(snapshot, f, ensure_ascii=False)
                os.replace(tmp, self.path)
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    store.dirty = True
                log.debug("翻译缓存写入失败: %s", exc)


# ---------------------------------------------------------------------
# 对外服务：缓存 → 候选链 → 冷却 → 回写缓存
# ---------------------------------------------------------------------
class TranslationService:
    def __init__(self, cfg: dict):
        self.cache = TranslationCache(enabled=bool(cfg.get("cache_enabled", True)))
        self.last_error: str = ""
        self.last_provider: str = ""
        self.last_fallback: str = ""
        self.stats = {"requests": 0, "hits": 0, "errors": 0}
        self._inst: Dict[str, BaseTranslator] = {}
        self._init_err: Dict[str, str] = {}
        self._sticky = ""
        self._sticky_until = 0.0
        self.reload(cfg)

    # ---------- 语言/跳过判断 ----------
    @staticmethod
    def _already_target(text: str, tgt: str) -> bool:
        """判断这段文字是否已经是目标语言（避免把中文界面再翻成英文、或反过来）。"""
        compact = re.sub(r"\s", "", text)
        if not compact:
            return True
        cjk = len(re.findall(f"[{CJK_CHARS}]", compact))
        if tgt.startswith("zh") or tgt in ("ja", "ko"):
            return cjk >= 3
        if tgt == "en":
            return cjk == 0 and bool(re.search("[A-Za-z]", compact))
        return False

    @staticmethod
    def _skip_text(text: str) -> bool:
        """纯数字、纯符号、URL、邮箱、版本号等不必送翻译，省请求。"""
        t = text.strip()
        if not t:
            return True
        if re.match(r"^(https?://|www\.|[\w.+-]+@[\w-]+\.[\w.]+$)", t):
            return True
        if not re.search(r"[0-9A-Za-z\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", t):
            return True
        if len(t) <= 2 and not re.search(r"[A-Za-z]{2}|[\u4e00-\u9fff]{2}", t):
            return True
        return False

    # ---------- 配置 ----------
    def reload(self, cfg: dict) -> None:
        self._cfg = cfg
        src = cfg.get("source_lang") or cfg.get("source") or "auto"
        tgt = cfg.get("target_lang") or cfg.get("target") or "zh-CN"
        # 防止把截图区域的 target 字典当语言码（完整配置直接传进来时）
        self._src = src if isinstance(src, str) else "auto"
        self._tgt = tgt if isinstance(tgt, str) and tgt in LANG_NAMES else "zh-CN"
        self.provider_name = cfg.get("provider", "auto")
        try:
            self._max_attempts = max(1, min(6, int(cfg.get("max_attempts", 3) or 3)))
        except Exception:
            self._max_attempts = 3
        order = cfg.get("auto_order") or DEFAULT_AUTO_ORDER
        self._auto_order = [p for p in order if p in PROVIDERS]
        if self.provider_name != "auto" and self.provider_name not in PROVIDERS:
            self.last_error = f"未知翻译服务：{self.provider_name}"
            self.provider_name = "auto"
        # 配置变化后重建实例（Key/URL 可能改了）
        self._inst.clear()
        self._init_err.clear()

    def _get(self, name: str) -> Optional[BaseTranslator]:
        if name in self._inst:
            return self._inst[name]
        if name in self._init_err:
            return None
        try:
            # 免费/网页源单次请求超时压到 6 秒内，避免某个源抽风时整帧卡十几秒；
            # 大模型/Ollama 保留用户设置的长超时（生成本来就慢）。
            tcfg = dict(self._cfg)
            if name not in ("llm", "ollama", "argos", "nllb"):
                try:
                    base_to = float(tcfg.get("timeout", 8) or 8)
                except Exception:
                    base_to = 8.0
                tcfg["timeout"] = max(2.0, min(base_to, 6.0))
            self._inst[name] = PROVIDERS[name](tcfg)
            return self._inst[name]
        except Exception as exc:  # noqa: BLE001
            self._init_err[name] = str(exc)
            log.debug("翻译源 %s 不可用：%s", name, exc)
            return None

    def _candidates(self) -> List[BaseTranslator]:
        """按顺序给出可用候选：手动模式=主源(+兜底)；自动模式=按健康度排序。"""
        primary = None
        if self.provider_name != "auto":
            primary = self._get(self.provider_name)
            if primary is not None and not self._cfg.get("fallback_online", True):
                return [primary]
            # 用户手选的源如果正在冷却（预检不通/刚失败），先走兜底，避免每帧卡十几秒
            if primary is not None and _cooling(primary.name) > 0 and self._cfg.get(
                    "fallback_online", True):
                primary = None
        names = list(self._auto_order)
        sticky = self._sticky if (self._sticky and time.time() < self._sticky_until
                                  and self._sticky in names) else ""
        usable, cooling = [], []
        for n in names:
            if n == self.provider_name:
                continue
            tr = self._get(n)
            if tr is None:
                continue
            (cooling if _cooling(n) > 0 else usable).append(tr)
        # 粘住的可用源保持第一；其余候选里把批量源放前、逐条慢源放后（保持原有相对顺序）
        if sticky:
            picked = [tr for tr in usable if tr.name == sticky]
            rest = [tr for tr in usable if tr.name != sticky]
            rest.sort(key=lambda tr: 1 if tr.name in SLOW_PER_ITEM else 0)
            usable = picked + rest
        else:
            usable.sort(key=lambda tr: 1 if tr.name in SLOW_PER_ITEM else 0)
        chain = ([primary] if primary else []) + usable
        if not chain:  # 全在冷却：挑冷却最快结束的硬试
            chain = cooling
        return chain

    # ---------- 主入口 ----------
    def translate(self, texts: List[str], src: Optional[str] = None,
                  tgt: Optional[str] = None) -> List[str]:
        """返回与输入等长的译文列表；失败的位置保留原文，原因写入 last_error。"""
        src = src or self._src
        tgt = tgt or self._tgt
        if not texts:
            return []
        if src == tgt and src != "auto":
            return list(texts)

        result: List[Optional[str]] = [None] * len(texts)
        pending: List[int] = []
        for i, text in enumerate(texts):
            if self._skip_text(text) or self._already_target(text, tgt):
                result[i] = text
                continue
            hit = self.cache.get(src, tgt, text)
            if hit is not None:
                result[i] = hit
                self.stats["hits"] += 1
            else:
                pending.append(i)

        if not pending:
            return [r if r is not None else texts[i] for i, r in enumerate(result)]

        batch = [texts[i] for i in pending]
        errors: List[str] = []
        self.last_provider = ""
        self.last_fallback = ""
        for attempt, tr in enumerate(self._candidates()):
            if attempt >= self._max_attempts:
                errors.append(f"已达到最多尝试 {self._max_attempts} 个翻译源的上限，其余源跳过")
                break
            try:
                self.stats["requests"] += 1
                translated = tr.translate_batch(batch, src, tgt)
                if len(translated) != len(batch):
                    raise TranslationError("翻译结果数量与原文不一致")
                for idx, out in zip(pending, translated):
                    if not out:
                        out = texts[idx]
                    result[idx] = out
                    self.cache.put(src, tgt, texts[idx], out)
                _mark_ok(tr.name)
                self.last_provider = tr.name
                self._sticky = tr.name
                self._sticky_until = time.time() + 120
                self.last_error = ""
                if errors:
                    self.last_fallback = errors[0]
                break
            except Exception as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                _mark_fail(tr.name)
                errors.append(f"{tr.name}: {exc}")
                log.warning("翻译失败（%s）：%s", tr.name, exc)
        else:
            self.last_error = "所有翻译源均失败：" + "；".join(errors[-2:]) if errors else ""

        if self.last_provider:
            # 有成功源时，把成功源写进状态，便于界面显示
            pass
        return [r if r is not None else texts[i] for i, r in enumerate(result)]

    def clear_cache(self) -> None:
        self.cache.clear()

    def health(self) -> Dict[str, dict]:
        return health_snapshot()


_WARMED = False

# 各引擎用于 TCP 预检的域名（1.5~2 秒连通性探测，避免首帧卡在被墙的接口上）
PROBE_HOSTS = {
    "google_free": "clients5.google.com",
    "reverso": "api.reverso.net",
    "mymemory": "api.mymemory.translated.net",
    "bing_free": "www.bing.com",
    "deepl_free": "www2.deepl.com",
    "youdao_free": "fanyi.youdao.com",
    "sogou_free": "fanyi.sogou.com",
    "tencent_free": "transmart.qq.com",
    "baidu_api": "fanyi-api.baidu.com",
    "youdao_api": "openapi.youdao.com",
    "tencent_api": "tmt.tencentcloudapi.com",
    "caiyun_api": "api.interpreter.caiyunai.com",
    "papago_api": "openapi.naver.com",
    "deepl": "api-free.deepl.com",
}


def _host_of(url: str) -> str:
    from urllib.parse import urlparse
    try:
        return urlparse(url).hostname or ""
    except Exception:
        return ""


def precheck(cfg: dict, timeout: float = 2.0) -> Dict[str, bool]:
    """并发做 TCP:443 连通性预检，不通的直接冷却 5 分钟。

    国内直连谷歌经常被丢包：不预检的话，第一帧会在一个不可达的 IP 上耗十几秒。
    """
    import socket
    from concurrent.futures import ThreadPoolExecutor

    targets: Dict[str, Tuple[str, int]] = {}
    for name in (cfg.get("auto_order") or DEFAULT_AUTO_ORDER):
        if name not in PROVIDERS:
            continue
        # 没填 Key / 没装依赖的源根本不可能用，别浪费时间探测
        try:
            ok_avail, _msg = PROVIDERS[name](cfg).available()
        except Exception:  # noqa: BLE001
            continue
        if not ok_avail:
            continue
        host = PROBE_HOSTS.get(name)
        port = 443
        if name == "libre":
            host = _host_of(cfg.get("libre", {}).get("url", ""))
        elif name == "lingva":
            host = _host_of(cfg.get("lingva", {}).get("url", ""))
        elif name == "llm":
            host = _host_of(cfg.get("llm", {}).get("base_url", ""))
        elif name == "ollama":
            host = _host_of(cfg.get("ollama", {}).get("base_url", ""))
            port = 11434
        if not host:
            continue
        targets[name] = (host, port)

    def alive(item):
        name, (h, p) = item
        try:
            with socket.create_connection((h, p), timeout=timeout):
                return name, True
        except Exception:
            return name, False

    result: Dict[str, bool] = {}
    if not targets:
        return result
    with ThreadPoolExecutor(max_workers=min(10, len(targets))) as ex:
        for name, ok in ex.map(alive, targets.items()):
            result[name] = ok
            if not ok:
                _cool(name, 300)
                log.info("翻译源 %s 预检不通（%s），本轮跳过", name, targets[name][0])
    return result


def warmup(cfg: dict) -> None:
    """后台预热：TCP 预检 + 对第一个可用源做一次真实翻译（完成 DNS/TLS 握手）。

    首次访问国外接口要做 DNS + TLS 握手，实测 4~9 秒；提前在后台做一次，
    用户第一帧就能在 1~2 秒内看到译文。失败也无所谓，正式请求会自己重试。
    """
    global _WARMED
    if _WARMED:
        return
    _WARMED = True

    def run() -> None:
        try:
            ok = precheck(cfg)
            if ok and not any(ok.values()):
                log.info("所有翻译源预检均不通，跳过预热")
                return
            svc = TranslationService({**cfg, "cache_enabled": False})
            svc.translate(["Hello"])
        except Exception as exc:  # noqa: BLE001
            log.debug("翻译源预热失败：%s", exc)

    threading.Thread(target=run, daemon=True, name="translate-warmup").start()


def test_translation(cfg: dict, text: str = "Hello, world! This is a screen translation test.") -> Tuple[str, str]:
    """设置面板的「测试翻译」按钮：返回 (译文, 实际使用的引擎 + 耗时)。

    cfg 既可以是完整应用配置（含 translate/language），也可以只传 translate 段。
    """
    if isinstance(cfg.get("translate"), dict):
        tc = dict(cfg["translate"])
        lang = cfg.get("language", {}) or {}
        tc["source_lang"] = lang.get("source", "auto")
        tc["target_lang"] = lang.get("target", "zh-CN")
    else:
        tc = dict(cfg)
    svc = TranslationService({**tc, "cache_enabled": False})
    t0 = time.perf_counter()
    out = svc.translate([text])[0]
    dt = (time.perf_counter() - t0) * 1000
    if out == text and svc.last_error:
        raise TranslationError(svc.last_error)
    name = svc.last_provider or svc.provider_name
    info = f"{name} · {dt:.0f}ms"
    if svc.last_fallback:
        info += f"（首选 {svc.provider_name} 失败，已自动换源）"
    return out, info
