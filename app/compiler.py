"""Turns a spoken ruleset into exact compiled rules.

* The OUTCOME of a rule (decision / reason / freeze / stop) uses fixed words,
  so it is read with regular expressions (deterministic, no AI needed).
* The CONDITION is translated by an LLM (Gemini free tier, Groq as backup),
  then validated against the keyword table and the text itself.
* Every rule text is compiled once and cached, so the same text always
  compiles to the same rule.
* Compilation starts the moment a ruleset arrives (even out of order), and the
  ACK never waits for it.
"""
import asyncio
import json
import os
import re
import time

from . import llm
from .keywords import (AGE_BANDS, ALIASES, ALL_KEYWORDS, DECISIONS, ENTRY_MODES,
                       EVENT_TYPES, OPS, RAILS, REASONS, SEGMENTS, VERDICTS)
from .prompt import FEW_SHOT, SYSTEM_PROMPT

ENUM_STRINGS = set(AGE_BANDS) | set(ENTRY_MODES) | set(EVENT_TYPES) | set(RAILS) | set(SEGMENTS) | set(VERDICTS)
CACHE_FILE = os.environ.get("COMPILE_CACHE_FILE", "")


class Rule:
    __slots__ = ("id", "priority", "enabled", "when", "decision", "reason", "freeze", "stop", "source")

    def __init__(self, meta, compiled):
        self.id = meta.get("id")
        self.priority = meta.get("priority", 0)
        self.enabled = meta.get("enabled", True) is True
        c = compiled or {}
        self.when = c.get("when")
        self.decision = c.get("decision", "APPROVE")
        self.reason = c.get("reason", "NONE")
        self.freeze = bool(c.get("freeze", False))
        self.stop = bool(c.get("stop", False))
        self.source = c.get("source")


# ---------------------------------------------------------------- outcome (regex)
_DECISION_PATTERNS = {
    "DECLINE": re.compile(r"\bdeclin(e|ed|es|ing)\b", re.I),
    "HOLD": re.compile(r"\b(hold|holds|held|holding)\b", re.I),
    "APPROVE": re.compile(r"\bapprov(e|ed|es|ing|al)\b", re.I),
}
_REASON_PATTERNS = {
    "ACCOUNT_TAKEOVER": re.compile(r"account[\s-]+takeover", re.I),
    "MULE_ACTIVITY": re.compile(r"\bmule\s+activit", re.I),
    "SOCIAL_ENGINEERING_SCAM": re.compile(r"social[\s-]+engineering", re.I),
    "CARD_TESTING": re.compile(r"\bcard[\s-]+testing\b", re.I),
    "DORMANT_REACTIVATION": re.compile(r"dormant[\s-]+reactivation", re.I),
    "NONE": re.compile(r"\bno\s+fraud\s+reason\b", re.I),
}
_STOP_RE = re.compile(r"\b(don['’]?t|do\s+not|doesn['’]?t|no\s+need\s+to|never|not)\s+(check|evaluat|look\s+at)\w*\s+(any\s+)?(further|more|other|later|remaining)", re.I)
_STOP_RE2 = re.compile(r"\bno\s+(further|more|later)\s+rules?\b", re.I)
_CONT_RE = re.compile(r"\b(keep|continue|carry\s+on)\s+(checking|evaluating|with)", re.I)
_FREEZE_RE = re.compile(r"\bfreez(e|es|ing)\b", re.I)


def _strip_quotes(text):
    return re.sub(r'"[^"]*"|“[^”]*”', '""', text)


def regex_outcome(text):
    """Best-effort deterministic outcome. Returns dict with keys that were unambiguous."""
    t = _strip_quotes(text)
    out = {}
    found = [d for d, p in _DECISION_PATTERNS.items() if p.search(t)]
    if len(found) == 1:
        out["decision"] = found[0]
    reasons = [r for r, p in _REASON_PATTERNS.items() if p.search(t)]
    if len(reasons) == 1:
        out["reason"] = reasons[0]
    out["freeze"] = bool(_FREEZE_RE.search(t))
    stop = bool(_STOP_RE.search(t) or _STOP_RE2.search(t))
    cont = bool(_CONT_RE.search(t))
    if stop != cont:
        out["stop"] = stop
    return out


