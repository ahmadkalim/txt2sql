"""Semantic cache of previously successful question -> SQL pairs (schema-only, zero result rows)."""
from __future__ import annotations

import json
import re
import threading
import time
import os
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CACHE_PATH = (
    Path("/tmp/voice_sql_cache.json")
    if os.environ.get("VERCEL")
    else (BASE_DIR / "logs" / "voice_sql_cache.json")
)

_TOKEN_RE = re.compile(r"[\w\u0600-\u06FF]+", re.UNICODE)
_STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "what", "which", "show", "me",
    "give", "list", "all", "of", "for", "in", "on", "to", "and", "or", "by",
    "من", "في", "على", "إلى", "ما", "هي", "هو", "عن", "مع", "أعطني", "اعرض",
}


def _tokens(text: str) -> set[str]:
    return {
        t.lower()
        for t in _TOKEN_RE.findall(text or "")
        if t.lower() not in _STOPWORDS and len(t) > 1
    }


def _similarity(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


class SemanticSQLCache:
    """Thread-safe JSON-backed cache of successful question -> SQL pairs."""

    def __init__(self, path: Path = DEFAULT_CACHE_PATH, max_entries: int = 200) -> None:
        self.path = path
        self.max_entries = max_entries
        self._lock = threading.RLock()

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save(self, entries: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(entries[-self.max_entries :], ensure_ascii=False, indent=2), encoding="utf-8")

    def put(self, question: str, sql: str, explanation: str = "", lang: str = "en") -> None:
        q = (question or "").strip()
        s = (sql or "").strip()
        if not q or not s:
            return
        with self._lock:
            entries = [e for e in self._load() if (e.get("question") or "").strip().lower() != q.lower()]
            entries.append({
                "question": q,
                "sql": s,
                "explanation": (explanation or "").strip(),
                "lang": lang,
                "ts": time.time(),
            })
            self._save(entries)

    def lookup(self, question: str, *, threshold: float = 0.85) -> dict[str, Any] | None:
        q = (question or "").strip()
        if not q:
            return None
        with self._lock:
            best: dict[str, Any] | None = None
            best_score = 0.0
            for e in self._load():
                score = _similarity(q, str(e.get("question") or ""))
                if score > best_score:
                    best_score = score
                    best = e
            if best is not None and best_score >= threshold:
                return {**best, "similarity": round(best_score, 3), "from_cache": True}
            return None
