#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OpenAI 兼容的 TTS 服务（Kokoro-82M-v1.1-zh 本地离线后端）。

这是 lgv35 上那个 edge-tts 版 `tts_server.py` 的**离线替身**：接口契约一模一样，
DeskSpirit 之类的客户端不用改任何代码，只要把 Base 指向本机即可。

为什么这样做（DeskSpirit 的实际契约，见 app 的 net/TtsClient.kt、audio/AudioPlayer.kt）：

  - 请求体只有 `{"model","input","voice"}`；没有 `response_format` / `speed`。
  - 响应靠 `Content-Type` 决定播放路径：
      * `audio/pcm;rate=24000;channels=1` → AudioTrack，**裸 PCM16 小端单声道**。
        这是最佳路径：球体会跟着 AI 的声音跳，KTV 字幕进度也准。
      * `audio/mpeg` → MediaPlayer，能播，但球体不随声音跳（不打频谱）。
  - ⚠️ 绝不要用 `audio/wav`：DeskSpirit 把含 "wave" 的 Content-Type 也当**裸 PCM** 播，
    会把 44 字节 WAV 头当采样点 → 噪音。所以本服务的默认格式是**裸 PCM**，不是 wav。
  - `GET /v1/models` 供设置页「拉取模型」按钮使用。

与 edge-tts 版的区别：

  - 完全离线，不走网络，模型常驻内存（首次启动约 20s，之后一直可用）。
  - **慢**：这台 N3060 无 AVX，实测 RTF≈6.7（合成 1 秒音频约需 6.7 秒）。
    所以除了同步接口，还额外提供**任务队列接口**给长文用（见下）。
  - 支持**逐词/逐字时间轴**（KTV 字幕）。

接口一览：

  GET  /healthz                     健康检查 + 队列深度 + 统计
  GET  /v1/models                   OpenAI 风格模型列表
  GET  /v1/audio/voices             音色列表（也接受 /v1/voices）

  POST /v1/audio/speech             **同步**合成，返回音频（默认裸 PCM）
                                    长文请用任务接口；超过 --max-sync-chars 返回 413
  POST /v1/audio/speech/stream      **流式**合成，chunked 裸 PCM，边合成边播
  POST /v1/audio/speech/timings     同步合成 + 返回逐词/逐字时间轴（JSON）

  POST /v1/audio/jobs               提交长文任务，立即返回 {id}
  GET  /v1/audio/jobs               任务列表
  GET  /v1/audio/jobs/{id}          任务状态 + 进度
  GET  /v1/audio/jobs/{id}/audio    下载成品音频
  GET  /v1/audio/jobs/{id}/timings  时间轴（JSON）
  DELETE /v1/audio/jobs/{id}        取消 / 删除

合成质量说明（长文为什么不会「语气漂移」）：
  kokoro-onnx 把长文本按「均衡装箱」切成等长批次（每批 ≤510 音素），
  每批用**同一个音色向量的固定行**（`voice[音素数-1]`），不是自回归续写，
  所以批次之间没有上下文累积漂移。均衡装箱让各批长度接近 → 风格行也接近。
  另提供 `--uniform-style` 让所有批次强制用同一风格行，做到音色完全一致。

已知限制：
  - 单次请求串行执行（ORT 已吃满 2 核 + 峰值约 1GB 内存），并发靠排队。
  - 任务在重启后会丢失「进行中」状态；已完成的任务会从磁盘恢复。
