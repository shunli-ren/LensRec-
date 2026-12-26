# -*- coding: utf-8 -*-
"""离线翻译模型管理与本地推理。

两条离线路线：

1. NLLB-200-distilled-600M（CTranslate2 int8）：**一个模型覆盖约 200 个语种**，
   模型目录 ``models/nllb-600m-int8``，首次翻译时懒加载（约占 600MB 内存）。
2. Argos Translate 语对包：轻量（每包 40~80MB）、中英质量好，目录
   ``models/argos/<from>_<to>``；没有直连包时自动经英语枢转（src→en→tgt）。

模型下载与 ``tools/fetch_models.py`` 共用同一套目录约定；设置面板的
「离线模型」页通过 :class:`ModelDownloadWorker` 在后台下载，不卡 UI。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import requests

from .logging_setup import get_logger

log = get_logger("offline")


def _cpu_threads() -> int:
    """离线推理线程上限：避免 ctranslate2 默认占满全部核心导致电脑卡顿。"""
    return max(1, min(4, int(os.cpu_count() or 4)))

# ---------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------

def app_root() -> Path:
    """exe 所在目录（PyInstaller）或项目根目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def models_dir(cfg: Optional[dict] = None) -> Path:
    """模型根目录：配置 offline.models_dir 优先，否则 <程序目录>/models。"""
    custom = ""
    if cfg:
        custom = str((cfg.get("offline") or {}).get("models_dir") or "").strip()
    if custom:
        return Path(custom).expanduser()
    return app_root() / "models"


def nllb_dir(cfg: Optional[dict] = None) -> Path:
    return models_dir(cfg) / "nllb-600m-int8"


def argos_dir(cfg: Optional[dict] = None) -> Path:
    return models_dir(cfg) / "argos"


# ---------------------------------------------------------------------
# 语言码
# ---------------------------------------------------------------------

# 界面里 17 个常用语种 -> NLLB(FLORES-200) 语言码；NLLB 实际支持 200 种，
# 这里列出常用的，其余语种直接传 FLORES 码也能用。
NLLB_CODES: Dict[str, str] = {
    "auto": "eng_Latn",
    "zh-CN": "zho_Hans", "zh": "zho_Hans", "zh-TW": "zho_Hant", "zt": "zho_Hant",
    "en": "eng_Latn", "ja": "jpn_Jpan", "ko": "kor_Hang",
    "fr": "fra_Latn", "de": "deu_Latn", "ru": "rus_Cyrl", "es": "spa_Latn",
    "it": "ita_Latn", "pt": "por_Latn", "ar": "arb_Arab", "th": "tha_Thai",
    "vi": "vie_Latn", "id": "ind_Latn", "tr": "tur_Latn", "nl": "nld_Latn",
    "pl": "pol_Latn", "uk": "ukr_Cyrl", "hi": "hin_Deva", "bn": "ben_Beng",
    "fa": "pes_Arab", "he": "heb_Hebr", "el": "ell_Grek", "cs": "ces_Latn",
    "da": "dan_Latn", "fi": "fin_Latn", "sv": "swe_Latn", "nb": "nob_Latn",
    "ro": "ron_Latn", "hu": "hun_Latn", "sk": "slk_Latn", "bg": "bul_Cyrl",
    "sr": "srp_Cyrl", "hr": "hrv_Latn", "ca": "cat_Latn", "eu": "eus_Latn",
    "gl": "glg_Latn", "et": "est_Latn", "lv": "lvs_Latn", "lt": "lit_Latn",
    "sl": "slv_Latn", "sq": "als_Latn", "mk": "mkd_Cyrl", "my": "mya_Mymr",
    "km": "khm_Khmr", "lo": "lao_Laoo", "ms": "zsm_Latn", "tl": "tgl_Latn",
    "sw": "swh_Latn", "ur": "urd_Arab", "az": "aze_Latn", "ka": "kat_Geor",
    "hy": "hye_Armn", "mn": "khk_Cyrl", "kk": "kaz_Cyrl", "uz": "uzn_Latn",
}

