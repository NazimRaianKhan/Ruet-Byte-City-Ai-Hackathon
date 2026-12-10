"""Shared comparison helpers."""
import json


def norm(c):
    if c is None:
        return None
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        return {k: sorted((norm(x) for x in c[k]), key=lambda x: json.dumps(x, sort_keys=True))}
    if "not" in c:
        return {"not": norm(c["not"])}
    f = c["fact"]
    if f.startswith("unknown"):
        f = "unknown"
    v = None if c["op"] == "is_missing" else c.get("value")
    return {"fact": f, "op": c["op"], "value": v}


def same(got, exp):
    if got is None:
        return False
    keys = ("decision", "reason", "freeze", "stop")
    return norm(got["when"]) == norm(exp["when"]) and all(got[k] == exp[k] for k in keys)


