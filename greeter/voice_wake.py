"""DeskGreeter 待机语音唤醒模块（「你好松果」，纯标准库优先 + 可选离线 KWS）。

设计原则：
1. 硬件独占安全：pause() 为同步屏障，立即终止 arecord 子进程并等待退出，确保移交
   o5-harness-rs 前 ALSA 麦克风零残留占用；会话退出回待机后 resume() 恢复监听。
2. 低耗零误触：优先检测本地离线 KWS（如 sherpa-onnx），未安装时回退至纯标准库
   PCM 能量 VAD + 短音频转写；安静环境零网络请求、零云端 Token 消耗。
3. 精准唤醒词过滤：固定匹配「你好松果」及常见中文语音近音变体，拒绝单说“你好”
   或长段无关闲聊导致的误唤醒。
"""

from __future__ import annotations

import base64
import collections
import io
import json
import math
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave
from pathlib import Path
from typing import Any, Callable, Optional

DEFAULT_WAKE_PHRASE = "你好松果"
DEFAULT_WAKE_PINYIN = (
    "ni3 hao3 song1 guo3",
    "song1 guo3 ni3 hao3",
    "ni3 hao3 xiao3 song1 guo3",
)
DEFAULT_MAIX_KWS_MODEL = "/root/models/am_3332_192_int8.mud"
DEFAULT_MAIX_KWS_GATE = 0.18
DEFAULT_MAIX_KWS_NEAR_GATE = 0.10
DEFAULT_MAIX_KWS_CLEAR_FRAMES = 150
DEFAULT_KWS_MIC_DIG_GAIN = 36
DEFAULT_O5_MIC_DIG_GAIN = 15
DEFAULT_SAMPLE_RATE = 16000
DEFAULT_FRAME_MS = 100
DEFAULT_MIN_RMS = 650.0
DEFAULT_MIN_SPEECH_SEC = 0.45
DEFAULT_MAX_SPEECH_SEC = 2.2
DEFAULT_SILENCE_END_SEC = 0.45
DEFAULT_WAKE_COOLDOWN_SEC = 2.5

_WAKE_PUNCT_RE = re.compile(r"[\s,，。！!？?、:：;；“”\"'「」()（）.~·-]+")

# 针对「你好松果」的中文语音识别近音容错集合
_NIHAO_SONGGUO_VARIANTS = (
    "你好松果",
    "你好小松果",
    "松果你好",
    "你好松国",
    "你好送果",
    "你好松菓",
    "你好松郭",
    "你号松果",
    "你好松过",
    "你好松哥",
    "您好松果",
    "您好小松果",
    "松果您好",
)


def _normalize_wake_text(text: str) -> str:
    return _WAKE_PUNCT_RE.sub("", str(text or "").strip()).lower()


def match_wake_phrase(text: str, wake_phrase: str = DEFAULT_WAKE_PHRASE) -> bool:
    """判断识别文本是否命中固定唤醒词（默认「你好松果」），防范误触发。"""
    norm = _normalize_wake_text(text)
    if not norm:
        return False
    target = _normalize_wake_text(wake_phrase or DEFAULT_WAKE_PHRASE)
    if not target:
        return False

    candidates = (
        _NIHAO_SONGGUO_VARIANTS
        if target == _normalize_wake_text(DEFAULT_WAKE_PHRASE)
        else (target,)
    )
    for variant in candidates:
        if norm == variant:
            return True
        # 允许唤醒词开头后紧跟简短指令（如「你好松果帮我看看这个」），但拒绝超长闲聊中偶现
        if norm.startswith(variant) and len(norm) <= len(variant) + 12:
            return True
        # 允许唤醒词前有 1-2 字口语起音（如「喂你好松果」「哎你好松果」）
        if len(norm) <= len(variant) + 6 and variant in norm:
            return True
    return False