# ---------------------------------------------------------------- validation
class BadCompile(Exception):
    pass


_NUM_RE = re.compile(r"-?\d+")


def _text_numbers(text):
    return {int(m.group()) for m in _NUM_RE.finditer(text)}


def _text_strings(text):
    return set(re.findall(r'"([^"]*)"', text)) | set(re.findall(r"“([^”]*)”", text))


def _norm_value(v):
    if type(v) is float and v.is_integer():
        return int(v)
    if type(v) is list:
        return [_norm_value(x) for x in v]
    return v


def clean_condition(cond, text, nums, strs, depth=0):
    if depth > 12 or type(cond) is not dict:
        raise BadCompile("condition must be an object")
    keys = set(cond)
    if keys == {"all"} or keys == {"any"}:
        k = next(iter(keys))
        if type(cond[k]) is not list:
            raise BadCompile(f"'{k}' must be a list")
        return {k: [clean_condition(c, text, nums, strs, depth + 1) for c in cond[k]]}
    if keys == {"not"}:
        return {"not": clean_condition(cond["not"], text, nums, strs, depth + 1)}
    if "fact" not in cond or "op" not in cond:
        raise BadCompile(f"bad leaf {json.dumps(cond)}")
    fact, op = cond["fact"], cond["op"]
    value = _norm_value(cond.get("value"))
    if op not in OPS:
        raise BadCompile(f"unknown op {op}")
    if not isinstance(fact, str):
        raise BadCompile("fact must be a string")
    fact = ALIASES.get(fact, fact)
    if fact.startswith("unknown.") and ("f." + fact[8:]) in ALL_KEYWORDS:
        fact = "f." + fact[8:]          # model hesitated on a feature that does exist
    elif fact.startswith("unknown.") and fact[8:] in ALL_KEYWORDS:
        fact = fact[8:]
    if fact not in ALL_KEYWORDS and not fact.startswith("unknown"):
        raise BadCompile(f"fact '{fact}' is not in the keyword table; use the exact keyword or 'unknown.<what>'")
    if op != "is_missing":
        vals = value if type(value) is list else [value]
        for v in vals:
            if type(v) is int and v not in nums:
                raise BadCompile(f"number {v} does not appear in the rule text")
            if type(v) is str and v not in strs and v not in ENUM_STRINGS:
                raise BadCompile(f"string value \"{v}\" is not quoted in the text nor a published enum value")
        if op in ("in", "not_in", "contains_any") and type(value) is not list:
            raise BadCompile(f"op {op} needs a list value")
    else:
        value = None
    return {"fact": fact, "op": op, "value": value}


def validate(raw, text):
    if type(raw) is not dict:
        raise BadCompile("output must be a JSON object")
    if "when" not in raw:
        raise BadCompile("missing 'when'")
    nums = _text_numbers(text)
    strs = _text_strings(text)
    when = clean_condition(raw["when"], text, nums, strs)
    out = {"when": when,
           "decision": raw.get("decision"), "reason": raw.get("reason"),
           "freeze": raw.get("freeze") is True, "stop": raw.get("stop") is True}
    rx = regex_outcome(text)
    out.update(rx)          # fixed outcome words win over the model
    if out["decision"] not in DECISIONS:
        raise BadCompile("bad decision")
    if out["reason"] not in REASONS:
        raise BadCompile("bad reason")
    if out["decision"] != "DECLINE":
        out["freeze"] = False
    return out


# ---------------------------------------------------------------- compile one text
_text_tasks = {}       # rule text -> asyncio.Task
_disk_cache = {}


def _load_disk_cache():
    if CACHE_FILE and os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                _disk_cache.update(json.load(f))
        except Exception:
            pass


