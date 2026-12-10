"""Engine tests: our own "guessed hidden cases", built from the spec.

Runs in-process (no network, no LLM): rules are given pre-compiled through the
compiler's text cache, so every test is deterministic.

    python -m pytest tests -q
"""
import asyncio
import json

import pytest
from starlette.testclient import TestClient

from app import compiler, main

client = TestClient(main.app)
client.__enter__()   # one event loop for all requests
_counter = [0]


def C(cid="C-1", **kw):
    c = {"id": cid, "segment": "SALARIED", "age_band": "26-35", "account_age_days": 1000,
         "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}
    c.update(kw)
    return c


def ts(h, m, s=0, day=10):
    return f"2026-12-{day:02d}T{h:02d}:{m:02d}:{s:02d}+06:00"


def rule(rid, compiled, priority=10, enabled=True):
    """Register a pre-compiled rule under a unique text and return the JSON rule."""
    _counter[0] += 1
    text = f"__test_rule_{_counter[0]}__"
    compiler._disk_cache[text] = compiled
    return {"id": rid, "priority": priority, "enabled": enabled, "text": text}


def ruleset(rules, default=("APPROVE", "NONE")):
    return {"version": "T", "default": {"decision": default[0], "reason": default[1]}, "rules": rules}


def new_session(rules=None, accounts=None, cap=5, default=("APPROVE", "NONE")):
    _counter[0] += 1
    sid = f"T-{_counter[0]}"
    accounts = accounts or [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                            {"account_id": "A-2", "customer_id": "C-2", "balance": 50000}]
    ev = {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(22, 0),
          "received_at": ts(22, 0),
          "config": {"night_start": ts(22, 0), "night_end": ts(4, 0, day=11),
                     "hold_capacity_per_hour": cap, "gap_timeout_ms": 300,
                     "accounts": accounts, "rules": ruleset(rules or [], default)}}
    r = post(ev)
    assert r == (200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})
    return sid


def post(ev, raw=None):
    resp = client.post("/decide", content=raw if raw is not None else json.dumps(ev),
                       headers={"content-type": "application/json"})
    return resp.status_code, resp.json()


def transfer(sid, seq, t, amount, cp="X-9", first_seen=None, rail="NPSB", acct="A-1",
             cust=None, device="D-1", geo="Rajshahi", memo=None):
    ev = {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": t, "received_at": t,
          "customer": cust or C(), "account_id": acct, "amount": amount, "rail": rail,
          "device_id": device, "geo": geo,
          "counterparty": {"account_id": cp, "bank": "B", "name": "N", "first_seen": first_seen}}
    if memo is not None:
        ev["memo"] = memo
    return ev


def ev_of(sid, seq, typ, t, **fields):
    ev = {"session_id": sid, "seq": seq, "type": typ, "ts": t, "received_at": t}
    ev.update(fields)
    return ev


LEAF = lambda f, o, v: {"fact": f, "op": o, "value": v}
OUT = lambda d, r="NONE", freeze=False, stop=False, when=None: {
    "when": when, "decision": d, "reason": r, "freeze": freeze, "stop": stop}


# ------------------------------------------------------------------ validation
def test_validation_errors():
    sid = new_session()
    assert post(None, raw=b"{not json") == (400, {"error": "MALFORMED_JSON"})
    assert post(None, raw=b"[1,2]") == (400, {"error": "MALFORMED_JSON"})
    ev = transfer(sid, 2, ts(22, 5), 100)
    bad = dict(ev); del bad["amount"]
    assert post(bad) == (400, {"error": "MISSING_FIELD"})
    bad = dict(ev); bad["amount"] = None
    assert post(bad) == (400, {"error": "MISSING_FIELD"})
    for v in (0, -5, 10.5, "100", True):
        bad = dict(ev); bad["amount"] = v
        assert post(bad) == (400, {"error": "INVALID_FIELD"}), v
    bad = dict(ev); bad["rail"] = "SWIFT"
    assert post(bad) == (400, {"error": "INVALID_FIELD"})
    bad = dict(ev); bad["ts"] = "2026-12-10 22:05:00"
    assert post(bad) == (400, {"error": "INVALID_FIELD"})
    bad = dict(ev); bad["type"] = "WIRE"
    assert post(bad) == (400, {"error": "UNKNOWN_TYPE"})
    bad = dict(ev); bad["session_id"] = "NOPE"
    assert post(bad) == (400, {"error": "UNKNOWN_SESSION"})
    bad = dict(ev); bad["account_id"] = "A-404"
    assert post(bad) == (400, {"error": "UNKNOWN_ACCOUNT"})
    bad = transfer(sid, 2, ts(22, 5), 100, rail="INTERNAL", cp="A-404")
    assert post(bad) == (400, {"error": "UNKNOWN_ACCOUNT"})
    bad = json.loads(json.dumps(ev)); del bad["counterparty"]["first_seen"]
    assert post(bad) == (400, {"error": "MISSING_FIELD"})
    # memo may be absent or null, extra fields ignored
    ok = dict(ev); ok["memo"] = None; ok["whatever"] = 1
    st, body = post(ok)
    assert st == 200 and body["decision"] == "APPROVE" and body["balance_after"] == 99900


