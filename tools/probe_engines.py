"""探测本机可用的免费翻译接口（开发用，不打包）。"""
import json
import re
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import requests

UA_MOZ = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
TEXT = "Network Settings"


def t_google():
    r = requests.get("https://translate.googleapis.com/translate_a/single",
                     params={"client": "gtx", "sl": "en", "tl": "zh-CN", "dt": "t", "q": TEXT},
                     timeout=8, headers={"User-Agent": UA_MOZ})
    return f"{r.status_code} {r.text[:90]}"


def t_edge():
    tok = requests.get("https://edge.microsoft.com/translate/auth", timeout=8,
                       headers={"User-Agent": UA_MOZ})
    if tok.status_code != 200:
        return f"auth {tok.status_code} {tok.text[:80]}"
    jw = tok.text.strip()
    r = requests.post("https://api-edge.cognitive.microsofttranslator.com/translate",
                      params={"api-version": "3.0", "from": "en", "to": "zh-Hans"},
                      json=[{"Text": TEXT}], timeout=8,
                      headers={"Authorization": f"Bearer {jw}", "User-Agent": UA_MOZ,
                               "Content-Type": "application/json"})
    return f"auth ok len={len(jw)} -> {r.status_code} {r.text[:110]}"


def t_youdao_legacy():
    r = requests.get("https://fanyi.youdao.com/translate",
                     params={"doctype": "json", "type": "EN2ZH_CN", "i": TEXT},
                     timeout=8, headers={"User-Agent": UA_MOZ, "Referer": "https://fanyi.youdao.com/"})
    return f"{r.status_code} {r.text[:110]}"


def t_youdao_dict():
    r = requests.get("https://dict.youdao.com/jsonapi",
                     params={"q": TEXT, "dict": '{"count":2,"dicts":[["ec"]]}'},
                     timeout=8, headers={"User-Agent": UA_MOZ})
    return f"{r.status_code} {r.text[:110]}"


def t_tencent():
    payload = {"header": {"fn": "auto_translation", "client_key":
                          "browser-chrome-126.0.0-Windows_10-undefined-undefined-1.0.0-undefined"},
               "type": "plain", "model_category": "normal", "source": {"lang": "en", "text_list": [TEXT]},
               "target": {"lang": "zh"}}
    r = requests.post("https://transmart.qq.com/api/imt", json=payload, timeout=8,
                      headers={"User-Agent": UA_MOZ, "Referer": "https://transmart.qq.com/zh-CN/index",
                               "Origin": "https://transmart.qq.com"})
    return f"{r.status_code} {r.text[:130]}"


def t_sogou():
    payload = {"from": "en", "to": "zh-CHS", "text": TEXT, "uuid": str(uuid.uuid4()),
               "client": "pc", "fr": "browser_pc", "needQc": 1}
    r = requests.post("https://fanyi.sogou.com/api/transpc/text/result", json=payload, timeout=8,
                      headers={"User-Agent": UA_MOZ, "Referer": "https://fanyi.sogou.com/text",
                               "Origin": "https://fanyi.sogou.com"})
    return f"{r.status_code} {r.text[:130]}"


def t_deepl_free():
    # 网页版 jsonrpc，无需 Key
    rid = 100000 + int(time.time()) % 10000
    body = {"jsonrpc": "2.0", "method": "LMT_handle_texts",
            "params": {"texts": [{"text": TEXT, "requestAlternatives": 0}],
                       "splitting": "newlines", "lang": {"source_lang_user_selected": "EN",
                                                        "target_lang": "ZH"},
                       "timestamp": int(time.time() * 1000), "commonJobParams": {"wasSpoken": False}},
            "id": rid}
    s = json.dumps(body, ensure_ascii=False)
    r = requests.post("https://www2.deepl.com/jsonrpc", data=s.encode(), timeout=8,
                      headers={"User-Agent": UA_MOZ, "Content-Type": "application/json",
                               "Referer": "https://www.deepl.com/", "Origin": "https://www.deepl.com"})
    return f"{r.status_code} {r.text[:130]}"


def t_baidu_sug():
    r = requests.get("https://fanyi.baidu.com/sug", data={"kw": TEXT}, timeout=8,
                     headers={"User-Agent": UA_MOZ})
    return f"{r.status_code} {r.text[:110]}"


def t_libre(k):
    url = f"https://{k}/translate"
    r = requests.post(url, json={"q": TEXT, "source": "en", "target": "zh", "format": "text"},
                      timeout=6, headers={"User-Agent": UA_MOZ})
    return f"{r.status_code} {r.text[:100]}"


def t_yandex():
    r = requests.get("https://translate.yandex.com/", timeout=8, headers={"User-Agent": UA_MOZ})
    return f"{r.status_code} len={len(r.text)}"


TESTS = {
    "google": t_google,
    "edge_ms": t_edge,
    "youdao_legacy": t_youdao_legacy,
    "youdao_dict": t_youdao_dict,
    "tencent": t_tencent,
    "sogou": t_sogou,
    "deepl_free": t_deepl_free,
    "baidu_sug": t_baidu_sug,
    "yandex": t_yandex,
    "libre_fedilab": lambda: t_libre("translate.fedilab.app"),
    "libre_de": lambda: t_libre("libretranslate.de"),
}

if __name__ == "__main__":
    only = sys.argv[1:] or list(TESTS)
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {k: ex.submit(TESTS[k]) for k in only}
        for k, f in futs.items():
            try:
                print(f"[{k}] {f.result()}")
            except Exception as e:
                print(f"[{k}] ERR {type(e).__name__} {str(e)[:90]}")
