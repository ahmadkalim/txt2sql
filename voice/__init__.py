"""Isolated Voice Analyst layer for sql_console_v2."""
from __future__ import annotations

import os


def is_voice_enabled() -> bool:
    """Return True when the voice-assistant layer is enabled via VOICE_ENABLED."""
    raw = os.environ.get("VOICE_ENABLED", "1").strip().lower()
    return raw in ("1", "true", "yes", "on")
