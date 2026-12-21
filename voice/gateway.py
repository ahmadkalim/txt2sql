"""Multi-model OpenAI-compatible gateway with TTFT timeout, hedging, and exponential cooldowns."""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import yaml
from dotenv import load_dotenv

from voice.privacy import assert_schema_only_payload, redact_log_text

BASE_DIR = Path(__file__).resolve().parent.parent
MODELS_YAML_PATH = Path(__file__).resolve().parent / "models.yaml"
load_dotenv(BASE_DIR / ".env", override=True)


@dataclass
class ModelSpec:
    id: str
    label: str
    provider: str
    model_id: str
    base_url: str
    api_key_env: str
    supports_arabic: bool = True
    timeout_s: float = 5.0
    cooldown_s: float = 25.0
    enabled: bool = True
    priority: int = 50


@dataclass
class ModelHealth:
    failures: int = 0
    cooldown_until: float = 0.0
    last_latency_ms: float | None = None
    last_error: str = ""
    last_ok_ts: float = 0.0


class ModelGateway:
    """Loads models.yaml, tracks health/cooldowns, and streams/completes via OpenAI-compat HTTP."""

    def __init__(self, yaml_path: Path = MODELS_YAML_PATH) -> None:
        self.yaml_path = yaml_path
        self._lock = threading.RLock()
        self._health: dict[str, ModelHealth] = {}
        self._models: list[ModelSpec] = self._load_yaml()

    def _load_yaml(self) -> list[ModelSpec]:
        if not self.yaml_path.exists():
            return []
        raw = yaml.safe_load(self.yaml_path.read_text(encoding="utf-8")) or {}
        items = raw.get("models") or []
        specs: list[ModelSpec] = []
        for item in items:
            specs.append(
                ModelSpec(
                    id=str(item["id"]),
                    label=str(item.get("label") or item["id"]),
                    provider=str(item["provider"]),
                    model_id=str(item["model_id"]),
                    base_url=str(item["base_url"]).rstrip("/"),
                    api_key_env=str(item.get("api_key_env") or ""),
                    supports_arabic=bool(item.get("supports_arabic", True)),
                    timeout_s=float(item.get("timeout_s", 5.0)),
                    cooldown_s=float(item.get("cooldown_s", 25.0)),
                    enabled=bool(item.get("enabled", True)),
                    priority=int(item.get("priority", 50)),
                )
            )
        specs.sort(key=lambda m: m.priority)
        return specs

    def reload(self) -> None:
        with self._lock:
            self._models = self._load_yaml()

    def _get_api_key(self, spec: ModelSpec) -> str:
        if spec.provider == "ollama":
            return "ollama"
        if not spec.api_key_env:
            return ""
        return os.environ.get(spec.api_key_env, "").strip()

    def is_configured(self, spec: ModelSpec) -> bool:
        if not spec.enabled:
            return False
        if spec.provider == "ollama":
            return bool(os.environ.get("OLLAMA_BASE_URL", "").strip())
        return bool(self._get_api_key(spec))

    def _health_of(self, model_id: str) -> ModelHealth:
        with self._lock:
            if model_id not in self._health:
                self._health[model_id] = ModelHealth()
            return self._health[model_id]

    def mark_success(self, model_id: str, latency_ms: float) -> None:
        with self._lock:
            h = self._health_of(model_id)
            h.failures = 0
            h.cooldown_until = 0.0
            h.last_latency_ms = round(latency_ms, 1)
            h.last_error = ""
            h.last_ok_ts = time.time()

    def mark_failure(self, model_id: str, error: str, base_cooldown_s: float = 25.0) -> float:
        with self._lock:
            h = self._health_of(model_id)
            h.failures += 1
            backoff = min(300.0, base_cooldown_s * (2 ** min(h.failures - 1, 4)))
            h.cooldown_until = time.time() + backoff
            h.last_error = redact_log_text(error)[:160]
            return backoff

    def set_enabled(self, model_id: str, enabled: bool) -> bool:
        with self._lock:
            for m in self._models:
                if m.id == model_id:
                    m.enabled = enabled
                    return True
            return False

    def reset_cooldowns(self) -> None:
        with self._lock:
            self._health.clear()

    def list_models_status(self) -> list[dict[str, Any]]:
        now = time.time()
        out: list[dict[str, Any]] = []
        with self._lock:
            for m in self._models:
                configured = self.is_configured(m)
                h = self._health_of(m.id)
                rem = max(0.0, h.cooldown_until - now)
                if not m.enabled:
                    status = "disabled"
                elif not configured:
                    status = "not_configured"
                elif rem > 0:
                    status = "cooling_down" if h.failures < 3 else "failing"
                elif h.failures > 0 and h.last_error:
                    status = "failing"
                else:
                    status = "healthy"
                out.append({
                    "id": m.id,
                    "label": m.label,
                    "provider": m.provider,
                    "model_id": m.model_id,
                    "supports_arabic": m.supports_arabic,
                    "enabled": m.enabled,
                    "configured": configured,
                    "status": status,
                    "cooldown_remaining_s": round(rem, 1),
                    "last_latency_ms": h.last_latency_ms,
                    "last_error": h.last_error,
                    "priority": m.priority,
                })
        return out

    def ordered_candidates(self, selected_id: str = "auto") -> list[ModelSpec]:
        now = time.time()
        with self._lock:
            configured = [m for m in self._models if m.enabled and self.is_configured(m)]
            ready = [m for m in configured if self._health_of(m.id).cooldown_until <= now]
            cooling = sorted(
                [m for m in configured if self._health_of(m.id).cooldown_until > now],
                key=lambda m: self._health_of(m.id).cooldown_until,
            )
            chain = ready + cooling
            if selected_id and selected_id != "auto":
                picked = [m for m in chain if m.id == selected_id]
                rest = [m for m in chain if m.id != selected_id]
                return picked + rest
            return chain

    async def _stream_single(
        self,
        spec: ModelSpec,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.15,
        max_tokens: int = 1200,
    ) -> AsyncIterator[str]:
        assert_schema_only_payload(
            system_prompt, user_prompt, provider=spec.provider, model=spec.model_id, purpose="voice_stream"
        )
        key = self._get_api_key(spec)
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        if spec.provider == "openrouter":
            headers["HTTP-Referer"] = "http://localhost:8000"
            headers["X-Title"] = "Voice SQL Analyst"
        payload = {
            "model": spec.model_id,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        url = f"{spec.base_url}/chat/completions"
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=spec.timeout_s)) as client:
            async with client.stream("POST", url, headers=headers, json=payload) as resp:
                if resp.status_code >= 400:
                    body = await resp.aread()
                    raise RuntimeError(f"HTTP {resp.status_code}: {body.decode('utf-8', 'ignore')[:180]}")
                emitted = False
                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    text = delta.get("content") or ""
                    if text:
                        emitted = True
                        yield text
                if not emitted:
                    raise RuntimeError("Empty stream response")

    async def stream_with_fallback(
        self,
        selected_id: str,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.15,
        max_tokens: int = 1200,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream tokens with TTFT timeout and automatic failover across configured models."""
        candidates = self.ordered_candidates(selected_id)
        if not candidates:
            raise RuntimeError("No configured models available.")

        prev_label: str | None = None
        last_err: Exception | None = None

        for idx, spec in enumerate(candidates):
            if cancel_event and cancel_event.is_set():
                return
            if idx > 0 and prev_label:
                yield {
                    "type": "switch",
                    "from_label": prev_label,
                    "to_id": spec.id,
                    "to_label": spec.label,
                    "reason": redact_log_text(str(last_err or "unavailable"))[:100],
                }
            prev_label = spec.label
            t0 = time.perf_counter()
            gen = self._stream_single(
                spec, system_prompt, user_prompt, temperature=temperature, max_tokens=max_tokens
            )
            try:
                first_tok = await asyncio.wait_for(gen.__anext__(), timeout=spec.timeout_s)
                ttft_ms = (time.perf_counter() - t0) * 1000.0
                yield {"type": "token", "text": first_tok, "model_id": spec.id, "label": spec.label}
                async for tok in gen:
                    if cancel_event and cancel_event.is_set():
                        await gen.aclose()
                        return
                    yield {"type": "token", "text": tok, "model_id": spec.id, "label": spec.label}
                total_ms = (time.perf_counter() - t0) * 1000.0
                self.mark_success(spec.id, total_ms)
                yield {
                    "type": "done",
                    "model_id": spec.id,
                    "label": spec.label,
                    "provider": spec.provider,
                    "ttft_ms": round(ttft_ms, 1),
                    "latency_ms": round(total_ms, 1),
                }
                return
            except PermissionError:
                raise
            except Exception as exc:
                last_err = exc
                self.mark_failure(spec.id, str(exc), spec.cooldown_s)
                try:
                    await gen.aclose()
                except Exception:
                    pass
                continue

        raise RuntimeError(f"All models failed: {redact_log_text(str(last_err or 'unknown'))}")

    async def complete_with_fallback(
        self,
        selected_id: str,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.15,
        max_tokens: int = 1200,
    ) -> dict[str, Any]:
        """Collect full streamed response + metadata with failover."""
        chunks: list[str] = []
        switches: list[dict[str, Any]] = []
        done_meta: dict[str, Any] = {}
        async for ev in self.stream_with_fallback(
            selected_id, system_prompt, user_prompt, temperature=temperature, max_tokens=max_tokens
        ):
            if ev["type"] == "token":
                chunks.append(ev["text"])
            elif ev["type"] == "switch":
                switches.append(ev)
            elif ev["type"] == "done":
                done_meta = ev
        return {
            "text": "".join(chunks),
            "switches": switches,
            **done_meta,
        }

    async def ping_model(self, spec: ModelSpec) -> dict[str, Any]:
        """Lightweight health check for a single model (tests spec directly without fallback)."""
        if not spec.enabled:
            return {"id": spec.id, "label": spec.label, "ok": False, "status": "disabled", "latency_ms": None}
        if not self.is_configured(spec):
            return {"id": spec.id, "label": spec.label, "ok": False, "status": "not_configured", "latency_ms": None}
        t0 = time.perf_counter()
        chunks: list[str] = []
        try:
            async for tok in self._stream_single(
                spec, "Reply with OK.", "ping", temperature=0.0, max_tokens=128
            ):
                chunks.append(tok)
                if len(chunks) >= 4:
                    break
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            ok = bool("".join(chunks).strip())
            if ok:
                self.mark_success(spec.id, ms)
            return {"id": spec.id, "label": spec.label, "ok": ok, "status": "healthy" if ok else "failing", "latency_ms": ms}
        except Exception as exc:
            self.mark_failure(spec.id, str(exc), spec.cooldown_s)
            return {"id": spec.id, "label": spec.label, "ok": False, "status": "failing", "error": redact_log_text(str(exc))[:120]}
