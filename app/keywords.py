"""Keyword table of the Night Watch rule language (Rule Language section 2).

Everything a rule may read is listed here. Anything else counts as *missing*.
"""

# --- Event types -----------------------------------------------------------
MONEY_IN_TYPES = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT_TYPES = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY_TYPES = MONEY_IN_TYPES | MONEY_OUT_TYPES
OUT = MONEY_OUT_TYPES

EVENT_TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}

# --- Event-field keywords (read straight from the current event) ------------
EVENT_FIELDS = [
    "event.type", "event.amount", "event.account_id", "event.customer.id",
    "event.customer.segment", "event.customer.age_band",
    "event.customer.account_age_days", "event.customer.last_active_days",
    "event.customer.avg_monthly_out", "event.customer.home_geo", "event.geo",
    "event.device_id", "event.rail", "event.memo", "event.counterparty.account_id",
    "event.counterparty.bank", "event.counterparty.name",
    "event.counterparty.first_seen", "event.agent_id", "event.card_id",
    "event.merchant.id", "event.merchant.category", "event.merchant.country",
    "event.entry_mode", "event.biller_category", "event.source",
    "event.source_country", "event.success", "event.old_device_id",
    "event.new_device_id", "event.method", "event.beneficiary.account_id",
    "event.beneficiary.bank", "event.beneficiary.name", "event.ref_seq",
    "event.verdict",
]

# --- Built-in facts ----------------------------------------------------------
BUILTIN_FACTS = [
    "account.balance", "txn.hour", "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg", "counterparty.is_new",
    "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
]

# --- Features ----------------------------------------------------------------
# agg:   count | sum | max | distinct | last | since
# types: event types that qualify
# key:   dotted path shared with the current event
# window: minutes (None = whole night so far)
# inc:   whether the current event also counts if it qualifies
# field: field read by distinct/last
# filt:  extra filter on the past event
FEATURES = {}


def _f(name, agg, types, key, window=None, inc=False, field=None, filt=None):
    FEATURES[name] = dict(agg=agg, types=set(types), key=key, window=window,
                          inc=inc, field=field, filt=filt)


_f("f.agents_90m", "distinct", {"MFS_CASHOUT"}, "account_id", 90, True, field="agent_id")
_f("f.bills_20m", "count", {"BILL_PAY"}, "account_id", 20)
_f("f.card_30m", "count", {"CARD_TXN"}, "card_id", 30)
_f("f.card_cnt_5m", "count", {"CARD_TXN"}, "card_id", 5)
_f("f.card_count_10m", "count", {"CARD_TXN"}, "card_id", 10)
_f("f.card_max_120m", "max", {"CARD_TXN"}, "card_id", 120, True)
_f("f.card_max_30m", "max", {"CARD_TXN"}, "card_id", 30)
_f("f.card_txn_15m", "count", {"CARD_TXN"}, "card_id", 15)
_f("f.cash_count_60m", "count", {"MFS_CASHOUT"}, "customer.id", 60)
_f("f.cash_max_45m", "max", {"MFS_CASHOUT"}, "account_id", 45)
_f("f.cashouts_10m", "count", {"MFS_CASHOUT"}, "account_id", 10)
_f("f.cp_senders_30m", "distinct", {"TRANSFER"}, "counterparty.account_id", 30, True, field="account_id")
_f("f.cust_amt_60m", "sum", {"TRANSFER", "LOGIN"}, "customer.id", 60)
_f("f.dev_big_60m", "count", {"TRANSFER", "MFS_CASHOUT"}, "device_id", 60, filt="amount_ge_10000")
_f("f.dev_fail_30m", "count", {"LOGIN"}, "device_id", 30, filt="failed")
_f("f.dev_people_60m", "distinct", {"LOGIN", "TRANSFER"}, "device_id", 60, field="customer.id")
_f("f.devices_60m", "distinct", {"LOGIN"}, "customer.id", 60, field="device_id")
_f("f.failed_25m", "count", {"LOGIN"}, "customer.id", 25, filt="failed")
for _n in (20, 30, 45, 60):
    _f(f"f.failed_logins_{_n}m", "count", {"LOGIN"}, "customer.id", _n, filt="failed")