# Argos 用 ISO 639-1；繁中是 zt
ARGOS_CODES: Dict[str, str] = {
    "zh-CN": "zh", "zh": "zh", "zh-TW": "zt", "zt": "zt",
    "en": "en", "ja": "ja", "ko": "ko", "fr": "fr", "de": "de", "ru": "ru",
    "es": "es", "it": "it", "pt": "pt", "ar": "ar", "th": "th", "vi": "vi",
    "id": "id", "tr": "tr", "nl": "nl", "pl": "pl", "uk": "uk", "hi": "hi",
}


def to_nllb_code(code: str) -> str:
    if not code or code == "auto":
        return "eng_Latn"
    if code in NLLB_CODES:
        return NLLB_CODES[code]
    base = code.split("-")[0].lower()
    return NLLB_CODES.get(base, "eng_Latn")


def to_argos_code(code: str) -> str:
    if not code or code == "auto":
        return "en"
    if code in ARGOS_CODES:
        return ARGOS_CODES[code]
    return code.split("-")[0].lower()


NLLB_REPO = "JustFrederik/nllb-200-distilled-600M-ct2-int8"
NLLB_FILES = [
    "config.json", "model.bin", "sentencepiece.bpe.model",
    "shared_vocabulary.txt", "tokenizer.json", "tokenizer_config.json",
    "special_tokens_map.json",
]
HF_MIRROR = "https://hf-mirror.com"


def download_nllb(cfg: Optional[dict] = None,
                  progress: Optional[Callable[[int, int, str], None]] = None,
                  cancel: Optional[threading.Event] = None) -> Path:
    """从 HF 镜像流式下载 NLLB 模型（支持断点续传）。"""
    d = nllb_dir(cfg)
    d.mkdir(parents=True, exist_ok=True)
    for fname in NLLB_FILES:
        dest = d / fname
        if dest.exists() and dest.stat().st_size > 0 and fname != "model.bin":
            continue
        if fname == "model.bin" and dest.exists() and dest.stat().st_size > 600_000_000:
            continue
        url = f"{HF_MIRROR}/{NLLB_REPO}/resolve/main/{fname}"
        part = dest.with_suffix(dest.suffix + ".part")
        pos = part.stat().st_size if part.exists() else 0
        headers = {"Range": f"bytes={pos}-"} if pos else {}
        with requests.get(url, stream=True, timeout=(15, 60), headers=headers) as r:
            if r.status_code not in (200, 206):
                raise RuntimeError(f"NLLB 下载 {fname} 失败：HTTP {r.status_code}")
            total = int(r.headers.get("content-length", 0)) + (
                pos if r.status_code == 206 else 0)
            mode = "ab" if r.status_code == 206 else "wb"
            if mode == "wb":
                pos = 0
            done = pos
            with open(part, mode) as f:
                for chunk in r.iter_content(1 << 20):
                    if cancel is not None and cancel.is_set():
                        raise RuntimeError("已取消下载")
                    if not chunk:
                        continue
                    f.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, total, f"下载 {fname}")
        part.rename(dest)
    if not (d / "model.bin").exists():
        raise RuntimeError("NLLB 下载结束但缺少 model.bin")
    return d


# ---------------------------------------------------------------------
# NLLB 本地推理（CTranslate2 + SentencePiece）
# ---------------------------------------------------------------------

