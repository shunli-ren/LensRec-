"""第三轮探测：更多免费源。"""
import json
import re
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
SENT = "Connection timeout is 30 seconds, please restart the application."


def youdao_dict_translate():
    r = requests.get("https://dict.youdao.com/translate",
                     params={"doctype": "json", "type": "EN2ZH_CN", "i": SENT},
                     timeout=8, headers={"User-Agent": UA})
    return f"{r.status_code} {r.text[:200]}"


def clients5_google():
    r = requests.get("https://clients5.google.com/translate_a/t",
                     params={"client": "dict-chrome-ex", "sl": "en", "tl": "zh-CN", "q": SENT},
                     timeout=8, headers={"User-Agent": UA})
    return f"{r.status_code} {r.text[:150]}"


def papago():
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": "https://papago.naver.com/",
                      "Accept": "application/json"})
    html = s.get("https://papago.naver.com/", timeout=8).text
    m = re.search(r'src="(/[^"]*papago[^"]*\.js)"', html) or re.search(r'src="(main[^"]*\.js)"', html)
    if not m:
        return f"page {len(html)} no js"
    js = s.get("https://papago.naver.com" + m.group(1), timeout=10).text
    ver = re.search(r'v1\.\d+\.\d+_[a-f0-9]+', js)
    key = re.search(r'"([A-Za-z0-9+/=]{40,})"', js)
    return f"js={len(js)} ver={bool(ver)} key={bool(key)}"


def reverso():
    r = requests.post("https://api.reverso.net/translate/v1/translation",
                      json={"format": "text", "from": "eng", "to": "chi", "input": SENT,
                            "options": {"sentenceSplitter": True, "origin": "translation.web",
                                        "contextResults": True, "languageDetection": True}},
                      timeout=10, headers={"User-Agent": UA, "Origin": "https://www.reverso.net",
                                           "Referer": "https://www.reverso.net/"})
    return f"{r.status_code} {r.text[:200]}"


def tartu():
    r = requests.post("https://api.tartunlp.ai/translation/v2",
                      json={"text": SENT, "src": "en", "tgt": "zh"},
                      timeout=10, headers={"User-Agent": UA})
    return f"{r.status_code} {r.text[:150]}"


def libre(k):
    r = requests.post(f"https://{k}/translate",
                      json={"q": SENT, "source": "en", "target": "zh", "format": "text"},
                      timeout=6, headers={"User-Agent": UA})
    return f"{r.status_code} {r.text[:90]}"


def lingva(k):
    r = requests.get(f"https://{k}/api/v1/en/zh/{requests.utils.quote(SENT)}", timeout=8,
                     headers={"User-Agent": UA})
    return f"{r.status_code} {r.text[:90]}"


def deepl_ua():
    rid = 2000000 + int(time.time()) % 100000
    body = {"jsonrpc": "2.0", "method": "LMT_handle_texts",
            "params": {"texts": [{"text": SENT, "requestAlternatives": 0}], "splitting": "newlines",
                        "lang": {"source_lang_user_selected": "EN", "target_lang": "ZH"},
                        "timestamp": int(time.time() * 1000)},
            "id": rid}
    tries = ["DeepL/16276046 CFNetwork/1410.0.3 Darwin/22.6.0",
             "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"]
    out = []
    for ua in tries:
        r = requests.post("https://www2.deepl.com/jsonrpc", json=body, timeout=8,
                          headers={"User-Agent": ua, "Content-Type": "application/json",
                                   "Referer": "https://www.deepl.com/", "Origin": "https://www.deepl.com"})
        out.append(f"{r.status_code}:{r.text[60:130]}")
    return " | ".join(out)


def bing_client():
    # Bing 新版 Edge 侧边栏接口
    s = requests.Session()
    s.headers.update({"User-Agent": UA})
    r = s.get("https://www.bing.com/translator", timeout=10)
    cookies = s.cookies.get_dict()
    ab = re.search(r'params_AbusePreventionHelper\s*=\s*\[([0-9]+),"([^"]+)"', r.text)
    IG = re.search(r'IG:"([^"]+)"', r.text)
    iid = re.search(r'data-iid="([^"]+)"', r.text)
    if not (ab and IG and iid):
        return f"parse fail {r.status_code} {r.url}"
    url = ("https://www.bing.com/ttranslatev3?isVertical=1&IG=%s&IID=%s.%d&SFX=1"
           % (IG.group(1), iid.group(1), int(time.time() * 1000)))
    r2 = s.post(url, data={"from": "en", "to": "zh-Hans", "text": SENT, "token": ab.group(2),
                           "key": ab.group(1)},
                headers={"Referer": "https://www.bing.com/translator", "Origin": "https://www.bing.com"},
                timeout=10, allow_redirects=True)
    return f"{r2.status_code} {r2.url[:60]} {r2.text[:120]}"


TESTS = {
    "youdao_dict": youdao_dict_translate,
    "clients5": clients5_google,
    "papago": papago,
    "reverso": reverso,
    "tartu": tartu,
    "deepl_ua": deepl_ua,
    "bing_client": bing_client,
    "libre_argos": lambda: libre("translate.argosopentech.com"),
    "libre_vern": lambda: libre("lt.vern.cc"),
    "lingva_zig": lambda: lingva("lingva.lunar.icu"),
}

if __name__ == "__main__":
    only = sys.argv[1:] or list(TESTS)
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {k: ex.submit(TESTS[k]) for k in only}
        for k, f in futs.items():
            try:
                print(f"[{k}] {f.result()}")
            except Exception as e:
                print(f"[{k}] ERR {type(e).__name__} {str(e)[:80]}")
