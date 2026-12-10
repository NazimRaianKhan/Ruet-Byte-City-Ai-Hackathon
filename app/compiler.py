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
from .prompt import EXAMPLE_ANSWER, EXAMPLE_TEXTS, SYSTEM_PROMPT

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
        items = [clean_condition(c, text, nums, strs, depth + 1) for c in cond[k]]
        return items[0] if len(items) == 1 else {k: items}      # all[X] and any[X] both mean X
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
    elif fact.startswith("unknown."):
        same_tail = [k for k in ALL_KEYWORDS if k.endswith("." + fact[8:])]
        if len(same_tail) == 1:
            fact = same_tail[0]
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


_WIN_RE = re.compile(r"^f\..*_(\d+)m(?:_inc)?$")


def _leaves(c):
    if "fact" in c:
        yield c
        return
    for k in ("all", "any"):
        for x in c.get(k, []):
            yield from _leaves(x)
    if "not" in c:
        yield from _leaves(c["not"])


def _bad_window(fact, nums):
    m = _WIN_RE.match(fact)
    return m is not None and int(m.group(1)) not in nums


def _repair(when, text, nums, strs):
    """Second opinion from the deterministic parser for leaves the model was unsure or wrong about:
    an 'unknown.*' fact, or a feature whose window (e.g. _15m) the text never mentions."""
    fb_leaves = None
    for leaf in _leaves(when):
        fact = leaf["fact"]
        wrong_window = _bad_window(fact, nums)
        if not (fact.startswith("unknown") or wrong_window):
            continue
        if fb_leaves is None:
            try:
                from .fallback_parser import parse_rule
                fb = parse_rule(text)
                fb_leaves = list(_leaves(clean_condition(fb["when"], text, nums, strs))) if fb else []
            except Exception:
                fb_leaves = []
        key = json.dumps([leaf["op"], leaf["value"]])
        cands = {l["fact"] for l in fb_leaves
                 if json.dumps([l["op"], l["value"]]) == key and not l["fact"].startswith("unknown")
                 and not _bad_window(l["fact"], nums)}
        if len(cands) == 1:
            leaf["fact"] = cands.pop()
        elif wrong_window:
            raise BadCompile(f"fact {fact} has a window the text never mentions; use the feature whose window "
                             f"matches the text exactly, or unknown.<what> if none exists")


def validate(raw, text):
    if type(raw) is not dict:
        raise BadCompile("output must be a JSON object")
    if "when" not in raw:
        raise BadCompile("missing 'when'")
    nums = _text_numbers(text)
    strs = _text_strings(text)
    when = clean_condition(raw["when"], text, nums, strs)
    _repair(when, text, nums, strs)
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
_text_tasks = {}       # rule text -> asyncio.Future with its compiled rule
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


BATCH_MAX = int(os.environ.get("COMPILE_BATCH_MAX", "4"))
COMPILE_GIVE_UP_S = float(os.environ.get("COMPILE_GIVE_UP_S", "240"))


def _numbered(texts):
    return "RULE TEXTS:\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(texts, 1))


def build_messages(texts, error=None, previous=None):
    """Chat turns: one worked example, then the numbered texts (plus the last mistakes on a retry)."""
    msgs = [("user", _numbered(EXAMPLE_TEXTS)),
            ("assistant", json.dumps(EXAMPLE_ANSWER, ensure_ascii=False)),
            ("user", _numbered(texts))]
    if error:
        msgs.append(("assistant", previous or "{}"))
        msgs.append(("user", f"That output is invalid: {error}. Output the corrected JSON for all "
                             f"{len(texts)} rule(s) only."))
    return msgs


def _items(raw, n):
    """Model output -> list of n rule objects (None where one is missing)."""
    rules = raw.get("rules") if type(raw) is dict else raw
    if type(rules) is not list:
        if n == 1 and type(raw) is dict and "when" in raw:
            return [raw]
        raise ValueError('output must be {"rules": [...]}')
    by_n = {}
    for pos, item in enumerate(rules):
        if type(item) is not dict:
            continue
        k = item.get("n")
        by_n.setdefault(k if type(k) is int and 1 <= k <= n else pos + 1, item)
    return [by_n.get(i) for i in range(1, n + 1)]


