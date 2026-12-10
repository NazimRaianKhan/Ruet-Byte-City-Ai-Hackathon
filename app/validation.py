"""Request validation (Problem Statement section 8.4).

Returns None for a valid event, or (status, error_code).
Python note: bool is a subclass of int, so every integer check is strict.
"""
import re
from datetime import datetime

from .keywords import (AGE_BANDS, ENTRY_MODES, EVENT_TYPES, RAILS, SEGMENTS,
                       VERDICTS)

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

MISSING = ("MISSING", 400)


class Invalid(Exception):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code = code
        self.status = status


def is_int(v):
    return type(v) is int


def is_str(v):
    return type(v) is str


def parse_ts(v):
    """Epoch seconds for a valid timestamp string, else None."""
    if not is_str(v) or not TS_RE.match(v):
        return None
    try:
        return int(datetime.fromisoformat(v).timestamp())
    except ValueError:
        return None


def valid_date(v):
    if not is_str(v) or not DATE_RE.match(v):
        return False
    try:
        datetime.strptime(v, "%Y-%m-%d")
        return True
    except ValueError:
        return False


# --- field checkers -----------------------------------------------------------

def _req(obj, key):
    if key not in obj or obj[key] is None:
        raise Invalid("MISSING_FIELD")
    return obj[key]


def _str(obj, key):
    v = _req(obj, key)
    if not is_str(v):
        raise Invalid("INVALID_FIELD")
    return v


def _int(obj, key, minimum=None):
    v = _req(obj, key)
    if not is_int(v) or (minimum is not None and v < minimum):
        raise Invalid("INVALID_FIELD")
    return v


def _bool(obj, key):
    v = _req(obj, key)
    if type(v) is not bool:
        raise Invalid("INVALID_FIELD")
    return v


def _enum(obj, key, values):
    v = _req(obj, key)
    if not is_str(v) or v not in values:
        raise Invalid("INVALID_FIELD")
    return v


def _ts(obj, key):
    v = _req(obj, key)
    if parse_ts(v) is None:
        raise Invalid("INVALID_FIELD")
    return v


def _obj(obj, key):
    v = _req(obj, key)
    if type(v) is not dict:
        raise Invalid("INVALID_FIELD")
    return v


def _customer(ev):
    c = _obj(ev, "customer")
    _str(c, "id")
    _enum(c, "segment", SEGMENTS)
    _enum(c, "age_band", AGE_BANDS)
    _int(c, "account_age_days", 0)
    _int(c, "last_active_days", 0)
    _int(c, "avg_monthly_out", 0)
    _str(c, "home_geo")


def _amount(ev):
    _int(ev, "amount", 1)


def _memo(ev):
    if "memo" in ev and ev["memo"] is not None and not is_str(ev["memo"]):
        raise Invalid("INVALID_FIELD")


def _money(ev):
    _customer(ev)
    _str(ev, "account_id")
    _amount(ev)


def _v_transfer(ev):
    _money(ev)
    _enum(ev, "rail", RAILS)
    _str(ev, "device_id")
    _str(ev, "geo")
    cp = _obj(ev, "counterparty")
    _str(cp, "account_id")
    _str(cp, "bank")
    _str(cp, "name")
    if "first_seen" not in cp:          # the key itself is required ...
        raise Invalid("MISSING_FIELD")
    fs = cp["first_seen"]               # ... but null is a valid value
    if fs is not None and not valid_date(fs):
        raise Invalid("INVALID_FIELD")
    _memo(ev)


def _v_card(ev):
    _money(ev)
    _str(ev, "card_id")
    m = _obj(ev, "merchant")
    _str(m, "id")
    _str(m, "category")
    _str(m, "country")
    _enum(ev, "entry_mode", ENTRY_MODES)


def _v_mfs(ev):
    _money(ev)
    _str(ev, "agent_id")
    _str(ev, "geo")
    _memo(ev)


def _v_bill(ev):
    _money(ev)
    _str(ev, "biller_category")


def _v_salary(ev):
    _money(ev)
    _str(ev, "source")


def _v_remit(ev):
    _money(ev)
    _str(ev, "source_country")


def _v_login(ev):
    _customer(ev)
    _str(ev, "device_id")
    _str(ev, "geo")
    _bool(ev, "success")


def _v_device_change(ev):
    _customer(ev)
    _str(ev, "old_device_id")
    _str(ev, "new_device_id")


def _v_reset(ev):
    _customer(ev)
    _str(ev, "device_id")
    _str(ev, "method")


def _v_benef(ev):
    _customer(ev)
    b = _obj(ev, "beneficiary")
    _str(b, "account_id")
    _str(b, "bank")
    _str(b, "name")


def _v_sim(ev):
    _customer(ev)


def _v_verdict(ev):
    _int(ev, "ref_seq", 1)
    _enum(ev, "verdict", VERDICTS)


def _v_rules_update(ev):
    _ruleset(_req(ev, "rules"))


def _ruleset(rs):
    if type(rs) is not dict:
        raise Invalid("INVALID_FIELD")
    d = _obj(rs, "default")
    _req(d, "decision")
    _req(d, "reason")
    rules = _req(rs, "rules")
    if type(rules) is not list:
        raise Invalid("INVALID_FIELD")
    for r in rules:
        if type(r) is not dict:
            raise Invalid("INVALID_FIELD")


def _v_session_start(ev):
    cfg = _obj(ev, "config")
    _ts(cfg, "night_start")
    _ts(cfg, "night_end")
    _int(cfg, "hold_capacity_per_hour", 0)
    _int(cfg, "gap_timeout_ms", 0)
    accts = _req(cfg, "accounts")
    if type(accts) is not list:
        raise Invalid("INVALID_FIELD")
    for a in accts:
        if type(a) is not dict:
            raise Invalid("INVALID_FIELD")
        _str(a, "account_id")
        _str(a, "customer_id")
        _int(a, "balance")
    _ruleset(_req(cfg, "rules"))


def _v_none(ev):
    pass


VALIDATORS = {
    "TRANSFER": _v_transfer, "CARD_TXN": _v_card, "MFS_CASHOUT": _v_mfs,
    "BILL_PAY": _v_bill, "SALARY_CREDIT": _v_salary, "REMITTANCE_IN": _v_remit,
    "LOGIN": _v_login, "DEVICE_CHANGE": _v_device_change,
    "PASSWORD_RESET": _v_reset, "BENEFICIARY_ADD": _v_benef, "SIM_SWAP": _v_sim,
    "ANALYST_VERDICT": _v_verdict, "RULES_UPDATE": _v_rules_update,
    "SESSION_START": _v_session_start, "SESSION_END": _v_none,
}


def validate_envelope(ev):
    """Envelope + type. Raises Invalid."""
    if type(ev) is not dict:
        raise Invalid("MALFORMED_JSON")
    _str(ev, "session_id")
    _int(ev, "seq", 1)
    t = _req(ev, "type")
    if not is_str(t) or t not in EVENT_TYPES:
        raise Invalid("UNKNOWN_TYPE")
    ts = _ts(ev, "ts")
    ra = _ts(ev, "received_at")
    if parse_ts(ra) < parse_ts(ts):     # received_at is never earlier than ts
        raise Invalid("INVALID_FIELD")


def validate_fields(ev):
    VALIDATORS[ev["type"]](ev)
