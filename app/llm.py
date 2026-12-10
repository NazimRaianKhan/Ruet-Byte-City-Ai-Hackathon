"""Free-tier LLM pool (Google Gemini + Groq) with rate-aware scheduling.

Every model has its own free quota bucket, so the pool spreads calls over
several models. A model that answers 429 (rate limit) or 503 (overloaded)
rests for a while; a slow model is "hedged" by starting the next one in
parallel. The first answer wins.
"""
import asyncio
import os
import re
import time
from collections import deque

import httpx

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GROQ_KEY = os.environ.get("GROQ_API_KEY", "").strip()
DEFAULT_POOL = ("gemini:gemini-3.5-flash,gemini:gemini-3.6-flash,groq:openai/gpt-oss-120b,"
                "gemini:gemini-3-flash-preview,gemini:gemini-3.5-flash-lite,"
                "groq:qwen/qwen3.8-27b,groq:openai/gpt-oss-20b")
POOL_SPEC = os.environ.get("LLM_POOL", DEFAULT_POOL)
HEDGE_S = float(os.environ.get("LLM_HEDGE_S", "3.5"))
REQUEST_TIMEOUT_S = float(os.environ.get("LLM_TIMEOUT_S", "15"))
GEMINI_RPM = int(os.environ.get("GEMINI_RPM", "8"))
GROQ_RPM = int(os.environ.get("GROQ_RPM", "2"))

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
    end = text.rfind("}")
    if start < 0 or end < 0:
        import json as _j
        raise ValueError("no JSON object in model output")
    import json as _j
    return _j.loads(text[start:end + 1])


class RateLimited(RuntimeError):
    pass


async def _gemini(model, system, messages):
    contents = [{"role": "model" if r == "assistant" else "user", "parts": [{"text": t}]}
                for r, t in messages]
    gen = {"temperature": 0, "responseMimeType": "application/json", "maxOutputTokens": 4096}
    if model.startswith("gemini-3"):
        gen["thinkingConfig"] = {"thinkingLevel": "low"}
    body = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
            "generationConfig": gen}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    r = await client().post(url, params={"key": GEMINI_KEY}, json=body)
    if r.status_code in (429, 503, 500, 502, 504):
        raise RateLimited(f"gemini {model} HTTP {r.status_code}")
    if r.status_code != 200:
        raise RuntimeError(f"gemini {model} HTTP {r.status_code}: {r.text[:200]}")
    data = r.json()
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


async def _groq(model, system, messages):
    msgs = [{"role": "system", "content": system}] + [{"role": r, "content": t} for r, t in messages]
    body = {"model": model, "messages": msgs, "temperature": 0,
            "response_format": {"type": "json_object"}, "max_completion_tokens": 3000}
    if "gpt-oss" in model:
        body["reasoning_effort"] = "low"
    if "qwen" in model:
        body["reasoning_effort"] = "none"
    r = await client().post("https://api.groq.com/openai/v1/chat/completions",
                            headers={"Authorization": f"Bearer {GROQ_KEY}"}, json=body)
    if r.status_code in (429, 503, 500, 502, 504):
        raise RateLimited(f"groq {model} HTTP {r.status_code}")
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
    """Best model (pool order = quality order) that still has free capacity."""
    now = time.monotonic()
    cands = [m for m in POOL if m.name not in exclude]
    for m in cands:
        if m.free(now) > 0:
            return m
    # everything saturated: least-recently-cooled model that is not disabled
    live = [m for m in cands if not m.disabled]
    if not live:
        return None
    return min(live, key=lambda m: max(m.cooldown_until, m.recent[0] + 60 if m.recent else 0))


async def _call(m, system, messages):
    m.recent.append(time.monotonic())
    try:
        return await m.fn(m.model, system, messages)
    except RateLimited:
        m.cooldown_until = time.monotonic() + 30
        raise
    except httpx.TimeoutException:
        m.cooldown_until = time.monotonic() + 10
        raise
    except RuntimeError as exc:
        if "HTTP 404" in str(exc) or "HTTP 400" in str(exc) and "API key" in str(exc):
            m.disabled = True
        raise


async def complete(system, messages, deadline_s=20.0):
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
        running[asyncio.ensure_future(_call(m, system, messages))] = m.name
        return True

    start_next()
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