_f("f.last_memo", "last", {"TRANSFER"}, "account_id", field="memo")
_f("f.last_out_memo", "last", {"TRANSFER", "MFS_CASHOUT"}, "account_id", field="memo")
_f("f.last_reset_method", "last", {"PASSWORD_RESET"}, "customer.id", field="method")
_f("f.mins_since_device_change", "since", {"DEVICE_CHANGE"}, "customer.id")
_f("f.mins_since_fail", "since", {"LOGIN"}, "customer.id", filt="failed")
_f("f.mins_since_login", "since", {"LOGIN"}, "customer.id", filt="succeeded")
_f("f.mins_since_out", "since", OUT, "account_id")
_f("f.mins_since_reset", "since", {"PASSWORD_RESET"}, "customer.id")
_f("f.mins_since_sim_swap", "since", {"SIM_SWAP"}, "customer.id")
_f("f.new_device", "last", {"DEVICE_CHANGE"}, "customer.id", field="new_device_id")
_f("f.out_cnt_60m", "count", OUT, "account_id", 60)
for _n in (10, 15, 20, 25, 30):
    _f(f"f.out_count_{_n}m", "count", OUT, "account_id", _n)
_f("f.out_new_sum_90m", "sum", {"TRANSFER"}, "account_id", 90, filt="new_payee")
_f("f.out_sum_30m_inc", "sum", OUT, "account_id", 30, True)
for _n in (15, 30, 60, 90):
    _f(f"f.out_sum_{_n}m", "sum", OUT, "account_id", _n)
_f("f.payers_60m", "distinct", {"TRANSFER"}, "counterparty.account_id", 60, False, field="account_id")
_f("f.senders_15m", "distinct", {"TRANSFER"}, "counterparty.account_id", 15, True, field="account_id")
_f("f.senders_to_cp_60m", "distinct", {"TRANSFER"}, "counterparty.account_id", 60, True, field="account_id")
_f("f.small_card_10m", "count", {"CARD_TXN"}, "card_id", 10, filt="amount_le_100")
_f("f.tr_max_60m", "max", {"TRANSFER"}, "account_id", 60)

FEATURE_NAMES = list(FEATURES)

ALL_KEYWORDS = set(EVENT_FIELDS) | set(BUILTIN_FACTS) | set(FEATURES)
# Facts that are echoed in the response "facts" object (never event.* fields).
REPORTABLE = set(BUILTIN_FACTS) | set(FEATURES)

# Aliases: names an LLM may produce by "pattern" for a feature that exists under
# another name with exactly the same meaning. Same semantics => safe to map.
ALIASES = {
    "f.out_count_60m": "f.out_cnt_60m",
    "f.out_cnt_10m": "f.out_count_10m", "f.out_cnt_15m": "f.out_count_15m",
    "f.out_cnt_20m": "f.out_count_20m", "f.out_cnt_25m": "f.out_count_25m",
    "f.out_cnt_30m": "f.out_count_30m",
    "f.failed_logins_25m": "f.failed_25m",
    "f.failed_20m": "f.failed_logins_20m", "f.failed_30m": "f.failed_logins_30m",
    "f.failed_45m": "f.failed_logins_45m", "f.failed_60m": "f.failed_logins_60m",
}
for _base, _n in (("f.card_30m", 30), ("f.card_cnt_5m", 5), ("f.card_count_10m", 10), ("f.card_txn_15m", 15)):
    for _pat in ("f.card_{n}m", "f.card_cnt_{n}m", "f.card_count_{n}m", "f.card_txn_{n}m"):
        _alias = _pat.format(n=_n)
        if _alias != _base:
            ALIASES[_alias] = _base

DECISIONS = ("APPROVE", "HOLD", "DECLINE")
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
REASONS = ("ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
           "CARD_TESTING", "DORMANT_REACTIVATION", "NONE")
OPS = ("eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing")

# Published enum values (may be spoken in plain words)
RAILS = ("NPSB", "BEFTN", "RTGS", "INTERNAL")
SEGMENTS = ("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL")
AGE_BANDS = ("18-25", "26-35", "36-45", "46-59", "60+")
ENTRY_MODES = ("ONLINE", "POS")
VERDICTS = ("FRAUD", "LEGIT")
