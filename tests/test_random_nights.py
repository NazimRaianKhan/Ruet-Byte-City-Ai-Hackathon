"""Randomized differential test: hundreds of generated events per run.

Every generated night is played twice against the app:
  * reference: strictly in seq order, one request at a time;
  * messy: the same events in shuffled waves sent concurrently, with duplicates
    (inside the wave and again later).
Every answer must be identical, duplicates must repeat the stored answer exactly,
and every balance_after is re-computed by an independent ledger model from the
decisions (debit, hold, release, capture, INTERNAL credit, money in).

Rules are random pre-compiled rule trees over many facts and features
(injected through the compiler cache, so no LLM is involved).
"""
import asyncio
import json
import random

from httpx import ASGITransport, AsyncClient

from app import compiler, main

NIGHTS = 25
EVENTS = 45
ACCTS = [("A-1", "C-1"), ("A-2", "C-2"), ("A-3", "C-3")]
_n = [0]

LEAVES = [
    ("event.amount", "gte", [500, 2000, 8000]), ("event.amount", "lt", [300, 1000]),
    ("account.balance", "lt", [5000, 20000]), ("txn.hour", "gte", [23, 1]),
    ("counterparty.is_new", "eq", [True, False]), ("f.out_count_10m", "gte", [1, 2]),
    ("f.out_sum_30m", "gt", [3000, 10000]), ("f.out_sum_30m_inc", "gte", [5000]),
    ("f.failed_logins_30m", "gte", [1, 2]), ("f.mins_since_sim_swap", "lte", [30, 90]),
    ("f.agents_90m", "gte", [2]), ("f.card_count_10m", "gte", [2]), ("f.small_card_10m", "gte", [1]),
    ("f.cashouts_10m", "gte", [1]), ("f.bills_20m", "gte", [1]), ("f.senders_15m", "gte", [2]),
    ("counterparty.confirmed_fraud", "eq", [True]), ("event.rail", "in", [["INTERNAL", "RTGS"]]),
    ("event.memo", "contains_any", [["gift", "LOAN"]]), ("event.memo", "is_missing", [None]),
    ("txn.amount_pct_of_monthly_avg", "gte", [20]), ("f.mins_since_login", "lte", [10]),
]


def rand_cond(rng, depth=0):
    r = rng.random()
    if depth < 2 and r < 0.25:
        return {rng.choice(["all", "any"]): [rand_cond(rng, depth + 1) for _ in range(rng.randint(1, 3))]}
    if depth < 2 and r < 0.33:
        return {"not": rand_cond(rng, depth + 1)}
    fact, op, vals = rng.choice(LEAVES)
    return {"fact": fact, "op": op, "value": rng.choice(vals)}


