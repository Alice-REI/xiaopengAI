# -*- coding: utf-8 -*-
"""
voice.py
========
小鹏 AI 出行服务管家 —— 语音识别 (ASR) 服务层。

接入 DashScope 平台两大语音识别大模型，与主 Agent 共用同一把 API Key：

+--------------------+-----------------------------------------------------+
| qwen3-asr-flash    | 千问3语音识别大模型（推荐）。OpenAI 兼容协议，          |
| （默认后端）        | 支持 Base64 Data URL 直传，多语言、强鲁棒，             |
|                    | 与座舱指令这类短语音场景契合。                          |
+--------------------+-----------------------------------------------------+
| sensevoice-v1      | SenseVoice 语音理解大模型（备选）。DashScope 原生协议， |
|                    | 50+ 语言，附带情感/声学事件标签，适合座舱情绪感知扩展。 |
+--------------------+-----------------------------------------------------+

设计原则与主引擎一致：**LLM/ASR 服务不可用时优雅降级**——
返回结构化错误而非抛异常，界面可提示用户改用文字输入。
"""

from __future__ import annotations

import base64
import io
import re
import time
from typing import Any, Dict, Optional, Tuple

from agent_engine import DASHSCOPE_BASE_URL, LLM_TIMEOUT_SECONDS, get_api_key

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

ASR_BACKEND_QWEN = "qwen3-asr-flash"      # 千问3 专用语音大模型（默认）
ASR_BACKEND_SENSEVOICE = "sensevoice-v1"  # DashScope Recognition 协议
ASR_BACKENDS = (ASR_BACKEND_QWEN, ASR_BACKEND_SENSEVOICE)

MAX_AUDIO_BYTES = 8 * 1024 * 1024  # 8MB（base64 后仍低于接口 10MB 上限）

# SenseVoice 输出中的特殊标签，如 <|zh|><|NEUTRAL|><|Speech|>
_SENSEVOICE_TAG_RE = re.compile(r"<\|[^|]*\|>")


# ---------------------------------------------------------------------------
# 音频格式探测（浏览器 MediaRecorder 产物可能是 wav/webm/ogg/mp4 等）
# ---------------------------------------------------------------------------

def detect_audio_format(data: bytes) -> Tuple[str, str]:
    """
    根据魔数探测音频格式，返回 (format, mime_type)。
    未知格式按 wav 兜底（由服务端二次校验）。
    """
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav", "audio/wav"
    if data[:4] == b"OggS":
        return "ogg", "audio/ogg"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "webm", "audio/webm"
    if data[:4] == b"fLaC":
        return "flac", "audio/flac"
    if data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return "mp3", "audio/mpeg"
    if len(data) > 11 and data[4:8] == b"ftyp":
        return "mp4", "audio/mp4"
    return "wav", "audio/wav"


# ---------------------------------------------------------------------------
# 后端 1：qwen3-asr-flash（OpenAI 兼容协议 + Base64 Data URL）
# ---------------------------------------------------------------------------

def _transcribe_with_qwen_asr(audio_bytes: bytes, api_key: str,
                              language: str = "zh") -> str:
    """
    官方调用形态（已按文档核实）::

        client.chat.completions.create(
            model="qwen3-asr-flash",
            messages=[{"role": "user", "content": [
                {"type": "input_audio", "input_audio": {"data": <Data-URL>}}]}],
            extra_body={"asr_options": {"language": "zh", "enable_itn": True}},
        )

    enable_itn=True 开启逆文本正则化（"三度"→"3度"），更贴合车控指令。
    """
    from openai import OpenAI

    fmt, mime = detect_audio_format(audio_bytes)
    data_uri = f"data:{mime};base64,{base64.b64encode(audio_bytes).decode()}"

    client = OpenAI(api_key=api_key, base_url=DASHSCOPE_BASE_URL,
                    timeout=LLM_TIMEOUT_SECONDS)
    # asr_options（ITN/语言）仅专用 ASR 模型支持；旗舰通用模型不传，避免 InvalidParameter
    extra = ({"asr_options": {"language": language, "enable_itn": True}}
             if ASR_BACKEND_QWEN.startswith("qwen3-asr") else {})
    completion = client.chat.completions.create(
        model=ASR_BACKEND_QWEN,
        messages=[{
            "role": "user",
            "content": [{"type": "input_audio", "input_audio": {"data": data_uri}}],
        }],
        stream=False,
        extra_body=extra,
    )
    text = (completion.choices[0].message.content or "").strip()
    if not text:
        raise RuntimeError("ASR 返回空文本（可能是静音或噪声音频）")
    return text


# ---------------------------------------------------------------------------
# 后端 2：SenseVoice（DashScope Recognition 同步调用，本地文件）
# ---------------------------------------------------------------------------

