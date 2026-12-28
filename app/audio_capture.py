"""v1.7.2 录屏音频：WASAPI 系统声音回环 + 麦克风采集，混音并封装进 MP4/WebM。

设计要点：
- 采集：PyAudioWPatch（PortAudio 的 WASAPI Loopback 分支）提供 Windows 原生「系统声音回环」
  与「麦克风」输入；每个音频来源一个后台线程，阻塞读 16bit PCM，暂停/停止事件立即生效。
- 同步（v1.7.2）：AudioSession.start() 只打开设备（start=False，不立即采集），等录制线程抓完
  第一帧、建立统一的 t0 时刻后再调用 begin_capture() 同时启动所有流与读线程，避免音频比画面
  早启动；录制结束时先在 t_end 调用 stop_now() 停住读线程，再把混音裁剪/补静音到与画面完全
  相同的有效时长（暂停时间不计入），从起点和终点两头保证音画同步。
- 重采样与下混：所有来源统一转成 48kHz / 双声道 float32 后再写 16bit WAV；
  8 声道 7.1 回环设备按 FL/FR + 0.707×FC + 0.707×BL/BR + 0.707×SL/SR 下混为立体声，避免丢人声。
- 混音：系统声与麦克风各写一个临时 WAV，结束时按采样点逐段相加并限幅，写成一个混合 WAV。
- 封装：PyAV（进程内 FFmpeg 库，不启动外部进程）把视频流直接复制，再把 WAV 编成
  MP4 = AAC 128k、WebM = Opus 96k，封装到临时文件后原子替换原文件；
  封装失败会保留原无声视频，并把混合音频另存为同名 .wav，方便手工合成。
- GIF / WebP 动图容器不支持音轨，由上层提示并跳过音频。

注意：本模块顶层不导入 pyaudiowpatch / av，避免启动时加载原生库失败影响主界面；
只有真正开始音频采集或封装时才会惰性导入。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import wave
from typing import Callable, List, Optional, Tuple

import numpy as np

from .config import BASE_DIR
from .logging_setup import get_logger

log = get_logger("audio")

AUDIO_SR = 48000
AUDIO_CHANNELS = 2
AUDIO_FRAME_BYTES = AUDIO_CHANNELS * 2  # 16bit * 2ch

MessageCallback = Optional[Callable[[str, bool], None]]

# v1.8.2：全局共享 PyAudio 实例 + 生命周期锁（修复「一键开启全部录制」闪退的根因）。
# 旧实现每个录制线程各自 pyaudio.PyAudio()，多个选区同时开始录制时多个线程并发执行
# Pa_Initialize / Pa_OpenStream / Pa_Terminate，PortAudio/WASAPI 原生层会访问冲突崩溃
# （0xC0000005）或卡死。现在全进程只初始化一次 PyAudio，设备枚举/打开/关闭/启动都在锁内
# 串行执行；各录制会话的读线程只读自己的 stream，互不干扰，进程退出时不 terminate（由系统回收）。
_PA_LOCK = threading.RLock()
_SHARED_PA = None
_SHARED_PYAUDIO = None
_MUX_SEM = threading.Semaphore(2)   # 多路同时收尾时最多 2 路并行封装音频，避免瞬时 CPU 峰值


def _get_shared_pa():
    """返回全进程唯一的 (PyAudio 实例, pyaudiowpatch 模块)；首次调用时在锁内初始化。"""
    global _SHARED_PA, _SHARED_PYAUDIO
    with _PA_LOCK:
        if _SHARED_PA is None:
            import pyaudiowpatch as pyaudio
            pa = pyaudio.PyAudio()   # 只在这里初始化一次，且全程串行
            _SHARED_PA = pa
            _SHARED_PYAUDIO = pyaudio
        return _SHARED_PA, _SHARED_PYAUDIO


# ---------------------------------------------------------------------
# 纯函数：下混 / 重采样（单元测试可直接调用）
# ---------------------------------------------------------------------
def downmix_to_stereo(samples, channels: int) -> np.ndarray:
    """把任意声道数的 int16/float PCM 下混为 48k 前的 float32 双声道 [-1, 1]。

    支持 1（单声道复制）、2（直通）、4（FL FR BL BR）、6（5.1）、8（7.1）；
    其余声道数取前两声道（不足则复制）。
    """
    x = np.asarray(samples)
    if x.dtype == np.int16:
        x = x.astype(np.float32) / 32768.0
    elif x.dtype != np.float32:
        x = x.astype(np.float32)
    if x.ndim == 1:
        x = x.reshape(-1, 1)
    ch = int(channels)
    if ch <= 0:
        ch = x.shape[1]
    if ch != x.shape[1]:
        if x.shape[1] == 1:
            x = np.repeat(x, ch, axis=1)
        else:
            x = x[:, :ch] if x.shape[1] > ch else np.pad(x, ((0, 0), (0, ch - x.shape[1])))
    if ch == 1:
        out = np.repeat(x, 2, axis=1)
    elif ch == 2:
        out = x.copy()
    else:
        fl = x[:, 0]
        fr = x[:, 1]
        out = np.column_stack([fl, fr]).astype(np.float32)
        if ch >= 6:
            # 5.1: FL FR FC LFE BL BR；7.1: 后面还有 SL SR
            fc = x[:, 2]
            out[:, 0] += 0.7071 * fc
            out[:, 1] += 0.7071 * fc
            out[:, 0] += 0.7071 * x[:, 4]
            out[:, 1] += 0.7071 * x[:, 5]
            if ch >= 8:
                out[:, 0] += 0.7071 * x[:, 6]
                out[:, 1] += 0.7071 * x[:, 7]
        elif ch >= 4:
            # 四声道: FL FR BL BR
            out[:, 0] += 0.7071 * x[:, 2]
            out[:, 1] += 0.7071 * x[:, 3]
        elif ch == 3:
            # 少见的 L R C
            out[:, 0] += 0.7071 * x[:, 2]
            out[:, 1] += 0.7071 * x[:, 2]
    np.clip(out, -1.0, 1.0, out=out)
    return np.ascontiguousarray(out, dtype=np.float32)


def resample_audio(pcm: np.ndarray, src_sr: int, dst_sr: int = AUDIO_SR) -> np.ndarray:
    """线性插值重采样（双声道 float32）；用于把 44.1k / 96k 等设备统一到 48k。"""
    src_sr = int(src_sr or 0)
    dst_sr = int(dst_sr or AUDIO_SR)
    if src_sr <= 0 or dst_sr <= 0 or src_sr == dst_sr or pcm.shape[0] < 2:
        return np.ascontiguousarray(pcm, dtype=np.float32)
    n = pcm.shape[0]
    new_n = max(1, int(round(n * dst_sr / float(src_sr))))
    if new_n == n:
        return np.ascontiguousarray(pcm, dtype=np.float32)
    old_idx = np.arange(n, dtype=np.float64)
    new_idx = np.linspace(0.0, float(n - 1), new_n, dtype=np.float64)
    out = np.empty((new_n, pcm.shape[1]), dtype=np.float32)
    for c in range(pcm.shape[1]):
        out[:, c] = np.interp(new_idx, old_idx, pcm[:, c])
    np.clip(out, -1.0, 1.0, out=out)
    return out


def float_to_s16_bytes(pcm: np.ndarray) -> bytes:
    arr = np.clip(np.asarray(pcm, dtype=np.float32), -1.0, 1.0)
    return (arr * 32767.0).astype("<i2").tobytes()


# ---------------------------------------------------------------------
# 设备枚举（设置面板用）
# ---------------------------------------------------------------------
def list_audio_devices() -> Tuple[List[str], List[str]]:
    """返回 (系统声音回环设备名列表, 麦克风设备名列表)，只列 WASAPI 设备。

    任何异常都返回空列表，绝不让设置面板因声卡驱动问题打不开。
    """
    loops: List[str] = []
    mics: List[str] = []
    try:
        # v1.8.2：复用全局共享 PyAudio，不 terminate；枚举期间持锁，避免与正在开始的录制并发
        with _PA_LOCK:
            pa, pyaudio = _get_shared_pa()
            wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            hi = int(wasapi["index"])
            for i in range(pa.get_device_count()):
                try:
                    d = pa.get_device_info_by_index(i)
                except Exception:
                    continue
                if int(d.get("hostApi", -1) or -1) != hi:
                    continue
                name = str(d.get("name", "") or "").strip()
                if not name:
                    continue
                if bool(d.get("isLoopbackDevice")):
                    if name not in loops:
                        loops.append(name)
                elif int(d.get("maxInputChannels", 0) or 0) > 0:
                    if name not in mics:
                        mics.append(name)
    except Exception as exc:  # noqa: BLE001
        log.debug("枚举 WASAPI 音频设备失败: %s", exc)
    return loops, mics


def _resolve_loopback(pa, pyaudio, wasapi: dict, wanted: str):
    """按配置名称找回环设备；找不到返回默认输出设备的回环设备；返回 (设备, 是否回退默认, 是否名称未找到)。"""
    wanted = str(wanted or "").strip()
    loopbacks = []
    try:
        loopbacks = list(pa.get_loopback_device_info_generator())
    except Exception:
        loopbacks = []
    not_found = False
    if wanted:
        for lb in loopbacks:
            if str(lb.get("name", "")) == wanted:
                return lb, False, False
        for lb in loopbacks:
            if str(lb.get("name", "")).replace(" [Loopback]", "") == wanted:
                return lb, False, False
        not_found = True
    # 默认输出设备 → 对应的 [Loopback] 设备
    try:
        default_idx = int(wasapi.get("defaultOutputDevice", -1) or -1)
    except Exception:
        default_idx = -1
    if default_idx >= 0:
        try:
            default_dev = pa.get_device_info_by_index(default_idx)
        except Exception:
            default_dev = None
        if default_dev is not None:
            if bool(default_dev.get("isLoopbackDevice")):
                return default_dev, bool(wanted), not_found
            dname = str(default_dev.get("name", "") or "")
            if dname:
                for lb in loopbacks:
                    if dname in str(lb.get("name", "")):
                        return lb, bool(wanted), not_found
    if loopbacks:
        return loopbacks[0], bool(wanted), not_found
    return None, False, not_found


def _resolve_mic(pa, pyaudio, wasapi: dict, wanted: str):
    """按配置名称找麦克风；找不到返回默认输入设备；返回 (设备, 是否回退默认, 是否名称未找到)。"""
    wanted = str(wanted or "").strip()
    hi = int(wasapi["index"])
    all_inputs = []
    for i in range(pa.get_device_count()):
        try:
            d = pa.get_device_info_by_index(i)
        except Exception:
            continue
        if int(d.get("hostApi", -1) or -1) != hi:
            continue
        if bool(d.get("isLoopbackDevice")):
            continue
        if int(d.get("maxInputChannels", 0) or 0) <= 0:
            continue
        all_inputs.append(d)
    not_found = False
    if wanted:
        for d in all_inputs:
            if str(d.get("name", "")) == wanted:
                return d, False, False
        not_found = True
    try:
        default_idx = int(wasapi.get("defaultInputDevice", -1) or -1)
    except Exception:
        default_idx = -1
    if default_idx >= 0:
        for d in all_inputs:
            if int(d.get("index", -1)) == default_idx:
                return d, bool(wanted), not_found
        try:
            d = pa.get_device_info_by_index(default_idx)
            if (not bool(d.get("isLoopbackDevice"))) and int(d.get("maxInputChannels", 0) or 0) > 0:
                return d, bool(wanted), not_found
        except Exception:
            pass
    if all_inputs:
        return all_inputs[0], bool(wanted), not_found
    return None, False, not_found


# ---------------------------------------------------------------------
# 单个音频来源：在会话线程中打开流 → 独立读线程采集
# ---------------------------------------------------------------------
def _open_stream_for(pa, pyaudio, kind: str, dev: dict):
    """按设备能力尝试若干 (声道, 采样率) 组合打开输入流，返回 (stream, ch, rate, frames_per)。"""
    label = "系统声音" if kind == "system" else "麦克风"
    dev_ch = max(1, int(dev.get("maxInputChannels", 1) or 1))
    rate = int(round(float(dev.get("defaultSampleRate", AUDIO_SR) or AUDIO_SR)))
    if kind == "system":
        # 回环设备优先用完整声道数（多声道设备 PortAudio 要求按设备声道打开），失败再退回双声道
        candidates = [
            (dev_ch, rate), (min(2, dev_ch), rate),
            (dev_ch, AUDIO_SR), (min(2, dev_ch), AUDIO_SR),
        ]
        frames_per = 2048
    else:
        candidates = [
            (min(2, dev_ch), rate), (1, rate),
            (min(2, dev_ch), AUDIO_SR), (1, AUDIO_SR),
        ]
        frames_per = 1024
    seen = set()
    last_exc: Optional[Exception] = None
    for ch, sr in candidates:
        key = (int(ch), int(sr))
        if key in seen or ch <= 0 or ch > dev_ch or sr <= 0:
            continue
        seen.add(key)
        try:
            stream = pa.open(format=pyaudio.paInt16, channels=int(ch), rate=int(sr),
                             input=True, input_device_index=int(dev["index"]),
                             frames_per_buffer=frames_per, start=False)
            return stream, int(ch), int(sr), frames_per
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            continue
    raise RuntimeError(f"无法打开{label}设备「{dev.get('name', '')}」：{last_exc}")


class _ReaderThread(threading.Thread):
    """只负责读取已打开的输入流 → 下混/重采样 → 写 48k 双声道 16bit WAV。

    v1.8.2：PyAudio 实例全进程共享；流在 AudioSession.start() 的全局锁内串行打开，读线程只做
    阻塞 read 与纯计算，退出时在全局锁内 stop/close 自己的流，避免 PortAudio 并发崩溃。
    """

    def __init__(self, kind: str, stream, channels: int, rate: int, frames_per: int,
                 wav_path: str, device_label: str,
                 pause_evt: threading.Event, stop_evt: threading.Event):
        super().__init__(name=f"st-audio-{kind}", daemon=True)
        self.kind = kind
        self.label = "系统声音" if kind == "system" else "麦克风"
        self.stream = stream
        self.channels = int(channels)
        self.rate = int(rate)
        self.frames_per = int(frames_per)
        self.wav_path = wav_path
        self.device_label = device_label
        self.pause_evt = pause_evt
        self.stop_evt = stop_evt
        self.errors: List[str] = []
        self.error_callback = None  # 由 AudioSession 注入 on_message

    def _report(self, msg: str) -> None:
        if msg in self.errors:
            return
        self.errors.append(msg)
        log.warning("%s", msg)
        cb = self.error_callback
        if cb is not None:
            try:
                cb(msg, True)
            except Exception:
                pass

    def run(self) -> None:  # noqa: D401
        wf = None
        try:
            wf = wave.open(self.wav_path, "wb")
            wf.setnchannels(AUDIO_CHANNELS)
            wf.setsampwidth(2)
            wf.setframerate(AUDIO_SR)
            while not self.stop_evt.is_set():
                data = self.stream.read(self.frames_per, exception_on_overflow=False)
                if not data:
                    continue
                # 暂停期间持续把设备缓冲读走并丢弃，避免恢复后播出暂停前的旧声音
                if self.pause_evt.is_set():
                    continue
                arr = np.frombuffer(data, dtype=np.int16).reshape(-1, self.channels)
                stereo = downmix_to_stereo(arr, self.channels)
                if self.rate != AUDIO_SR:
                    stereo = resample_audio(stereo, self.rate, AUDIO_SR)
                wf.writeframes(float_to_s16_bytes(stereo))
        except Exception as exc:  # noqa: BLE001
            self._report(f"{self.label}采集中断：{exc}")
        finally:
            if wf is not None:
                try:
                    wf.close()
                except Exception:
                    pass
            st = getattr(self, "stream", None)
            if st is not None:
                try:
                    with _PA_LOCK:
                        try:
                            st.stop_stream()
                        except Exception:
                            pass
                        try:
                            st.close()
                        except Exception:
                            pass
                except Exception:
                    pass


# ---------------------------------------------------------------------
# 混音 / 封装
# ---------------------------------------------------------------------
def _mix_wavs(paths: List[str], out_path: str) -> None:
    """把多个 48k 双声道 16bit WAV 按采样点相加并限幅，输出一个混合 WAV（逐秒流式，内存占用很小）。"""
    chunk_frames = AUDIO_SR  # 每次处理 1 秒
    readers = []
    try:
        for p in paths:
            r = wave.open(p, "rb")
            if r.getnchannels() != AUDIO_CHANNELS or r.getframerate() != AUDIO_SR or r.getsampwidth() != 2:
                r.close()
                raise RuntimeError(f"音频格式不一致：{os.path.basename(p)}")
            readers.append(r)
        with wave.open(out_path, "wb") as wf:
            wf.setnchannels(AUDIO_CHANNELS)
            wf.setsampwidth(2)
            wf.setframerate(AUDIO_SR)
            while True:
                chunks = [r.readframes(chunk_frames) for r in readers]
                lens = [len(c) // 2 for c in chunks]
                if not any(lens):
                    break
                max_samples = max(lens)
                mix = np.zeros(max_samples, dtype=np.float32)
                for c, n in zip(chunks, lens):
                    if n <= 0:
                        continue
                    arr = np.frombuffer(c, dtype="<i2").astype(np.float32)
                    mix[:arr.shape[0]] += arr
                np.clip(mix, -32768.0, 32767.0, out=mix)
                wf.writeframes(mix.astype("<i2").tobytes())
    finally:
        for r in readers:
            try:
                r.close()
            except Exception:
                pass


def _fit_wav_duration(path: str, seconds: float) -> None:
    """把 48k 双声道 16bit WAV 精确裁剪或末尾补静音到指定秒数（原地原子替换）。

    音画同步关键：视频画面时间轴与音频采样数都以“有效录制时长（不含暂停）”为准，
    多出来的尾巴裁掉、不足的末尾补静音，保证容器里两条流同长、同起点。
    """
    target = max(1, int(round(float(seconds) * AUDIO_SR)))
    tmp = path + ".fit.wav"
    try:
        with wave.open(path, "rb") as r:
            ch = r.getnchannels()
            sw = r.getsampwidth()
            sr = r.getframerate()
            if ch != AUDIO_CHANNELS or sr != AUDIO_SR or sw != 2:
                raise RuntimeError("混合音频格式不是 48k/双声道/16bit")
            frame_bytes = ch * sw
            with wave.open(tmp, "wb") as w:
                w.setnchannels(ch)
                w.setsampwidth(sw)
                w.setframerate(sr)
                remain = target
                while remain > 0:
                    want = min(remain, AUDIO_SR * 2)
                    data = r.readframes(want)
                    got = len(data) // frame_bytes
                    if data:
                        w.writeframes(data)
                    if got < want:
                        # 音频比画面短：末尾补静音，不影响前面的采样对齐
                        w.writeframes(b"\x00" * ((want - got) * frame_bytes))
                    remain -= want
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass


class AudioSession:
    """一次录制对应的音频采集会话：打开设备流 → 同步启动读线程 → 停止并混音 → 交给封装函数。

    v1.7.2 起分为三步，保证音频与画面使用同一条时间轴：
    1. start()：只打开 WASAPI 设备流（start=False）并准备读线程，不采集；
    2. begin_capture()：在录制线程抓完第一帧建立 t0 的同一时刻启动全部流和读线程；
    3. stop_now() / stop_and_mix(target_duration=...)：画面结束的同一时刻停住采集，
       混音后把时长精确裁剪/补齐到与视频相同的有效时长。
    """

    def __init__(self, system_enabled: bool = True, mic_enabled: bool = False,
                 system_device: str = "", mic_device: str = "",
                 pause_evt: Optional[threading.Event] = None,
                 on_message: MessageCallback = None):
        self.system_enabled = bool(system_enabled)
        self.mic_enabled = bool(mic_enabled)
        self.system_device = str(system_device or "")
        self.mic_device = str(mic_device or "")
        self.pause_evt = pause_evt or threading.Event()
        self.stop_evt = threading.Event()
        self.on_message = on_message
        self.tmp_root = os.path.join(BASE_DIR, "cache", "audio_tmp")
        self.tmp_dir = ""
        self.workers: List[_ReaderThread] = []
        self.mixed_path: Optional[str] = None
        self.errors: List[str] = []
        self.devices: List[str] = []
        self._pa = None
        self._open_errors: List[str] = []
        self._begun = False
        self._stopped = False

    def _emit(self, msg: str, is_error: bool = True) -> None:
        log.warning("%s", msg)
        if is_error:
            self._open_errors.append(msg)
        if self.on_message is not None:
            try:
                self.on_message(msg, bool(is_error))
            except Exception:
                pass

    def start(self) -> bool:
        """打开已启用的音频来源（不立即采集），准备读线程。

        v1.7.2：这里只打开设备（start=False）并完成设备解析，读线程尚未启动；等录制线程
        抓完第一帧建立统一 t0 后调用 begin_capture() 再真正开始采集，避免音频早于画面。
        返回 True 表示至少一路音频准备就绪；False 表示所有来源都不可用（失败原因已通过
        on_message 通知，上层继续录无声视频即可）；`pyaudiowpatch` 初始化异常会向上抛出。
        """
        if not (self.system_enabled or self.mic_enabled):
            raise RuntimeError("未启用任何音频来源")
        os.makedirs(self.tmp_root, exist_ok=True)
        self.tmp_dir = tempfile.mkdtemp(prefix="rec_", dir=self.tmp_root)
        try:
            pa, pyaudio = _get_shared_pa()
            with _PA_LOCK:
                wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"音频引擎初始化失败：{exc}") from exc

        specs = []
        if self.system_enabled:
            specs.append(("system", self.system_device))
        if self.mic_enabled:
            specs.append(("mic", self.mic_device))
        # v1.8.2：设备解析与流打开全部在全局锁内依次执行（多个选区一键录制时不会并发打开 WASAPI 流）
        with _PA_LOCK:
            for kind, wanted in specs:
                label = "系统声音" if kind == "system" else "麦克风"
                try:
                    if kind == "system":
                        dev, fallback, not_found = _resolve_loopback(pa, pyaudio, wasapi, wanted)
                        if not_found and fallback and dev is not None:
                            self._emit(f"未找到已选的系统声音设备「{wanted}」，已改用默认输出设备", False)
                        if dev is None:
                            raise RuntimeError("未找到可用的系统声音回环设备（请确认已连接并启用扬声器/耳机）")
                    else:
                        dev, fallback, not_found = _resolve_mic(pa, pyaudio, wasapi, wanted)
                        if not_found and fallback and dev is not None:
                            self._emit(f"未找到已选的麦克风「{wanted}」，已改用默认麦克风", False)
                        if dev is None:
                            raise RuntimeError("未找到可用的麦克风设备（请确认已连接并启用麦克风）")
                    dev_name = str(dev.get("name", "") or "")
                    stream, ch, rate, frames_per = _open_stream_for(pa, pyaudio, kind, dev)
                except Exception as exc:  # noqa: BLE001
                    self._emit(f"{label}采集不可用：{exc}", True)
                    continue
                w = _ReaderThread(kind, stream, ch, rate, frames_per,
                                  os.path.join(self.tmp_dir, f"{kind}.wav"), dev_name,
                                  self.pause_evt, self.stop_evt)
                w.error_callback = self._emit_error_later
                self.workers.append(w)
                self.devices.append(dev_name)
        if not self.workers:
            return False
        return True

    def begin_capture(self) -> bool:
        """在录制 t0 时刻启动全部音频流与读线程；返回是否至少有一路成功启动。"""
        if self._begun:
            return any(w.is_alive() for w in self.workers)
        self._begun = True
        started = 0
        for w in self.workers:
            st = getattr(w, "stream", None)
            if st is None:
                continue
            try:
                with _PA_LOCK:
                    st.start_stream()
                w.start()
                started += 1
            except Exception as exc:  # noqa: BLE001
                self._emit(f"{w.label}启动采集失败：{exc}", True)
                try:
                    with _PA_LOCK:
                        try:
                            st.stop_stream()
                        except Exception:
                            pass
                        try:
                            st.close()
                        except Exception:
                            pass
                except Exception:
                    pass
                try:
                    w.stream = None  # type: ignore[assignment]
                except Exception:
                    pass
        if started == 0:
            return False
        return True

    def stop_now(self) -> None:
        """在画面结束的同一时刻停住音频采集（只等读线程退出，不释放 PyAudio、不混音）。"""
        self._stopped = True
        self.stop_evt.set()
        for w in self.workers:
            if w.is_alive():
                try:
                    w.join(timeout=2.0)
                except Exception:
                    pass

    def _emit_error_later(self, msg: str, is_error: bool = True) -> None:
        # 读线程运行中遇到异常时的回调（此时打开阶段已结束，直接转发；错误会并入 stop_and_mix 的列表）
        if is_error and msg not in self._open_errors:
            self._open_errors.append(msg)
        if self.on_message is not None:
            try:
                self.on_message(msg, bool(is_error))
            except Exception:
                pass

    def _close_pa(self) -> None:
        """v1.8.2：PyAudio 实例全进程共享常驻，不再由单个会话 terminate（避免并发初始化/销毁崩溃）。

        每个会话自己的 stream 在读线程退出时或 _close_unstarted_streams() 中关闭；PyAudio 实例在进程
        退出时由操作系统回收，避免在还有录制线程运行时销毁全局 PortAudio 影响其他选区。
        """
        self._pa = None

    def _close_unstarted_streams(self) -> None:
        """关闭还没启动读线程的流（例如准备好音频但录制立即被取消）。"""
        for w in self.workers:
            if w.is_alive():
                continue
            st = getattr(w, "stream", None)
            if st is None:
                continue
            try:
                with _PA_LOCK:
                    try:
                        st.stop_stream()
                    except Exception:
                        pass
                    try:
                        st.close()
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                w.stream = None  # type: ignore[assignment]
            except Exception:
                pass

    def active_workers(self) -> List[_ReaderThread]:
        return list(self.workers)

    def stop_and_mix(self, target_duration: Optional[float] = None) -> Tuple[Optional[str], List[str]]:
        """停止所有读线程、释放音频设备并混音；返回 (混合 WAV 路径或 None, 错误/提示列表)。

        target_duration（秒，有效录制时长，不含暂停）：混音结果会精确裁剪/补静音到该时长，
        与视频流时间轴严格一致，避免音频比画面长或短造成音画不同步。
        """
        self.stop_now()
        self._close_unstarted_streams()
        # 所有已启动读线程都已调用 stream.stop_stream()/close()，这里再释放 PortAudio 实例
        self._close_pa()
        errors: List[str] = []
        for e in self._open_errors:
            if e not in errors:
                errors.append(e)
        for w in self.workers:
            for e in w.errors:
                if e not in errors:
                    errors.append(e)
            if w.is_alive():
                errors.append(f"{w.label}采集线程未能在预期时间内结束")
        existing = [w.wav_path for w in self.workers
                    if os.path.exists(w.wav_path) and os.path.getsize(w.wav_path) > 44]
        self.mixed_path = None
        if len(existing) == 1:
            mixed = os.path.join(self.tmp_dir, "mixed.wav")
            try:
                os.replace(existing[0], mixed)
                self.mixed_path = mixed
            except Exception as exc:  # noqa: BLE001
                errors.append(f"整理音频文件失败：{exc}")
        elif len(existing) > 1:
            mixed = os.path.join(self.tmp_dir, "mixed.wav")
            try:
                _mix_wavs(existing, mixed)
                self.mixed_path = mixed
            except Exception as exc:  # noqa: BLE001
                errors.append(f"系统声音与麦克风混音失败：{exc}")
        if self.mixed_path and target_duration is not None and float(target_duration) > 0.02:
            try:
                _fit_wav_duration(self.mixed_path, float(target_duration))
            except Exception as exc:  # noqa: BLE001
                log.warning("对齐音轨时长失败（保留原始混音长度）：%s", exc)
                errors.append(f"对齐音轨时长失败：{exc}")
        self.errors = errors
        return self.mixed_path, list(errors)

    def cleanup(self) -> None:
        self.stop_now()
        self._close_unstarted_streams()
        self._close_pa()
        d = self.tmp_dir
        self.tmp_dir = ""
        if d and os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)


def fallback_audio_path(video_path: str) -> str:
    """音频封装失败时，混合音轨另存到视频旁边的同名 .wav（不覆盖已有文件）。"""
    base = os.path.splitext(video_path)[0]
    p = base + ".wav"
    n = 1
    while os.path.exists(p):
        p = f"{base}_{n}.wav"
        n += 1
    return p


def _mux_audio_to_video_impl(video_path: str, wav_path: str, fmt: str) -> None:
    """把 WAV 音轨封装进 MP4(AAC)/WebM(Opus)：视频流直接复制（不重编码），成功后原子替换原视频。

    失败时抛出异常，原视频保持不动（临时文件会被清理）；由调用方决定保留单独 WAV。
    """
    fmt = str(fmt or "").lower()
    if fmt not in ("mp4", "webm"):
        raise ValueError(f"该格式不支持音频：{fmt}")
    import av  # 惰性导入：只有带音频录制时才需要加载 PyAV 原生库

    container = "mp4" if fmt == "mp4" else "webm"
    acodec = "aac" if fmt == "mp4" else "libopus"
    bitrate = 128000 if fmt == "mp4" else 96000
    tmp_out = video_path + f".muxing.{fmt}"
    try:
        if os.path.exists(tmp_out):
            os.remove(tmp_out)
    except Exception:
        pass
    vin = None
    awin = None
    out = None
    try:
        vin = av.open(video_path)
        if not vin.streams.video:
            raise RuntimeError("原视频没有视频流")
        vstream = vin.streams.video[0]
        awin = av.open(wav_path)
        if not awin.streams.audio:
            raise RuntimeError("混合音频文件为空")
        out = av.open(tmp_out, "w", format=container)
        vout = out.add_stream_from_template(vstream)
        aout = out.add_stream(acodec, rate=AUDIO_SR)
        try:
            aout.layout = "stereo"
        except Exception:
            pass
        try:
            aout.bit_rate = bitrate
        except Exception:
            pass
        # 1) 视频包原样复制（不改码，速度快、画质无损）
        for pkt in vin.demux(vstream):
            if pkt.dts is None:
                continue
            pkt.stream = vout
            out.mux(pkt)
        # 2) WAV 解码 → AAC/Opus 编码
        for frame in awin.decode(audio=0):
            frame.pts = None
            for pkt in aout.encode(frame):
                out.mux(pkt)
        for pkt in aout.encode(None):
            out.mux(pkt)
        out.close()
        out = None
        awin.close()
        awin = None
        vin.close()
        vin = None
        if not os.path.exists(tmp_out) or os.path.getsize(tmp_out) < 1024:
            raise RuntimeError("封装后的文件为空")
        os.replace(tmp_out, video_path)
    finally:
        for obj in (out, awin, vin):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except Exception:
                pass


def mux_audio_to_video(video_path: str, wav_path: str, fmt: str) -> None:
    """音轨封装统一入口：多选区同时收尾时最多 2 路并行封装，其余排队，避免瞬时 CPU 峰值卡住界面。"""
    with _MUX_SEM:
        _mux_audio_to_video_impl(video_path, wav_path, fmt)