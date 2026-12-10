"""Deterministic (no-AI) parser for spoken rules - the safety net.

It follows the desk's published conventions (Rule Language 1.7): fixed
boundary words, quoted values, explicit grouping words ("both/and",
"either/or", "all of these", "any one of these", "it is not the case that").
It is used only when no LLM could compile a rule in time.
"""
import re

from .compiler import regex_outcome

Q = "⟨{}⟩"   # placeholder for quoted strings


def _protect_quotes(text):
    vals = []

    def sub(m):
        vals.append(m.group(1) if m.group(1) is not None else m.group(2))
        return Q.format(len(vals) - 1)
    text = re.sub(r'"([^"]*)"|“([^”]*)”', sub, text)
    # a list of quoted values is one unit: keep group splitting out of it
    text = re.sub(r"⟨\d+⟩(?:\s*,\s*(?:or\s+|and\s+)?⟨\d+⟩)+", lambda m: "[" + m.group(0) + "]", text)
    text = re.sub(r",\s*ignoring\s+case", " ignoring case", text, flags=re.I)
    return text, vals


_OUTCOME_RES = [
    r"\b(?:and\s+)?(?:then\s+)?(?:approve|hold|decline)\s+(?:it|the\s+\w+)(?:\s+for\s+the\s+analysts)?",
    r"\b(?:as\s+(?:an?\s+)?(?:account[\s-]+takeover|mule\s+activity|social[\s-]+engineering\s+scam|card[\s-]+testing|dormant[\s-]+reactivation)|with\s+no\s+fraud\s+reason)",
    r"\b(?:and\s+)?freez(?:e|ing)\s+the\s+account",
    r"\b(?:and\s+)?(?:once\s+that\s+matches,?\s*)?(?:don['’]?t|do\s+not)\s+check\s+any\s+further\s+rules",
    r"\b(?:and\s+)?keep\s+checking\s+the\s+rest",
]


