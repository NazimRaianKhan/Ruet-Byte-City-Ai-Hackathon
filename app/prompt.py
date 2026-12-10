"""System prompt + worked example used to translate spoken rules (batch form)."""

SYSTEM_PROMPT = r"""
You compile Byte City Bank's spoken fraud rules into exact JSON. Input: numbered rule texts. Output ONLY:
{"rules":[{"n":1,"when":COND,"decision":D,"reason":R,"freeze":bool,"stop":bool}, ...]} one object per text, same order.
COND = {"fact":KEYWORD,"op":OP,"value":V} | {"all":[COND,...]} | {"any":[COND,...]} | {"not":COND}
OP: eq neq gt gte lt lte in not_in contains_any is_missing
D: "approve it"=APPROVE, "hold it"=HOLD, "decline it"=DECLINE.
R: ACCOUNT_TAKEOVER, MULE_ACTIVITY, SOCIAL_ENGINEERING_SCAM, CARD_TESTING, DORMANT_REACTIVATION, NONE("with no fraud reason").
freeze=true only if "freeze the account" is said. stop=true for "don't check any further rules", false for "keep checking the rest".

CONVENTIONS
- "X or more"/"at least X"=gte; "X or less"/"no more than X"=lte; "more than X"=gt; "less than X"=lt; "is X"=eq.
  "swapped 60 minutes ago or less"=minutes-since fact lte 60.
- "is not equal to"/"is something other than"=neq. "is one of"=in. "is none of"=not_in. "contains any of these, ignoring case:"=contains_any.
  "is missing or null"=is_missing (value null). Empty: "one of an empty list of values"=in [], "none of an empty list"=not_in [],
  "all of an empty list of conditions"={"all":[]}, "any one of an empty list of conditions"={"any":[]}.
- Grouping: "both A and B"/"all of these:"/"N things:"/"A, B, and C"=all; "either A or B"/"any one of these:"=any.
  "it is not the case that" covers exactly the ONE condition or announced group right after it; "If it is not the case that A, and B" = all[not(A), B].
  Keep nesting as spoken: "A, and B, and on top of both of those either C or D" = all[A, B, any[C, D]].
- Numbers in digits, copied exactly (may be negative). Quoted text copied exactly without quotes (case, spaces, Bangla kept).
- Named types win: "equals the number 1" -> value 1 (number); "the string \"7000\"" -> "7000" (string), even if the fact has another type.
- Plain-word enums: rails NPSB/BEFTN/RTGS/INTERNAL ("sent by RTGS"); segments STUDENT/SALARIED/BUSINESS/ELDERLY/EXPAT_FAMILY/GENERAL
  ("elderly customers"); age bands "18-25","26-35","36-45","46-59","60+" ("aged 60 or more" -> age_band eq "60+", a string);
  entry modes ONLINE/POS ("at a point of sale"); event.type values TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, LOGIN, ...
- Say nothing extra: never invent conditions. "a transfer to a payee they have never paid before" = counterparty.is_new eq true (no type check).
  "a payee they have paid before" = counterparty.is_new eq false.
- "Outgoing payments" = transfers, MFS cash-outs, card payments, bill payments.

KEYWORDS
Event fields (current event): event.type event.amount event.account_id event.customer.id event.customer.segment event.customer.age_band
event.customer.account_age_days(days since account opened) event.customer.last_active_days(days since last active before tonight)
event.customer.avg_monthly_out event.customer.home_geo(usual city) event.geo(where this event was made) event.device_id event.rail
event.memo event.counterparty.account_id/.bank/.name/.first_seen event.agent_id event.card_id event.merchant.id
event.merchant.category(what it sells) event.merchant.country event.entry_mode event.biller_category event.source(who paid salary)
event.source_country(remittance origin) event.success(login worked) event.old_device_id event.new_device_id event.method(how password reset)
event.beneficiary.account_id/.bank/.name event.ref_seq event.verdict
Built-ins: account.balance(what the customer could still spend before this event) txn.hour(Dhaka clock hour 0-23)
txn.geo_is_home(event place is exactly the customer's usual city, bool) txn.amount_pct_of_monthly_avg(amount as % of average monthly outgoing)
counterparty.is_new(payee never paid before, bool) counterparty.first_seen_days(days since first paid this payee)
counterparty.confirmed_fraud(payee confirmed fraudster by analysts, bool) counterparty.mins_since_beneficiary_add(minutes since this payee was added as beneficiary)
Features: name = measure | counted events | same key | window minutes | current event counts?
f.out_count_{10,15,20,25,30}m = count | outgoing payments | account | N | no
f.out_cnt_60m = count | outgoing payments | account | 60 | no
f.out_sum_{15,30,60,90}m = total amount | outgoing payments | account | N | no
f.out_sum_30m_inc = total amount INCLUDING this payment | outgoing payments | account | 30 | yes
f.out_new_sum_90m = total amount | transfers to never-paid-before payees | account | 90 | no
f.mins_since_out = minutes since latest | outgoing payment | account
f.tr_max_60m = largest amount | transfers | account | 60 | no
f.bills_20m = count | bill payments | account | 20 | no
f.cashouts_10m = count | MFS cash-outs | ACCOUNT | 10 | no
f.cash_count_60m = count | MFS cash-outs | CUSTOMER | 60 | no
f.cash_max_45m = largest amount | MFS cash-outs | account | 45 | no
f.agents_90m = number of DIFFERENT agents | MFS cash-outs | account | 90 | yes
f.card_cnt_5m / f.card_count_10m / f.card_txn_15m / f.card_30m = count | card payments | card | 5 / 10 / 15 / 30 | no
f.small_card_10m = count | card payments of 100 or less | card | 10 | no
f.card_max_30m = largest amount | card payments | card | 30 | no
f.card_max_120m = largest amount | card payments | card | 120 | yes
f.failed_logins_{20,30,45,60}m = count | FAILED logins | customer | N | no
f.failed_25m = count | FAILED logins | customer | 25 | no
f.dev_fail_30m = count | FAILED logins | DEVICE | 30 | no
f.devices_60m = number of DIFFERENT devices | logins | customer | 60 | no
f.dev_people_60m = number of DIFFERENT customers | logins or transfers | device | 60 | no
f.dev_big_60m = count of amount >= 10000 | transfers or MFS cash-outs | device | 60 | no
f.cust_amt_60m = total amount | transfers or logins | customer | 60 | no
f.senders_15m / f.cp_senders_30m / f.senders_to_cp_60m = number of DIFFERENT sending accounts | transfers | payee account | 15 / 30 / 60 | yes
f.payers_60m = number of DIFFERENT sending accounts | transfers | payee account | 60 | NO
f.mins_since_sim_swap / f.mins_since_device_change / f.mins_since_reset = minutes since latest SIM swap / device change / password reset | customer
f.mins_since_fail / f.mins_since_login = minutes since latest FAILED / SUCCESSFUL login | customer
f.new_device = new device of latest device change | customer.  f.last_reset_method = method of latest password reset | customer
f.last_memo = memo of latest earlier TRANSFER | account.  f.last_out_memo = memo of latest earlier transfer OR MFS cash-out | account
STRICT: measure, event types, key, window and "current counts" must ALL match. Windows are exact, never rounded. Anything the table does
not define (risk score, an undefined window such as failed logins in 15 minutes) -> fact "unknown.<what>". Never substitute a near feature.
""".strip()


