"""Speech-to-Text (STT) chain: Groq Whisper -> local faster-whisper -> browser/text fallback."""
from __future__ import annotations

import asyncio
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

_ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
_FASTER_WHISPER_MODEL: Any = None


def detect_language(text: str, fallback: str = "en") -> str:
    """Detect Arabic vs English from transcribed text."""
    if _ARABIC_CHAR_RE.search(text or ""):
        return "ar"
    if (text or "").strip():
        return "en"
    return fallback if fallback in ("en", "ar") else "en"


def _get_local_whisper() -> Any:
    global _FASTER_WHISPER_MODEL
    if _FASTER_WHISPER_MODEL is not None:
        return _FASTER_WHISPER_MODEL
    from faster_whisper import WhisperModel  # type: ignore[import-not-found]

    model_size = os.environ.get("VOICE_WHISPER_MODEL", "base").strip() or "base"
    _FASTER_WHISPER_MODEL = WhisperModel(model_size, device="cpu", compute_type="int8")
    return _FASTER_WHISPER_MODEL


def is_faster_whisper_available() -> bool:
    try:
        import faster_whisper  # noqa: F401
        return True
    except ImportError:
        return False


def stt_capabilities() -> dict[str, Any]:
    groq_ok = bool(os.environ.get("GROQ_API_KEY", "").strip())
    fw_ok = is_faster_whisper_available()
    return {
        "web_speech": {"available": True, "type": "browser", "note": "Requires EN/AR toggle"},
        "groq_whisper": {"available": groq_ok, "type": "cloud", "model": "whisper-large-v3-turbo"},
        "faster_whisper": {
            "available": fw_ok,
            "type": "local",
            "model": os.environ.get("VOICE_WHISPER_MODEL", "base"),
        },
    }


async def transcribe_audio(
    audio_bytes: bytes,
    *,
    filename: str = "audio.webm",
    language_hint: str = "auto",
    local_only: bool = False,
) -> dict[str, Any]:
    """Transcribe audio bytes using Groq Whisper (unless local_only) -> faster-whisper."""
    t0 = time.perf_counter()
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()

    if not local_only and groq_key:
        try:
            data: dict[str, Any] = {"model": "whisper-large-v3-turbo", "response_format": "verbose_json"}
            if language_hint in ("en", "ar"):
                data["language"] = language_hint
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {groq_key}"},
                    data=data,
                    files={"file": (filename, audio_bytes, "audio/webm")},
                )
            if resp.status_code < 400:
                body = resp.json()
                text = (body.get("text") or "").strip()
                raw_lang = str(body.get("language") or "").lower()
                lang = "ar" if raw_lang.startswith("ar") else detect_language(text)
                return {
                    "ok": True,
                    "text": text,
                    "lang": lang,
                    "engine": "groq_whisper",
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                }
        except Exception:
            pass

    if is_faster_whisper_available():
        def _run_local() -> tuple[str, str]:
            model = _get_local_whisper()
            suffix = Path(filename).suffix or ".webm"
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                tmp.write(audio_bytes)
                tmp_path = Path(tmp.name)
            try:
                lang_arg = language_hint if language_hint in ("en", "ar") else None
                segments, info = model.transcribe(str(tmp_path), language=lang_arg)
                text = " ".join(s.text.strip() for s in segments).strip()
                det = getattr(info, "language", "en")
                lang = "ar" if str(det).startswith("ar") else detect_language(text)
                return text, lang
            finally:
                tmp_path.unlink(missing_ok=True)

        text, lang = await asyncio.to_thread(_run_local)
        return {
            "ok": True,
            "text": text,
            "lang": lang,
            "engine": "faster_whisper",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    return {
        "ok": False,
        "text": "",
        "lang": language_hint if language_hint in ("en", "ar") else "en",
        "engine": "none",
        "error": "No server-side STT engine available; use browser Web Speech or text input.",
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }
