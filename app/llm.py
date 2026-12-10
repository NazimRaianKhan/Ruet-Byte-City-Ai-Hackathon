"""Free-tier LLM pool (Google Gemini + Groq) with rate-aware scheduling.

Every model has its own free quota bucket, so the pool spreads calls over
several models. A model that answers 429 (rate limit) or 503 (overloaded)
rests for a while; a slow model is "hedged" by starting the next one in
parallel. The first answer wins.
"""
import asyncio
import json
import os
import re
import time
from collections import deque

import httpx

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GROQ_KEY = os.environ.get("GROQ_API_KEY", "").strip()
# Groq first (1000 requests/day per model); Gemini free tier is only ~20 requests/day per model.
# The last three only add spare quota: they are asked only when every model before them is busy.
DEFAULT_POOL = ("groq:openai/gpt-oss-120b,gemini:gemini-3.5-flash,groq:qwen/qwen3.8-27b,"
                "gemini:gemini-3-flash-preview,gemini:gemini-3.5-flash-lite,gemini:gemini-3.6-flash,"
                "groq:openai/gpt-oss-20b,gemini:gemini-3.8-flash,gemini:gemini-3.7-flash,"
                "gemini:gemini-3.1-flash-lite")
POOL_SPEC = os.environ.get("LLM_POOL", DEFAULT_POOL)
HEDGE_S = float(os.environ.get("LLM_HEDGE_S", "4"))
REQUEST_TIMEOUT_S = float(os.environ.get("LLM_TIMEOUT_S", "25"))
GEMINI_RPM = int(os.environ.get("GEMINI_RPM", "5"))
GROQ_RPM = int(os.environ.get("GROQ_RPM", "1"))       # Groq free tier: 8000 tokens/min per model
GROQ_TPM = int(os.environ.get("GROQ_TPM", "8000"))

_client = None


def client():
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S,
                                    limits=httpx.Limits(max_connections=60))
    return _client


def parse_json(text):
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in model output")
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError as exc:
        raise ValueError(f"bad JSON: {exc}") from None
    return obj


class RateLimited(RuntimeError):
    def __init__(self, msg, cooldown=30.0):
        super().__init__(msg)
        self.cooldown = cooldown


def _rate_cooldown(r):
    """Seconds to rest after a 429/5xx: long for a used-up daily quota, else retry-after or 30 s."""
    body = r.text[:2000]
    if r.status_code == 429 and ("PerDay" in body or "per day" in body.lower() or "(RPD)" in body):
        return 3600.0
    try:
        return min(300.0, max(5.0, float(r.headers.get("retry-after", "30"))))
    except ValueError:
        return 30.0


def _approx_tokens(system, messages):
    return (len(system) + sum(len(t) for _, t in messages)) // 3 + 50


async def _gemini(model, system, messages, max_out=2000):
    contents = [{"role": "model" if r == "assistant" else "user", "parts": [{"text": t}]}
                for r, t in messages]
    gen = {"temperature": 0, "responseMimeType": "application/json", "maxOutputTokens": max_out + 2000}
    if model.startswith("gemini-3"):
        gen["thinkingConfig"] = {"thinkingLevel": "low"}
    body = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
            "generationConfig": gen}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    r = await client().post(url, params={"key": GEMINI_KEY}, json=body)
    if r.status_code in (429, 503, 500, 502, 504):
        raise RateLimited(f"gemini {model} HTTP {r.status_code}", _rate_cooldown(r))
    if r.status_code != 200:
        raise RuntimeError(f"gemini {model} HTTP {r.status_code}: {r.text[:200]}")
    data = r.json()
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


async def _groq(model, system, messages, max_out=2000):
    msgs = [{"role": "system", "content": system}] + [{"role": r, "content": t} for r, t in messages]
    # Groq rejects a request whose prompt + max_completion_tokens exceeds the per-minute token limit
    room = GROQ_TPM - _approx_tokens(system, messages) - 200
    body = {"model": model, "messages": msgs, "temperature": 0,
            "response_format": {"type": "json_object"}, "max_completion_tokens": max(600, min(max_out, room))}
    if "gpt-oss" in model:
        body["reasoning_effort"] = "low"
    if "qwen" in model:
        body["reasoning_effort"] = "none"
    r = await client().post("https://api.groq.com/openai/v1/chat/completions",
                            headers={"Authorization": f"Bearer {GROQ_KEY}"}, json=body)
    if r.status_code in (413, 429, 503, 500, 502, 504):
        raise RateLimited(f"groq {model} HTTP {r.status_code}", _rate_cooldown(r))
    if r.status_code != 200:
        raise RuntimeError(f"groq {model} HTTP {r.status_code}: {r.text[:200]}")
    return r.json()["choices"][0]["message"]["content"]