def _save_disk_cache():
    if not CACHE_FILE:
        return
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(_disk_cache, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


_load_disk_cache()


def build_messages(text, error=None, previous=None):
    shots = []
    for t, ans in FEW_SHOT:
        shots.append(("user", f"RULE TEXT:\n{t}"))
        shots.append(("assistant", json.dumps(ans, ensure_ascii=False)))
    shots.append(("user", f"RULE TEXT:\n{text}"))
    if error:
        shots.append(("assistant", previous or "{}"))
        shots.append(("user", f"That output is invalid: {error}. Fix it and output the corrected JSON only."))
    return shots


COMPILE_GIVE_UP_S = float(os.environ.get("COMPILE_GIVE_UP_S", "90"))


async def _compile_text(text):
    if text in _disk_cache:
        return _disk_cache[text]
    t0 = time.time()
    error = previous = None
    last_exc = None
    bad_outputs = 0
    while time.time() - t0 < COMPILE_GIVE_UP_S and bad_outputs < 3:
        try:
            raw_text, source = await llm.complete(SYSTEM_PROMPT, build_messages(text, error, previous))
        except Exception as exc:          # every model busy / failing: back off, try again
            last_exc = exc
            print(f"[compile] providers failed ({exc}); retrying", flush=True)
            await asyncio.sleep(2.0)
            continue
        try:
            raw = llm.parse_json(raw_text)
            out = validate(raw, text)
            out["source"] = f"{source} ({time.time() - t0:.1f}s)"
            _disk_cache[text] = out
            _save_disk_cache()
            return out
        except (BadCompile, ValueError) as exc:
            bad_outputs += 1
            error, previous, last_exc = str(exc), raw_text, exc
            print(f"[compile] invalid output from {source}: {exc}", flush=True)
    fb = fallback_compile(text)
    print(f"[compile] LLM FAILED for text: {text[:100]}... -> {last_exc}; fallback={'yes' if fb else 'no'}",
          flush=True)
    return fb


_fallback_memo = {}


def _fallback_cached(text):
    if text not in _fallback_memo:
        _fallback_memo[text] = fallback_compile(text)
    return _fallback_memo[text]


def fallback_compile(text):
    """Deterministic parser used when no LLM could compile the text."""
    try:
        from .fallback_parser import parse_rule
        out = parse_rule(text)
        if out is not None:
            out = validate(out, text)
            out["source"] = "deterministic-fallback"
        return out
    except Exception as exc:
        print(f"[compile] fallback parser error: {exc}", flush=True)
        return None


def compile_text(text):
    task = _text_tasks.get(text)
    if task is None or (task.done() and task.result() is None):
        task = asyncio.ensure_future(_compile_text(text))
        _text_tasks[text] = task
    return task


# ---------------------------------------------------------------- rulesets
class RulesetHandle:
    def __init__(self, ruleset):
        self.default = dict(ruleset.get("default") or {"decision": "APPROVE", "reason": "NONE"})
        self.metas = []
        self.tasks = []
        self.texts = []
        for r in ruleset.get("rules") or []:
            if type(r) is not dict:
                continue
            self.metas.append(r)
            text = r.get("text")
            self.texts.append(text)
            if r.get("enabled") is True and isinstance(text, str):
                self.tasks.append(compile_text(text))
            else:
                self.tasks.append(None)         # disabled: skipped completely
        self._final = None

    async def resolve(self, budget):
        if self._final is not None:
            return self._final
        live = [t for t in self.tasks if t is not None and not t.done()]
        if live:
            await asyncio.wait(live, timeout=budget)
        rules = []
        complete = True
        for meta, task, text in zip(self.metas, self.tasks, self.texts):
            if task is None:
                rules.append(Rule(meta, None))
            elif task.done():
                rules.append(Rule(meta, task.result()))
            else:
                complete = False            # LLM still busy: use the deterministic parse for now
                rules.append(Rule(meta, _fallback_cached(text)))
        result = (self.default, rules)
        if complete:
            self._final = result
        return result


_handles = {}


def prepare(ruleset):
    """Start compiling a ruleset now (idempotent). Returns its handle."""
    key = json.dumps(ruleset, sort_keys=True, ensure_ascii=False)
    h = _handles.get(key)
    if h is None:
        h = RulesetHandle(ruleset if type(ruleset) is dict else {})
        _handles[key] = h
    return h