# ------------------------------------------------------------------ ordering / idempotency
def test_out_of_order_duplicates_and_stale():
    sid = new_session()

    async def run():
        from httpx import ASGITransport, AsyncClient
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t") as ac:
            async def send(ev, delay=0):
                await asyncio.sleep(delay)
                r = await ac.post("/decide", json=ev)
                return r.status_code, r.json()
            # seq 3 arrives before seq 2
            e2 = transfer(sid, 2, ts(22, 5), 60000)
            e3 = transfer(sid, 3, ts(22, 6), 60000)
            r3, r2 = await asyncio.gather(send(e3), send(e2, 0.05))
            assert r2[1]["decision"] == "APPROVE" and r2[1]["balance_after"] == 40000
            assert r3[1]["decision"] == "DECLINE" and r3[1]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
            # duplicate -> same answer; different payload -> mismatch
            assert await send(e2) == r2
            e2b = dict(e2); e2b["amount"] = 1
            assert await send(e2b) == (409, {"error": "PAYLOAD_MISMATCH"})
            # seq 4 lost: seq 5 waits gap timeout then is processed; late 4 is stale
            e5 = transfer(sid, 5, ts(22, 8), 100)
            r5 = await send(e5)
            assert r5[0] == 200 and r5[1]["balance_after"] == 39900
            e4 = transfer(sid, 4, ts(22, 7), 100)
            assert await send(e4) == (409, {"error": "STALE_SEQ"})
            # duplicate while still pending shares the answer
            e7 = transfer(sid, 7, ts(22, 10), 100)
            e6 = transfer(sid, 6, ts(22, 9), 100)
            ra, rb, rc = await asyncio.gather(send(e7), send(e7, 0.02), send(e6, 0.05))
            assert ra == rb and ra[1]["balance_after"] == 39700
    asyncio.run(run())


def test_slow_event_duplicate_and_gap_while_busy(monkeypatch):
    """A slow event (e.g. waiting for its rules to compile): its duplicate shares the answer,
    and a missing seq behind it still times out on schedule, so its late copy is stale."""
    from app import session as S
    sid = new_session()
    orig = S.Session.process

    async def slow(self, ev, arrived):
        if ev["session_id"] == sid and ev["seq"] == 2:
            await asyncio.sleep(1.0)
        return await orig(self, ev, arrived)
    monkeypatch.setattr(S.Session, "process", slow)

    async def run():
        from httpx import ASGITransport, AsyncClient
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t") as ac:
            async def send(ev, delay=0):
                await asyncio.sleep(delay)
                r = await ac.post("/decide", json=ev)
                return r.status_code, r.json()
            e2 = transfer(sid, 2, ts(22, 5), 100)
            e3 = transfer(sid, 3, ts(22, 6), 100)
            e4 = transfer(sid, 4, ts(22, 7), 100)
            r2, r2dup, r4, r3late = await asyncio.wait_for(asyncio.gather(
                send(e2), send(e2, 0.1), send(e4, 0.15), send(e3, 0.7)), 5)
            assert r2 == r2dup and r2[0] == 200 and r2[1]["balance_after"] == 99900
            assert r3late == (409, {"error": "STALE_SEQ"})
            assert r4[0] == 200 and r4[1]["balance_after"] == 99800
    asyncio.run(run())