async def _compile_group(texts, futs):
    """Compile several texts with one LLM call; rules that come back invalid are retried with the error."""
    t0 = time.time()
    todo = list(range(len(texts)))
    error = previous = None
    bad_rounds = 0
    try:
        while todo and llm.alive() and time.time() - t0 < COMPILE_GIVE_UP_S and bad_rounds < 3:
            sub = [texts[i] for i in todo]
            try:
                raw_text, source = await llm.complete(SYSTEM_PROMPT, build_messages(sub, error, previous),
                                                      max_out=700 + 350 * len(sub))
            except Exception as exc:          # every model busy / failing: wait for one to free up
                if not llm.alive():           # every key/model rejected: use the deterministic parser now
                    break
                wait = min(30.0, max(2.0, llm.next_free_in()))
                print(f"[compile] providers busy ({str(exc)[:160]}); retry in {wait:.0f}s", flush=True)
                await asyncio.sleep(wait)
                continue
            try:
                items = _items(llm.parse_json(raw_text), len(sub))
            except ValueError as exc:
                bad_rounds += 1
                error, previous = str(exc), raw_text
                print(f"[compile] unreadable output from {source}: {exc}", flush=True)
                continue
            still, errs, prev_items = [], [], []
            for j, i in enumerate(todo):
                try:
                    if items[j] is None:
                        raise BadCompile("this rule is missing from the output")
                    out = validate(items[j], texts[i])
                    out["source"] = f"{source} ({time.time() - t0:.1f}s)"
                    _disk_cache[texts[i]] = out
                    if not futs[i].done():
                        futs[i].set_result(out)
                except BadCompile as exc:
                    still.append(i)
                    errs.append(f"rule {len(still)}: {exc}")
                    prev_items.append(dict(items[j] or {}, n=len(still)))
                    print(f"[compile] invalid rule from {source}: {exc}", flush=True)
            _save_disk_cache()
            if still:
                bad_rounds += 1
                error = "; ".join(errs)
                previous = json.dumps({"rules": prev_items}, ensure_ascii=False)
            todo = still
    finally:
        for i in todo:
            if not futs[i].done():
                fb = fallback_compile(texts[i])
                print(f"[compile] LLM gave up on: {texts[i][:90]}... fallback={'yes' if fb else 'no'}", flush=True)
                futs[i].set_result(fb)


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


def compile_texts(texts):
    """Start compiling every text that is not compiled or in flight yet. Returns one future per text."""
    loop = asyncio.get_running_loop()
    futs, new = [], []
    for t in texts:
        f = _text_tasks.get(t)
        stale = f is not None and f.done() and (f.result() is None or
                                                f.result().get("source") == "deterministic-fallback")
        if f is None or stale:
            f = loop.create_future()
            if t in _disk_cache:
                f.set_result(_disk_cache[t])
            else:
                new.append(t)
            _text_tasks[t] = f
        futs.append(f)
    new = list(dict.fromkeys(new))
    for k in range(0, len(new), BATCH_MAX):
        chunk = new[k:k + BATCH_MAX]
        asyncio.ensure_future(_compile_group(chunk, [_text_tasks[t] for t in chunk]))
    return futs


# ---------------------------------------------------------------- rulesets
class RulesetHandle:
    def __init__(self, ruleset):
        self.default = dict(ruleset.get("default") or {"decision": "APPROVE", "reason": "NONE"})
        self.metas = [r for r in ruleset.get("rules") or [] if type(r) is dict]
        self.texts = [r.get("text") for r in self.metas]
        live = [t for r, t in zip(self.metas, self.texts) if r.get("enabled") is True and isinstance(t, str)]
        futs = dict(zip(live, compile_texts(live)))
        # disabled rules are skipped completely
        self.tasks = [futs.get(t) if r.get("enabled") is True and isinstance(t, str) else None
                      for r, t in zip(self.metas, self.texts)]
        self._final = None

    async def resolve(self, budget):
        if self._final is not None:
            return self._final
        live = [t for t in self.tasks if t is not None and not t.done()]
        if live and budget > 0:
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
