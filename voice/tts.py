"""Text-to-Speech (TTS) router with strict schema_only vs contains_data privacy enforcement.

- `contains_data`: local Piper -> local OS/browser voice -> on-screen text only. NEVER cloud TTS.
- `schema_only`: Edge-TTS (ar-QA-AmalNeural / en-US-JennyNeural) -> local Piper -> browser/OS voice.
"""
from __future__ import annotations

import asyncio
import base64
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from voice.privacy import (
    TTS_SCOPE_CONTAINS_DATA,
    TTS_SCOPE_SCHEMA_ONLY,
    assert_tts_privacy,
)

FILLER_LINES: dict[str, list[str]] = {
    "en": [
        "Sure thing, let me pull that up for you right now.",
        "Of course, give me just a second to check that.",
        "Got it, let me look into those numbers for you.",
        "On it — checking that for you now.",
        "Let me check our records for you, one moment.",
    ],
    "ar": [
        "أبشر، خلني أشيك لك على البيانات حالاً.",
        "أكيد، لحظة واحدة بس أراجع لك التفاصيل.",
        "حاضر، جاري التحقق من الأرقام الآن.",
        "على الرحب والسعة، ثوانٍ وأكون معك بالتفاصيل.",
        "أعطني لحظة بسيطة أراجع السجلات لك.",
    ],
}

HOLD_FILLER_LINES: dict[str, list[str]] = {
    "en": [
        "Still pulling that together for you, just another moment.",
        "Almost there, just verifying the details now.",
    ],
    "ar": [
        "لا زلت أراجع البيانات لك، لحظات بسيطة بس.",
        "قاربنا على الانتهاء، أتأكد من التفاصيل النهائية.",
    ],
}

_EDGE_VOICES = {
    "ar": "ar-QA-AmalNeural",
    "ar_male": "ar-QA-MoazNeural",
    "en": "en-US-JennyNeural",
}

_FILLER_CACHE: dict[str, list[dict[str, Any]]] = {}


def is_edge_tts_available() -> bool:
    try:
        import edge_tts  # noqa: F401
        return True
    except ImportError:
        return False


def _piper_binary() -> str | None:
    cand = os.environ.get("VOICE_PIPER_BIN", "piper").strip() or "piper"
    return shutil.which(cand)


def _piper_model_for(lang: str) -> Path | None:
    env_name = "VOICE_PIPER_MODEL_AR" if lang == "ar" else "VOICE_PIPER_MODEL_EN"
    raw = os.environ.get(env_name, "").strip()
    if raw and Path(raw).exists():
        return Path(raw)
    return None


def is_piper_available(lang: str | None = None) -> bool:
    if not _piper_binary():
        return False
    if lang is not None:
        return _piper_model_for(lang) is not None
    return _piper_model_for("en") is not None or _piper_model_for("ar") is not None


def tts_capabilities() -> dict[str, Any]:
    el_ok = bool(os.environ.get("ELEVENLABS_API_KEY", "").strip())
    vapi_ok = bool(os.environ.get("VAPI_API_KEY", "").strip())
    return {
        "piper": {
            "available": is_piper_available(),
            "type": "local",
            "supports_contains_data": True,
        },
        "elevenlabs": {
            "available": el_ok,
            "type": "cloud",
            "supports_contains_data": False,
            "model": "eleven_flash_v2_5",
        },
        "edge_tts": {
            "available": is_edge_tts_available(),
            "type": "cloud",
            "supports_contains_data": False,
            "arabic_voice": _EDGE_VOICES["ar"],
            "english_voice": _EDGE_VOICES["en"],
        },
        "vapi": {
            "available": vapi_ok,
            "type": "cloud",
            "supports_contains_data": False,
        },
        "os_browser_local": {
            "available": True,
            "type": "local",
            "supports_contains_data": True,
        },
    }


