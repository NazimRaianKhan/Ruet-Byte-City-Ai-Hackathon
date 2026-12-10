"""Facts, features and the condition evaluator (Rule Language 1.3 - 1.6)."""
import unicodedata
from datetime import date

from .keywords import (BUILTIN_FACTS, EVENT_FIELDS, FEATURES, MONEY_OUT_TYPES)


class _Missing:
    """Sentinel for a missing fact (reported as JSON null)."""

    def __repr__(self):
        return "MISSING"


MISSING = _Missing()
_EVENT_FIELD_SET = set(EVENT_FIELDS)
_BUILTIN_SET = set(BUILTIN_FACTS)


def jtype(v):
    """JSON type name. Booleans are NOT numbers."""
    if v is None:
        return "null"
    if type(v) is bool:
        return "bool"
    if type(v) in (int, float):
        return "num"
    if type(v) is str:
        return "str"
    if type(v) is list:
        return "arr"
    if type(v) is dict:
        return "obj"
    return "other"


def get_path(obj, path):
    """Dotted-path lookup. Returns MISSING when absent or null."""
    cur = obj
    for part in path.split("."):
        if type(cur) is not dict or part not in cur:
            return MISSING
        cur = cur[part]
    return MISSING if cur is None else cur


def _same(a, b):
    """Strict JSON equality (types must match; booleans are not numbers)."""
    ta, tb = jtype(a), jtype(b)
    if ta != tb or ta in ("arr", "obj", "other", "null"):
        return False
    return a == b