def test_rush_hour_concurrency():
    sid = new_session(accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}])

    async def run():
        from httpx import ASGITransport, AsyncClient
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t") as ac:
            evs = [transfer(sid, s, ts(22, 10, s), 1000) for s in range(2, 32)]
            import random
            random.shuffle(evs)
            rs = await asyncio.gather(*[ac.post("/decide", json=e) for e in evs])
            res = {e["seq"]: r.json() for e, r in zip(evs, rs)}
            approved = [s for s in sorted(res) if res[s]["decision"] == "APPROVE"]
            assert approved == list(range(2, 12))
            assert res[12]["reason_codes"] == ["INSUFFICIENT_FUNDS"] and res[31]["balance_after"] == 0
    asyncio.run(run())


# ------------------------------------------------------------------ rules / ledger
def test_hold_capacity_freeze_verdicts_internal():
    rules = [
        rule("R-HOLD", OUT("HOLD", "MULE_ACTIVITY", when=LEAF("event.amount", "gte", 5000))),
        rule("R-DEC", OUT("DECLINE", "ACCOUNT_TAKEOVER", freeze=True, stop=True,
                          when=LEAF("event.amount", "gte", 40000)), priority=5),
    ]
    sid = new_session(rules, cap=2)
    s, b = post(transfer(sid, 2, ts(22, 1), 5000, cp="A-2", rail="INTERNAL"))
    assert b["decision"] == "HOLD" and b["balance_after"] == 95000 and b["matched_rules"] == ["R-HOLD"]
    s, b = post(transfer(sid, 3, ts(22, 2), 6000))
    assert b["decision"] == "HOLD" and b["balance_after"] == 89000
    s, b = post(transfer(sid, 4, ts(22, 3), 7000))          # capacity used up this hour
    assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert b["matched_rules"] == ["R-HOLD"] and b["balance_after"] == 82000
    s, b = post(transfer(sid, 5, ts(23, 0), 5000))          # new hour, new capacity
    assert b["decision"] == "HOLD"
    # LEGIT on the INTERNAL hold credits A-2; FRAUD on seq 3 releases 6000
    ack = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
    assert post(ev_of(sid, 6, "ANALYST_VERDICT", ts(23, 1), ref_seq=2, verdict="LEGIT")) == (200, ack)
    assert post(ev_of(sid, 7, "ANALYST_VERDICT", ts(23, 2), ref_seq=3, verdict="FRAUD")) == (200, ack)
    assert post(ev_of(sid, 8, "ANALYST_VERDICT", ts(23, 3), ref_seq=3, verdict="FRAUD")) == (200, ack)
    s, b = post(ev_of(sid, 9, "SALARY_CREDIT", ts(23, 4), customer=C("C-2"), account_id="A-2",
                      amount=1, source="ACME"))
    assert b == {**b, "decision": "APPROVE", "reason_codes": ["NONE"], "balance_after": 55001}
    s, b = post(transfer(sid, 10, ts(23, 5), 100))
    assert b["balance_after"] == 77000 - 100 + 6000
    # FRAUD verdict on transfer seq 3 confirms payee X-9
    # Freeze: strictest decision wins, freeze applied, later money-out declined
    s, b = post(transfer(sid, 11, ts(23, 6), 40000))
    assert b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert b["matched_rules"] == ["R-DEC"] and b["reason_codes"] == ["ACCOUNT_TAKEOVER"]
    s, b = post(transfer(sid, 12, ts(23, 7), 10))
    assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["matched_rules"] == [] and b["actions"] == []
    s, b = post(ev_of(sid, 13, "REMITTANCE_IN", ts(23, 8), customer=C(), account_id="A-1",
                      amount=10, source_country="AE"))
    assert b["decision"] == "APPROVE"


