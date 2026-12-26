# -*- coding: utf-8 -*-
"""离线模型下载器：NLLB-200（200 语种单模型）+ Argos 语对包。

用法：
    python tools/fetch_models.py                 # NLLB + 中英双向 Argos
    python tools/fetch_models.py --argos ja,ko  # 额外下载 en<->ja/ko
    python tools/fetch_models.py --all-argos     # 下载索引里全部语对（数 GB）
    python tools/fetch_models.py --no-nllb       # 只下 Argos

模型统一放到项目根的 models/ 下，打包时随目录版 exe 分发；
程序运行时也支持在设置面板里增量下载，不依赖本脚本。
"""
from __future__ import annotations

import argparse
import io
import os
import sys
import zipfile
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
MODELS = ROOT / "models"
ARGOS_DIR = MODELS / "argos"
NLLB_DIR = MODELS / "nllb-600m-int8"

INDEX_URLS = [
    "https://gh-proxy.com/https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json",
    "https://ghproxy.net/https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json",
    "https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json",
]
# 索引里的 argos-net.com 经常不稳，官方 CDN 同路径可替换
CDN_FALLBACK = "https://data.argosopentech.com/argospm/v1/{fname}"

NLLB_REPO = "JustFrederik/nllb-200-distilled-600M-ct2-int8"
NLLB_FILES = [
    "config.json", "model.bin", "sentencepiece.bpe.model",
    "shared_vocabulary.txt", "tokenizer.json", "tokenizer_config.json",
    "special_tokens_map.json",
]


def log(msg: str) -> None:
    print(msg, flush=True)


def fetch_index() -> list[dict]:
    last = None
    for url in INDEX_URLS:
        try:
            r = requests.get(url, timeout=30)
            r.raise_for_status()
            data = r.json()
            if isinstance(data, list) and data:
                log(f"[index] {url} -> {len(data)} 个语对")
                return data
        except Exception as exc:  # noqa: BLE001
            last = exc
            log(f"[index] 失败 {url}: {type(exc).__name__}")
    raise RuntimeError(f"Argos 索引全部不可用: {last}")


def _download(url: str, dest: Path) -> None:
    """流式下载，支持断点续传；dest 为最终文件，临时文件 .part。"""
    part = dest.with_suffix(dest.suffix + ".part")
    pos = part.stat().st_size if part.exists() else 0
    headers = {"Range": f"bytes={pos}-"} if pos else {}
    with requests.get(url, stream=True, timeout=(15, 60), headers=headers) as r:
        if r.status_code == 416 and dest.exists():
            return
        if r.status_code not in (200, 206):
            raise RuntimeError(f"HTTP {r.status_code} for {url}")
        total = int(r.headers.get("content-length", 0)) + pos
        mode = "ab" if r.status_code == 206 and pos else "wb"
        if mode == "wb":
            pos = 0
        done = pos
        last_pct = -1
        with open(part, mode) as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                if not chunk:
                    continue
                f.write(chunk)
                done += len(chunk)
                if total:
                    pct = int(done * 100 / total)
                    if pct >= last_pct + 5:
                        log(f"    {dest.name}: {pct}% ({done/1e6:.0f}/{total/1e6:.0f} MB)")
                        last_pct = pct
    part.rename(dest)


def install_argos(pkg: dict) -> None:
    code = pkg.get("code") or f"translate-{pkg['from_code']}_{pkg['to_code']}"
    out_dir = ARGOS_DIR / code.replace("translate-", "")
    if (out_dir / "metadata.json").exists():
        log(f"[argos] 已存在，跳过: {out_dir.name}")
        return
    fname = f"{code}-{pkg.get('package_version', '1_9')}.argosmodel"
    # 版本号里的点在文件名中是下划线（1.9 -> 1_9）
    ver = pkg.get("package_version", "1.9").replace(".", "_")
    candidates = list(pkg.get("links") or [])
    candidates.append(CDN_FALLBACK.format(fname=f"{code}-{ver}.argosmodel"))

    pkg_file = ARGOS_DIR / "packages" / f"{code}-{ver}.argosmodel"
    pkg_file.parent.mkdir(parents=True, exist_ok=True)
    last_exc = None
    if not pkg_file.exists():
        for url in candidates:
            try:
                log(f"[argos] 下载 {code} <- {url}")
                _download(url, pkg_file)
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                log(f"    失败: {type(exc).__name__}: {exc}")
                pkg_file.unlink(missing_ok=True)
        else:
            raise RuntimeError(f"{code} 所有下载地址失败: {last_exc}")

    log(f"[argos] 解压安装 {code}")
    out_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(pkg_file) as zf:
        zf.extractall(out_dir)
    # 兼容压缩包内多一层顶层目录的情况：把含 metadata.json 的子目录内容提上来
    if not (out_dir / "metadata.json").exists():
        subs = [p for p in out_dir.iterdir() if p.is_dir()]
        for sub in subs:
            if (sub / "metadata.json").exists():
                for item in sub.iterdir():
                    item.rename(out_dir / item.name)
                sub.rmdir()
                break
    if not (out_dir / "metadata.json").exists():
        raise RuntimeError(f"{code} 解压后未找到 metadata.json")
    log(f"[argos] 完成: {out_dir}")


def fetch_nllb() -> None:
    NLLB_DIR.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    from huggingface_hub import hf_hub_download

    for fname in NLLB_FILES:
        dest = NLLB_DIR / fname
        if dest.exists() and dest.stat().st_size > 0:
            log(f"[nllb] 已存在: {fname}")
            continue
        log(f"[nllb] 下载 {fname}")
        path = hf_hub_download(
            repo_id=NLLB_REPO, filename=fname,
            local_dir=str(NLLB_DIR),
            endpoint="https://hf-mirror.com",
        )
        log(f"[nllb] 完成: {path}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--argos", default="zh,zt",
                    help="除英语外要下载的语对代码，逗号分隔；自动包含 en<->xx 双向")
    ap.add_argument("--all-argos", action="store_true", help="下载索引内全部语对")
    ap.add_argument("--no-nllb", action="store_true")
    args = ap.parse_args()

    ARGOS_DIR.mkdir(parents=True, exist_ok=True)

    if not args.no_nllb:
        try:
            fetch_nllb()
        except Exception as exc:  # noqa: BLE001
            log(f"[nllb] 下载失败（不影响 Argos）: {type(exc).__name__}: {exc}")

    index = fetch_index()
    wanted: set[tuple[str, str]] = set()
    if args.all_argos:
        for p in index:
            wanted.add((p["from_code"], p["to_code"]))
    else:
        codes = {c.strip() for c in args.argos.split(",") if c.strip()}
        for c in codes:
            wanted.add(("en", c))
            wanted.add((c, "en"))

    by_pair = {(p["from_code"], p["to_code"]): p for p in index}
    ok = fail = 0
    for src, tgt in sorted(wanted):
        pkg = by_pair.get((src, tgt))
        if not pkg:
            log(f"[argos] 索引中没有 {src}->{tgt}，跳过")
            continue
        try:
            install_argos(pkg)
            ok += 1
        except Exception as exc:  # noqa: BLE001
            fail += 1
            log(f"[argos] {src}->{tgt} 安装失败: {exc}")
    log(f"全部结束：成功 {ok}，失败 {fail}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
