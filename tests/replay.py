"""Replay a night file (grader format) against a running service.

Usage:  python tests/replay.py <night.json> [base_url] [--session-suffix X]

Deliveries of wave "seq" are sent one at a time; consecutive deliveries of an
"ooo" wave (same block) are sent concurrently with a small stagger, like the
grader does. Every graded field is compared (explanation is not graded).
"""
import asyncio
import json
import sys
import time

import httpx

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts", "error")


def compare(expected_status, expected, got_status, got):
    problems = []
    if expected_status != got_status:
        problems.append(f"status {got_status} != {expected_status}")
    for k in GRADED:
        if k not in expected:
            continue
        if k == "facts":
            ef, gf = expected.get("facts") or {}, (got or {}).get("facts") or {}
            for name, val in ef.items():
                if name not in gf or gf[name] != val or type(gf[name]) is not type(val):
                    problems.append(f"facts[{name}] {gf.get(name, '<absent>')!r} != {val!r}")
            continue
        if (got or {}).get(k) != expected[k]:
            problems.append(f"{k}: {(got or {}).get(k)!r} != {expected[k]!r}")
    return problems


async def send(client, base, ev, raw=None):
    data = raw if raw is not None else json.dumps(ev)
    r = await client.post(base + "/decide", content=data, headers={"content-type": "application/json"})
    try:
        body = r.json()
    except Exception:
        body = {"_raw": r.text}
    return r.status_code, body


async def replay(path, base="http://127.0.0.1:7860", suffix=None, verbose=True):
    night = json.load(open(path, encoding="utf-8"))
    deliveries = night["deliveries"]
    if suffix:
        for d in deliveries:
            if "session_id" in d.get("event", {}):
                d["event"]["session_id"] += suffix
    fails = 0
    checks = 0
    async with httpx.AsyncClient(timeout=10) as client:
        i = 0
        while i < len(deliveries):
            d = deliveries[i]
            if d.get("wave", "seq") == "seq":
                group = [d]
                i += 1
            else:
                block = d.get("block")
                group = []
                while i < len(deliveries) and deliveries[i].get("wave") == d["wave"] \
                        and deliveries[i].get("block") == block:
                    group.append(deliveries[i])
                    i += 1

            async def one(k, dd):
                await asyncio.sleep(0.03 * k + dd.get("delay", 0))
                t0 = time.time()
                st, body = await send(client, base, dd.get("event"), dd.get("raw"))
                return dd, st, body, time.time() - t0

            results = await asyncio.gather(*[one(k, dd) for k, dd in enumerate(group)])
            for dd, st, body, dt in results:
                checks += 1
                probs = compare(dd["status"], dd["body"], st, body)
                seq = (dd.get("event") or {}).get("seq")
                if dt > 7.5:
                    probs.append(f"SLOW {dt:.1f}s")
                if probs:
                    fails += 1
                    print(f"  FAIL seq={seq} type={(dd.get('event') or {}).get('type')} ({dt:.2f}s): " + "; ".join(probs))
                    if verbose:
                        print(f"     got: {json.dumps(body)[:400]}")
                elif verbose:
                    print(f"  ok   seq={seq} {(dd.get('event') or {}).get('type')} ({dt:.2f}s) "
                          f"{body.get('decision', body.get('error'))}")
    print(f"{path}: {checks - fails}/{checks} deliveries fully correct")
    return fails


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    suffix = None
    if "--session-suffix" in sys.argv:
        suffix = sys.argv[sys.argv.index("--session-suffix") + 1]
        args.remove(suffix)
    base = args[1] if len(args) > 1 else "http://127.0.0.1:7860"
    sys.exit(1 if asyncio.run(replay(args[0], base, suffix)) else 0)