class NllbEngine:
    """NLLB-200 int8 单模型，线程安全地懒加载。"""

    def __init__(self, cfg: Optional[dict] = None):
        self._dir = nllb_dir(cfg)
        off = (cfg or {}).get("offline") or {}
        self._device = str(off.get("device", "cpu"))
        self._compute_type = str(off.get("compute_type", "int8"))
        self._lock = threading.Lock()
        self._translator = None
        self._sp = None

    def available(self) -> Tuple[bool, str]:
        d = self._dir
        if not d.exists():
            return False, f"未下载 NLLB 模型（目录 {d}）"
        if not (d / "model.bin").exists():
            return False, "NLLB model.bin 缺失"
        if not (d / "sentencepiece.bpe.model").exists():
            return False, "NLLB 分词模型缺失"
        return True, ""

    def model_size_mb(self) -> int:
        total = 0
        if self._dir.exists():
            for f in self._dir.rglob("*"):
                if f.is_file():
                    total += f.stat().st_size
        return int(total / 1e6)

    def _ensure(self) -> None:
        if self._translator is not None:
            return
        with self._lock:
            if self._translator is not None:
                return
            ok, msg = self.available()
            if not ok:
                raise RuntimeError(msg)
            import ctranslate2  # type: ignore
            import sentencepiece as spm  # type: ignore

            log.info("首次加载 NLLB 离线模型：%s", self._dir)
            self._sp = spm.SentencePieceProcessor(
                model_file=str(self._dir / "sentencepiece.bpe.model"))
            self._translator = ctranslate2.Translator(
                str(self._dir), device=self._device,
                compute_type=self._compute_type,
                intra_threads=_cpu_threads(), inter_threads=1)
            log.info("NLLB 模型加载完成")

    def translate_batch(self, texts: List[str], src: str, tgt: str) -> List[str]:
        self._ensure()
        src_tok = to_nllb_code(src)
        tgt_tok = to_nllb_code(tgt)
        # 编码：源语言标记 + BPE + </s>
        sources = []
        for text in texts:
            pieces = self._sp.encode(text, out_type=str)
            if not pieces or pieces[-1] != "</s>":
                pieces = pieces + ["</s>"]
            sources.append([src_tok] + pieces)
        target_prefix = [[tgt_tok]] * len(sources)
        results = self._translator.translate_batch(
            sources, target_prefix=target_prefix,
            max_batch_size=32, beam_size=1)
        out: List[str] = []
        for i, r in enumerate(results):
            hyp = list(r.hypotheses[0])
            # 某些版本会把目标语言前缀也放进结果，去掉开头的语言标记
            if hyp and hyp[0] == tgt_tok:
                hyp = hyp[1:]
            if hyp and hyp[-1] == "</s>":
                hyp = hyp[:-1]
            out.append(self._sp.decode(hyp).strip())
        return out


# ---------------------------------------------------------------------
# Argos 语对包管理 + 本地推理
# ---------------------------------------------------------------------

INDEX_URLS = [
    "https://gh-proxy.com/https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json",
    "https://ghproxy.net/https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json",
    "https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json",
]
CDN_FALLBACK = "https://data.argosopentech.com/argospm/v1/{fname}"

# 常用语对（设置面板一键下载）
COMMON_CODES = ["zh", "zt", "ja", "ko", "fr", "de", "es", "ru", "it", "pt",
                "ar", "hi", "th", "vi", "id", "tr", "nl", "pl"]


