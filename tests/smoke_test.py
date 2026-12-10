"""Smoke test: plays one short night against a running Night Watch API and prints a checklist.

    python tests/smoke_test.py https://error404-night-watch.onrender.com
    python tests/smoke_test.py http://127.0.0.1:7860          (a local server)

Every run uses a new session_id, so it can be run again and again.
Exit code 0 means every check passed.
"""
import asyncio
import json
import sys
import time

import httpx

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:7860").rstrip("/")
SID = f"SMOKE-{int(time.time())}"
RULE = ("If the amount is 20000 Taka or more, hold it for the analysts as mule activity "
        "and keep checking the rest.")
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 1000,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}
results = []


def ts(minute):
    return f"2026-12-10T23:{minute:02d}:00+06:00"


def transfer(seq, minute, amount, sid=None):
    return {"session_id": sid or SID, "seq": seq, "type": "TRANSFER", "ts": ts(minute),
            "received_at": ts(minute), "customer": CUST, "account_id": "A-1", "amount": amount,
            "rail": "NPSB", "device_id": "D-1", "geo": "Rajshahi",
            "counterparty": {"account_id": "X-9", "bank": "Eastern Bank", "name": "Payee",
                             "first_seen": None}}


def check(name, ok, got):
    results.append(ok)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    if not ok:
        print(f"       got: {json.dumps(got, ensure_ascii=False)[:300]}")


async def main():
    async with httpx.AsyncClient(base_url=BASE, timeout=20) as c:
        async def post(ev, raw=None):
            r = await c.post("/decide", content=raw if raw is not None else json.dumps(ev),
                             headers={"content-type": "application/json"})
            return r.status_code, r.json()

        print(f"Testing {BASE}  (session {SID})\n")
        r = await c.get("/health")
        check("1. GET /health answers 200 {\"status\":\"ok\"}", r.status_code == 200 and r.json() == {"status": "ok"},
              r.text)

        start = {"session_id": SID, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
                 "config": {"night_start": "2026-12-10T22:30:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
                            "hold_capacity_per_hour": 5, "gap_timeout_ms": 1500,
                            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 50000}],
                            "rules": {"version": "smoke-1",
                                      "default": {"decision": "APPROVE", "reason": "NONE"},
                                      "rules": [{"id": "R-BIG", "priority": 10, "enabled": True, "text": RULE}]}}}
        st, b = await post(start)
        check("2. SESSION_START (balance 50000, one spoken rule) is acknowledged", st == 200 and b.get("decision") == "ACK", b)

        st, b = await post(transfer(2, 1, 25000))
        print(f"       the rule says: {RULE}")
        print(f"       answer: {json.dumps(b, ensure_ascii=False)}")
        check("3. transfer of 25000 -> HOLD by R-BIG (mule activity), 25000 reserved, balance 25000",
              st == 200 and b.get("decision") == "HOLD" and b.get("matched_rules") == ["R-BIG"]
              and b.get("reason_codes") == ["MULE_ACTIVITY"] and b.get("balance_after") == 25000, b)

        st, b3 = await post(transfer(3, 2, 1000))
        check("4. transfer of 1000 -> no rule matches, ruleset default APPROVE, balance 24000",
              st == 200 and b3.get("decision") == "APPROVE" and b3.get("matched_rules") == []
              and b3.get("balance_after") == 24000, b3)

        st, again = await post(transfer(3, 2, 1000))
        check("5. the same event sent twice -> exactly the same answer (idempotency)", (st, again) == (200, b3), again)

        changed = transfer(3, 2, 999)
        st, b = await post(changed)
        check("6. same seq with a different payload -> 409 PAYLOAD_MISMATCH",
              (st, b) == (409, {"error": "PAYLOAD_MISMATCH"}), b)

        salary = {"session_id": SID, "seq": 5, "type": "SALARY_CREDIT", "ts": ts(4), "received_at": ts(4),
                  "customer": CUST, "account_id": "A-1", "amount": 10000, "source": "ACME Ltd"}

        async def later(ev, delay):
            await asyncio.sleep(delay)
            return await post(ev)
        (s5, b5), (s4, b4) = await asyncio.gather(post(salary), later(transfer(4, 3, 2000), 0.2))
        check("7. out of order: seq 5 (salary +10000) arrives before seq 4 (transfer 2000) -> "
              "4 is applied first (22000), then 5 (32000)",
              s4 == 200 and s5 == 200 and b4.get("balance_after") == 22000 and b5.get("balance_after") == 32000,
              {"seq4": b4, "seq5": b5})

        verdict = {"session_id": SID, "seq": 6, "type": "ANALYST_VERDICT", "ts": ts(5), "received_at": ts(5),
                   "ref_seq": 2, "verdict": "FRAUD"}
        st, b = await post(verdict)
        st7, b7 = await post(transfer(7, 6, 100))
        check("8. analyst says FRAUD for the held 25000 -> money released: next transfer of 100 "
              "leaves 56900", st == 200 and st7 == 200 and b7.get("balance_after") == 56900, b7)

        t0 = time.time()
        st9, b9 = await post(transfer(9, 8, 100))          # seq 8 is "lost"
        waited = time.time() - t0
        st8, b8 = await post(transfer(8, 7, 100))          # ...and arrives too late
        check(f"9. seq 8 lost: seq 9 waits the gap timeout ({waited:.1f}s) then is processed; "
              "the late seq 8 -> 409 STALE_SEQ",
              st9 == 200 and b9.get("balance_after") == 56800 and (st8, b8) == (409, {"error": "STALE_SEQ"}),
              {"seq9": b9, "late seq8": b8})

        st, b = await post(None, raw='{"session_id": "x", "seq": ')
        check("10. broken JSON -> 400 MALFORMED_JSON", (st, b) == (400, {"error": "MALFORMED_JSON"}), b)
        no_amount = transfer(10, 9, 100)
        del no_amount["amount"]
        st, b = await post(no_amount)
        check("11. transfer without amount -> 400 MISSING_FIELD", (st, b) == (400, {"error": "MISSING_FIELD"}), b)
        st, b = await post(transfer(2, 1, 100, sid="NO-SUCH-NIGHT"))
        check("12. event for a night that never started -> 400 UNKNOWN_SESSION",
              (st, b) == (400, {"error": "UNKNOWN_SESSION"}), b)

        end = {"session_id": SID, "seq": 10, "type": "SESSION_END", "ts": ts(10), "received_at": ts(10)}
        st, b = await post(end)
        check("13. SESSION_END is acknowledged", st == 200 and b.get("decision") == "ACK", b)

    print(f"\n{sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