async def _synth_piper(text: str, lang: str) -> bytes | None:
    bin_path = _piper_binary()
    model_path = _piper_model_for(lang)
    if not bin_path or not model_path:
        return None

    def _run() -> bytes | None:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            out_path = Path(tmp.name)
        try:
            proc = subprocess.run(
                [bin_path, "--model", str(model_path), "--output_file", str(out_path)],
                input=text.encode("utf-8"),
                capture_output=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 44:
                return out_path.read_bytes()
            return None
        finally:
            out_path.unlink(missing_ok=True)

    return await asyncio.to_thread(_run)


async def _synth_elevenlabs(text: str, lang: str) -> bytes | None:
    key = os.environ.get("ELEVENLABS_API_KEY", "").strip()
    if not key:
        return None
    import httpx

    voice_id = os.environ.get("ELEVENLABS_VOICE_ID", "JBFqnCBsd6RMkjVDRZzb").strip() or "JBFqnCBsd6RMkjVDRZzb"
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    async with httpx.AsyncClient(timeout=12.0) as client:
        resp = await client.post(
            url,
            headers={"xi-api-key": key, "Content-Type": "application/json"},
            json={"text": text, "model_id": "eleven_flash_v2_5"},
        )
    if resp.status_code == 200 and resp.content:
        return resp.content
    return None


async def _synth_edge_tts(text: str, lang: str) -> bytes | None:
    if not is_edge_tts_available():
        return None
    import edge_tts  # type: ignore[import-not-found]

    voice = _EDGE_VOICES["ar"] if lang == "ar" else _EDGE_VOICES["en"]
    comm = edge_tts.Communicate(text, voice)
    chunks: list[bytes] = []
    async for chunk in comm.stream():
        if chunk.get("type") == "audio" and chunk.get("data"):
            chunks.append(chunk["data"])
    return b"".join(chunks) if chunks else None


async def synthesize_speech(
    text: str,
    *,
    lang: str = "en",
    scope: str = TTS_SCOPE_SCHEMA_ONLY,
    local_only: bool = False,
    preferred_engine: str = "auto",
) -> dict[str, Any]:
    """Synthesize speech while strictly enforcing data privacy scope."""
    clean = (text or "").strip()
    if not clean:
        return {"mode": "text_only", "scope": scope, "engine": "none", "audio_b64": None, "mime": None}

    # 1. Local Piper is valid for BOTH schema_only and contains_data
    assert_tts_privacy(scope, "piper")
    piper_wav = await _synth_piper(clean, lang)
    if piper_wav:
        return {
            "mode": "audio",
            "scope": scope,
            "engine": "piper",
            "mime": "audio/wav",
            "audio_b64": base64.b64encode(piper_wav).decode("ascii"),
        }

    # 2. Cloud ElevenLabs / Edge-TTS are strictly restricted to schema_only and online mode
    if scope == TTS_SCOPE_SCHEMA_ONLY and not local_only and preferred_engine not in ("os_voice", "piper"):
        order = (
            ["edge_tts", "elevenlabs"]
            if preferred_engine == "edge_tts"
            else ["elevenlabs", "edge_tts"]
        )
        for eng in order:
            if eng == "elevenlabs" and os.environ.get("ELEVENLABS_API_KEY", "").strip():
                assert_tts_privacy(scope, "elevenlabs")
                try:
                    mp3 = await _synth_elevenlabs(clean, lang)
                    if mp3:
                        return {
                            "mode": "audio",
                            "scope": scope,
                            "engine": "elevenlabs",
                            "mime": "audio/mpeg",
                            "audio_b64": base64.b64encode(mp3).decode("ascii"),
                        }
                except Exception:
                    pass
            elif eng == "edge_tts":
                assert_tts_privacy(scope, "edge_tts")
                try:
                    mp3 = await _synth_edge_tts(clean, lang)
                    if mp3:
                        return {
                            "mode": "audio",
                            "scope": scope,
                            "engine": "edge_tts",
                            "mime": "audio/mpeg",
                            "audio_b64": base64.b64encode(mp3).decode("ascii"),
                        }
                except Exception:
                    pass

    # 3. Fallback: local OS/browser speech synthesis (contains_data must use localService voices only)
    return {
        "mode": "os_voice_only" if scope == TTS_SCOPE_CONTAINS_DATA else "browser_tts",
        "scope": scope,
        "engine": "os_voice",
        "mime": None,
        "audio_b64": None,
        "text": clean,
        "lang": lang,
    }


async def warm_filler_cache() -> dict[str, list[dict[str, Any]]]:
    """Pre-synthesize filler phrases per language at startup (schema_only)."""
    if _FILLER_CACHE:
        return _FILLER_CACHE
    for lang, lines in FILLER_LINES.items():
        items: list[dict[str, Any]] = []
        for idx, line in enumerate(lines):
            res = await synthesize_speech(line, lang=lang, scope=TTS_SCOPE_SCHEMA_ONLY)
            items.append({"id": f"{lang}_{idx}", "text": line, **res})
        _FILLER_CACHE[lang] = items
    return _FILLER_CACHE


def get_cached_fillers(lang: str = "en") -> list[dict[str, Any]]:
    if lang in _FILLER_CACHE:
        return _FILLER_CACHE[lang]
    return [
        {"id": f"{lang}_{i}", "text": line, "mode": "browser_tts", "scope": TTS_SCOPE_SCHEMA_ONLY, "lang": lang}
        for i, line in enumerate(FILLER_LINES.get(lang, FILLER_LINES["en"]))
    ]