def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(fact, op, value):
    if op == "is_missing":
        return fact is MISSING or fact is None
    if fact is MISSING or fact is None:
        return False
    if op == "eq":
        return _same(fact, value)
    if op == "neq":
        ta = jtype(fact)
        if ta != jtype(value) or ta in ("arr", "obj", "other", "null"):
            return False
        return fact != value
    if op in ("gt", "gte", "lt", "lte"):
        if jtype(fact) != "num" or jtype(value) != "num":
            return False
        if op == "gt":
            return fact > value
        if op == "gte":
            return fact >= value
        if op == "lt":
            return fact < value
        return fact <= value
    if op in ("in", "not_in"):
        if jtype(value) != "arr" or jtype(fact) in ("arr", "obj", "other"):
            return False
        hit = any(_same(fact, e) for e in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if jtype(fact) != "str" or jtype(value) != "arr":
            return False
        f = _norm(fact)
        return any(jtype(e) == "str" and _norm(e) in f for e in value)
    return False


def eval_cond(cond, ctx):
    if "all" in cond:
        return all(eval_cond(c, ctx) for c in cond["all"])
    if "any" in cond:
        return any(eval_cond(c, ctx) for c in cond["any"])
    if "not" in cond:
        return not eval_cond(cond["not"], ctx)
    return eval_leaf(ctx.get(cond.get("fact")), cond.get("op"), cond.get("value"))


def cond_facts(cond, out):
    """Collect fact keywords read by a condition, in reading order."""
    if "all" in cond or "any" in cond:
        for c in cond.get("all", cond.get("any", [])):
            cond_facts(c, out)
    elif "not" in cond:
        cond_facts(cond["not"], out)
    else:
        f = cond.get("fact")
        if isinstance(f, str) and f not in out:
            out.append(f)
    return out


class Hist:
    """One processed event of the night (history entry)."""
    __slots__ = ("seq", "type", "t", "ev")

    def __init__(self, seq, typ, t, ev):
        self.seq, self.type, self.t, self.ev = seq, typ, t, ev


def _filter_ok(filt, ev):
    if filt is None:
        return True
    if filt == "failed":
        return ev.get("success") is False
    if filt == "succeeded":
        return ev.get("success") is True
    amt = ev.get("amount")
    if filt == "amount_ge_10000":
        return type(amt) is int and amt >= 10000
    if filt == "amount_le_100":
        return type(amt) is int and amt <= 100
    if filt == "new_payee":
        return get_path(ev, "counterparty.first_seen") is MISSING
    return False


def _dkey(v):
    return (jtype(v), v)


def compute_feature(name, ev, t, history):
    spec = FEATURES[name]
    key = spec["key"]
    cur_key = get_path(ev, key)
    if cur_key is MISSING:
        return MISSING
    agg, types, window = spec["agg"], spec["types"], spec["window"]
    lo = None if window is None else t - window * 60
    filt, field = spec["filt"], spec["field"]

    def qualifies(h):
        if h.type not in types:
            return False
        if lo is not None and not (lo <= h.t <= t):
            return False
        k = get_path(h.ev, key)
        if k is MISSING or not _same(k, cur_key):
            return False
        return _filter_ok(filt, h.ev)

    if agg in ("last", "since"):
        for h in reversed(history):
            if qualifies(h):
                if agg == "since":
                    return (t - h.t) // 60
                return get_path(h.ev, field)  # MISSING if absent / null
        return MISSING

    items = [h.ev for h in history if qualifies(h)]
    cur_ok = (spec["inc"] and ev.get("type") in types and _filter_ok(filt, ev))
    if cur_ok:
        items.append(ev)
    if agg == "count":
        return len(items)
    if agg == "sum":
        return sum(e["amount"] for e in items if type(e.get("amount")) is int)
    if agg == "max":
        amts = [e["amount"] for e in items if type(e.get("amount")) is int]
        return max(amts) if amts else MISSING
    if agg == "distinct":
        vals = set()
        for e in items:
            v = get_path(e, field)
            if v is not MISSING:
                vals.add(_dkey(v))
        return len(vals)
    return MISSING


class FactContext:
    """Computes (and memoises) facts for one event about to hit the rules."""

    def __init__(self, ev, t, history, balance, confirmed_fraud):
        self.ev = ev
        self.t = t
        self.history = history
        self.balance = balance
        self.confirmed_fraud = confirmed_fraud
        self.cache = {}

    def get(self, name):
        if not isinstance(name, str):
            return MISSING
        if name in self.cache:
            return self.cache[name]
        v = self._compute(name)
        self.cache[name] = v
        return v

    def _compute(self, name):
        ev = self.ev
        if name in _EVENT_FIELD_SET:
            return get_path(ev, name[len("event."):])
        if name in FEATURES:
            return compute_feature(name, ev, self.t, self.history)
        if name not in _BUILTIN_SET:
            return MISSING          # not in the keyword table => missing
        typ = ev.get("type")
        out = typ in MONEY_OUT_TYPES
        if name == "account.balance":
            return self.balance if out else MISSING
        if name == "txn.hour":
            return int(ev["ts"][11:13]) if out else MISSING
        if name == "txn.geo_is_home":
            geo = get_path(ev, "geo")
            home = get_path(ev, "customer.home_geo")
            if not out or geo is MISSING or home is MISSING:
                return MISSING
            return geo == home
        if name == "txn.amount_pct_of_monthly_avg":
            if not out:
                return MISSING
            avg = get_path(ev, "customer.avg_monthly_out")
            avg = avg if type(avg) is int else 0
            return (ev["amount"] * 100) // max(1, avg)
        if typ != "TRANSFER":
            return MISSING
        cp = ev.get("counterparty") or {}
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            fs = cp.get("first_seen")
            if fs is None:
                return MISSING
            d_ev = date.fromisoformat(ev["ts"][:10])
            return (d_ev - date.fromisoformat(fs)).days
        if name == "counterparty.confirmed_fraud":
            return cp.get("account_id") in self.confirmed_fraud
        if name == "counterparty.mins_since_beneficiary_add":
            cust = get_path(ev, "customer.id")
            cpa = cp.get("account_id")
            for h in reversed(self.history):
                if (h.type == "BENEFICIARY_ADD"
                        and _same(get_path(h.ev, "customer.id"), cust)
                        and _same(get_path(h.ev, "beneficiary.account_id"), cpa)):
                    return (self.t - h.t) // 60
            return MISSING
        return MISSING