def compute_pcm16_rms(pcm_bytes: bytes) -> float:
    """使用纯标准库计算 16-bit 小端单声道 PCM 音频的均方根音量（RMS）。"""
    n_samples = len(pcm_bytes) // 2
    if n_samples <= 0:
        return 0.0
    samples = struct.unpack(f"<{n_samples}h", pcm_bytes[: n_samples * 2])
    acc = 0.0
    for s in samples:
        acc += float(s) * float(s)
    return math.sqrt(acc / n_samples)


def pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE) -> bytes:
    """将 16-bit mono PCM 字节流封装为标准内存 WAV 字节。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


class EnergyVadSegmenter:
    """轻量零依赖能量门控语音分段器（含前置缓冲与动态底噪跟踪）。"""

    def __init__(
        self,
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        frame_ms: int = DEFAULT_FRAME_MS,
        min_rms: float = DEFAULT_MIN_RMS,
        min_speech_sec: float = DEFAULT_MIN_SPEECH_SEC,
        max_speech_sec: float = DEFAULT_MAX_SPEECH_SEC,
        silence_end_sec: float = DEFAULT_SILENCE_END_SEC,
        pre_roll_frames: int = 2,
    ) -> None:
        self.sample_rate = sample_rate
        self.frame_ms = max(20, int(frame_ms))
        self.frame_sec = self.frame_ms / 1000.0
        self.min_rms = max(120.0, float(min_rms))
        self.min_speech_frames = max(1, int(round(min_speech_sec / self.frame_sec)))
        self.max_speech_frames = max(self.min_speech_frames + 1, int(round(max_speech_sec / self.frame_sec)))
        self.silence_end_frames = max(1, int(round(silence_end_sec / self.frame_sec)))
        self._pre_roll: collections.deque[bytes] = collections.deque(maxlen=max(1, int(pre_roll_frames)))
        self._noise_floor: float = self.min_rms * 0.5
        self._in_speech: bool = False
        self._speech_frames: list[bytes] = []
        self._voiced_count: int = 0
        self._silence_count: int = 0

    def reset(self) -> None:
        self._pre_roll.clear()
        self._in_speech = False
        self._speech_frames.clear()
        self._voiced_count = 0
        self._silence_count = 0

    def feed(self, pcm_frame: bytes) -> Optional[bytes]:
        """喂入一帧 PCM；当检测到完整短语音片段时返回拼接后的 PCM 字节，否则返回 None。"""
        if not pcm_frame:
            return None
        rms = compute_pcm16_rms(pcm_frame)
        threshold = max(self.min_rms, self._noise_floor * 2.4)
        is_voiced = rms >= threshold

        if not self._in_speech:
            if is_voiced:
                self._in_speech = True
                self._speech_frames = list(self._pre_roll) + [pcm_frame]
                self._voiced_count = 1
                self._silence_count = 0
                self._pre_roll.clear()
            else:
                # 慢速自适应更新环境底噪，上限封顶避免嘈杂环境彻底聋掉
                self._noise_floor = min(self.min_rms * 1.8, self._noise_floor * 0.92 + rms * 0.08)
                self._pre_roll.append(pcm_frame)
            return None

        self._speech_frames.append(pcm_frame)
        if is_voiced:
            self._voiced_count += 1
            self._silence_count = 0
        else:
            self._silence_count += 1

        if self._silence_count >= self.silence_end_frames or len(self._speech_frames) >= self.max_speech_frames:
            voiced = self._voiced_count
            segment = b"".join(self._speech_frames)
            self.reset()
            if voiced >= self.min_speech_frames:
                return segment
        return None


def _build_multipart_wav(wav_bytes: bytes, model: str, language: str = "zh") -> tuple[bytes, str]:
    """构建标准 multipart/form-data 请求体用于 /v1/audio/transcriptions。"""
    boundary = f"----DeskGreeterWake{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for name, val in (("model", model), ("language", language)):
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="wake.wav"\r\n'
        f"Content-Type: audio/wav\r\n\r\n".encode("utf-8")
        + wav_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _build_map_api_root(base_url: str) -> str:
    raw = str(base_url or "").strip().rstrip("/")
    if not raw:
        return "https://api.modelbest.cn/v1"
    for suffix in ("/chat/completions", "/audio/transcriptions", "/audio/speech"):
        if raw.endswith(suffix):
            raw = raw[: -len(suffix)]
    if not raw.endswith("/v1"):
        raw = raw + "/v1"
    return raw


class MapWakeRecognizer:
    """使用面壁 MAP API 识别短人声片段（自动兼容 /v1/audio/transcriptions 与多模态 chat 回退）。"""

    def __init__(
        self,
        api_key_getter: Callable[[], str],
        base_url_getter: Callable[[], str],
        *,
        asr_model: str = "whisper-1",
        chat_audio_model: str = "MiniCPM-o-5.0",
        timeout_seconds: float = 4.0,
    ) -> None:
        self._api_key_getter = api_key_getter
        self._base_url_getter = base_url_getter
        self._asr_model = asr_model
        self._chat_audio_model = chat_audio_model
        self._timeout_seconds = max(2.0, float(timeout_seconds))
        self._transcriptions_unsupported = False

    def __call__(self, wav_bytes: bytes) -> str:
        api_key = str(self._api_key_getter() or "").strip()
        if not api_key or not wav_bytes:
            return ""
        root = _build_map_api_root(self._base_url_getter())

        # 1. 优先尝试标准 /v1/audio/transcriptions
        if not self._transcriptions_unsupported:
            body, content_type = _build_multipart_wav(wav_bytes, self._asr_model)
            req = urllib.request.Request(
                url=f"{root}/audio/transcriptions",
                data=body,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": content_type,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self._timeout_seconds) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    if isinstance(data, dict):
                        return str(data.get("text") or "").strip()
            except urllib.error.HTTPError as exc:
                if exc.code in (404, 405, 501):
                    self._transcriptions_unsupported = True
                else:
                    return ""
            except Exception:
                return ""

        # 2. 回退至多模态 chat/completions（仅返回简短原话听写）
        audio_b64 = base64.b64encode(wav_bytes).decode("ascii")
        payload = {
            "model": self._chat_audio_model,
            "temperature": 0.0,
            "max_tokens": 24,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "请仅原样转写这段中文短语音里的文字，不要解释或补充。若无人声或听不清请只输出空字符串。",
                        },
                        {
                            "type": "input_audio",
                            "input_audio": {"data": audio_b64, "format": "wav"},
                        },
                    ],
                }
            ],
        }
        req2 = urllib.request.Request(
            url=f"{root}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req2, timeout=self._timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                choices = data.get("choices") if isinstance(data, dict) else None
                if isinstance(choices, list) and choices:
                    msg = choices[0].get("message") or {}
                    return str(msg.get("content") or "").strip()
        except Exception:
            return ""
        return ""


def _detect_maix_kws_model() -> Optional[Path]:
    """探测松果 CAM 原生 NPU 离线拼音 KWS 模型（am_3332_192_int8.mud）。"""
    env_model = os.environ.get("DESK_GREETER_MAIX_KWS_MODEL", "").strip()
    candidates = [
        Path(env_model) if env_model else None,
        Path(DEFAULT_MAIX_KWS_MODEL),
    ]
    for p in candidates:
        if p is not None and p.is_file():
            return p
    return None


def _has_maix_speech() -> bool:
    try:
        from maix import nn  # type: ignore
        return hasattr(nn, "Speech") and hasattr(nn, "SpeechDevice")
    except Exception:
        return False


def _detect_offline_kws_dir() -> Optional[Path]:
    """探测板端本地离线 KWS 模型目录（存在 sherpa_onnx 与模型文件时优先启用纯离线模式）。"""
    env_dir = os.environ.get("DESK_GREETER_KWS_DIR", "").strip()
    candidates = [
        Path(env_dir) if env_dir else None,
        Path("/root/models/kws"),
        Path(__file__).resolve().parent.parent / "data" / "kws",
    ]
    for p in candidates:
        if p is not None and p.is_dir() and any(p.glob("*.onnx")):
            return p
    return None


class VoiceWakeListener:
    """待机语音唤醒监听器（固定唤醒词「你好松果」，支持同步暂停释放 ALSA 麦克风）。"""

    def __init__(
        self,
        *,
        wake_phrase: str = DEFAULT_WAKE_PHRASE,
        enabled: bool = True,
        audio_device: str = "",
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        frame_ms: int = DEFAULT_FRAME_MS,
        min_rms: float = DEFAULT_MIN_RMS,
        cooldown_seconds: float = DEFAULT_WAKE_COOLDOWN_SEC,
        recognizer_fn: Optional[Callable[[bytes], str]] = None,
        log_fn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.wake_phrase = str(wake_phrase or DEFAULT_WAKE_PHRASE).strip() or DEFAULT_WAKE_PHRASE
        self.audio_device = str(audio_device or os.environ.get("DESK_GREETER_MIC_DEVICE", "")).strip()
        self.sample_rate = int(sample_rate)
        self.frame_ms = int(frame_ms)
        self.frame_bytes = int(self.sample_rate * 2 * (self.frame_ms / 1000.0))
        self.cooldown_seconds = max(0.5, float(cooldown_seconds))
        self._recognizer_fn = recognizer_fn
        self._log_fn = log_fn
        self._segmenter = EnergyVadSegmenter(
            sample_rate=self.sample_rate,
            frame_ms=self.frame_ms,
            min_rms=min_rms,
        )

        self._lock = threading.Lock()
        self._enabled = bool(enabled)
        self._paused = not bool(enabled)
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._state_changed = threading.Event()
        self._capture_proc: Optional[subprocess.Popen[bytes]] = None
        self._thread: Optional[threading.Thread] = None
        self._last_trigger_ts: float = 0.0
        self._last_matched_text: str = ""
        self._backend: str = "idle"
        self._has_arecord: bool = bool(shutil.which("arecord"))
        self._maix_kws_model: Optional[Path] = _detect_maix_kws_model()
        self._use_maix_kws: bool = bool(self._maix_kws_model is not None and _has_maix_speech())

    @property
    def backend(self) -> str:
        return self._backend

    def _log(self, msg: str) -> None:
        if callable(self._log_fn):
            try:
                self._log_fn(msg)
            except Exception:
                pass

    def start(self) -> None:
        """启动后台待机语音唤醒线程（优先松果原生 NPU 离线 KWS，其次 arecord+VAD）。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            if self._use_maix_kws:
                self._backend = "maix_npu_kws"
                self._thread = threading.Thread(
                    target=self._run_maix_kws_loop,
                    name="voice-wake-maix-kws",
                    daemon=True,
                )
                self._thread.start()
                self._log(
                    f"待机语音唤醒已启动（唤醒词: {self.wake_phrase}, 引擎: maix_npu_kws 纯离线 NPU, 模型: {self._maix_kws_model}）"
                )
                return
            if not self._has_arecord:
                self._backend = "unavailable"
                self._log("未检测到 arecord，待机语音唤醒「你好松果」已静默跳过。")
                return
            kws_dir = _detect_offline_kws_dir()
            self._backend = "sherpa_kws" if kws_dir is not None else "vad_asr"
            self._thread = threading.Thread(
                target=self._run_loop,
                name="voice-wake-listener",
                daemon=True,
            )
            self._thread.start()
            self._log(f"待机语音唤醒已启动（唤醒词: {self.wake_phrase}, 引擎: {self._backend}）")

    def set_enabled(self, enabled: bool) -> None:
        """热切换语音唤醒开关；关闭时同步释放 ALSA 麦克风。"""
        flag = bool(enabled)
        with self._lock:
            if self._enabled == flag:
                return
            self._enabled = flag
        if not flag:
            self.pause()
        else:
            self.resume()

    def pause(self, timeout: float = 1.2) -> None:
        """同步暂停录音并立即终止 arecord，确保 ALSA 麦克风已完全释放。"""
        with self._lock:
            self._paused = True
            proc = self._capture_proc
            self._capture_proc = None
            self._state_changed.set()
        self._terminate_proc(proc, timeout=timeout)
        # 移交声卡给 O5 前将硬件数字录音增益还原为 O5 原厂安全值，避免影响回声消除
        if self._use_maix_kws:
            _set_board_mic_dig_gain(DEFAULT_O5_MIC_DIG_GAIN)
        self._segmenter.reset()

    def resume(self) -> None:
        """恢复待机语音监听（仅在已启用且未停止时生效）。"""
        with self._lock:
            if not self._enabled or self._stop_event.is_set():
                return
            self._paused = False
            self._wake_event.clear()
            self._state_changed.set()

    def stop(self) -> None:
        """停止后台监听线程并释放全部音频资源。"""
        self._stop_event.set()
        self.pause(timeout=1.0)
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=1.5)

    def poll_triggered(self) -> Optional[dict[str, str]]:
        """非阻塞轮询是否命中唤醒词；命中时消费事件并返回元数据。"""
        if not self._wake_event.is_set():
            return None
        with self._lock:
            if not self._wake_event.is_set():
                return None
            self._wake_event.clear()
            return {
                "phrase": self.wake_phrase,
                "matched_text": self._last_matched_text,
                "backend": self._backend,
            }

    def process_pcm_frame(self, pcm_frame: bytes, now: Optional[float] = None) -> bool:
        """处理单帧 PCM（同时供后台线程与单元测试调用），命中唤醒词返回 True。"""
        ts = time.monotonic() if now is None else float(now)
        if ts - self._last_trigger_ts < self.cooldown_seconds:
            return False
        segment = self._segmenter.feed(pcm_frame)
        if not segment:
            return False
        if not callable(self._recognizer_fn):
            return False
        wav_bytes = pcm16_to_wav_bytes(segment, sample_rate=self.sample_rate)
        try:
            text = str(self._recognizer_fn(wav_bytes) or "").strip()
        except Exception:
            text = ""
        if text and match_wake_phrase(text, self.wake_phrase):
            with self._lock:
                self._last_trigger_ts = ts
                self._last_matched_text = text[:40]
                self._wake_event.set()
            self._log(f"语音唤醒命中「{self.wake_phrase}」（识别: {text[:32]}）")
            return True
        return False

    @staticmethod
    def _terminate_proc(proc: Optional[subprocess.Popen[bytes]], timeout: float = 1.0) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=max(0.2, float(timeout)))
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=0.5)
        except Exception:
            pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass

    def _spawn_arecord(self) -> Optional[subprocess.Popen[bytes]]:
        cmd = [
            "arecord",
            "-q",
            "-t", "raw",
            "-f", "S16_LE",
            "-c", "1",
            "-r", str(self.sample_rate),
        ]
        if self.audio_device:
            cmd.extend(["-D", self.audio_device])
        try:
            return subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except Exception as exc:
            self._log(f"启动 arecord 监听失败: {exc}")
            return None

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                paused = self._paused or (not self._enabled)
            if paused:
                self._state_changed.wait(timeout=0.25)
                self._state_changed.clear()
                continue

            proc = self._spawn_arecord()
            if proc is None or proc.stdout is None:
                time.sleep(1.0)
                continue

            with self._lock:
                if self._paused or self._stop_event.is_set():
                    self._terminate_proc(proc)
                    continue
                self._capture_proc = proc

            try:
                while not self._stop_event.is_set():
                    with self._lock:
                        if self._paused or not self._enabled:
                            break
                    chunk = proc.stdout.read(self.frame_bytes)
                    if not chunk:
                        break
                    if len(chunk) < self.frame_bytes:
                        continue
                    if self.process_pcm_frame(chunk):
                        # 命中后立刻释放麦克风，等待主循环接管启动 O5
                        self.pause(timeout=0.8)
                        break
            except Exception:
                pass
            finally:
                with self._lock:
                    if self._capture_proc is proc:
                        self._capture_proc = None
                self._terminate_proc(proc, timeout=0.6)
                if not self._stop_event.is_set() and not self._paused:
                    time.sleep(0.2)

    def _spawn_maix_kws_worker(self) -> Optional[subprocess.Popen[bytes]]:
        """在独立子进程中运行 maix.nn.Speech KWS；pause() 结束子进程即可由内核 100% 释放声卡与 VNPU。"""
        import sys

        dev = self.audio_device or "plughw:0,0"
        model_path = str(self._maix_kws_model or DEFAULT_MAIX_KWS_MODEL)
        gate = os.environ.get("DESK_GREETER_KWS_GATE", str(DEFAULT_MAIX_KWS_GATE)).strip()
        cmd = [
            sys.executable,
            "-u",
            "-m",
            "greeter.voice_wake",
            "--maix-kws",
            "--model",
            model_path,
            "--device",
            dev,
            "--gate",
            gate,
        ]
        try:
            return subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except Exception as exc:
            self._log(f"启动 Maix NPU KWS 子进程失败: {exc}")
            return None

    def _run_maix_kws_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                paused = self._paused or (not self._enabled)
            if paused:
                self._state_changed.wait(timeout=0.25)
                self._state_changed.clear()
                continue

            proc = self._spawn_maix_kws_worker()
            if proc is None or proc.stdout is None:
                time.sleep(1.5)
                continue

            with self._lock:
                if self._paused or self._stop_event.is_set():
                    self._terminate_proc(proc)
                    continue
                self._capture_proc = proc

            try:
                while not self._stop_event.is_set():
                    with self._lock:
                        if self._paused or not self._enabled:
                            break
                    raw_line = proc.stdout.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", errors="ignore").strip()
                    if line.startswith("WAKE_NEAR"):
                        parts = line.split("\t")
                        prob_s = parts[1] if len(parts) > 1 else ""
                        self._log(f"待机语音唤醒接近阈值未触发: prob={prob_s}")
                        continue
                    if not line.startswith("WAKE_HIT"):
                        continue
                    now_ts = time.monotonic()
                    if now_ts - self._last_trigger_ts < self.cooldown_seconds:
                        continue
                    parts = line.split("\t")
                    prob_s = parts[1] if len(parts) > 1 else ""
                    kw_s = parts[2] if len(parts) > 2 else self.wake_phrase
                    with self._lock:
                        self._last_trigger_ts = now_ts
                        self._last_matched_text = f"{kw_s}({prob_s})" if prob_s else kw_s
                        self._wake_event.set()
                    self._log(f"纯离线 NPU 语音唤醒命中「{self.wake_phrase}」({prob_s})")
                    # 立刻终止 KWS 子进程释放 ALSA 麦克风，等待主循环接管启动 O5
                    self.pause(timeout=1.0)
                    break
            except Exception:
                pass
            finally:
                with self._lock:
                    if self._capture_proc is proc:
                        self._capture_proc = None
                self._terminate_proc(proc, timeout=0.8)
                if not self._stop_event.is_set() and not self._paused:
                    time.sleep(0.5)


