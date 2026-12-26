"""第二轮探测：句子级免费接口。"""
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


def iciba():
    r = requests.post("https://fy.iciba.com/ajax.php?a=fy", data={"f": "en", "t": "zh", "w": SENT},
                      timeout=8, headers={"User-Agent": UA, "Referer": "https://www.iciba.com/"})
    return f"{r.status_code} {r.text[:150]}"


def youdao_sent():
    r = requests.get("https://dict.youdao.com/jsonapi",
                     params={"q": SENT, "dict": '{"count":2,"dicts":[["fanyi"]]}'},
                     timeout=8, headers={"User-Agent": UA})
    return f"{r.status_code} {r.text[:200]}"


def edge_variants():
    out = []
    for host in ("https://edge.microsoft.com/translate/auth",
                 "https://edge.microsoft.com/translate/auth?client=edge"):
        r = requests.get(host, timeout=8, headers={"User-Agent": UA})
        out.append(f"{host.split('?')[0]}?{host.split('?')[-1][:6]}={r.status_code}:{len(r.text)}")
    return " ".join(out)


def deepl_v2():
    rid = 3000000 + int(time.time() * 1000) % 100000
    body = {
        "jsonrpc": "2.0", "method": "LMT_handle_texts",
        "params": {"texts": [{"text": SENT, "requestAlternatives": 0}],
                   "splitting": "newlines", "lang": {"source_lang_user_selected": "EN", "target_lang": "ZH"},
                   "timestamp": int(time.time() * 1000),
                   "commonJobParams": {"mode": "translate", "regionalVariant": "zh-Hans", "wasSpoken": False}},
        "id": rid,
    }
    s = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    r = requests.post("https://www2.deepl.com/jsonrpc", data=s.encode(), timeout=8,
                      headers={"User-Agent": UA, "Content-Type": "application/json",
                               "Accept": "*/*", "Referer": "https://www.deepl.com/translator",
                               "Origin": "https://www.deepl.com"})
    return f"{r.status_code} {r.text[:200]}"


def yandex():
    s = requests.Session()
    s.headers.update({"User-Agent": UA})
    page = s.get("https://translate.yandex.com/?source_lang=en&target_lang=zh", timeout=10).text
    m = re.search(r'"srv":"([^"]+)"', page) or re.search(r"srv=([0-9a-f]+)", page)
    if not m:
        return f"no srv token, page len={len(page)}"
    srv = m.group(1)
    r = s.post("https://translate.yandex.net/api/v1/tr.json/translate",
               params={"srv": srv, "lang": "en-zh"}, data={"text": SENT}, timeout=10,
               headers={"Content-Type": "application/x-www-form-urlencoded"})
    return f"srv={srv[:8]} -> {r.status_code} {r.text[:150]}"


def sogou_signed():
    text, f, t = SENT, "en", "zh-CHS"
    uid = str(uuid.uuid4())
    # 网页版签名：md5(from + to + text + secret + uuid)，secret 为公开常量
    import hashlib
    s = hashlib.md5(f"{f}{t}{text}109984457{uuid}".encode()).hexdigest()
    payload = {"from": f, "to": t, "text": text, "uuid": uid, "s": s, "client": "pc", "fr": "browser_pc"}
    r = requests.post("https://fanyi.sogou.com/api/transpc/text/result", json=payload, timeout=8,
                      headers={"User-Agent": UA, "Referer": "https://fanyi.sogou.com/text",
                               "Origin": "https://fanyi.sogou.com"})
    return f"{r.status_code} {r.text[:150]}"


def baidu_full():
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": "https://fanyi.baidu.com/"})
    home = s.get("https://fanyi.baidu.com/", timeout=8).text
    tok = re.search(r'window\.__INITIAL_STATE__.*?token[\'"]?\s*[:=]\s*[\'"]([a-f0-9]{20,})', home, re.S)
    sign = re.search(r"sign:\s*'([a-f0-9]{20,})'", home)
    return f"home={len(home)} token={bool(tok)} sign={bool(sign)}"


def mymemory():
    r = requests.get("https://api.mymemory.translated.net/get",
                     params={"q": "Network Settings", "langpair": "en|zh-CN"}, timeout=8,
                     headers={"User-Agent": UA})
    return f"{r.status_code} {r.text[:110]}"


def transmart2():
    r = requests.post("https://transmart.qq.com/api/imt",
                      json={"header": {"fn": "auto_translation", "client_key": "browser-chrome-120.0.0-Windows_10-1.0.0"},
                            "type": "plain", "model_category": "normal",
                            "source": {"lang": "en", "text_list": [SENT]}, "target": {"lang": "zh"}},
                      timeout=10, headers={"User-Agent": UA, "Referer": "https://transmart.qq.com/"})
    return f"{r.status_code} {r.text[:150]}"


TESTS = {"iciba": iciba, "youdao_sent": youdao_sent, "edge_auth": edge_variants,
         "deepl_v2": deepl_v2, "yandex": yandex, "sogou_signed": sogou_signed,
         "baidu_full": baidu_full, "mymemory": mymemory, "transmart": transmart2}

if __name__ == "__main__":
    only = sys.argv[1:] or list(TESTS)
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {k: ex.submit(TESTS[k]) for k in only}
        for k, f in futs.items():
            try:
                print(f"[{k}] {f.result()}")
            except Exception as e:
                print(f"[{k}] ERR {type(e).__name__} {str(e)[:80]}")