def _transcribe_with_sensevoice(audio_bytes: bytes, api_key: str) -> Dict[str, Any]:
    """
    官方调用形态（dashscope SDK 同步识别本地文件）。
    返回 {"text": ..., "emotion": ...}；SenseVoice 自带情感标签，
    可用于座舱情绪感知的后续扩展。
    """
    import tempfile

    import dashscope
    from dashscope.audio.asr import Recognition

    dashscope.api_key = api_key
    fmt, _ = detect_audio_format(audio_bytes)

    # Recognition 接受本地文件路径：落临时文件后同步调用
    with tempfile.NamedTemporaryFile(suffix=f".{fmt}", delete=False) as tmp:
        tmp.write(audio_bytes)
        tmp_path = tmp.name

    recognition = Recognition(model=ASR_BACKEND_SENSEVOICE,
                              format=fmt, sample_rate=16000, callback=None)
    result = recognition.call(tmp_path)

    sentences = []
    try:
        raw_sentences = result.get_sentence() or []
        if isinstance(raw_sentences, dict):
            raw_sentences = [raw_sentences]
        sentences = [s.get("text", "") for s in raw_sentences if s.get("text")]
    except AttributeError:
        raise RuntimeError(f"SenseVoice 调用失败：{getattr(result, 'message', result)}")

    merged = " ".join(sentences).strip()
    if not merged:
        raise RuntimeError("SenseVoice 未识别出有效语音内容")

    # 提取情感标签（如 <|HAPPY|>），剥离后返回纯净文本
    tags = _SENSEVOICE_TAG_RE.findall(merged)
    clean_text = _SENSEVOICE_TAG_RE.sub("", merged).strip()
    emotion = next((t.strip("<|>") for t in tags
                    if t.strip("<|>") not in ("zh", "en", "yue", "ja", "ko",
                                              "Speech", "Music", "Applause",
                                              "BGM", "Laughter")), "")
    return {"text": clean_text or merged, "emotion": emotion}


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------

def transcribe(audio_bytes: bytes,
               api_key: Optional[str] = None,
               backend: str = ASR_BACKEND_QWEN,
               language: str = "zh") -> Dict[str, Any]:
    """
    语音转文字统一入口。

    参数
    ----
    audio_bytes : 原始音频字节（st.audio_input / 上传文件）
    api_key     : DashScope Key，缺省读环境变量 DASHSCOPE_API_KEY
    backend     : qwen3-asr-flash | sensevoice-v1
    language    : 专用 ASR 模型的语言参数（zh/en/...）

    返回
    ----
    {"ok": bool, "text": str, "backend": str, "emotion": str,
     "elapsed_ms": int, "error": str}
    """
    t0 = time.time()
    base = {"ok": False, "text": "", "backend": backend, "emotion": "",
            "elapsed_ms": 0, "error": ""}

    if not audio_bytes:
        return {**base, "error": "未收到音频数据"}
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        return {**base, "error": f"音频过大（>{MAX_AUDIO_BYTES // 1024 // 1024}MB），请缩短录音时长"}

    key = (api_key or get_api_key()).strip()
    if not key:
        return {**base, "error": "未配置 DASHSCOPE_API_KEY，语音服务不可用，请改用文字输入"}

    try:
        if backend == ASR_BACKEND_SENSEVOICE:
            out = _transcribe_with_sensevoice(audio_bytes, key)
            text, emotion = out["text"], out.get("emotion", "")
        else:
            text, emotion = _transcribe_with_qwen_asr(audio_bytes, key, language), ""
        return {**base, "ok": True, "text": text, "emotion": emotion,
                "elapsed_ms": int((time.time() - t0) * 1000)}
    except Exception as exc:  # noqa: BLE001 —— ASR 失败必须优雅降级，不阻断主流程
        # 主后端失败时自动尝试另一后端，双失败才报错
        try:
            if backend == ASR_BACKEND_QWEN:
                out = _transcribe_with_sensevoice(audio_bytes, key)
                return {**base, "ok": True, "text": out["text"],
                        "emotion": out.get("emotion", ""),
                        "backend": ASR_BACKEND_SENSEVOICE,
                        "elapsed_ms": int((time.time() - t0) * 1000),
                        "error": f"主后端({backend})失败已自动切换：{exc}"}
            raise exc
        except Exception:  # noqa: BLE001
            return {**base, "elapsed_ms": int((time.time() - t0) * 1000),
                    "error": f"语音识别失败：{exc}"}


def read_audio_bytes(audio_obj: Any) -> bytes:
    """把 st.audio_input / UploadedFile 返回的对象统一读成 bytes。"""
    if audio_obj is None:
        return b""
    if isinstance(audio_obj, (bytes, bytearray)):
        return bytes(audio_obj)
    if isinstance(audio_obj, io.BytesIO):
        return audio_obj.getvalue()
    if hasattr(audio_obj, "read"):
        data = audio_obj.read()
        return data if isinstance(data, bytes) else b""
    return b""