def rand_rules(rng):
    rules = []
    for i in range(rng.randint(1, 5)):
        _n[0] += 1
        text = f"__random_rule_{_n[0]}__"
        dec = rng.choice(["APPROVE", "HOLD", "HOLD", "DECLINE"])
        compiler._disk_cache[text] = {
            "when": rand_cond(rng), "decision": dec,
            "reason": rng.choice(["ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "CARD_TESTING", "NONE"]),
            "freeze": dec == "DECLINE" and rng.random() < 0.3, "stop": rng.random() < 0.3}
        rules.append({"id": f"R-{i}{rng.choice('ABC')}", "priority": rng.randint(1, 4),
                      "enabled": rng.random() < 0.85, "text": text})
    return {"version": "rnd", "default": {"decision": rng.choice(["APPROVE", "APPROVE", "HOLD"]),
                                          "reason": "NONE"}, "rules": rules}


def ts(i):
    from datetime import datetime, timedelta
    t = datetime(2026, 12, 10, 22, 30) + timedelta(minutes=2 * i)
    return t.strftime("%Y-%m-%dT%H:%M:%S+06:00")


def gen_night(rng, sid):
    def cust(k):
        return {"id": ACCTS[k][1], "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
                "last_active_days": 2, "avg_monthly_out": 20000, "home_geo": "Dhaka"}
    evs = [{"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": "2026-12-11T04:00:00+06:00",
                       "hold_capacity_per_hour": 2, "gap_timeout_ms": 1500,
                       "accounts": [{"account_id": a, "customer_id": c, "balance": rng.choice([3000, 15000, 40000])}
                                    for a, c in ACCTS],
                       "rules": rand_rules(rng)}}]
    for seq in range(2, EVENTS + 1):
        k = rng.randrange(3)
        base = {"session_id": sid, "seq": seq, "ts": ts(seq), "received_at": ts(seq), "customer": cust(k)}
        kind = rng.choices(["TRANSFER", "CARD_TXN", "MFS_CASHOUT", "BILL_PAY", "SALARY_CREDIT", "LOGIN",
                            "SIM_SWAP", "ANALYST_VERDICT", "RULES_UPDATE"],
                           [30, 12, 10, 6, 6, 14, 4, 10, 3])[0]
        amt = rng.choice([50, 90, 400, 1500, 2500, 6000, 12000])
        acct = ACCTS[k][0]
        if kind == "TRANSFER":
            internal = rng.random() < 0.3
            cp = ACCTS[(k + 1) % 3][0] if internal else rng.choice(["X-1", "X-2", "X-3"])
            e = dict(base, type=kind, account_id=acct, amount=amt, rail="INTERNAL" if internal else "NPSB",
                     device_id=rng.choice(["D-1", "D-2"]), geo=rng.choice(["Dhaka", "Khulna"]),
                     counterparty={"account_id": cp, "bank": "B", "name": "N",
                                   "first_seen": rng.choice([None, "2026-11-01"])})
            if rng.random() < 0.5:
                e["memo"] = rng.choice(["Gift for you", "loan", "rent", "উপহার"])
        elif kind == "CARD_TXN":
            e = dict(base, type=kind, account_id=acct, amount=amt, card_id=f"K-{k}",
                     merchant={"id": "M-1", "category": "GROCERY", "country": rng.choice(["BD", "SG"])},
                     entry_mode=rng.choice(["ONLINE", "POS"]))
        elif kind == "MFS_CASHOUT":
            e = dict(base, type=kind, account_id=acct, amount=amt, agent_id=rng.choice(["AG-1", "AG-2", "AG-3"]),
                     geo="Dhaka")
        elif kind == "BILL_PAY":
            e = dict(base, type=kind, account_id=acct, amount=amt, biller_category="ELECTRICITY")
        elif kind == "SALARY_CREDIT":
            e = dict(base, type=kind, account_id=acct, amount=amt * 3, source="ACME")
        elif kind == "LOGIN":
            e = dict(base, type=kind, device_id=rng.choice(["D-1", "D-2"]), geo="Dhaka", success=rng.random() < 0.6)
        elif kind == "SIM_SWAP":
            e = dict(base, type=kind)
        elif kind == "ANALYST_VERDICT":
            e = {"session_id": sid, "seq": seq, "type": kind, "ts": ts(seq), "received_at": ts(seq),
                 "ref_seq": rng.randint(1, seq - 1), "verdict": rng.choice(["FRAUD", "LEGIT"])}
        else:
            e = {"session_id": sid, "seq": seq, "type": kind, "ts": ts(seq), "received_at": ts(seq),
                 "rules": rand_rules(rng)}
        evs.append(e)
    evs.append({"session_id": sid, "seq": EVENTS + 1, "type": "SESSION_END", "ts": ts(EVENTS + 1),
                "received_at": ts(EVENTS + 1)})
    return evs


def with_sid(evs, sid):
    out = []
    for e in evs:
        e = json.loads(json.dumps(e))
        e["session_id"] = sid
        out.append(e)
    return out


def ledger_check(evs, res):
    """Independent money model, driven only by the decisions."""
    bal = {a: None for a, _ in ACCTS}
    for a in evs[0]["config"]["accounts"]:
        bal[a["account_id"]] = a["balance"]
    holds = {}
    out_types = {"TRANSFER", "CARD_TXN", "MFS_CASHOUT", "BILL_PAY"}
    for e in evs:
        st, body = res[e["seq"]]
        assert st == 200, (e, body)
        t = e["type"]
        if t in ("SALARY_CREDIT", "REMITTANCE_IN"):
            bal[e["account_id"]] += e["amount"]
            assert body["balance_after"] == bal[e["account_id"]]
        elif t in out_types:
            a, amt, d = e["account_id"], e["amount"], body["decision"]
            internal_to = e["counterparty"]["account_id"] if t == "TRANSFER" and e["rail"] == "INTERNAL" else None
            if d == "APPROVE":
                bal[a] -= amt
                if internal_to:
                    bal[internal_to] += amt
            elif d == "HOLD":
                bal[a] -= amt
                holds[e["seq"]] = (a, amt, internal_to)
            assert body["balance_after"] == bal[a], (e["seq"], body, bal)
            assert bal[a] >= 0
        elif t == "ANALYST_VERDICT":
            h = holds.pop(e["ref_seq"], None)
            if h:
                a, amt, internal_to = h
                if e["verdict"] == "FRAUD":
                    bal[a] += amt
                elif internal_to:
                    bal[internal_to] += amt


def test_random_nights_order_duplicates_concurrency_and_ledger():
    rng = random.Random(20261210)

    async def run():
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t") as ac:
            async def send(ev, delay=0.0):
                if delay:
                    await asyncio.sleep(delay)
                r = await ac.post("/decide", json=ev)
                return r.status_code, r.json()

            total = 0
            for night in range(NIGHTS):
                evs = gen_night(rng, "x")
                ref_evs = with_sid(evs, f"REF-{night}")
                mess_evs = with_sid(evs, f"MESS-{night}")
                ref = {}
                for e in ref_evs:
                    ref[e["seq"]] = await send(e)
                ledger_check(ref_evs, ref)

                got = {1: await send(mess_evs[0])}                  # SESSION_START alone first
                i, later = 1, []
                while i < len(mess_evs):
                    wave = mess_evs[i:i + rng.randint(1, 6)]
                    i += len(wave)
                    order = wave[:]
                    rng.shuffle(order)
                    dups = [e for e in wave if rng.random() < 0.2]
                    later += [e for e in wave if rng.random() < 0.15]
                    jobs = [send(e, 0.01 * k) for k, e in enumerate(order)] + [send(e, 0.005) for e in dups]
                    outs = await asyncio.gather(*jobs)
                    for e, o in zip(order + dups, outs):
                        if e["seq"] in got:
                            assert o == got[e["seq"]], ("duplicate differs", e["seq"])
                        got[e["seq"]] = o
                for e in later:
                    assert await send(e) == got[e["seq"]], ("late duplicate differs", e["seq"])
                for s in ref:
                    assert got[s] == ref[s], (night, s, got[s], ref[s])
                total += len(evs) + len(later)
            assert total > 1000
    asyncio.run(run())
