"""Free-tier LLM clients (Google Gemini + Groq) with hedged fail-over.

complete() tries providers in order; if the current one is slow (HEDGE_S) or
fails (rate limit, outage), the next one is started in parallel. The first
valid answer wins.
"""
import asyncio
import json
import os
import re

import httpx

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GROQ_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GEMINI_MODELS = [m.strip() for m in os.environ.get(
    "GEMINI_MODELS", "gemini-3.5-flash,gemini-2.5-flash,gemini-3.5-flash-lite").split(",") if m.strip()]
GROQ_MODELS = [m.strip() for m in os.environ.get(
    "GROQ_MODELS", "openai/gpt-oss-120b").split(",") if m.strip()]
HEDGE_S = float(os.environ.get("LLM_HEDGE_S", "3.0"))
REQUEST_TIMEOUT_S = float(os.environ.get("LLM_TIMEOUT_S", "12"))

_client = None


def client():
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S,
                                    limits=httpx.Limits(max_connections=50))
    return _client


def parse_json(text):
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("no JSON object in model output")
    return json.loads(text[start:end + 1])


async def _gemini(model, system, messages):
    contents = [{"role": "model" if r == "assistant" else "user", "parts": [{"text": t}]}
                for r, t in messages]
    gen = {"temperature": 0, "responseMimeType": "application/json", "maxOutputTokens": 4096}
    if model.startswith("gemini-2.5"):
        gen["thinkingConfig"] = {"thinkingBudget": 0 if "lite" in model else 512}
    elif model.startswith("gemini-3"):
        gen["thinkingConfig"] = {"thinkingLevel": "low"}
    body = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
            "generationConfig": gen}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    r = await client().post(url, params={"key": GEMINI_KEY}, json=body)
    if r.status_code != 200:
        raise RuntimeError(f"gemini {model} HTTP {r.status_code}: {r.text[:200]}")
    data = r.json()
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


async def _groq(model, system, messages):
    msgs = [{"role": "system", "content": system}] + [{"role": r, "content": t} for r, t in messages]
    body = {"model": model, "messages": msgs, "temperature": 0,
            "response_format": {"type": "json_object"}, "max_completion_tokens": 4096}
    if "gpt-oss" in model:
        body["reasoning_effort"] = "low"
    r = await client().post("https://api.groq.com/openai/v1/chat/completions",
                            headers={"Authorization": f"Bearer {GROQ_KEY}"}, json=body)
    if r.status_code != 200:
        raise RuntimeError(f"groq {model} HTTP {r.status_code}: {r.text[:200]}")
    return r.json()["choices"][0]["message"]["content"]


def providers():
    out = []
    if GEMINI_KEY:
        out += [(f"gemini:{m}", _gemini, m) for m in GEMINI_MODELS[:1]]
    if GROQ_KEY:
        out += [(f"groq:{m}", _groq, m) for m in GROQ_MODELS[:1]]
    if GEMINI_KEY:
        out += [(f"gemini:{m}", _gemini, m) for m in GEMINI_MODELS[1:]]
    if GROQ_KEY:
        out += [(f"groq:{m}", _groq, m) for m in GROQ_MODELS[1:]]
    return out


async def complete(system, messages):
    """Return (text, provider_name). Raises RuntimeError if every provider fails."""
    chain = providers()
    if not chain:
        raise RuntimeError("no LLM API key configured")
    errors = []
    running = {}
    idx = 0

    def start_next():
        nonlocal idx
        if idx < len(chain):
            name, fn, model = chain[idx]
            idx += 1
            running[asyncio.ensure_future(fn(model, system, messages))] = name
            return True
        return False

    start_next()
    try:
        while running:
            done, _ = await asyncio.wait(list(running), timeout=HEDGE_S,
                                         return_when=asyncio.FIRST_COMPLETED)
            if not done:                 # slow: hedge with the next provider
                start_next()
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
                if not running:
                    start_next()
        raise RuntimeError("; ".join(errors) or "all providers failed")
    finally:
        for task in running:
            task.cancel()