class ArgosManager:
    """扫描/下载/删除 Argos 语对包，并提供 CT2 翻译（支持英语枢转）。"""

    def __init__(self, cfg: Optional[dict] = None):
        self._dir = argos_dir(cfg)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._index_cache = self._dir / "index.json"
        self._index_data: Optional[List[dict]] = None
        self._index_ts = 0.0
        self._engines: Dict[str, "_ArgosPair"] = {}
        self._lock = threading.Lock()

    # ---------- 索引 ----------
    def fetch_index(self, timeout: float = 30.0, force: bool = False) -> List[dict]:
        # 内存缓存 10 分钟，批量下载几十个语对时不重复请求
        if not force and self._index_data and time.time() - self._index_ts < 600:
            return self._index_data
        last = None
        for url in INDEX_URLS:
            try:
                r = requests.get(url, timeout=timeout)
                r.raise_for_status()
                data = r.json()
                if isinstance(data, list) and data:
                    self._index_data = data
                    self._index_ts = time.time()
                    try:
                        self._index_cache.write_text(
                            json.dumps(data, ensure_ascii=False), encoding="utf-8")
                    except Exception:  # noqa: BLE001
                        pass
                    return data
            except Exception as exc:  # noqa: BLE001
                last = exc
        if self._index_data:
            return self._index_data
        if self._index_cache.exists():
            try:
                data = json.loads(self._index_cache.read_text(encoding="utf-8"))
                self._index_data = data
                return data
            except Exception:  # noqa: BLE001
                pass
        raise RuntimeError(f"Argos 语对索引获取失败：{last}")

    def list_available(self) -> List[dict]:
        try:
            return self.fetch_index()
        except Exception:  # noqa: BLE001
            if self._index_cache.exists():
                return json.loads(self._index_cache.read_text(encoding="utf-8"))
            return []

    # ---------- 已安装 ----------
    def installed_pairs(self) -> List[Tuple[str, str, Path]]:
        out = []
        if not self._dir.exists():
            return out
        for sub in sorted(self._dir.iterdir()):
            if not sub.is_dir():
                continue
            meta = sub / "metadata.json"
            if not meta.exists():
                continue
            try:
                data = json.loads(meta.read_text(encoding="utf-8"))
                out.append((data["from_code"], data["to_code"], sub))
            except Exception:  # noqa: BLE001
                continue
        return out

    def has_pair(self, src: str, tgt: str) -> bool:
        s, t = to_argos_code(src), to_argos_code(tgt)
        return any(a == s and b == t for a, b, _ in self.installed_pairs())

    def installed_size_mb(self) -> int:
        total = 0
        for f in self._dir.rglob("*"):
            if f.is_file() and "packages" not in f.parts:
                total += f.stat().st_size
        return int(total / 1e6)

    def remove_pair(self, src: str, tgt: str) -> bool:
        import shutil
        s, t = to_argos_code(src), to_argos_code(tgt)
        for a, b, path in self.installed_pairs():
            if a == s and b == t:
                shutil.rmtree(path, ignore_errors=True)
                self._engines.pop(f"{a}_{b}", None)
                return True
        return False

    # ---------- 下载安装 ----------
    def download_pair(self, src: str, tgt: str,
                      progress: Optional[Callable[[int, int, str], None]] = None,
                      cancel: Optional[threading.Event] = None) -> Path:
        """下载并解压一个语对；progress(done_bytes, total_bytes, message)。"""
        index = self.fetch_index()
        s, t = to_argos_code(src), to_argos_code(tgt)
        pkg = next((p for p in index
                    if p.get("from_code") == s and p.get("to_code") == t), None)
        if pkg is None:
            raise RuntimeError(f"Argos 索引中没有 {s}->{t} 语对")
        return self.install_package(pkg, progress=progress, cancel=cancel)

    def install_package(self, pkg: dict,
                        progress: Optional[Callable[[int, int, str], None]] = None,
                        cancel: Optional[threading.Event] = None) -> Path:
        code = pkg.get("code") or f"translate-{pkg['from_code']}_{pkg['to_code']}"
        pair_name = code.replace("translate-", "")
        out_dir = self._dir / pair_name
        if (out_dir / "metadata.json").exists():
            return out_dir

        ver = str(pkg.get("package_version", "1.9")).replace(".", "_")
        fname = f"{code}-{ver}.argosmodel"
        candidates = list(pkg.get("links") or [])
        candidates.append(CDN_FALLBACK.format(fname=fname))

        pkg_dir = self._dir / "packages"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        archive = pkg_dir / fname
        part = archive.with_suffix(".argosmodel.part")

        last_exc = None
        if not archive.exists():
            for url in candidates:
                try:
                    pos = part.stat().st_size if part.exists() else 0
                    headers = {"Range": f"bytes={pos}-"} if pos else {}
                    with requests.get(url, stream=True, timeout=(15, 60),
                                      headers=headers) as r:
                        if r.status_code not in (200, 206):
                            raise RuntimeError(f"HTTP {r.status_code}")
                        total = int(r.headers.get("content-length", 0)) + (
                            pos if r.status_code == 206 else 0)
                        mode = "ab" if r.status_code == 206 else "wb"
                        if mode == "wb":
                            pos = 0
                        done = pos
                        with open(part, mode) as f:
                            for chunk in r.iter_content(1 << 20):
                                if cancel is not None and cancel.is_set():
                                    raise RuntimeError("已取消下载")
                                if not chunk:
                                    continue
                                f.write(chunk)
                                done += len(chunk)
                                if progress:
                                    progress(done, total, f"下载 {pair_name}")
                    part.rename(archive)
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    log.warning("Argos 下载失败 %s: %s", url, exc)
            else:
                raise RuntimeError(f"{pair_name} 下载失败：{last_exc}")

        if progress:
            progress(0, 0, f"解压 {pair_name}")
        out_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(out_dir)
        # 兼容压缩包内多包一层目录
        if not (out_dir / "metadata.json").exists():
            for sub in [p for p in out_dir.iterdir() if p.is_dir()]:
                if (sub / "metadata.json").exists():
                    for item in sub.iterdir():
                        item.rename(out_dir / item.name)
                    sub.rmdir()
                    break
        if not (out_dir / "metadata.json").exists():
            raise RuntimeError(f"{pair_name} 解压后缺少 metadata.json")
        try:
            archive.unlink()  # 安装成功后删除压缩包省空间
        except Exception:  # noqa: BLE001
            pass
        return out_dir

    # ---------- 推理 ----------
    def _pair_engine(self, src: str, tgt: str) -> "_ArgosPair":
        s, t = to_argos_code(src), to_argos_code(tgt)
        key = f"{s}_{t}"
        with self._lock:
            eng = self._engines.get(key)
            if eng is not None:
                return eng
            path = None
            for a, b, p in self.installed_pairs():
                if a == s and b == t:
                    path = p
                    break
            if path is None:
                raise RuntimeError(f"缺少 Argos 语对 {s}->{t}")
            eng = _ArgosPair(path)
            self._engines[key] = eng
            return eng

    def translate_batch(self, texts: List[str], src: str, tgt: str,
                        pivot_en: bool = True) -> List[str]:
        s, t = to_argos_code(src), to_argos_code(tgt)
        try:
            eng = self._pair_engine(s, t)
            return eng.translate_batch(texts)
        except RuntimeError:
            if not pivot_en or s == "en" or t == "en":
                raise
            # 经英语枢转：s -> en -> t
            to_en = self._pair_engine(s, "en")
            en_texts = to_en.translate_batch(texts)
            from_en = self._pair_engine("en", t)
            return from_en.translate_batch(en_texts)


