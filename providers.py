"""Strict multi-provider LLM router with ordered failover and transparent execution reporting.
Order when failing over: Gemini -> Groq -> OpenRouter -> Local Ollama (qwen2.5-coder:3b / qwen3.5:4b).
Never fakes success or silently runs a different model without reporting executed_provider/executed_model.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv

import leak_guard
from memory_logger import (
    log_egress_event,
    log_leak_incident,
    log_llm_exchange,
)

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
CONFIG_PATH = BASE_DIR / "settings.json"
load_dotenv(ENV_PATH, override=False)

_ORIG_ASYNC_CLIENT = httpx.AsyncClient
_SHARED_CLIENT: httpx.AsyncClient | None = None
_SHARED_CLIENT_LOOP: object | None = None
_SETTINGS_LOCK = threading.RLock()
_COOLDOWN_LOCK = threading.RLock()

CATALOG_MODELS: list[dict[str, Any]] = [
    {"spec": "auto", "provider": "auto", "model": "auto", "label": "Auto (Smart Local + Cloud Router)", "tier": "auto"},
    {"spec": "gemini:gemini-2.5-flash", "provider": "gemini", "model": "gemini-2.5-flash", "label": "Gemini 2.5 Flash (Cloud Primary)", "tier": "cloud"},
    {"spec": "gemini:gemini-3.5-flash-lite", "provider": "gemini", "model": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash-Lite (Cloud Fast)", "tier": "cloud"},
    {"spec": "groq:openai/gpt-oss-120b", "provider": "groq", "model": "openai/gpt-oss-120b", "label": "Groq GPT-OSS 120B (Cloud)", "tier": "cloud"},
    {"spec": "groq:openai/gpt-oss-20b", "provider": "groq", "model": "openai/gpt-oss-20b", "label": "Groq GPT-OSS 20B (Cloud)", "tier": "cloud"},
    {"spec": "openrouter:openrouter/free", "provider": "openrouter", "model": "openrouter/free", "label": "OpenRouter Free Router (Cloud)", "tier": "cloud"},
    {"spec": "ollama:qwen2.5-coder:3b", "provider": "ollama", "model": "qwen2.5-coder:3b", "label": "Local Ollama: qwen2.5-coder:3b (Local)", "tier": "local"},
    {"spec": "ollama:qwen3.5:4b", "provider": "ollama", "model": "qwen3.5:4b", "label": "Local Ollama: qwen3.5:4b (Local)", "tier": "local"},
]

PROVIDER_TOKEN_CAPS: dict[str, int] = {
    "gemini": 120000,
    "groq": 32000,
    "openrouter": 14000,
    "ollama": 7500,
}

CLOUD_PROVIDERS = {"gemini", "groq", "openrouter"}
ZERO_DATA_FIREWALL_MSG = leak_guard.LEAK_BLOCK_MESSAGE

HEALTH_PING_SYSTEM = "Reply with OK."
HEALTH_PING_USER = "ping"


class _ClientScope:
    """Reuses a pooled AsyncClient in production while respecting `patch('providers.httpx.AsyncClient')` in tests."""

    def __init__(self, timeout: float = 45.0) -> None:
        self.timeout = timeout
        self._transient: httpx.AsyncClient | None = None

    async def __aenter__(self) -> httpx.AsyncClient:
        global _SHARED_CLIENT, _SHARED_CLIENT_LOOP
        if httpx.AsyncClient is not _ORIG_ASYNC_CLIENT:
            self._transient = httpx.AsyncClient(timeout=self.timeout)
            return await self._transient.__aenter__()
        loop = asyncio.get_running_loop()
        # A pooled client is bound to the loop that created it. If the loop changed
        # (test client, server restart, reload), make a new client instead of failing
        # every provider call with "Event loop is closed".
        if _SHARED_CLIENT is None or _SHARED_CLIENT.is_closed or _SHARED_CLIENT_LOOP is not loop:
            _SHARED_CLIENT = _ORIG_ASYNC_CLIENT(
                timeout=self.timeout,
                limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
            )
            _SHARED_CLIENT_LOOP = loop
        return _SHARED_CLIENT

    async def __aexit__(self, *exc: Any) -> bool:
        if self._transient is not None:
            return await self._transient.__aexit__(*exc)
        return False


def _assert_zero_data_egress(
    prov: str,
    system: str,
    user: str,
    *,
    model: str = "",
    purpose: str = "chat",
) -> dict[str, Any]:
    """Strict pre-flight validator for cloud providers."""
    if prov not in CLOUD_PROVIDERS:
        return {"verdict": "local", "blocking": False, "findings": [], "reasons": []}
    verdict = leak_guard.classify_payload(system, user)
    if verdict["blocking"]:
        log_leak_incident(
            provider=prov, model=model, purpose=purpose, classification=verdict,
            system=system, user=user,
        )
        err = PermissionError(ZERO_DATA_FIREWALL_MSG)
        err.leak_findings = verdict["findings"]  # type: ignore[attr-defined]
        raise err
    return verdict


_COOLDOWN_UNTIL: dict[str, float] = {}
COOLDOWN_SECONDS = 25.0

# Timeouts (seconds). Env overrides let an operator tune them without code edits.
def _env_seconds(name: str, default: float) -> float:
    raw = os.environ.get(name, "")
    if not raw.strip():
        return default
    try:
        return max(1.0, float(raw))
    except ValueError:
        return default


ATTEMPT_TIMEOUT_SECONDS = _env_seconds("LLM_ATTEMPT_TIMEOUT", 20.0)
LOCAL_ATTEMPT_TIMEOUT_SECONDS = _env_seconds("LLM_LOCAL_ATTEMPT_TIMEOUT", 30.0)
RETRY_ATTEMPT_TIMEOUT_SECONDS = _env_seconds("LLM_RETRY_TIMEOUT", 10.0)
TOTAL_TIMEOUT_SECONDS = _env_seconds("LLM_TOTAL_TIMEOUT", 60.0)
MIN_ATTEMPT_SECONDS = 5.0

_COOLDOWN_MARKERS = (
    "429", "404", "413", "empty response", "timeout", "timed out",
    "high demand", "overloaded", "service unavailable", "rate limit",
    " 502", " 503", " 504",
)


def _should_cooldown(error_text: str) -> bool:
    """True for failures that make an immediate retry of the same model wasteful."""
    low = (error_text or "").lower()
    return any(marker in low for marker in _COOLDOWN_MARKERS)


def get_cooldowns_snapshot() -> dict[str, float]:
    now = time.time()
    with _COOLDOWN_LOCK:
        return {k: round(v - now, 1) for k, v in _COOLDOWN_UNTIL.items() if v > now}


def estimate_tokens(text: str) -> int:
    """Fast conservative token estimator (~4 chars/token + overhead) for pre-flight 413 prevention."""
    return max(1, (len(text or "") // 4) + 32)


def parse_spec(spec: str) -> tuple[str, str]:
    if spec == "auto":
        return "auto", "auto"
    if ":" in spec:
        prov, rest = spec.split(":", 1)
        if prov in ("gemini", "groq", "openrouter", "ollama"):
            return prov, rest
    return "ollama", spec


def mask_key(val: str) -> str:
    if not val:
        return ""
    if len(val) <= 10:
        return "*" * len(val)
    return f"{val[:6]}...{val[-4:]}"


def _validate_ollama_url(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    parsed = urlparse(u)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Invalid Ollama Base URL: must be http:// or https:// with host.")
    return u


def load_settings() -> dict[str, Any]:
    with _SETTINGS_LOCK:
        load_dotenv(ENV_PATH, override=False)
        defaults = {
            "primary_model": os.environ.get("DEFAULT_PRIMARY_MODEL", "gemini:gemini-2.5-flash"),
            "critic_model": os.environ.get("DEFAULT_GROQ_MODEL", "groq:openai/gpt-oss-120b"),
            "critic_enabled": False,
            "timezone": os.environ.get("APP_TIMEZONE", "Asia/Qatar"),
            "ollama_base_url": os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
            "gemini_model": "gemini-2.5-flash",
            "groq_model": "openai/gpt-oss-120b",
            "openrouter_model": "openrouter/free",
            "local_fallback_1": "qwen2.5-coder:3b",
            "local_fallback_2": "qwen3.5:4b",
            "max_output_tokens": 2048,
        }
        if CONFIG_PATH.exists():
            try:
                saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                defaults.update({k: v for k, v in saved.items() if v is not None})
            except Exception:
                pass
        return defaults


def get_public_settings() -> dict[str, Any]:
    s = load_settings()
    g = os.environ.get("GEMINI_API_KEY", "")
    q = os.environ.get("GROQ_API_KEY", "")
    o = os.environ.get("OPENROUTER_API_KEY", "")
    s["gemini_key_masked"] = mask_key(g)
    s["groq_key_masked"] = mask_key(q)
    s["openrouter_key_masked"] = mask_key(o)
    s["gemini_configured"] = bool(g)
    s["groq_configured"] = bool(q)
    s["openrouter_configured"] = bool(o)
    return s


def _upsert_env_file(path: Path, updates: dict[str, str]) -> None:
    """Update specific keys in `.env` while preserving all existing comments and custom vars."""
    existing_lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    seen: set[str] = set()
    out_lines: list[str] = []
    for ln in existing_lines:
        stripped = ln.strip()
        if not stripped or stripped.startswith("#") or "=" not in ln:
            out_lines.append(ln)
            continue
        k, _ = ln.split("=", 1)
        k_clean = k.strip()
        if k_clean in updates:
            out_lines.append(f"{k_clean}={updates[k_clean]}")
            seen.add(k_clean)
        else:
            out_lines.append(ln)
    for k, v in updates.items():
        if k not in seen:
            out_lines.append(f"{k}={v}")
    path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def save_settings(updates: dict[str, Any]) -> dict[str, Any]:
    with _SETTINGS_LOCK:
        s = load_settings()
        work = dict(updates)
        if "ollama_base_url" in work and isinstance(work["ollama_base_url"], str) and work["ollama_base_url"].strip():
            work["ollama_base_url"] = _validate_ollama_url(work["ollama_base_url"])

        key_map = {
            "gemini_api_key": "GEMINI_API_KEY",
            "groq_api_key": "GROQ_API_KEY",
            "openrouter_api_key": "OPENROUTER_API_KEY",
            "ollama_base_url": "OLLAMA_BASE_URL",
        }
        for k, env_name in key_map.items():
            val = work.pop(k, None)
            if isinstance(val, str) and val.strip() and "..." not in val:
                os.environ[env_name] = val.strip()
        allowed_settings = {
            "primary_model", "critic_model", "critic_enabled", "timezone",
            "ollama_base_url", "gemini_model", "groq_model", "openrouter_model",
            "local_fallback_1", "local_fallback_2", "max_output_tokens",
        }
        for k, v in work.items():
            if k in allowed_settings and v is not None:
                s[k] = v
        CONFIG_PATH.write_text(json.dumps(s, indent=2), encoding="utf-8")

        env_updates = {
            "GEMINI_API_KEY": os.environ.get("GEMINI_API_KEY", ""),
            "GROQ_API_KEY": os.environ.get("GROQ_API_KEY", ""),
            "OPENROUTER_API_KEY": os.environ.get("OPENROUTER_API_KEY", ""),
            "OLLAMA_BASE_URL": os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
            "APP_TIMEZONE": str(s.get("timezone", "Asia/Qatar")),
        }
        _upsert_env_file(ENV_PATH, env_updates)
        return get_public_settings()


async def _call_single(
    spec: str,
    system: str,
    user: str,
    *,
    temperature: float = 0.0,
    max_tokens: int = 1024,
    purpose: str = "chat",
) -> tuple[str, str]:
    """Call exact provider:model. Returns (text, reasoning_note). Raises descriptive error on failure."""
    prov, model = parse_spec(spec)
    try:
        verdict = _assert_zero_data_egress(prov, system, user, model=model, purpose=purpose)
    except PermissionError as exc:
        log_egress_event(
            prov, model, system, user, cloud=prov in CLOUD_PROVIDERS, blocked=True,
            purpose=purpose, verdict="leak",
            detectors=[str(f.get("detector")) for f in getattr(exc, "leak_findings", [])],
        )
        raise
    log_egress_event(
        prov, model, system, user, cloud=prov in CLOUD_PROVIDERS, purpose=purpose,
        verdict=str(verdict.get("verdict", "clean")),
        detectors=[str(f.get("detector")) for f in verdict.get("findings", [])],
    )
    async with _ClientScope(timeout=45.0) as client:
        if prov == "gemini":
            key = os.environ.get("GEMINI_API_KEY", "")
            if not key:
                raise RuntimeError("401 Invalid Key: GEMINI_API_KEY is not set")
            # Send API key in header instead of URL query string to avoid proxy/log exposure.
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
            payload = {
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens},
            }
            r = await client.post(url, headers=headers, json=payload)
            if r.status_code == 429:
                raise RuntimeError("429 Rate Limited (Gemini)")
            if r.status_code == 404:
                raise RuntimeError(f"404 Model Not Found ({model})")
            if r.status_code in (401, 403):
                msg = "Invalid/Revoked Key"
                try:
                    msg = r.json().get("error", {}).get("message") or msg
                except Exception:
                    pass
                raise RuntimeError(f"{r.status_code} {msg}")
            if r.status_code >= 400:
                msg = f"HTTP {r.status_code}"
                try:
                    msg = r.json().get("error", {}).get("message") or msg
                except Exception:
                    pass
                raise RuntimeError(f"Gemini error: {msg}")
            parts = r.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
            return "".join(p.get("text", "") for p in parts).strip(), ""

        if prov in ("groq", "openrouter"):
            base = "https://api.groq.com/openai/v1" if prov == "groq" else "https://openrouter.ai/api/v1"
            key = os.environ.get("GROQ_API_KEY" if prov == "groq" else "OPENROUTER_API_KEY", "")
            if not key:
                raise RuntimeError(f"401 Invalid Key: {prov.upper()}_API_KEY is not set")
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
            payload = {
                "model": model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "temperature": temperature,
                "max_tokens": max(max_tokens, 1024),
            }
            r = await client.post(f"{base}/chat/completions", headers=headers, json=payload)
            if r.status_code == 413:
                raise RuntimeError(f"413 Payload Too Large ({prov})")
            if r.status_code == 429:
                raise RuntimeError(f"429 Rate Limited ({prov})")
            if r.status_code == 404:
                raise RuntimeError(f"404 Model Not Found ({spec})")
            if r.status_code in (401, 403):
                raise RuntimeError(f"{r.status_code} Invalid Key ({prov})")
            if r.status_code >= 400:
                raise RuntimeError(f"{prov} HTTP {r.status_code}: {r.text[:180]}")
            msg = r.json().get("choices", [{}])[0].get("message", {})
            return (msg.get("content") or "").strip(), (msg.get("reasoning") or "").strip()

        ollama_url = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
        payload = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": False,
            "options": {"temperature": temperature, "num_ctx": 8192, "num_predict": max(64, int(max_tokens))},
        }
        try:
            r = await client.post(f"{ollama_url}/api/chat", json=payload)
            if r.status_code == 400:
                minimal = {
                    "model": model,
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                    "stream": False,
                }
                r = await client.post(f"{ollama_url}/api/chat", json=minimal)
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
            msg = r.json().get("message", {})
            content = (msg.get("content") or "").strip()
            thinking = (msg.get("thinking") or "").strip()
            if not content and thinking and ("{" in thinking or "SELECT " in thinking.upper()):
                content = thinking
            return content, thinking
        except Exception as exc:
            detail = str(exc).strip() or type(exc).__name__
            raise RuntimeError(f"Ollama Offline/Error ({model}): {detail}") from exc


def select_auto_chain(task_hint: dict[str, Any] | None, settings: dict[str, Any]) -> list[str]:
    """Smartly route Auto model selection across local Ollama and cloud APIs based on complexity and efficiency."""
    hint = task_hint or {}
    complexity = str(hint.get("complexity", "complex")).lower()
    exec_mode = str(hint.get("execution_mode", "auto")).lower()
    gem = f"gemini:{settings.get('gemini_model', 'gemini-2.5-flash')}"
    groq = f"groq:{settings.get('groq_model', 'openai/gpt-oss-120b')}"
    or_free = f"openrouter:{settings.get('openrouter_model', 'openrouter/free')}"
    loc1 = f"ollama:{settings.get('local_fallback_1', 'qwen2.5-coder:3b')}"
    loc2 = f"ollama:{settings.get('local_fallback_2', 'qwen3.5:4b')}"

    if complexity == "simple" or exec_mode == "chat_only":
        ordered = [loc1, loc2, gem, groq, or_free]
    else:
        ordered = [gem, groq, or_free, loc2, loc1]

    seen: set[str] = set()
    return [x for x in ordered if not (x in seen or seen.add(x))]


def build_failover_chain(primary_spec: str, settings: dict[str, Any], task_hint: dict[str, Any] | None = None) -> list[str]:
    """Strict ordered failover: selected primary (or Auto) -> Gemini -> Groq -> OpenRouter -> Local 1 -> Local 2."""
    if primary_spec == "auto":
        return select_auto_chain(task_hint, settings)
    ordered = [
        primary_spec,
        f"gemini:{settings.get('gemini_model', 'gemini-2.5-flash')}",
        f"groq:{settings.get('groq_model', 'openai/gpt-oss-120b')}",
        f"openrouter:{settings.get('openrouter_model', 'openrouter/free')}",
        f"ollama:{settings.get('local_fallback_1', 'qwen2.5-coder:3b')}",
        f"ollama:{settings.get('local_fallback_2', 'qwen3.5:4b')}",
    ]
    seen: set[str] = set()
    chain: list[str] = []
    for item in ordered:
        if item not in seen:
            seen.add(item)
            chain.append(item)
    return chain


async def generate_with_failover(
    primary_spec: str,
    system: str,
    user: str,
    *,
    temperature: float = 0.0,
    max_tokens: int = 2048,
    task_hint: dict[str, Any] | None = None,
    purpose: str = "chat",
    _retry_after_clear: bool = False,
    total_timeout: float | None = None,
) -> dict[str, Any]:
    """Call primary_spec first (respecting cooldowns and pre-flight token caps); fail over cleanly.

    Every attempt has a wall-clock limit and the chain has a total time limit. When the last
    cloud line (OpenRouter) times out, higher-priority cloud models get one availability
    recheck before a short OpenRouter retry, so one slow provider cannot hold the queue.
    """
    settings = load_settings()
    chain = build_failover_chain(primary_spec, settings, task_hint=task_hint)
    failures: list[str] = []
    tried_any = False
    est_tokens = estimate_tokens(f"{system}\n{user}")

    budget = TOTAL_TIMEOUT_SECONDS if total_timeout is None else max(1.0, float(total_timeout))
    deadline = time.monotonic() + budget
    # (spec, forced): forced entries bypass cooldown once for a recheck or retry.
    queue: list[tuple[str, bool]] = [(spec, False) for spec in chain]
    reprobed_openrouter = False
    idx = 0

    while idx < len(queue):
        spec, forced = queue[idx]
        idx += 1
        remaining = deadline - time.monotonic()
        if remaining < MIN_ATTEMPT_SECONDS:
            failures.append(f"{spec}: skipped (total timeout {budget:.0f}s reached)")
            break
        if not forced:
            now_ts = time.time()
            with _COOLDOWN_LOCK:
                until = _COOLDOWN_UNTIL.get(spec, 0.0)
            if until > now_ts:
                rem = round(until - now_ts, 1)
                failures.append(f"{spec}: cooldown ({rem}s remaining)")
                continue
        prov, model = parse_spec(spec)
        cap = PROVIDER_TOKEN_CAPS.get(prov, 16000)
        if est_tokens > cap:
            failures.append(f"{spec}: skipped pre-flight (est {est_tokens} > {cap} token cap)")
            continue
        per_attempt = LOCAL_ATTEMPT_TIMEOUT_SECONDS if prov == "ollama" else ATTEMPT_TIMEOUT_SECONDS
        if forced:
            per_attempt = min(per_attempt, RETRY_ATTEMPT_TIMEOUT_SECONDS)
        attempt_timeout = min(per_attempt, remaining)
        tried_any = True
        t0 = time.perf_counter()
        timed_out = False
        try:
            text, reasoning = await asyncio.wait_for(
                _call_single(
                    spec, system, user, temperature=temperature, max_tokens=max_tokens, purpose=purpose,
                ),
                timeout=attempt_timeout,
            )
            if not text or not text.strip():
                raise RuntimeError(f"Empty response from {spec}")
            with _COOLDOWN_LOCK:
                _COOLDOWN_UNTIL.pop(spec, None)
            log_llm_exchange(
                provider=prov, model=model, system=system, user=user,
                response=text, reasoning=reasoning, cloud=prov in CLOUD_PROVIDERS,
                ok=True, latency_ms=round((time.perf_counter() - t0) * 1000, 1), purpose=purpose,
            )
            return {
                "text": text,
                "reasoning": reasoning,
                "executed_provider": prov,
                "executed_model": model,
                "executed_spec": spec,
                "used_fallback": (primary_spec != "auto" and idx > 1) or bool(failures),
                "fallback_reason": " -> ".join(failures) if failures else None,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            }
        except PermissionError:
            log_llm_exchange(
                provider=prov, model=model, system=system, user=user,
                cloud=prov in CLOUD_PROVIDERS, ok=False, blocked=True,
                error=ZERO_DATA_FIREWALL_MSG, purpose=purpose,
            )
            raise
        except Exception as exc:
            is_timeout = isinstance(exc, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException))
            if is_timeout:
                err_s = f"timeout after {attempt_timeout:.0f}s"
                timed_out = True
            else:
                err_s = str(exc).strip() or type(exc).__name__
            log_llm_exchange(
                provider=prov, model=model, system=system, user=user,
                cloud=prov in CLOUD_PROVIDERS, ok=False, error=err_s,
                latency_ms=round((time.perf_counter() - t0) * 1000, 1), purpose=purpose,
            )
            if _should_cooldown(err_s):
                with _COOLDOWN_LOCK:
                    _COOLDOWN_UNTIL[spec] = time.time() + COOLDOWN_SECONDS
            failures.append(f"{spec}: {err_s}")
            # Last cloud line was slow: recheck higher-priority cloud models (skipped or
            # failed earlier) once, then give OpenRouter one short retry.
            if prov == "openrouter" and timed_out and not reprobed_openrouter:
                reprobed_openrouter = True
                higher = [
                    s for s in chain[: chain.index(spec)]
                    if parse_spec(s)[0] in CLOUD_PROVIDERS
                ]
                insert_at = idx
                for hs in higher:
                    queue.insert(insert_at, (hs, True))
                    insert_at += 1
                queue.insert(insert_at, (spec, True))

    if not tried_any and not _retry_after_clear:
        with _COOLDOWN_LOCK:
            had_cd = bool(_COOLDOWN_UNTIL)
            _COOLDOWN_UNTIL.clear()
        if had_cd:
            left = max(MIN_ATTEMPT_SECONDS, deadline - time.monotonic())
            return await generate_with_failover(
                primary_spec, system, user, temperature=temperature, max_tokens=max_tokens,
                task_hint=task_hint, purpose=purpose, _retry_after_clear=True,
                total_timeout=left,
            )
    raise RuntimeError("All providers in failover chain failed: " + " | ".join(failures))


async def test_all_providers() -> list[dict[str, Any]]:
    """Ping Gemini, Groq, OpenRouter, and Local Ollama and report real status."""
    s = load_settings()
    targets = [
        ("gemini", s.get("gemini_model", "gemini-2.5-flash")),
        ("groq", s.get("groq_model", "openai/gpt-oss-120b")),
        ("openrouter", s.get("openrouter_model", "openrouter/free")),
        ("ollama", s.get("local_fallback_1", "qwen2.5-coder:3b")),
        ("ollama", s.get("local_fallback_2", "qwen3.5:4b")),
    ]
    results: list[dict[str, Any]] = []
    for prov, model in targets:
        spec = f"{prov}:{model}"
        t0 = time.perf_counter()
        try:
            if prov == "ollama":
                ollama_url = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
                async with httpx.AsyncClient(timeout=6.0) as client:
                    r = await client.get(f"{ollama_url}/api/tags")
                    r.raise_for_status()
                    names = [m.get("name", "") for m in r.json().get("models", [])]
                ok = model in names or any(n.startswith(model) for n in names)
                status = "Connected" if ok else f"Model '{model}' not pulled"
                results.append({"provider": prov, "model": model, "ok": ok, "status": status, "latency_ms": round((time.perf_counter() - t0) * 1000, 1)})
            else:
                txt, _ = await _call_single(
                    spec, HEALTH_PING_SYSTEM, HEALTH_PING_USER, max_tokens=32, purpose="health",
                )
                results.append({"provider": prov, "model": model, "ok": True, "status": f"Connected ({txt[:30]})", "latency_ms": round((time.perf_counter() - t0) * 1000, 1)})
        except Exception as exc:
            results.append({"provider": prov, "model": model, "ok": False, "status": str(exc), "latency_ms": round((time.perf_counter() - t0) * 1000, 1)})
    return results