def test_multiple_matches_strictest_wins_and_reasons():
    rules = [
        rule("R-B", OUT("HOLD", "ACCOUNT_TAKEOVER", when=LEAF("event.amount", "gt", 10)), priority=20),
        rule("R-A", OUT("APPROVE", "NONE", when=LEAF("event.amount", "gt", 10)), priority=20),
        rule("R-C", OUT("DECLINE", "MULE_ACTIVITY", when=LEAF("event.amount", "gt", 10)), priority=30),
        rule("R-D", OUT("DECLINE", "CARD_TESTING", when=LEAF("event.amount", "gt", 10)), priority=40, enabled=False),
    ]
    sid = new_session(rules)
    s, b = post(transfer(sid, 2, ts(22, 1), 100))
    assert b["matched_rules"] == ["R-A", "R-B", "R-C"]
    # organisers' clarification: reasons only from matched rules with the winning decision
    assert b["decision"] == "DECLINE" and b["reason_codes"] == ["MULE_ACTIVITY"]
    assert b["actions"] == []

    rules = [
        rule("R-1", OUT("DECLINE", "CARD_TESTING", when=LEAF("event.amount", "gt", 10)), priority=50),
        rule("R-2", OUT("HOLD", "MULE_ACTIVITY", when=LEAF("event.amount", "gt", 10)), priority=10),
        rule("R-3", OUT("DECLINE", "ACCOUNT_TAKEOVER", when=LEAF("event.amount", "gt", 10)), priority=20),
        rule("R-4", OUT("DECLINE", "NONE", when=LEAF("event.amount", "gt", 10)), priority=30),
    ]
    sid = new_session(rules)
    s, b = post(transfer(sid, 2, ts(22, 1), 100))
    assert b["matched_rules"] == ["R-2", "R-3", "R-4", "R-1"]
    # organisers' clarification: NONE is left out when there are other reasons
    assert b["decision"] == "DECLINE" and b["reason_codes"] == ["ACCOUNT_TAKEOVER", "CARD_TESTING"]


def test_default_used_when_nothing_matches():
    rules = [rule("R-1", OUT("DECLINE", "MULE_ACTIVITY", when=LEAF("event.amount", "gt", 10 ** 12)))]
    sid = new_session(rules, default=("HOLD", "SOCIAL_ENGINEERING_SCAM"))
    s, b = post(transfer(sid, 2, ts(22, 1), 100))
    assert b["decision"] == "HOLD" and b["reason_codes"] == ["SOCIAL_ENGINEERING_SCAM"]
    assert b["matched_rules"] == []


# ------------------------------------------------------------------ operators
def test_operator_semantics():
    from app.facts import MISSING, eval_leaf
    assert eval_leaf(True, "eq", 1) is False
    assert eval_leaf(1, "eq", True) is False
    assert eval_leaf(MISSING, "neq", 5) is False
    assert eval_leaf(MISSING, "not_in", [1]) is False
    assert eval_leaf(None, "is_missing", None) is True
    assert eval_leaf(5, "in", []) is False and eval_leaf(5, "not_in", []) is True
    assert eval_leaf(5, "not_in", ["5"]) is True
    assert eval_leaf("Send Cash NOW", "contains_any", ["cash"]) is True
    assert eval_leaf("x", "contains_any", [""]) is True
    assert eval_leaf("x", "contains_any", []) is False
    assert eval_leaf(5, "contains_any", ["5"]) is False
    assert eval_leaf("7000", "gt", 10) is False
    assert eval_leaf(10 ** 15, "gt", 2 ** 40) is True
    assert eval_leaf("a", "eq", "A") is False