def _condition_text(t):
    for rx in _OUTCOME_RES:
        t = re.sub(rx, " ", t, flags=re.I)
    t = re.sub(r"\bonce\s+that\s+matches\b", " ", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip(" ,.;:")
    t = re.sub(r"^(if|when|whenever)\s+", "", t, flags=re.I)
    t = re.sub(r"[,\s]+(then)\s*[,.]?\s*$", "", t, flags=re.I)
    t = re.sub(r"\s*,?\s*\b(?:if|when|whenever)\s+", " ⟦IF⟧ ", t, flags=re.I)
    if "⟦IF⟧" in t:
        t = t.split("⟦IF⟧", 1)[1]
    t = re.sub(r"\bthen\b", " ", t, flags=re.I)
    t = re.sub(r"(,\s*)+", ", ", t)
    t = re.sub(r"\s+", " ", t).strip(" ,.;:")
    t = re.sub(r"\.\s*$", "", t)
    return t


# ----------------------------------------------------------------------- grouping
_INTRO_ALL = re.compile(r"^(?:all of (?:these|the following)(?: (?:are|is) (?:true|met))?|(?:two|three|four|five|six|\d+) things(?: (?:come together|are true|hold|all hold))?)\s*:\s*", re.I)
_INTRO_ANY = re.compile(r"^(?:any one of (?:these|the following)(?: (?:is|are) true)?|any of (?:these|the following)(?: (?:is|are) true)?|at least one of (?:these|the following)(?: (?:is|are) true)?)\s*:\s*", re.I)
_NOT = re.compile(r"^it is not the case that\s+", re.I)


def _split_top(text, seps):
    """Split on separator regex at depth 0 (depth from parentheses)."""
    parts, depth, last = [], 0, 0
    i = 0
    pat = re.compile(seps, re.I)
    while i < len(text):
        c = text[i]
        if c in "([":
            depth += 1
        elif c in ")]":
            depth -= 1
        elif depth == 0:
            m = pat.match(text, i)
            if m and m.end() > i:
                parts.append(text[last:i])
                last = i = m.end()
                continue
        i += 1
    parts.append(text[last:])
    return [p.strip(" ,;.") for p in parts if p.strip(" ,;.")]


_QUALIFIER = re.compile(r"^(?:this (?:one|transfer|payment|cash-out|event)(?: is)? (?:too|included|also counts)|counting (?:this|it)|not counting|including this|excluding this|this included|with this)", re.I)


def _merge_qualifiers(parts):
    out = []
    for p in parts:
        if out and _QUALIFIER.match(p):
            out[-1] = out[-1] + ", " + p
        else:
            out.append(p)
    return out


def parse_cond(text, vals, depth=0):
    text = text.strip(" ,;.")
    text = re.sub(r"^(?:and|also)\s+", "", text, flags=re.I)
    text = re.sub(r"^on top of (?:both of )?(?:those|that|these)[, ]*", "", text, flags=re.I)
    if depth > 8:
        raise ValueError("too deep")
    mnot = m = _NOT.match(text)
    if m and re.match(r"(?:both|either|all of|any one of|any of|at least one of|\w+ things)\b", text[m.end():], re.I):
        return {"not": parse_cond(text[m.end():], vals, depth + 1)}
    m = _INTRO_ALL.match(text)
    if m:
        items = _merge_qualifiers(_split_top(text[m.end():], r"\s*(?:;|,)\s*(?:and\s+)?|\s+and\s+(?=(?:the|it|this|their|its|a|an|either|both)\b)"))
        return {"all": [parse_cond(i, vals, depth + 1) for i in items]}
    m = _INTRO_ANY.match(text)
    if m:
        items = _merge_qualifiers(_split_top(text[m.end():], r"\s*(?:;|,)\s*(?:or\s+)?|\s+or\s+(?=(?:the|it|this|their|its|a|an|either|both)\b)"))
        return {"any": [parse_cond(i, vals, depth + 1) for i in items]}
    if re.match(r"^both\s+", text, re.I):
        body = re.sub(r"^both\s+", "", text, flags=re.I)
        parts = _split_top(body, r"\s*,?\s+and\s+")
        if len(parts) >= 2:
            return {"all": [parse_cond(parts[0], vals, depth + 1),
                            parse_cond(" and ".join(parts[1:]), vals, depth + 1)]}
    if re.match(r"^either\s+", text, re.I):
        body = re.sub(r"^either\s+", "", text, flags=re.I)
        parts = _split_top(body, r"\s*,?\s+or\s+(?!(?:more|less)\b)")
        if len(parts) >= 2:
            return {"any": [parse_cond(p, vals, depth + 1) for p in parts]}
    # flat conjunction / disjunction at top level
    parts = _split_top(text, r"\s*,\s*and\s+|\s*;\s*(?:and\s+)?|,\s+(?=(?:it|the|this|their|they|its|either|both|it's)\b)|\s+and\s+(?=(?:it|the|this|their|they|its|either|both|it's)\b)")
    parts = _merge_qualifiers(parts)
    if len(parts) > 1:
        return {"all": [parse_cond(p, vals, depth + 1) for p in parts]}
    parts = _merge_qualifiers(_split_top(text, r"\s*,?\s+or\s+(?=(?:it|the|this|their|they|its|either|both|it's)\b)"))
    if len(parts) > 1:
        return {"any": [parse_cond(p, vals, depth + 1) for p in parts]}
    if mnot:
        return {"not": parse_cond(text[mnot.end():], vals, depth + 1)}
    return parse_leaf(text, vals)


# ----------------------------------------------------------------------- leaves
def _vlist(s, vals):
    out = []
    for tok in re.findall(r"⟨(\d+)⟩|(-?\d+)|\b(true|false|null)\b", s):
        if tok[0]:
            out.append(vals[int(tok[0])])
        elif tok[1]:
            out.append(int(tok[1]))
        else:
            out.append({"true": True, "false": False, "null": None}[tok[2]])
    return out


def _scalar(s, vals):
    s = s.strip()
    m = re.search(r"the string\s+⟨(\d+)⟩", s)
    if m:
        return vals[int(m.group(1))]
    m = re.search(r"the number\s+(-?\d+)", s)
    if m:
        return int(m.group(1))
    m = re.search(r"⟨(\d+)⟩", s)
    if m:
        return vals[int(m.group(1))]
    m = re.search(r"\b(true|false)\b", s)
    if m:
        return m.group(1) == "true"
    m = re.search(r"-?\d+", s)
    if m:
        return int(m.group())
    return None


ENUMS = {
    "rtgs": ("event.rail", "RTGS"), "npsb": ("event.rail", "NPSB"), "beftn": ("event.rail", "BEFTN"),
    "internal": ("event.rail", "INTERNAL"),
    "elderly": ("event.customer.segment", "ELDERLY"), "student": ("event.customer.segment", "STUDENT"),
    "salaried": ("event.customer.segment", "SALARIED"), "business": ("event.customer.segment", "BUSINESS"),
    "expat": ("event.customer.segment", "EXPAT_FAMILY"),
    "online": ("event.entry_mode", "ONLINE"), "point of sale": ("event.entry_mode", "POS"),
}


def _op_value(s, vals):
    """Return (op, value, rest_of_phrase)."""
    rules = [
        (r"\bis missing or null\b", "is_missing", None),
        (r"\bcontains any of (?:these|the following)(?:,?\s*ignoring case)?:?\s*(.*)$", "contains_any", "list"),
        (r"\b(?:is|are|was) none of(?: these| the following)?:?\s*(.*)$", "not_in", "list"),
        (r"\b(?:is|are|was) one of(?: these| the following)?:?\s*(.*)$", "in", "list"),
        (r"\b(?:is|was) not equal to\s+(.*)$", "neq", "scalar"),
        (r"\b(?:is|was) something other than\s+(.*)$", "neq", "scalar"),
        (r"\bno more than\s+(-?\d+)", "lte", "num"),
        (r"\bat least\s+(-?\d+)", "gte", "num"),
        (r"\bmore than\s+(-?\d+)", "gt", "num"),
        (r"\b(?:less|fewer) than\s+(-?\d+)", "lt", "num"),
        (r"(-?\d+)(?:\s+\w+){0,3}?\s+or more\b", "gte", "num"),
        (r"(-?\d+)(?:\s+\w+){0,3}?\s+or less\b", "lte", "num"),
        (r"(-?\d+)(?:\s+\w+){0,3}?\s+or fewer\b", "lte", "num"),
        (r"\b(?:done|made|reset|paid|sent)\s+(?:by|via|through)\s+(⟨\d+⟩)", "eq", "scalar"),
        (r"\b(?:is|equals|was|is equal to|are)\s+(the string ⟨\d+⟩|the number -?\d+|⟨\d+⟩|true|false|-?\d+)", "eq", "scalar"),
    ]
    for rx, op, kind in rules:
        m = re.search(rx, s, re.I)
        if not m:
            continue
        rest = (s[:m.start()] + " " + s[m.end():]) if kind != "list" else s[:m.start()]
        if op == "is_missing":
            return op, None, rest
        g = m.group(1)
        if kind == "list":
            return op, _vlist(g, vals), rest
        if kind == "num":
            return op, int(g), rest
        return op, _scalar(g, vals), rest
    return None, None, s


def _window(s):
    m = re.search(r"(?:in|within|during|over)? ?the (?:last |past )?(\d+) minutes", s)
    return int(m.group(1)) if m else None


def _counted(s, keys):
    return any(k in s for k in keys)


def classify(phrase, op, value):
    s = phrase.lower()
    w = _window(s)
    incl = _counted(s, ("included", "including this", "counting this", "this one too", "this one included",
                        "this payment too", "this transfer too", "also counts", "this cash-out too", "counting it"))
    excl = _counted(s, ("not counting", "excluding", "without counting", "not including"))
    count = op in ("gt", "gte", "lt", "lte", "eq", "neq")
    outgoing = "outgoing payment" in s or ("transfer" in s and "cash-out" in s and "card" in s and "bill" in s)
    since = ("minutes ago" in s or "minutes since" in s or "minutes have passed" in s or "minutes had passed" in s
             or re.search(r"\bago\b", s) is not None)

    if "sim" in s and "swap" in s:
        return "f.mins_since_sim_swap"
    if "beneficiar" in s or "saved" in s and "payee" in s:
        return "counterparty.mins_since_beneficiary_add"
    if "password" in s or "reset" in s:
        if since or "minutes" in s:
            return "f.mins_since_reset"
        return "f.last_reset_method"
    if "device change" in s or "changed device" in s or "moved the account" in s or "new device" in s:
        if since or "minutes" in s:
            return "f.mins_since_device_change"
        return "f.new_device"
    if "log in" in s or "login" in s or "logged in" in s or "log-in" in s:
        if "different device" in s:
            return "f.devices_60m" if w == 60 else "unknown.devices"
        if "different customer" in s or "different people" in s:
            return "f.dev_people_60m" if w == 60 else "unknown.dev_people"
        failed = "fail" in s or "did not work" in s or "didn't work" in s or "unsuccessful" in s
        if failed:
            if w is None and (since or "latest" in s or "last failed" in s):
                return "f.mins_since_fail"
            if "same device" in s or "this device" in s or "the device" in s:
                return "f.dev_fail_30m" if w == 30 else "unknown.dev_fail"
            if w == 25:
                return "f.failed_25m"
            if w in (20, 30, 45, 60):
                return f"f.failed_logins_{w}m"
            return "unknown.failed_logins"
        if since:
            return "f.mins_since_login"
    if "memo" in s or "note" in s:
        if "latest" in s or "last" in s or "previous" in s or "earlier" in s:
            if "cash" in s:
                return "f.last_out_memo"
            return "f.last_memo"
        return "event.memo"
    if "different" in s and ("account" in s or "sender" in s) and "payee" in s:
        if w == 15:
            return "f.senders_15m"
        if w == 30:
            return "f.cp_senders_30m"
        if w == 60:
            return "f.payers_60m" if excl or not incl else "f.senders_to_cp_60m"
        return "unknown.senders"
    if "different" in s and "agent" in s:
        return "f.agents_90m" if w == 90 else "unknown.agents"
    if outgoing:
        if "total" in s or "sum" in s or "altogether" in s:
            if incl and w == 30:
                return "f.out_sum_30m_inc"
            return f"f.out_sum_{w}m" if w in (15, 30, 60, 90) else "unknown.out_sum"
        if since and w is None:
            return "f.mins_since_out"
        if w == 60:
            return "f.out_cnt_60m"
        return f"f.out_count_{w}m" if w in (10, 15, 20, 25, 30) else "unknown.out_count"
    if "card payment" in s or "card was used" in s or "same card" in s:
        if "largest" in s or "biggest" in s or "highest" in s:
            if w == 120:
                return "f.card_max_120m"
            return "f.card_max_30m" if w == 30 else "unknown.card_max"
        if "100" in s and ("or less" in s or "at most" in s or "no more than" in s):
            return "f.small_card_10m" if w == 10 else "unknown.small_card"
        names = {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}
        if w in names:
            return names[w]
        if w is not None:
            return "unknown.card_count"
    if "cash-out" in s or "cash out" in s or "cashout" in s or "mfs" in s:
        if "largest" in s or "biggest" in s:
            return "f.cash_max_45m" if w == 45 else "unknown.cash_max"
        if w == 60:
            return "f.cash_count_60m"
        if w == 10:
            return "f.cashouts_10m"
        if w is not None:
            return "unknown.cash_count"
    if "bill payment" in s and w is not None:
        return "f.bills_20m" if w == 20 else "unknown.bills"
    if ("never paid" in s or "new payee" in s or "not paid before" in s) and ("total" in s or "sum" in s):
        return "f.out_new_sum_90m" if w == 90 else "unknown.out_new_sum"
    if ("largest" in s or "biggest" in s) and "transfer" in s:
        return "f.tr_max_60m" if w == 60 else "unknown.tr_max"
    if "device" in s and ("10000" in s or "different" in s):
        return "f.dev_big_60m" if "10000" in s else "f.dev_people_60m"
    if "transfers or logins" in s or "logins or transfers" in s:
        return "f.cust_amt_60m"
    # ----- built-ins
    if "could still spend" in s or "balance" in s:
        return "account.balance"
    if "hour" in s:
        return "txn.hour"
    if "percent" in s or "%" in s:
        return "txn.amount_pct_of_monthly_avg"
    if "fraudster" in s or "confirmed" in s:
        return "counterparty.confirmed_fraud"
    if "first paid" in s and "days" in s:
        return "counterparty.first_seen_days"
    if "paid before" in s or "never paid" in s or "new payee" in s or "payee is new" in s:
        return "counterparty.is_new"
    if "usual" in s or "home" in s:
        if "geo" in s or "place" in s or "city" in s or "made" in s or "location" in s:
            return "txn.geo_is_home"
        return "event.customer.home_geo"
    # ----- event fields
    if "amount" in s and "average" not in s:
        return "event.amount"
    if "average monthly" in s:
        return "event.customer.avg_monthly_out"
    if "segment" in s:
        return "event.customer.segment"
    if "age band" in s or "aged" in s:
        return "event.customer.age_band"
    if "days old" in s or "opened" in s or "account age" in s:
        return "event.customer.account_age_days"
    if "inactive" in s or "last active" in s:
        return "event.customer.last_active_days"
    if "rail" in s or "sent by" in s:
        return "event.rail"
    if "payee" in s and "bank" in s:
        return "event.counterparty.bank"
    if "payee" in s and "name" in s:
        return "event.counterparty.name"
    if "payee" in s and "account" in s:
        return "event.counterparty.account_id"
    if "agent" in s:
        return "event.agent_id"
    if "merchant" in s:
        if "country" in s:
            return "event.merchant.country"
        if "categor" in s or "sells" in s:
            return "event.merchant.category"
        return "event.merchant.id"
    if "entry mode" in s or "online" in s or "point of sale" in s:
        return "event.entry_mode"
    if "bill" in s:
        return "event.biller_category"
    if "salary" in s:
        return "event.source"
    if "remittance" in s:
        return "event.source_country"
    if "device" in s:
        return "event.device_id"
    if "card" in s:
        return "event.card_id"
    if "place" in s or "city" in s or "district" in s or "made from" in s or "location" in s:
        return "event.geo"
    if "type" in s:
        return "event.type"
    return None


def parse_leaf(text, vals):
    s = text.strip()
    low = s.lower()
    for word, (fact, val) in ENUMS.items():
        if re.fullmatch(rf"(?:the )?(?:customer is an? |it(?:'s| is) an? |the transfer is |it was |the card was used |sent )?{word}(?: customers?| transfer| payment| card payment)?", low):
            return {"fact": fact, "op": "eq", "value": val}
    if re.search(r"sent by (rtgs|npsb|beftn|internal)", low) and not re.search(r"(one of|none of|not equal|other than)", low):
        return {"fact": "event.rail", "op": "eq", "value": re.search(r"sent by (\w+)", low).group(1).upper()}
    if re.search(r"aged 60 or more", low):
        return {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}
    op, value, rest = _op_value(s, vals)
    if op is not None and ("percent" in low or "%" in low):
        return {"fact": "txn.amount_pct_of_monthly_avg", "op": op, "value": value}
    if op is None:
        # boolean phrasing without an operator
        if re.search(r"never paid before|has never paid|new payee", low):
            return {"fact": "counterparty.is_new", "op": "eq", "value": True}
        if re.search(r"paid before", low):
            return {"fact": "counterparty.is_new", "op": "eq", "value": False}
        if re.search(r"fraudster|confirmed", low):
            return {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True}
        if re.search(r"usual city|home", low):
            return {"fact": "txn.geo_is_home", "op": "eq", "value": "not" not in low}
        raise ValueError(f"no operator in leaf: {text}")
    fact = classify(s, op, value)
    if fact is None:
        fact = "unknown.unrecognised"
    return {"fact": fact, "op": op, "value": value}


def parse_rule(text):
    outcome = regex_outcome(text)
    if "decision" not in outcome or "reason" not in outcome or "stop" not in outcome:
        return None
    protected, vals = _protect_quotes(text)
    cond_text = _condition_text(protected)
    if re.search(r"all of an empty list of conditions", cond_text, re.I):
        when = {"all": []}
    elif re.search(r"any (?:one )?of an empty list of conditions", cond_text, re.I):
        when = {"any": []}
    else:
        cond_text = re.sub(r"(one|none) of an empty list of values, which is (?:never|always) true",
                           lambda m: f"{m.group(1)} of", cond_text, flags=re.I)
        cond_text = re.sub(r"\([^)]*\)", " ", cond_text)
        cond_text = re.sub(r"\s+", " ", cond_text).strip()
        when = parse_cond(cond_text, vals)
    out = {"when": when}
    out.update(outcome)
    out.setdefault("freeze", False)
    return out