class _ArgosPair:
    """单个 Argos 语对目录的 CT2 封装（自动识别 tokenizer 文件名）。"""

    def __init__(self, path: Path):
        self.path = path
        meta = json.loads((path / "metadata.json").read_text(encoding="utf-8"))
        self.src = meta.get("from_code", "")
        self.tgt = meta.get("to_code", "")

        # model.bin 可能在根目录或 model/ 子目录
        bin_files = list(path.rglob("model.bin"))
        if not bin_files:
            raise RuntimeError(f"{path.name} 中找不到 model.bin")
        self.model_dir = bin_files[0].parent

        spm_files = list(path.rglob("*.model")) + list(path.rglob("*.spm"))
        self.src_spm = self._pick(spm_files, ("source", "src", "input")) or (
            spm_files[0] if spm_files else None)
        self.tgt_spm = self._pick(spm_files, ("target", "tgt", "output")) or self.src_spm
        if self.src_spm is None:
            raise RuntimeError(f"{path.name} 中找不到 sentencepiece 模型")

        self._translator = None
        self._src_sp = None
        self._tgt_sp = None

    @staticmethod
    def _pick(files: List[Path], keywords: Tuple[str, ...]) -> Optional[Path]:
        for f in files:
            name = f.name.lower()
            if any(k in name for k in keywords):
                return f
        return None

    def _ensure(self) -> None:
        if self._translator is not None:
            return
        import ctranslate2  # type: ignore
        import sentencepiece as spm  # type: ignore

        self._src_sp = spm.SentencePieceProcessor(model_file=str(self.src_spm))
        if self.tgt_spm and self.tgt_spm != self.src_spm:
            self._tgt_sp = spm.SentencePieceProcessor(model_file=str(self.tgt_spm))
        else:
            self._tgt_sp = self._src_sp
        self._translator = ctranslate2.Translator(
            str(self.model_dir), device="cpu", compute_type="int8",
            intra_threads=_cpu_threads(), inter_threads=1)

    def translate_batch(self, texts: List[str]) -> List[str]:
        self._ensure()
        sources = [self._src_sp.encode(t, out_type=str) for t in texts]
        results = self._translator.translate_batch(
            sources, max_batch_size=32, beam_size=3)
        out = []
        for r in results:
            hyp = r.hypotheses[0]
            if hyp and hyp[-1] in ("</s>", "<unk>"):
                hyp = hyp[:-1]
            out.append(self._tgt_sp.decode(hyp).strip())
        return out