class Model:
    def __init__(self, provider, model):
        self.name = f"{provider}:{model}"
        self.fn = _gemini if provider == "gemini" else _groq
        self.model = model
        self.rpm = GEMINI_RPM if provider == "gemini" else GROQ_RPM
        self.recent = deque()
        self.cooldown_until = 0.0
        self.disabled = False

    def free(self, now):
        while self.recent and now - self.recent[0] > 60:
            self.recent.popleft()
        if self.disabled or now < self.cooldown_until:
            return 0
        return self.rpm - len(self.recent)


def _build_pool():
    pool = []
    for item in POOL_SPEC.split(","):
        item = item.strip()
        if ":" not in item:
            continue
        prov, model = item.split(":", 1)
        if prov == "gemini" and GEMINI_KEY or prov == "groq" and GROQ_KEY:
            pool.append(Model(prov, model))
    return pool


POOL = _build_pool()


def _pick(exclude):
    """Best model (pool order = preference order) that has free capacity right now, else None."""
    now = time.monotonic()
    for m in POOL:
        if m.name not in exclude and m.free(now) > 0:
            return m
    return None


def alive():
    """True while at least one model can still answer (not disabled by a bad key or model name)."""
    return any(not m.disabled for m in POOL)


def next_free_in():
    """Seconds until some model has capacity again (for callers that must wait)."""
    now = time.monotonic()
    waits = []
    for m in POOL:
        if m.disabled:
            continue
        if m.free(now) > 0:
            return 0.0
        t = max(m.cooldown_until, (m.recent[0] + 60) if len(m.recent) >= m.rpm and m.recent else 0)
        waits.append(max(0.0, t - now))
    return min(waits) if waits else 60.0


async def _call(m, system, messages, max_out):
    try:
        return await m.fn(m.model, system, messages, max_out)
    except RateLimited as exc:
        m.cooldown_until = time.monotonic() + exc.cooldown
        print(f"[llm] {m.name} resting {exc.cooldown:.0f}s ({exc})", flush=True)
        raise
    except httpx.TimeoutException:
        m.cooldown_until = time.monotonic() + 10
        raise
    except RuntimeError as exc:
        msg = str(exc)
        if "HTTP 404" in msg or "HTTP 401" in msg or "HTTP 403" in msg or ("HTTP 400" in msg and "API key" in msg):
            m.disabled = True                       # wrong model name or rejected key: stop asking it
        raise


async def complete(system, messages, deadline_s=45.0, max_out=2000):
    """Return (text, model_name). Raises RuntimeError if nothing answers in time."""
    if not POOL:
        raise RuntimeError("no LLM API key configured")
    loop = asyncio.get_running_loop()
    end = loop.time() + deadline_s
    tried, errors, running = set(), [], {}

    def start_next():
        m = _pick(tried)
        if m is None:
            return False
        tried.add(m.name)
        m.recent.append(time.monotonic())          # reserve now, so parallel callers pick another model
        running[asyncio.ensure_future(_call(m, system, messages, max_out))] = m.name
        return True

    if not start_next():
        raise RuntimeError("every model is resting")
    try:
        while running:
            left = end - loop.time()
            if left <= 0:
                break
            done, _ = await asyncio.wait(list(running), timeout=min(HEDGE_S, left),
                                         return_when=asyncio.FIRST_COMPLETED)
            if not done:
                start_next()                       # slow: hedge with another model
                continue
            for task in done:
                name = running.pop(task)
                try:
                    text = task.result()
                    if text and text.strip():
                        return text, name
                    errors.append(f"{name}: empty")
                except Exception as exc:
                    errors.append(f"{name}: {exc}")
            if not running and not start_next():
                break
        raise RuntimeError("; ".join(errors) or "no model answered in time")
    finally:
        for task in running:
            task.cancel()
