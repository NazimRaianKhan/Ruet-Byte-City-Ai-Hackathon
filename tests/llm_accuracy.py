"""Measure the live rule compiler against tests/llm_cases.py.

Usage (keys from .env):  python -m tests.llm_accuracy [model_override]
"""
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import compiler, llm  # noqa: E402
from tests.llm_cases import CASES  # noqa: E402


from tests.llm_accuracy_lib import norm, same  # noqa: E402


async def main():
    if len(sys.argv) > 1:          # e.g. groq:openai/gpt-oss-120b  (comma-separated list allowed)
        llm.POOL[:] = [llm.Model(*x.strip().split(":", 1)) for x in sys.argv[1].split(",")]
    compiler._disk_cache.clear()
    t0 = time.time()
    results = await asyncio.gather(*compiler.compile_texts([t for t, _ in CASES]))
    ok = 0
    for (text, exp), got in zip(CASES, results):
        if exp is None:
            ok += got is not None
            print(f"[{'ok ' if got else 'ERR'}] (any) {text[:70]}  -> {json.dumps(got and got['when'])[:150]}")
            continue
        good = same(got, exp)
        ok += good
        if not good:
            print(f"[BAD] {text[:110]}\n      got: {json.dumps(got, ensure_ascii=False)[:400]}\n      exp: {json.dumps(exp, ensure_ascii=False)[:400]}")
        else:
            print(f"[ok ] {got.get('source')}  {text[:70]}")
    fb = sum(1 for r in results if r and r.get("source") == "deterministic-fallback")
    print(f"(answers that came from the deterministic fallback instead of an LLM: {fb})")
    print(f"\n{ok}/{len(CASES)} correct in {time.time() - t0:.1f}s")


asyncio.run(main())