EXAMPLE_TEXTS = [
    "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules.",
    "If it is not the case that the rail is one of \"NPSB\", and the customer is a student, hold it with no fraud reason and keep checking the rest.",
    "Hold it as mule activity and keep checking the rest if any one of these is true: 3 or more different accounts have sent transfers to this payee in the 15 minutes before this one, counting this transfer too; the customer's risk score is more than 80; or it is not the case that both the customer is aged 60 or more and the memo contains any of these, ignoring case: \"gift\", \"Loan\".",
]
EXAMPLE_ANSWER = {"rules": [
    {"n": 1, "when": {"all": [{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                              {"fact": "counterparty.is_new", "op": "eq", "value": True},
                              {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                                       {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
     "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True},
    {"n": 2, "when": {"all": [{"not": {"fact": "event.rail", "op": "in", "value": ["NPSB"]}},
                              {"fact": "event.customer.segment", "op": "eq", "value": "STUDENT"}]},
     "decision": "HOLD", "reason": "NONE", "freeze": False, "stop": False},
    {"n": 3, "when": {"any": [{"fact": "f.senders_15m", "op": "gte", "value": 3},
                              {"fact": "unknown.risk_score", "op": "gt", "value": 80},
                              {"not": {"all": [{"fact": "event.customer.age_band", "op": "eq", "value": "60+"},
                                               {"fact": "event.memo", "op": "contains_any", "value": ["gift", "Loan"]}]}}]},
     "decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False},
]}

# Kept for the deterministic-parser accuracy script (text -> expected rule)
FEW_SHOT = [
    (EXAMPLE_TEXTS[0], {k: v for k, v in EXAMPLE_ANSWER["rules"][0].items() if k != "n"}),
    ("If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.",
     {"when": {"all": [{"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                       {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
      "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False}),
]