"""

import argparse
import base64
import contextlib
import json
import logging
import mimetypes
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

# ----------------------------------------------------------------------------
# 常量与默认配置（均可用命令行参数 / 环境变量覆盖）
# ----------------------------------------------------------------------------

HERE = os.path.dirname(os.path.abspath(__file__))
WEBUI_DIR = os.path.join(HERE, "webui")

SAMPLE_RATE = 24000
BYTES_PER_SAMPLE = 2

DEFAULT_HOST = os.environ.get("KOKO_HOST", "0.0.0.0")
DEFAULT_PORT = int(os.environ.get("KOKO_PORT", "11436"))
DEFAULT_VOICE = os.environ.get("KOKO_VOICE", "zf_094")
DEFAULT_MALE_VOICE = os.environ.get("KOKO_MALE_VOICE", "zm_009")
DEFAULT_MODEL_FILE = os.environ.get("KOKO_MODEL", os.path.join(HERE, "models/kokoro-v1.1-zh.onnx"))
DEFAULT_VOICES_FILE = os.environ.get("KOKO_VOICES", os.path.join(HERE, "models/voices-v1.1-zh.bin"))
DEFAULT_VOCAB_FILE = os.environ.get("KOKO_VOCAB", os.path.join(HERE, "models/config.json"))
DEFAULT_API_KEY = os.environ.get("KOKO_API_KEY", "")
DEFAULT_JOBS_DIR = os.environ.get("KOKO_JOBS_DIR", os.path.join(HERE, "out/jobs"))

REQUEST_MAX_BYTES = 8 << 20      # 请求体上限 8MB（长文任务用）
MAX_QUEUE = 16                   # 排队上限，超过返回 503

# 输出格式：名字 → (Content-Type, ffmpeg 输出参数)；输入恒为裸 PCM16 24k 单声道
FORMATS = {
    "pcm": ("audio/pcm;rate=%d;channels=1" % SAMPLE_RATE,
            ["-f", "s16le", "-acodec", "pcm_s16le", "-ar", str(SAMPLE_RATE), "-ac", "1"]),
    "wav": ("audio/wav",
            ["-f", "wav", "-acodec", "pcm_s16le", "-ar", str(SAMPLE_RATE), "-ac", "1"]),
    "mp3": ("audio/mpeg",
            ["-f", "mp3", "-acodec", "libmp3lame", "-ar", str(SAMPLE_RATE), "-ac", "1", "-q:a", "5"]),
    "opus": ("audio/ogg",
             ["-f", "ogg", "-acodec", "libopus", "-ar", "48000", "-ac", "1", "-b:a", "32k"]),
    "aac": ("audio/aac",
            ["-f", "adts", "-acodec", "aac", "-ar", str(SAMPLE_RATE), "-ac", "1", "-b:a", "48k"]),
    "flac": ("audio/flac",
             ["-f", "flac", "-acodec", "flac", "-ar", str(SAMPLE_RATE), "-ac", "1"]),
}

FORMAT_ALIASES = {
    "pcm": "pcm", "raw": "pcm", "l16": "pcm",
    "wav": "wav", "wave": "wav",
    "mp3": "mp3", "mpeg": "mp3",
    "opus": "opus", "ogg": "opus",
    "aac": "aac", "m4a": "aac",
    "flac": "flac",
}

# OpenAI 音色名 → 音色包的音色（中文场景）。未知值一律优雅回退默认，不报错。
VOICE_MAP = {
    "alloy": "zf_001", "echo": "zm_009", "fable": "zf_002", "onyx": "zm_010",
    "nova": "zf_003", "shimmer": "zf_004", "ash": "zm_011", "coral": "zf_005",
    "sage": "zf_006", "verse": "zm_012", "ballad": "zm_013",
}

log = logging.getLogger("koko")

# ----------------------------------------------------------------------------
# 文本清洗
# ----------------------------------------------------------------------------

def preprocess_text(text: str) -> str:
    """清洗文本（丢掉 BMP 之外的字符，再去空白）。"""
    if not text:
        return ""
    cleaned = "".join(ch for ch in text if ord(ch) < 0x10000)
    return cleaned.strip()


def clamp_speed(value) -> float:
    """OpenAI 的 speed 是 0.25–4.0，Kokoro 只接受 0.5–2.0，夹住。"""
    try:
        speed = float(value)
    except (TypeError, ValueError):
        return 1.0
    if speed <= 0:
        return 1.0
    return max(0.5, min(2.0, speed))


def parse_optional_bool(value) -> bool | None:
    """解析可省略的布尔字段：None 表示沿用服务端默认值。"""
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def parse_chunk(value) -> int | None:
    """批大小：0/空 = 模型默认（510），否则 1..510。"""
    if value is None or value == "":
        return None
    try:
        chunk = int(value)
    except (TypeError, ValueError):
        raise ValueError("chunk 必须是 0-510 的整数") from None
    if chunk == 0:
        return None
    if not 1 <= chunk <= 510:
        raise ValueError("chunk 必须在 1-510 之间（0=默认 510）")
    return chunk


def ffmpeg_available(ffmpeg: str) -> bool:
    return bool((ffmpeg and os.path.exists(ffmpeg)) or shutil.which(ffmpeg))


def pick_format(body_or_value) -> str:
    """DeskSpirit 不发 response_format → 默认裸 PCM。"""
    if isinstance(body_or_value, dict):
        raw = body_or_value.get("response_format") or body_or_value.get("format") or ""
    else:
        raw = body_or_value or ""
    key = str(raw).strip().lower()
    if not key:
        return "pcm"
    fmt = FORMAT_ALIASES.get(key)
    if not fmt:
        log.warning("不支持的 response_format=%r，改用 pcm", raw)
        return "pcm"
    return fmt


# ----------------------------------------------------------------------------
# ffmpeg 转码
# ----------------------------------------------------------------------------

_PCM_IN = ["-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1"]


def pcm_bytes(samples: np.ndarray) -> bytes:
    """float32 [-1,1] → s16le 裸 PCM。"""
    return (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def encode_pcm(pcm: bytes, fmt: str, ffmpeg: str) -> tuple[str, bytes]:
    """裸 PCM → 目标格式，返回 (content_type, body)。"""
    content_type, args = FORMATS[fmt]
    if fmt == "pcm":
        return content_type, pcm
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", *_PCM_IN, "-i", "pipe:0", *args, "pipe:1"],
        input=pcm, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError("ffmpeg 转码失败(%s): %s"
                           % (fmt, proc.stderr.decode("utf-8", "replace")[:200]))
    return content_type, proc.stdout


def encode_pipe(fmt: str, path: str, ffmpeg: str) -> subprocess.Popen:
    """开一个把裸 PCM 边写边编码成文件的 ffmpeg 进程（长文用，避免整段驻留内存）。"""
    _, args = FORMATS[fmt]
    if fmt == "pcm":
        args = ["-f", "s16le", "-acodec", "pcm_s16le", "-ar", str(SAMPLE_RATE), "-ac", "1"]
    return subprocess.Popen(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *_PCM_IN, "-i", "pipe:0", *args, path],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )


# ----------------------------------------------------------------------------
# G2P：音素串 + 词/字级对齐单元
# ----------------------------------------------------------------------------

_EN_RE = re.compile(r"([A-Za-z \'-]*[A-Za-z][A-Za-z \'-]*)|([^A-Za-z]+)")
_CJK_RE = re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]")


def _is_unit_char(ch: str) -> bool:
    """参与对齐的字符：空白和 '/' 只是分隔符，不计入。"""
    return (not ch.isspace()) and ch != "/"


def _is_tone_digit(ch: str) -> bool:
    return "1" <= ch <= "5"


def g2p_units(g2p, text: str) -> tuple[str, list[tuple[str, str]]]:
    """文本 → (音素串, [(单元文本, 单元音素子串), ...])。

    复刻 misaki.zh.ZHG2P.__call__ 的分段逻辑（中英交替），但保留 jieba 词边界，
    这样后面才能把模型返回的音素时间轴映射回「词」。
    注意 cn2an 会把「67」转成「六十七」，map_punctuation 会把全角标点转成半角。
    """
    import cn2an
    from misaki.zh import ZHG2P

    text = cn2an.transform(text, "an2cn")
    text = ZHG2P.map_punctuation(text)
    if not text.strip():
        return "", []

    frontend = getattr(g2p, "frontend", None)
    en_callable = getattr(g2p, "en_callable", None)
    unk = getattr(g2p, "unk", "❓")

    if frontend is None:                      # legacy 路径，没有词边界可用
        phonemes, _ = g2p(text)
        return phonemes, [(text, phonemes)]

    units: list[tuple[str, str]] = []
    segments: list[str] = []
    for en_seg, zh_seg in _EN_RE.findall(text):
        en_seg, zh_seg = en_seg.strip(), zh_seg.strip()
        if zh_seg:
            result, tokens = frontend(zh_seg)
            for tk in tokens:
                if tk.phonemes is None:
                    continue
                units.append((tk.text, tk.phonemes + tk.whitespace))
            segments.append(result)
        elif en_callable is None:
            segments.append(unk)
            units.append((en_seg, unk))
        else:
            phonemes = en_callable(en_seg)
            segments.append(phonemes)
            units.append((en_seg, phonemes))
    return " ".join(segments), units


class Aligner:
    """把「音素下标」翻译成「词 / 字 的时间」的映射器。

    `known` 必须是**实际参与合成的**音素序列（只含词表内字符），也就是各批次
    `Tokenizer.known()` 结果按顺序拼接。不能直接拿整串的 known：kokoro-onnx 的
    均衡分包会在批次边界丢掉一部分空格，两者长度并不相等（实测 113 vs 109），
    用整串算下标会让尾部时间轴整体错位。

    对齐本身与空白无关：只比较「去掉空白和 /」之后的紧凑串。
    """

    def __init__(self, known: str, units: list[tuple[str, str]]):
        self.known = known
        # 紧凑串第 j 个字符 → known 串下标
        c2k: list[int] = []
        k = 0
        for ch in known:
            if _is_unit_char(ch):
                c2k.append(k)
            k += 1
        self.c2k = c2k
        self.compact = "".join(ch for ch in known if _is_unit_char(ch))

        self.spans: list[tuple[str, int, int]] = []
        cursor = 0
        for text, ph in units:
            cu = "".join(ch for ch in ph if _is_unit_char(ch))
            if not cu:
                continue
            self.spans.append((text, cursor, cursor + len(cu)))
            cursor += len(cu)
        # 顺序匹配的自检：紧凑串应当正好是各单元紧凑形式的拼接
        if cursor != len(self.compact):
            log.warning("时间轴对齐长度不一致：单元 %d vs 紧凑 %d，词级时间轴将不可靠",
                        cursor, len(self.compact))

    def _span_time(self, timings, a: int, b: int) -> tuple[float, float] | None:
        if a >= len(self.c2k):
            return None
        b = min(b, len(self.c2k))
        if b <= a:
            return None
        k0, k1 = self.c2k[a], self.c2k[b - 1]
        if k1 >= len(timings):
            return None
        return float(timings[k0].start), float(timings[k1].end)

    def words(self, timings) -> list[dict]:
        out = []
        for text, a, b in self.spans:
            span = self._span_time(timings, a, b)
            if span is None:
                continue
            out.append({"text": text, "start": round(span[0], 3), "end": round(span[1], 3)})
        return out

    def chars(self, timings, limit: int = 200000) -> list[dict]:
        """词内部的逐字时间轴：中文音节以声调数字结尾，据此切分。

        只对「整词都是汉字且字数与音节数相等」的词输出，宁缺毋滥。
        """
        out: list[dict] = []
        for text, a, b in self.spans:
            if len(out) >= limit:
                break
            if len(text) < 2 or not text or not _CJK_RE.fullmatch(text[0]):
                continue
            if not all(_CJK_RE.fullmatch(ch) for ch in text):
                continue
            piece = self.compact[a:b]
            ranges: list[tuple[int, int]] = []
            start = 0
            for i, ch in enumerate(piece):
                if _is_tone_digit(ch):
                    ranges.append((start, i + 1))
                    start = i + 1
            if start < len(piece):
                ranges.append((start, len(piece)))
            if len(ranges) != len(text):
                continue
            for ch, (s, e) in zip(text, ranges):
                span = self._span_time(timings, a + s, a + e)
                if span is None:
                    continue
                out.append({"text": ch, "start": round(span[0], 3), "end": round(span[1], 3)})
        return out


# ----------------------------------------------------------------------------
# 合成引擎（单例，串行）
# ----------------------------------------------------------------------------

class Engine:
    def __init__(self, args):
        self.args = args
        self.lock = threading.RLock()
        self.ready = False
        self.error: str | None = None
        self.kokoro = None
        self.g2p = None
        self.voices: list[str] = []
        self.vocab: dict = {}
        self.has_timings = False
        self.rtf_last = 0.0
        # 交互请求优先：长文任务在批次之间让路，避免对话请求被卡十几分钟
        self._interactive = 0
        self._gate = threading.Condition()
        self.stats = {
            "requests": 0, "batches": 0,
            "audio_seconds": 0.0, "synth_seconds": 0.0,
            "started": time.time(),
        }

    # ---- 调度 ----

    @contextlib.contextmanager
    def interactive(self):
        """交互请求（/v1/audio/speech*）的优先级闸门。"""
        with self._gate:
            self._interactive += 1
            self._gate.notify_all()
        try:
            with self.lock:
                yield
        finally:
            with self._gate:
                self._interactive -= 1
                self._gate.notify_all()

    def wait_for_idle_interactive(self, timeout: float = 30.0) -> None:
        """长文任务在批次之间调用：有交互请求在等就让路。

        但最多只等 timeout 秒 —— 否则持续不断的对话请求会把长文任务饿死。
        """
        deadline = time.time() + timeout
        with self._gate:
            while self._interactive > 0:
                remaining = deadline - time.time()
                if remaining <= 0:
                    return
                self._gate.wait(timeout=min(1.0, remaining))

    # ---- 加载 ----

    def load(self) -> None:
        import onnxruntime as ort
        from kokoro_onnx import Kokoro

        log.info("加载模型 %s", self.args.model)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = self.args.threads
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        # ORT 默认让线程自旋等活，在共用的机器上白烧 CPU；关掉更友好
        # 但个别设备（lgv35）实测自旋反而快 ~27%，可用 KOKO_ORT_SPIN=1 打开
        opts.add_session_config_entry("session.intra_op.allow_spinning",
                                      os.environ.get("KOKO_ORT_SPIN", "0"))

        # 默认只用 CPU；带 CUDA 显卡的设备可设 KOKO_ORT_EP=cuda 走 GPU，
        # 失败时自动回退 CPU，避免服务起不来。
        ep = os.environ.get("KOKO_ORT_EP", "cpu").strip().lower()
        if ep == "cuda":
            providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
        else:
            if ep != "cpu":
                log.warning("未知 KOKO_ORT_EP=%r，按 CPU 处理", ep)
            providers = ["CPUExecutionProvider"]
        try:
            session = ort.InferenceSession(
                self.args.model, sess_options=opts, providers=providers
            )
        except Exception as exc:
            if ep != "cuda":
                raise
            log.warning("CUDAExecutionProvider 初始化失败，回退 CPU：%s", exc)
            session = ort.InferenceSession(
                self.args.model, sess_options=opts, providers=["CPUExecutionProvider"]
            )
        log.info("ORT providers: %s", session.get_providers())
        session._model_path = self.args.model          # Kokoro.from_session 要用
        self.kokoro = Kokoro.from_session(
            session, self.args.voices, vocab_config=self.args.vocab
        )
        self.voices = self.kokoro.get_voices()
        self.vocab = self.kokoro.tokenizer.vocab
        self.has_timings = bool(self.kokoro.has_timings)
        log.info("模型就绪：%d 个音色，时间轴支持=%s", len(self.voices), self.kokoro.has_timings)

        self.g2p = self._build_g2p()

    def _build_g2p(self):
        from misaki import zh

        en_callable = None
        if not self.args.no_english:
            try:
                from misaki import en
                from misaki.espeak import EspeakFallback

                en_g2p = en.G2P(trf=False, british=False,
                                fallback=EspeakFallback(british=False), unk="")
                # ZHG2P 要的是「文本 → 音素串」，而 misaki.en.G2P 返回 (音素, tokens)
                en_callable = lambda t: en_g2p(t)[0]      # noqa: E731
                log.info("英文 G2P 已启用（中英混读）")
            except Exception as exc:                        # noqa: BLE001
                log.warning("英文 G2P 不可用，英文片段会被丢弃：%s", exc)

        g2p = zh.ZHG2P(version="1.1", en_callable=en_callable)
        log.info("中文 G2P 就绪（misaki zh v1.1）")
        return g2p

    # ---- 音色解析 ----

    def _resolve_single_voice(self, name: str) -> str:
        name = (name or "").strip()
        if not name:
            return self.args.voice
        if name in self.voices:
            return name
        mapped = VOICE_MAP.get(name.lower())
        if mapped and mapped in self.voices:
            return mapped
        low = name.lower()
        if low in ("female", "woman", "女", "女声", "zh-female"):
            return self.args.voice
        if low in ("male", "man", "男", "男声", "zh-male"):
            return self.args.male_voice
        log.warning("未知音色 %r，回退默认 %s", name, self.args.voice)
        return self.args.voice

    def resolve_voice_spec(self, spec: str) -> tuple[str | np.ndarray, str]:
        """解析音色规格，返回 (音色名或混合后的风格向量, 展示用标签)。

        支持单个声线、OpenAI 别名，以及上游 kokoro-tts 风格的混合语法：
            "zf_043:60,zm_009:40"  /  "zf_043,zf_075"  /  任意多个声线
        权重会自动归一化。非法混合会回退默认音色（保持服务兼容性）。
        """
        spec = (spec or "").strip()
        if not spec:
            return self.args.voice, self.args.voice
        if "," in spec or ":" in spec:
            parts: list[tuple[str, float]] = []
            for raw in spec.split(","):
                raw = raw.strip()
                if not raw:
                    continue
                if ":" in raw:
                    vname, weight_text = raw.rsplit(":", 1)
                    try:
                        weight = float(weight_text)
                    except ValueError:
                        log.warning("非法声线混合权重 %r，回退默认 %s", raw, self.args.voice)
                        return self.args.voice, self.args.voice
                else:
                    vname, weight = raw, 1.0
                if weight <= 0:
                    log.warning("声线混合权重必须为正数 %r，回退默认 %s", raw, self.args.voice)
                    return self.args.voice, self.args.voice
                parts.append((self._resolve_single_voice(vname), weight))
            if not parts:
                return self.args.voice, self.args.voice
            if len(parts) == 1:
                return parts[0][0], parts[0][0]
            total = sum(w for _, w in parts)
            style = None
            for vname, weight in parts:
                pack = self.kokoro.get_voice_style(vname).astype(np.float32) * (weight / total)
                style = pack if style is None else style + pack
            label = ",".join(f"{v}:{w:g}" for v, w in parts)
            log.info("声线混合：%s", label)
            return style, label
        resolved = self._resolve_single_voice(spec)
        return resolved, resolved

    def resolve_voice(self, name: str) -> str | np.ndarray:
        return self.resolve_voice_spec(name)[0]

    # ---- 批次（长文核心）----

    def prepare(self, phonemes: str, voice: str | np.ndarray, speed: float,
                sentence_pause: float, clause_pause: float, chunk: int | None = None,
                uniform_style: bool | None = None):
        """返回 (风格向量, 规范化音素, [(批次音素, 批次后停顿), ...])。

        chunk 不为空时用更小的批大小（长文任务用：单批占用时间短，交互请求
        最多只等一批；代价是批次边界多一些）。默认交给 kokoro-onnx 的 510。
        uniform_style 为 None 时使用服务启动参数。
        """
        if isinstance(voice, str):
            if voice not in self.kokoro.voices:
                raise ValueError("Voice %s not found in available voices" % voice)
            pack = self.kokoro.get_voice_style(voice)
        else:
            pack = np.asarray(voice, dtype=np.float32)
        use_uniform = self.args.uniform_style if uniform_style is None else bool(uniform_style)

        if chunk and chunk < 510:
            from kokoro_onnx.chunker import pause_after, split_phonemes

            if not 0.5 <= speed <= 2.0:
                raise ValueError("Speed should be between 0.5 and 2.0, got %s" % speed)
            style = pack
            norm = " ".join(phonemes.split())
            parts = split_phonemes(norm, chunk)
            if not parts:
                raise ValueError("Nothing to synthesize, text produced no phonemes")
            batches = [(part, pause_after(part, sentence_pause, clause_pause))
                       for part in parts[:-1]]
            batches.append((parts[-1], 0.0))
        else:
            style, norm, batches = self.kokoro._prepare(
                phonemes, pack, speed, "en-us", True, sentence_pause, clause_pause
            )
        if use_uniform and len(batches) > 1:
            # 所有批次强制用同一风格行，音色零漂移（取中位批次长度对应的行）
            lengths = [len(b[0]) for b in batches]
            row = sorted(lengths)[len(lengths) // 2]
            style = pack[max(1, min(row, len(pack))) - 1]
        return style, norm, batches

    def synth_batch(self, batch_phonemes: str, style, speed: float,
                    sentence_pause: float, clause_pause: float, trim: bool = True):
        """合成一批，返回 (音频 float32, 该批的逐音素时间轴)。"""
        from kokoro_onnx.pauses import insert as insert_pauses
        from kokoro_onnx.sliding import timings as make_timings

        audio, edges = self.kokoro._create_batch(batch_phonemes, style, speed, trim, 0.0)
        if edges is not None:
            known = self.kokoro.tokenizer.known(batch_phonemes)
            spoken = make_timings(known, edges, SAMPLE_RATE)
        else:
            spoken = []
        # 句末/逗号后按标点补足停顿（在批次内做，避免长文整段驻留内存）
        audio, spoken = insert_pauses(audio, spoken, SAMPLE_RATE, sentence_pause, clause_pause)
        return audio, spoken

    def synth_full_with_known(self, phonemes: str, voice: str | np.ndarray, speed: float,
                              sentence_pause: float, clause_pause: float, continuous: bool,
                              trim: bool = True, uniform_style: bool | None = None,
                              chunk: int | None = None):
        """一次拿到整段音频、时间轴，以及实际参与合成的已知音素串。"""
        t0 = time.time()
        if continuous:
            norm = " ".join(phonemes.split())
            known_seq = self.kokoro.tokenizer.known(norm)
            audio, sr, spoken = self.kokoro.create_timed(
                phonemes, voice=voice, speed=speed, is_phonemes=True, trim=trim,
                sentence_pause=sentence_pause, clause_pause=clause_pause,
                continuous=True,
            )
            batch_count = 1
        else:
            style, _norm, batches = self.prepare(
                phonemes, voice, speed, sentence_pause, clause_pause,
                chunk=chunk, uniform_style=uniform_style,
            )
            parts: list[np.ndarray] = []
            spoken: list = []
            known_parts: list[str] = []
            offset = 0
            for batch_phonemes, pause in batches:
                audio_b, spoken_b = self.synth_batch(
                    batch_phonemes, style, speed, sentence_pause, clause_pause, trim=trim,
                )
                if pause > 0:
                    audio_b = np.concatenate([
                        audio_b,
                        np.zeros(int(pause * SAMPLE_RATE), dtype=audio_b.dtype),
                    ])
                shift = offset / SAMPLE_RATE
                if spoken_b:
                    spoken.extend(
                        _Timing(t.phoneme, t.start + shift, t.end + shift) for t in spoken_b
                    )
                parts.append(audio_b)
                offset += len(audio_b)
                known_parts.append(self.kokoro.tokenizer.known(batch_phonemes))
            audio = np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)
            sr = SAMPLE_RATE
            known_seq = "".join(known_parts)
            batch_count = len(batches)
        self._record(audio, sr, time.time() - t0, batches=batch_count)
        return audio, sr, spoken, known_seq

    def synth_full(self, phonemes: str, voice: str | np.ndarray, speed: float,
                   sentence_pause: float, clause_pause: float, continuous: bool,
                   trim: bool = True, uniform_style: bool | None = None,
                   chunk: int | None = None):
        """同步接口用：一次拿到整段音频 + 时间轴。"""
        audio, sr, spoken, _known = self.synth_full_with_known(
            phonemes, voice, speed, sentence_pause, clause_pause, continuous,
            trim=trim, uniform_style=uniform_style, chunk=chunk,
        )
        return audio, sr, spoken

    def _record(self, audio, sr, elapsed: float, batches: int) -> None:
        dur = len(audio) / sr
        self.rtf_last = (elapsed / dur) if dur > 0 else 0.0
        self.stats["requests"] += 1
        self.stats["batches"] += batches
        self.stats["audio_seconds"] += dur
        self.stats["synth_seconds"] += elapsed


# ----------------------------------------------------------------------------
# 任务队列（长文）
# ----------------------------------------------------------------------------

class Job:
    def __init__(self, jid: str, body: dict):
        self.id = jid
        self.text = body["input"]
        self.voice = body.get("voice", DEFAULT_VOICE)
        self.voice_style = body.get("voice_style", self.voice)
        self.speed = float(body.get("speed", 1.0))
        self.fmt = body.get("format", "mp3")
        self.continuous = bool(body.get("continuous", False))
        self.sentence_pause = float(body.get("sentence_pause", 0.25))
        self.clause_pause = float(body.get("clause_pause", 0.1))
        self.want_timings = bool(body.get("timings", False))
        self.trim = bool(body.get("trim", True))
        self.uniform_style = body.get("uniform_style")
        self.chunk = int(body.get("chunk") or 0) or None
        self.status = "queued"          # queued|running|done|error|cancelled
        self.done = 0
        self.total = 0
        self.duration = 0.0
        self.error: str | None = None
        self.created = time.time()
        self.started: float | None = None
        self.finished: float | None = None
        self.audio_path: str | None = None
        self.timings_path: str | None = None
        self.units: list[dict] = []
        self.chars: list[dict] = []
        self.cancel = False

    def public(self) -> dict:
        base = "/v1/audio/jobs/%s" % self.id
        out = {
            "id": self.id,
            "object": "audio.job",
            "status": self.status,
            "progress": {
                "done": self.done,
                "total": self.total,
                "percent": round(100.0 * self.done / self.total, 1) if self.total else 0.0,
            },
            "duration": round(self.duration, 3),
            "chars": len(self.text),
            "voice": self.voice,
            "format": self.fmt,
            "trim": self.trim,
            "uniform_style": self.uniform_style,
            "created": round(self.created, 3),
            "started": round(self.started, 3) if self.started else None,
            "finished": round(self.finished, 3) if self.finished else None,
            "error": self.error,
        }
        if self.audio_path:
            out["audio_url"] = base + "/audio"
        if self.timings_path:
            out["timings_url"] = base + "/timings"
        return out


class JobManager:
    def __init__(self, engine: Engine, args):
        self.engine = engine
        self.args = args
        self.jobs: dict[str, Job] = {}
        self.q: queue.Queue = queue.Queue()
        self.lock = threading.Lock()
        os.makedirs(args.jobs_dir, exist_ok=True)
        self._restore()
        self.worker = threading.Thread(target=self._loop, name="job-worker", daemon=True)
        self.worker.start()
        self.pending = 0        # 排队中（不含正在跑的）

    # ---- 磁盘恢复：只恢复已完成的成品 ----

    def _restore(self) -> None:
        try:
            names = sorted(os.listdir(self.args.jobs_dir))
        except OSError:
            return
        count = 0
        for jid in names:
            meta = os.path.join(self.args.jobs_dir, jid, "job.json")
            if not os.path.exists(meta):
                continue
            try:
                with open(meta, encoding="utf-8") as fp:
                    data = json.load(fp)
                job = Job(jid, data)
                job.status = "done"
                job.done = job.total = max(1, data.get("batches") or 1)
                job.duration = data.get("duration") or 0.0
                job.created = data.get("created") or 0.0
                job.finished = data.get("finished") or 0.0
                audio = os.path.join(self.args.jobs_dir, jid, "audio." + job.fmt)
                if os.path.exists(audio):
                    job.audio_path = audio
                units = os.path.join(self.args.jobs_dir, jid, "timings.json")
                if os.path.exists(units):
                    job.timings_path = units
                self.jobs[jid] = job
                count += 1
            except Exception as exc:                        # noqa: BLE001
                log.warning("恢复任务 %s 失败：%s", jid, exc)
        if count:
            log.info("从磁盘恢复了 %d 个已完成任务", count)

    def _trim(self) -> None:
        """只保留最近 --jobs-keep 个任务。"""
        keep = self.args.jobs_keep
        if keep <= 0 or len(self.jobs) <= keep:
            return
        ordered = sorted(self.jobs.values(), key=lambda j: j.created)
        for job in ordered[: len(self.jobs) - keep]:
            if job.status == "running":
                continue
            self.jobs.pop(job.id, None)
            shutil.rmtree(os.path.join(self.args.jobs_dir, job.id), ignore_errors=True)

    def submit(self, body: dict) -> Job:
        jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        job = Job(jid, body)
        with self.lock:
            self.jobs[jid] = job
            self.pending += 1
            self._trim()
        self.q.put(jid)
        return job

    def cancel(self, jid: str) -> bool:
        job = self.jobs.get(jid)
        if not job or job.status in ("done", "error", "cancelled"):
            return False
        job.cancel = True
        if job.status == "queued":
            job.status = "cancelled"
        return True

    def delete(self, jid: str) -> bool:
        with self.lock:
            job = self.jobs.pop(jid, None)
        if not job:
            return False
        job.cancel = True
        shutil.rmtree(os.path.join(self.args.jobs_dir, jid), ignore_errors=True)
        return True

    # ---- 工作线程 ----

    def _loop(self) -> None:
        while True:
            jid = self.q.get()
            if jid is None:
                return
            job = self.jobs.get(jid)
            with self.lock:
                self.pending = max(0, self.pending - 1)
            if job is None or job.status == "cancelled":
                continue
            try:
                self._run(job)
            except Exception as exc:                            # noqa: BLE001
                log.exception("任务 %s 失败", job.id)
                job.status = "error"
                job.error = str(exc)
                job.finished = time.time()

    def _run(self, job: Job) -> None:
        eng = self.engine
        args = self.args
        job.status = "running"
        job.started = time.time()
        outdir = os.path.join(args.jobs_dir, job.id)
        os.makedirs(outdir, exist_ok=True)
        audio_path = os.path.join(outdir, "audio." + job.fmt)
        tmp_path = audio_path + ".part"

        try:
            t0 = time.time()
            phonemes, units = g2p_units(eng.g2p, job.text)
            if not phonemes.strip():
                raise RuntimeError("文本没有产生任何音素（可能全是符号/英文且英文 G2P 不可用）")

            with eng.lock:
                style, norm, batches = eng.prepare(
                    phonemes, job.voice_style, job.speed, job.sentence_pause,
                    job.clause_pause, chunk=job.chunk, uniform_style=job.uniform_style,
                )
                job.total = len(batches)
                # 时间轴按「实际参与合成的音素序列」对齐（分批会丢空格）
                known_seq = (
                    "".join(eng.kokoro.tokenizer.known(bp) for bp, _ in batches)
                    if job.want_timings else ""
                )
            aligner = Aligner(known_seq, units) if job.want_timings else None

            proc = encode_pipe(job.fmt, tmp_path, args.ffmpeg)
            offset = 0                      # 已写入的采样数
            raw_timings: list = []
            try:
                for i, (batch_phonemes, pause) in enumerate(batches):
                    if job.cancel:
                        raise KeyboardInterrupt("cancelled")
                    # 批次之间让路：有交互请求在等就先别抢锁
                    eng.wait_for_idle_interactive()
                    with eng.lock:
                        audio, spoken = eng.synth_batch(
                            batch_phonemes, style, job.speed,
                            job.sentence_pause, job.clause_pause, trim=job.trim,
                        )
                    if pause > 0:          # 批次之间的停顿（末尾批为 0）
                        audio = np.concatenate([
                            audio,
                            np.zeros(int(pause * SAMPLE_RATE), dtype=audio.dtype),
                        ])
                    proc.stdin.write(pcm_bytes(audio))
                    if aligner is not None:
                        shift = offset / SAMPLE_RATE
                        raw_timings.extend(
                            _Timing(t.phoneme, t.start + shift, t.end + shift) for t in spoken
                        )
                    offset += len(audio)
                    job.done = i + 1
                    job.duration = offset / SAMPLE_RATE
                proc.stdin.close()
                rc = proc.wait()
                if rc != 0:
                    raise RuntimeError("ffmpeg 编码失败：%s"
                                       % proc.stderr.read().decode("utf-8", "replace")[:200])
            except KeyboardInterrupt:
                proc.kill()
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                job.status = "cancelled"
                job.finished = time.time()
                log.info("任务 %s 已取消", job.id)
                return
            except Exception:
                proc.kill()
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                raise

            os.replace(tmp_path, audio_path)
            job.audio_path = audio_path
            job.duration = offset / SAMPLE_RATE
            elapsed = time.time() - t0

            if aligner is not None:
                job.units = aligner.words(raw_timings)
                job.chars = aligner.chars(raw_timings, limit=args.max_chars_timings)
                job.timings_path = os.path.join(outdir, "timings.json")
                with open(job.timings_path, "w", encoding="utf-8") as fp:
                    json.dump(
                        {"duration": round(job.duration, 3), "sample_rate": SAMPLE_RATE,
                         "words": job.units, "chars": job.chars},
                        fp, ensure_ascii=False,
                    )

            job.status = "done"
            job.finished = time.time()
            eng.stats["requests"] += 1
            eng.stats["batches"] += job.total
            eng.stats["audio_seconds"] += job.duration
            eng.stats["synth_seconds"] += elapsed
            eng.rtf_last = elapsed / job.duration if job.duration else 0.0
            log.info("任务 %s 完成：%d 字 → %.1fs %s，%d 批，用时 %.0fs (RTF %.2f)",
                     job.id, len(job.text), job.duration, job.fmt, job.total, elapsed,
                     eng.rtf_last)

            with open(os.path.join(outdir, "job.json"), "w", encoding="utf-8") as fp:
                json.dump({"input": job.text, "voice": job.voice, "format": job.fmt,
                           "speed": job.speed, "continuous": job.continuous,
                           "sentence_pause": job.sentence_pause,
                           "clause_pause": job.clause_pause, "timings": job.want_timings,
                           "trim": job.trim, "uniform_style": job.uniform_style,
                           "chunk": job.chunk,
                           "created": job.created, "finished": job.finished,
                           "duration": job.duration, "batches": job.total},
                          fp, ensure_ascii=False)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise


# 任务内部用的轻量时间轴（避免 import 私有模块时报错）
class _Timing:
    __slots__ = ("phoneme", "start", "end")

    def __init__(self, phoneme: str, start: float, end: float):
        self.phoneme, self.start, self.end = phoneme, start, end


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------

_engine: Engine = None
_jobs: JobManager = None
_cfg = None
_inflight = 0
_inflight_lock = threading.Lock()


def _queue_depth() -> int:
    waiting = 0
    if _jobs:
        waiting += _jobs.pending
    with _inflight_lock:
        waiting += max(0, _inflight - 1)
    return waiting


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "kokoro-tts-server/1.0"

    # ---- 基础工具 ----

    def _send(self, code, content_type, body: bytes, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self._common_headers(extra)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _common_headers(self, extra: dict | None = None) -> None:
        if _engine and _engine.rtf_last:
            self.send_header("X-Synth-RTF", "%.2f" % _engine.rtf_last)
        self.send_header("X-Queue-Depth", str(_queue_depth()))
        for key, value in (extra or {}).items():
            self.send_header(key, str(value))

    def _send_json(self, code, obj, extra: dict | None = None) -> None:
        self._send(code, "application/json; charset=utf-8",
                   json.dumps(obj, ensure_ascii=False).encode("utf-8"), extra)

    def _error(self, code, message, err_type="invalid_request_error") -> None:
        log.info("-> %d %s", code, message)
        self._send_json(code, {"error": {"message": message, "type": err_type, "code": None}})

    def _authorized(self) -> bool:
        if not _cfg.api_key:
            return True
        header = self.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        token = token or self.headers.get("api-key", "").strip()
        return token == _cfg.api_key

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > REQUEST_MAX_BYTES:
            raise ValueError("请求体过大（上限 %d 字节）" % REQUEST_MAX_BYTES)
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8", "replace")) if raw else {}

    def log_message(self, fmt, *args):
        log.debug("%s - %s", self.address_string(), fmt % args)

    # ---- 请求体解析 ----

    def _parse_speech_body(self, max_chars: int) -> dict:
        body = self._read_json()
        text = preprocess_text(str(body.get("input") or body.get("text") or ""))
        if not text:
            raise ValueError("input 为空")
        if len(text) > max_chars:
            raise ValueError(
                "输入 %d 字，超过同步接口上限 %d 字；长文请用 POST /v1/audio/jobs"
                % (len(text), max_chars)
            )
        voice, voice_label = _engine.resolve_voice_spec(str(body.get("voice") or ""))
        return {
            "input": text,
            "voice": voice,
            "voice_label": voice_label,
            "speed": clamp_speed(body.get("speed", _cfg.speed)),
            "format": pick_format(body),
            "continuous": bool(body.get("continuous", False)),
            "sentence_pause": float(body.get("sentence_pause", 0.25)),
            "clause_pause": float(body.get("clause_pause", 0.1)),
            "timings": bool(body.get("timings", False)),
            "trim": bool(body.get("trim", True)),
            "uniform_style": parse_optional_bool(body.get("uniform_style")),
            "chunk": parse_chunk(body.get("chunk")),
        }

    # ---- 路由 ----

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"

        if path in ("/health", "/healthz"):
            return self._send_json(200, {
                "status": "ok" if (_engine and _engine.ready) else "loading",
                "backend": "kokoro-onnx",
                "model": os.path.basename(_cfg.model),
                "default_voice": _cfg.voice,
                "voice_count": len(_engine.voices) if _engine else 0,
                "sample_rate": SAMPLE_RATE,
                "threads": _cfg.threads,
                "uniform_style": _cfg.uniform_style,
                "timings": _engine.has_timings if _engine else False,
                "queue_depth": _queue_depth(),
                "rtf_last": round(_engine.rtf_last, 2) if _engine else None,
                "error": _engine.error if _engine else None,
                "stats": _engine.stats if _engine else None,
            })

        if path == "/v1/audio/options":
            ready = bool(_engine and _engine.ready)
            return self._send_json(200, {
                "object": "audio.options",
                "ready": ready,
                "model": os.path.basename(_cfg.model),
                "default_voice": _cfg.voice,
                "male_voice": _cfg.male_voice,
                "voice_count": len(_engine.voices) if _engine else 0,
                "sample_rate": SAMPLE_RATE,
                "speed": {"min": 0.5, "max": 2.0, "default": _cfg.speed},
                "formats": list(FORMATS.keys()),
                "pauses": {"sentence_default": 0.25, "clause_default": 0.1},
                "limits": {
                    "sync_chars": _cfg.max_sync_chars,
                    "stream_chars": _cfg.max_stream_chars,
                    "job_chars": _cfg.max_job_chars,
                },
                "supports": {
                    "timings": bool(_engine and _engine.has_timings),
                    "continuous": True,
                    "blend": True,
                    "uniform_style": True,
                    "trim": True,
                    "chunk": True,
                },
                "uniform_style_default": _cfg.uniform_style,
                "job_chunk_default": _cfg.job_chunk,
                "threads": _cfg.threads,
                "models": _cfg.models,
                "api_key_required": bool(_cfg.api_key),
            })

        if path.endswith("/models"):
            return self._send_json(200, {
                "object": "list",
                "data": [{"id": m, "object": "model", "owned_by": "kokoro"}
                         for m in _cfg.models],
            })

        if path.endswith("/audio/voices") or path == "/v1/voices":
            return self._send_json(200, {
                "object": "list",
                "default": _cfg.voice,
                "sample_rate": SAMPLE_RATE,
                "data": [{"id": v, "name": v, "gender": _voice_gender(v),
                          "language": _voice_language(v)}
                         for v in (_engine.voices or [])],
            })

        if path == "/v1/audio/jobs" or path.startswith("/v1/audio/jobs/"):
            if _jobs is None:
                return self._error(503, "服务尚未就绪", "unavailable_error")

        if path == "/v1/audio/jobs":
            jobs = sorted(_jobs.jobs.values(), key=lambda j: j.created, reverse=True)
            return self._send_json(200, {"object": "list", "data": [j.public() for j in jobs]})

        m = re.fullmatch(r"/v1/audio/jobs/([A-Za-z0-9._-]+)", path)
        if m:
            job = _jobs.jobs.get(m.group(1))
            if not job:
                return self._error(404, "任务不存在: %s" % m.group(1), "not_found_error")
            return self._send_json(200, job.public())

        m = re.fullmatch(r"/v1/audio/jobs/([A-Za-z0-9._-]+)/audio", path)
        if m:
            job = _jobs.jobs.get(m.group(1))
            if not job or not job.audio_path:
                return self._error(404, "音频不存在", "not_found_error")
            return self._send_file(job.audio_path, FORMATS[job.fmt][0])

        m = re.fullmatch(r"/v1/audio/jobs/([A-Za-z0-9._-]+)/timings", path)
        if m:
            job = _jobs.jobs.get(m.group(1))
            if not job:
                return self._error(404, "任务不存在", "not_found_error")
            if not job.timings_path:
                return self._send_json(200, {"id": job.id, "duration": round(job.duration, 3),
                                             "words": [], "chars": []})
            return self._send_file(job.timings_path, "application/json; charset=utf-8")

        if path in ("/", "/ui") or path.startswith("/ui/"):
            return self._serve_static(path)

        return self._error(404, "未找到路径: %s" % path, "not_found_error")

    do_HEAD = do_GET

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if not self._authorized():
            return self._error(401, "无效的 API key", "authentication_error")
        if not (_engine and _engine.ready):
            return self._error(503, "模型仍在加载中", "unavailable_error")

        try:
            if path == "/v1/audio/jobs":
                return self._post_job()
            if path.endswith("/audio/speech"):
                return self._post_speech()
            if path.endswith("/audio/speech/stream"):
                return self._post_stream()
            if path.endswith("/audio/speech/timings"):
                return self._post_timings()
        except ValueError as exc:
            return self._error(400, str(exc))
        except Exception as exc:                            # noqa: BLE001
            log.exception("请求失败")
            return self._error(500, "合成失败: %s" % exc, "server_error")
        return self._error(404, "未找到路径: %s" % path, "not_found_error")

    # ---- 具体接口 ----

    def _post_speech(self):
        params = self._parse_speech_body(_cfg.max_sync_chars)
        if params["format"] != "pcm" and not ffmpeg_available(_cfg.ffmpeg):
            return self._error(503, "服务器未安装 ffmpeg，仅支持 pcm 格式", "unavailable_error")
        global _inflight
        with _inflight_lock:
            _inflight += 1
            depth = _inflight - 1 + _jobs.pending
        if depth > MAX_QUEUE:
            with _inflight_lock:
                _inflight -= 1
            return self._error(503, "队列已满（%d），请稍后重试" % depth, "unavailable_error")
        try:
            with _engine.interactive():
                phonemes, _ = g2p_units(_engine.g2p, params["input"])
                if not phonemes.strip():
                    return self._error(400, "文本没有产生任何音素")
                audio, sr, _ = _engine.synth_full(
                    phonemes, params["voice"], params["speed"],
                    params["sentence_pause"], params["clause_pause"], params["continuous"],
                    trim=params["trim"], uniform_style=params["uniform_style"],
                    chunk=params["chunk"],
                )
            content_type, body = encode_pcm(pcm_bytes(audio), params["format"], _cfg.ffmpeg)
            log.info("speech: %d 字 → %s %dKB %.0fs (voice=%s, rtf=%.2f, queue=%d)",
                     len(params["input"]), params["format"], len(body) // 1024,
                     len(audio) / sr * _engine.rtf_last, params["voice_label"],
                     _engine.rtf_last, depth)
            return self._send(200, content_type, body, {
                "X-Duration": "%.3f" % (len(audio) / sr),
                "X-Voice": params["voice_label"],
            })
        finally:
            with _inflight_lock:
                _inflight -= 1

    def _post_timings(self):
        params = self._parse_speech_body(_cfg.max_sync_chars)
        with _engine.interactive():
            phonemes, units = g2p_units(_engine.g2p, params["input"])
            if not phonemes.strip():
                return self._error(400, "文本没有产生任何音素")
            audio, sr, spoken, known_seq = _engine.synth_full_with_known(
                phonemes, params["voice"], params["speed"],
                params["sentence_pause"], params["clause_pause"], params["continuous"],
                trim=params["trim"], uniform_style=params["uniform_style"],
                chunk=params["chunk"],
            )
        aligner = Aligner(known_seq, units)
        payload = {
            "duration": round(len(audio) / sr, 3),
            "sample_rate": sr,
            "format": params["format"],
            "words": aligner.words(spoken),
            "chars": aligner.chars(spoken, limit=_cfg.max_chars_timings),
        }
        # 同时给音频，省一次请求（裸 PCM 的 base64）
        payload["audio_base64"] = base64.b64encode(pcm_bytes(audio)).decode("ascii")
        return self._send_json(200, payload)

    def _post_stream(self):
        """流式输出：chunked 裸 PCM，边合成边发。"""
        params = self._parse_speech_body(_cfg.max_stream_chars)
        phonemes, _ = g2p_units(_engine.g2p, params["input"])
        if not phonemes.strip():
            return self._error(400, "文本没有产生任何音素")

        self.send_response(200)
        self.send_header("Content-Type", "audio/pcm;rate=%d;channels=1" % SAMPLE_RATE)
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Access-Control-Allow-Origin", "*")
        self._common_headers()
        self.end_headers()

        def write_chunk(data: bytes) -> None:
            self.wfile.write(b"%x\r\n" % len(data))
            self.wfile.write(data)
            self.wfile.write(b"\r\n")
            self.wfile.flush()

        try:
            with _engine.interactive():
                style, _, batches = _engine.prepare(
                    phonemes, params["voice"], params["speed"],
                    params["sentence_pause"], params["clause_pause"],
                    chunk=params["chunk"], uniform_style=params["uniform_style"],
                )
                for batch_phonemes, pause in batches:
                    audio, _spoken = _engine.synth_batch(
                        batch_phonemes, style, params["speed"],
                        params["sentence_pause"], params["clause_pause"],
                        trim=params["trim"],
                    )
                    if pause > 0:
                        audio = np.concatenate([
                            audio, np.zeros(int(pause * SAMPLE_RATE), dtype=audio.dtype)])
                    write_chunk(pcm_bytes(audio))
            write_chunk(b"")
        except (BrokenPipeError, ConnectionResetError):
            log.info("客户端中断了流式请求")
        except Exception:                                  # noqa: BLE001
            # 头已经发出去了，没法再改成 500；只能干净地结束 chunked 正文
            log.exception("流式合成失败")
            with contextlib.suppress(Exception):
                write_chunk(b"")

    def _post_job(self):
        body = self._read_json()
        text = preprocess_text(str(body.get("input") or body.get("text") or ""))
        if not text:
            return self._error(400, "input 为空")
        if len(text) > _cfg.max_job_chars:
            return self._error(413, "输入 %d 字，超过上限 %d 字"
                               % (len(text), _cfg.max_job_chars))
        if _jobs.pending > MAX_QUEUE:
            return self._error(503, "队列已满（%d），请稍后重试" % _jobs.pending,
                               "unavailable_error")
        requested = body.get("response_format") or body.get("format")
        if not ffmpeg_available(_cfg.ffmpeg):
            return self._error(503, "服务器未安装 ffmpeg，长文任务不可用", "unavailable_error")
        voice, voice_label = _engine.resolve_voice_spec(str(body.get("voice") or ""))
        chunk_in = body.get("chunk")
        if chunk_in in (None, "", 0, "0"):
            chunk = _cfg.job_chunk or None
        else:
            chunk = parse_chunk(chunk_in)
        job = _jobs.submit({
            "input": text,
            "voice": voice_label,
            "voice_style": voice,
            "speed": clamp_speed(body.get("speed", _cfg.speed)),
            # 长文默认用 mp3（体积小、能流式播）；显式指定格式时按指定的来
            "format": pick_format(requested) if requested else "mp3",
            "continuous": bool(body.get("continuous", False)),
            "sentence_pause": float(body.get("sentence_pause", 0.25)),
            "clause_pause": float(body.get("clause_pause", 0.1)),
            # 时间轴对超长文本很占内存，默认只在 2 万字以内生成
            "timings": bool(body.get("timings", len(text) <= 20000)),
            "trim": bool(body.get("trim", True)),
            "uniform_style": parse_optional_bool(body.get("uniform_style")),
            # 批大小：默认用模型上限（音质最好）；调小可缩短交互请求的最长等待
            "chunk": chunk,
        })
        log.info("新任务 %s：%d 字，音色 %s，格式 %s", job.id, len(text), job.voice, job.fmt)
        return self._send_json(202, job.public())

    def do_DELETE(self):  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        m = re.fullmatch(r"/v1/audio/jobs/([A-Za-z0-9._-]+)", path)
        if not m:
            return self._error(404, "未找到路径: %s" % path, "not_found_error")
        jid = m.group(1)
        job = _jobs.jobs.get(jid)
        if not job:
            return self._error(404, "任务不存在", "not_found_error")
        if job.status in ("queued", "running"):
            _jobs.cancel(jid)
            return self._send_json(200, {"id": jid, "status": "cancelling"})
        _jobs.delete(jid)
        return self._send_json(200, {"id": jid, "status": "deleted"})

    def _send_file(self, path: str, content_type: str) -> None:
        try:
            size = os.path.getsize(path)
        except OSError:
            return self._error(404, "文件不存在", "not_found_error")
        with open(path, "rb") as fp:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(size))
            self.send_header("Access-Control-Allow-Origin", "*")
            self._common_headers()
            self.end_headers()
            if self.command == "HEAD":
                return
            shutil.copyfileobj(fp, self.wfile, 1 << 16)

    def _serve_static(self, path: str) -> None:
        """托管 webui/ 下的静态文件（无外部 CDN，可离线使用）。"""
        if path in ("/", "/ui"):
            rel = "index.html"
        elif path.startswith("/ui/"):
            rel = path[len("/ui/"):]
        else:
            return self._error(404, "未找到页面", "not_found_error")
        base = os.path.realpath(WEBUI_DIR)
        target = os.path.realpath(os.path.join(base, rel))
        try:
            inside = os.path.commonpath([base, target]) == base
        except ValueError:
            inside = False
        if not inside or not os.path.isfile(target):
            return self._error(404, "静态文件不存在: %s" % rel, "not_found_error")
        ctype = mimetypes.guess_type(target)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        with open(target, "rb") as fp:
            body = fp.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self._common_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_OPTIONS(self):  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, api-key")
        self.send_header("Content-Length", "0")
        self.end_headers()


def _voice_gender(voice: str) -> str:
    if voice.startswith("zf") or voice.startswith("af") or voice.startswith("bf"):
        return "Female"
    if voice.startswith("zm") or voice.startswith("am"):
        return "Male"
    return "Unknown"


def _voice_language(voice: str) -> str:
    if voice.startswith("zf") or voice.startswith("zm"):
        return "zh-CN"
    if voice.startswith("af") or voice.startswith("am"):
        return "en-US"
    if voice.startswith("bf") or voice.startswith("bm"):
        return "en-GB"
    return "Unknown"


# ----------------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------------

def parse_args(argv=None):
    p = argparse.ArgumentParser(description="OpenAI 兼容 TTS 服务（Kokoro-82M-v1.1-zh 离线后端）")
    p.add_argument("--host", default=DEFAULT_HOST, help="监听地址（默认 %(default)s）")
    p.add_argument("-p", "--port", type=int, default=DEFAULT_PORT, help="监听端口（默认 %(default)s）")
    p.add_argument("--voice", default=DEFAULT_VOICE, help="默认音色（默认 %(default)s）")
    p.add_argument("--speed", type=float, default=1.0,
                   help="请求未指定 speed 时的默认语速（默认 %(default)s；"
                        "1.25 左右接近 edge-tts 晓晓的语速）")
    p.add_argument("--male-voice", default=DEFAULT_MALE_VOICE, help="男声别名指向的音色（默认 %(default)s）")
    p.add_argument("--model", default=DEFAULT_MODEL_FILE, help="ONNX 模型路径")
    p.add_argument("--voices-file", dest="voices", default=DEFAULT_VOICES_FILE, help="音色包路径")
    p.add_argument("--vocab", default=DEFAULT_VOCAB_FILE, help="config.json（词表）路径")
    p.add_argument("--threads", type=int, default=2, help="ORT 线程数（默认 %(default)s，实测 2 最优）")
    p.add_argument("--uniform-style", action="store_true",
                   help="长文所有批次强制用同一风格行（音色零漂移）")
    p.add_argument("--no-english", action="store_true", help="不加载英文 G2P（省内存，英文会被丢弃）")
    p.add_argument("--api-key", default=DEFAULT_API_KEY, help="要求 Bearer key；留空则不校验")
    p.add_argument("--ffmpeg", default=shutil.which("ffmpeg") or "ffmpeg", help="ffmpeg 路径")
    p.add_argument("--jobs-dir", default=DEFAULT_JOBS_DIR, help="长文任务输出目录")
    p.add_argument("--jobs-keep", type=int, default=50, help="最多保留多少个任务（默认 %(default)s）")
    p.add_argument("--max-sync-chars", type=int, default=1000, help="同步接口字数上限（默认 %(default)s）")
    p.add_argument("--max-stream-chars", type=int, default=20000, help="流式接口字数上限（默认 %(default)s）")
    p.add_argument("--max-job-chars", type=int, default=100000,
                   help="任务接口字数上限（默认 %(default)s；注意 1 万字音频约需 10 小时合成）")
    p.add_argument("--max-chars-timings", type=int, default=200000, help="单次返回逐字时间轴的上限")
    p.add_argument("--job-chunk", type=int, default=0,
                   help="长文任务的批大小（音素数）。0=用模型上限 510（音质最好）；"
                        "调到 200 左右可把交互请求的最长等待缩短到约 4 分钟")
    p.add_argument("--models", default="kokoro,kokoro-82m-v1.1-zh,tts-1,qwen3-tts,edge-tts",
                   help="GET /v1/models 返回的 model id（逗号分隔）")
    p.add_argument("-v", "--verbose", action="store_true", help="打开 debug 日志")
    return p.parse_args(argv)


def main(argv=None) -> int:
    global _cfg, _engine, _jobs
    _cfg = parse_args(argv)
    _cfg.models = [m.strip() for m in _cfg.models.split(",") if m.strip()]

    logging.basicConfig(
        level=logging.DEBUG if _cfg.verbose else logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )

    for path, what in ((_cfg.model, "模型"), (_cfg.voices, "音色包"), (_cfg.vocab, "词表")):
        if not os.path.exists(path):
            log.error("找不到%s：%s", what, path)
            return 1
    if not ffmpeg_available(_cfg.ffmpeg):
        log.warning("找不到 ffmpeg（%s），仅支持裸 PCM 同步合成；mp3 等格式与长文任务不可用",
                    _cfg.ffmpeg)

    httpd = ThreadingHTTPServer((_cfg.host, _cfg.port), Handler)
    httpd.daemon_threads = True
    log.info("HTTP 已监听 http://%s:%d（模型后台加载中…）", _cfg.host, _cfg.port)

    thread = threading.Thread(target=_load_engine, name="engine-loader", daemon=True)
    thread.start()
    log.info("DeskSpirit 设置: Base=http://<本机IP>:%d/v1  model=kokoro  voice=%s",
             _cfg.port, _cfg.voice)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("收到中断，正在退出…")
    finally:
        httpd.server_close()
    return 0


@contextlib.contextmanager
def _muffle_stderr(noise: str):
    """吞掉 C++ 层直接写 fd 2 的噪音。

    Debian 版 onnxruntime 会把 ONNX 的 schema 注册两遍，启动时刷出几百行
    "Schema error: ... already registered"。那是无害的重复注册，但会把日志淹掉。
    """
    saved = os.dup(2)
    with tempfile.TemporaryFile(mode="w+b") as tmp:
        os.dup2(tmp.fileno(), 2)
        try:
            yield
        finally:
            os.dup2(saved, 2)
            os.close(saved)
            tmp.seek(0)
            for line in tmp.read().decode("utf-8", "replace").splitlines():
                if line.strip() and noise not in line:
                    print(line, file=sys.stderr)


def _load_engine() -> None:
    global _engine, _jobs
    _engine = Engine(_cfg)
    try:
        with _muffle_stderr("Schema error"):
            _engine.load()
    except Exception as exc:                                # noqa: BLE001
        log.exception("模型加载失败")
        _engine.error = str(exc)
        return
    _jobs = JobManager(_engine, _cfg)
    _engine.ready = True
    log.info("服务已就绪")


if __name__ == "__main__":
    sys.exit(main())