# ------------------------------------------------------------------ features & facts
def test_features_and_facts():
    reads = ["f.failed_logins_20m", "f.failed_25m", "f.dev_fail_30m", "f.devices_60m",
             "f.mins_since_sim_swap", "f.mins_since_login", "f.mins_since_fail",
             "f.mins_since_reset", "f.last_reset_method", "f.mins_since_device_change", "f.new_device",
             "f.out_count_10m", "f.out_cnt_60m", "f.out_sum_30m", "f.out_sum_30m_inc",
             "f.out_new_sum_90m", "f.tr_max_60m", "f.mins_since_out", "f.last_memo", "f.last_out_memo",
             "f.senders_15m", "f.payers_60m", "f.senders_to_cp_60m", "f.cp_senders_30m",
             "f.card_30m", "f.card_max_120m", "f.dev_big_60m", "f.dev_people_60m", "f.cust_amt_60m",
             "f.agents_90m", "f.cash_count_60m", "f.cashouts_10m", "f.cash_max_45m", "f.bills_20m",
             "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
             "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
             "counterparty.mins_since_beneficiary_add", "event.amount", "f.made_up_score"]
    when = {"any": [LEAF(n, "is_missing", None) for n in reads]}
    rules = [rule("R-READ", OUT("APPROVE", "NONE", when={"all": [when, LEAF("event.amount", "lt", 0)]}))]
    sid = new_session(rules, accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                                       {"account_id": "A-2", "customer_id": "C-2", "balance": 100000}])
    seq = [1]

    def nxt():
        seq[0] += 1
        return seq[0]

    post(ev_of(sid, nxt(), "LOGIN", ts(22, 0), customer=C(), device_id="D-1", geo="Dhaka", success=False))
    post(ev_of(sid, nxt(), "LOGIN", ts(22, 1), customer=C(), device_id="D-2", geo="Dhaka", success=True))
    post(ev_of(sid, nxt(), "LOGIN", ts(22, 2), customer=C(), device_id="D-1", geo="Dhaka", success=False))
    post(ev_of(sid, nxt(), "SIM_SWAP", ts(22, 3), customer=C()))
    post(ev_of(sid, nxt(), "PASSWORD_RESET", ts(22, 4), customer=C(), device_id="D-1", method="CALL_CENTER"))
    post(ev_of(sid, nxt(), "DEVICE_CHANGE", ts(22, 5), customer=C(), old_device_id="D-1", new_device_id="D-9"))
    post(ev_of(sid, nxt(), "BENEFICIARY_ADD", ts(22, 6), customer=C(),
               beneficiary={"account_id": "X-5", "bank": "B", "name": "N"}))
    post(transfer(sid, nxt(), ts(22, 10), 20000, cp="X-5", memo="rent"))                 # new payee
    post(transfer(sid, nxt(), ts(22, 12), 15000, cp="X-5", acct="A-2", cust=C("C-2"), device="D-1"))
    post(ev_of(sid, nxt(), "MFS_CASHOUT", ts(22, 14), customer=C(), account_id="A-1", amount=3000,
               agent_id="AG-1", geo="Dhaka"))
    post(ev_of(sid, nxt(), "CARD_TXN", ts(22, 15), customer=C(), account_id="A-1", amount=50, card_id="K-1",
               merchant={"id": "M", "category": "GROCERY", "country": "BD"}, entry_mode="ONLINE"))
    post(ev_of(sid, nxt(), "BILL_PAY", ts(22, 16), customer=C(), account_id="A-1", amount=500,
               biller_category="ELECTRICITY"))
    st, b = post(transfer(sid, nxt(), ts(22, 20), 60000, cp="X-5", first_seen="2026-11-30",
                          geo="Dhaka", device="D-1"))
    f = b["facts"]
    assert "event.amount" not in f and "f.made_up_score" not in f
    exp = {
        "f.failed_logins_20m": 2, "f.failed_25m": 2, "f.dev_fail_30m": 2, "f.devices_60m": 2,
        "f.mins_since_sim_swap": 17, "f.mins_since_login": 19, "f.mins_since_fail": 18,
        "f.mins_since_reset": 16, "f.last_reset_method": "CALL_CENTER", "f.mins_since_device_change": 15,
        "f.new_device": "D-9", "f.out_count_10m": 4, "f.out_cnt_60m": 4,
        "f.out_sum_30m": 20000 + 3000 + 50 + 500, "f.out_sum_30m_inc": 23550 + 60000,
        "f.out_new_sum_90m": 20000, "f.tr_max_60m": 20000, "f.mins_since_out": 4,
        "f.last_memo": "rent", "f.last_out_memo": None,
        "f.senders_15m": 2, "f.payers_60m": 2, "f.senders_to_cp_60m": 2, "f.cp_senders_30m": 2,
        "f.card_30m": None, "f.card_max_120m": None, "f.dev_big_60m": 2, "f.dev_people_60m": 2,
        "f.cust_amt_60m": 20000, "f.agents_90m": 1, "f.cash_count_60m": 1, "f.cashouts_10m": 1,
        "f.cash_max_45m": 3000, "f.bills_20m": 1,
        "account.balance": 100000 - 20000 - 3000 - 50 - 500, "txn.hour": 22, "txn.geo_is_home": False,
        "txn.amount_pct_of_monthly_avg": 200, "counterparty.is_new": False,
        "counterparty.first_seen_days": 10, "counterparty.confirmed_fraud": False,
        "counterparty.mins_since_beneficiary_add": 14,
    }
    for k, v in exp.items():
        assert f.get(k, "<absent>") == v and type(f.get(k)) is type(v), (k, f.get(k, "<absent>"), v)