def _set_board_mic_dig_gain(gain: int) -> None:
    """调节板端 ALSA 麦克风左右声道数字增益（待机 KWS 提振远场灵敏度，进 O5 前还原防回声）。"""
    if not shutil.which("amixer"):
        return
    val = str(max(0, min(120, int(gain))))
    for ctrl in ("name=RX LEFT DIG GAIN", "name=RX RIGHT DIG GAIN"):
        try:
            subprocess.run(
                ["amixer", "-q", "cset", ctrl, val],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
        except Exception:
            pass


def _ensure_board_mic_unmuted() -> None:
    """KWS 启动前兜底解除板端硬件 ADC MUTE，防止异常会话残留静音。"""
    if not shutil.which("amixer"):
        return
    try:
        subprocess.run(
            ["amixer", "-q", "cset", "name=ADC MUTE", "off"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
    except Exception:
        pass


def _run_maix_kws_cli(model_path: str, device: str, gate: float) -> int:
    """独立板端 NPU KWS 子进程入口（供 VoiceWakeListener 启动与内核级释放）。"""
    import signal

    running = True

    def _handle_sig(_signum: int, _frame: Any) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    _ensure_board_mic_unmuted()
    kws_gain = int(os.environ.get("DESK_GREETER_KWS_MIC_GAIN", str(DEFAULT_KWS_MIC_DIG_GAIN)) or DEFAULT_KWS_MIC_DIG_GAIN)
    _set_board_mic_dig_gain(kws_gain)

    from maix import err, nn  # type: ignore

    try:
        sp = nn.Speech(model_path)
        init_ok = False
        for dev_try in (device, "plughw:0,0", "hw:0,0", "default"):
            if not dev_try:
                continue
            if sp.init(nn.SpeechDevice.DEVICE_MIC, dev_try) == err.Err.ERR_NONE:
                init_ok = True
                break
        if not init_ok:
            return 2

        kw_list = list(DEFAULT_WAKE_PINYIN)
        hit_gate = max(0.10, min(0.95, float(gate)))
        cb_gate = min(hit_gate, DEFAULT_MAIX_KWS_NEAR_GATE)
        cb_gates = [cb_gate for _ in kw_list]
        hit_flag = [False]
        last_near_ts = [0.0]

        def _cb(probs: Any, _n: int) -> None:
            try:
                vals = [float(v) for v in probs]
            except Exception:
                return
            if not vals:
                return
            best = max(vals)
            if best >= hit_gate:
                hit_flag[0] = True
                print(f"WAKE_HIT\t{best:.3f}\t{DEFAULT_WAKE_PHRASE}", flush=True)
                return
            now_ts = time.monotonic()
            if best >= DEFAULT_MAIX_KWS_NEAR_GATE and (now_ts - last_near_ts[0]) >= 3.0:
                last_near_ts[0] = now_ts
                print(f"WAKE_NEAR\t{best:.3f}", flush=True)

        if sp.kws(kw_list, cb_gates, _cb, True) != err.Err.ERR_NONE:
            return 3

        print("WAKE_READY", flush=True)
        idle_frames = 0
        while running and not hit_flag[0]:
            frames = sp.run(1)
            if frames < 1:
                break
            idle_frames += 1
            # 长时间待机定期清理底层 CTC/AGC 缓存，防止状态漂移导致唤醒变迟钝
            if idle_frames >= DEFAULT_MAIX_KWS_CLEAR_FRAMES and (time.monotonic() - last_near_ts[0]) >= 4.0:
                try:
                    sp.clear()
                except Exception:
                    pass
                idle_frames = 0
        return 0
    finally:
        _set_board_mic_dig_gain(DEFAULT_O5_MIC_DIG_GAIN)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="DeskGreeter Maix NPU KWS Worker")
    parser.add_argument("--maix-kws", action="store_true")
    parser.add_argument("--model", default=DEFAULT_MAIX_KWS_MODEL)
    parser.add_argument("--device", default="plughw:0,0")
    parser.add_argument("--gate", type=float, default=DEFAULT_MAIX_KWS_GATE)
    ns = parser.parse_args()
    if ns.maix_kws:
        raise SystemExit(_run_maix_kws_cli(ns.model, ns.device, ns.gate))
