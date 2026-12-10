"""One simulated night: sequencer + bank ledger + decision pipeline.

Everything for a night runs on the single asyncio event loop, and events are
applied strictly in seq order by one "pump" at a time, so balances can never
race even when 30 requests for the same account arrive together.
"""
import asyncio
import json
import time

from . import compiler
from .facts import MISSING, FactContext, Hist, cond_facts, eval_cond
from .keywords import (MONEY_IN_TYPES, MONEY_OUT_TYPES, REPORTABLE, SEVERITY)
from .validation import parse_ts

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
START_WAIT_S = 6.0       # SESSION_START waits at most this long for its rules before the ACK (8 s limit)
COMPILE_WAIT_S = 5.5     # RULES_UPDATE waits at most this long, counted from the earliest waiting event


def canonical(ev):
    """Payload identity for duplicate detection (received_at excluded)."""
    body = {k: v for k, v in ev.items() if k != "received_at"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class Account:
    __slots__ = ("id", "customer_id", "balance", "frozen")

    def __init__(self, aid, cid, balance):
        self.id, self.customer_id, self.balance, self.frozen = aid, cid, balance, False


class Hold:
    __slots__ = ("account_id", "amount", "internal_to", "open")

    def __init__(self, account_id, amount, internal_to):
        self.account_id, self.amount, self.internal_to, self.open = account_id, amount, internal_to, True


class Pending:
    __slots__ = ("ev", "canon", "future", "arrived")

    def __init__(self, ev, canon, future, arrived):
        self.ev, self.canon, self.future, self.arrived = ev, canon, future, arrived


class Session:
    def __init__(self, start_ev):
        cfg = start_ev["config"]
        self.id = start_ev["session_id"]
        self.created = time.time()
        self.gap_s = max(0, cfg["gap_timeout_ms"]) / 1000.0
        self.hold_cap = cfg["hold_capacity_per_hour"]
        self.accounts = {a["account_id"]: Account(a["account_id"], a["customer_id"], a["balance"])
                         for a in cfg["accounts"]}
        self.next_seq = start_ev["seq"]
        self.done = {}          # seq -> (status, body, canon)
        self.skipped = set()    # seqs given up after the gap timeout
        self.pending = {}       # seq -> Pending (stays here while it is being processed)
        self.inflight = None    # seq being processed right now
        self.pumping = False
        self.timer = None
        self.history = []       # Hist entries, seq order
        self.by_seq = {}        # seq -> processed event
        self.holds = {}         # seq -> Hold
        self.hold_used = {}     # "YYYY-MM-DDTHH" -> number of final HOLDs
        self.confirmed_fraud = set()
        self.ruleset = None     # compiler.RulesetHandle

    # ------------------------------------------------------------------ sequencer
    async def submit(self, ev):
        """Entry point for a valid event of this night. Returns (status, body)."""
        seq = ev["seq"]
        canon = canonical(ev)
        if seq in self.done:
            st, body, c = self.done[seq]
            return (st, body) if c == canon else (409, {"error": "PAYLOAD_MISMATCH"})
        if seq in self.pending:             # waiting, or being processed right now
            p = self.pending[seq]
            if p.canon != canon:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(p.future)
        if seq in self.skipped or seq < self.next_seq:
            return 409, {"error": "STALE_SEQ"}
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self.pending[seq] = Pending(ev, canon, fut, loop.time())
        if ev["type"] == "RULES_UPDATE":
            compiler.prepare(ev["rules"])   # start compiling now, even while an earlier seq is missing
        await self.pump()
        return await asyncio.shield(fut)

    async def pump(self):
        if self.pumping:
            self._gap_check()               # busy: a missing seq can still time out meanwhile
            return
        self.pumping = True
        try:
            while True:
                while self.next_seq in self.skipped:
                    self.next_seq += 1
                p = self.pending.get(self.next_seq)
                if p is not None:
                    self.inflight = self.next_seq
                    try:
                        st, body = await self.process(p.ev, p.arrived)
                    except Exception as exc:     # never take the night down
                        st, body = self.safe_fallback(p.ev, exc)
                    self.done[self.next_seq] = (st, body, p.canon)
                    del self.pending[self.next_seq]
                    self.inflight = None
                    if not p.future.done():
                        p.future.set_result((st, body))
                    self.next_seq += 1
                    continue
                if self._gap_check():
                    continue
                break
        finally:
            self.pumping = False

    def _gap_check(self):
        """Give up missing seqs once the earliest waiting event has waited gap_timeout_ms.
        Also runs while an earlier event is still being processed (e.g. waiting for its rules
        to compile), so the give-up time never depends on our own processing time.
        Returns True if seqs were given up."""
        waiting = [s for s in self.pending if s != self.inflight]
        if not waiting:
            return False
        first = self.next_seq + 1 if self.inflight is not None else self.next_seq
        missing = [s for s in range(first, min(waiting)) if s not in self.skipped]
        if not missing:
            return False
        loop = asyncio.get_running_loop()
        deadline = min(self.pending[s].arrived for s in waiting) + self.gap_s
        now = loop.time()
        if now >= deadline:
            self.skipped.update(missing)
            return True
        self._arm(deadline - now)
        return False

    def _arm(self, delay):
        if self.timer is not None:
            self.timer.cancel()
        loop = asyncio.get_running_loop()
        self.timer = loop.call_later(delay + 0.002, lambda: asyncio.ensure_future(self.pump()))

    def safe_fallback(self, ev, exc):
        import traceback
        traceback.print_exc()
        if ev.get("type") in MONEY_IN_TYPES | MONEY_OUT_TYPES:
            acct = self.accounts.get(ev.get("account_id"))
            bal = acct.balance if acct else None
            return 200, {"decision": "APPROVE" if ev["type"] in MONEY_IN_TYPES else "DECLINE",
                         "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                         "balance_after": bal, "facts": {}, "explanation": f"internal error: {exc}"}
        return 200, dict(ACK)

    # ------------------------------------------------------------------ pipeline
    async def process(self, ev, arrived):
        typ = ev["type"]
        seq = ev["seq"]
        t = parse_ts(ev["ts"])
        if typ in MONEY_IN_TYPES:
            body = self._money_in(ev)
        elif typ in MONEY_OUT_TYPES:
            body = await self._money_out(ev, t, arrived)
        else:
            body = dict(ACK)
            if typ == "SESSION_START":
                self.ruleset = compiler.prepare(ev["config"]["rules"])
                await self._await_rules(arrived + START_WAIT_S)
            elif typ == "RULES_UPDATE":
                self.ruleset = compiler.prepare(ev["rules"])
                first = min([arrived] + [p.arrived for p in self.pending.values()])
                await self._await_rules(first + COMPILE_WAIT_S)
            elif typ == "ANALYST_VERDICT":
                self._verdict(ev)
        self.history.append(Hist(seq, typ, t, ev))
        self.by_seq[seq] = (ev, body)
        return 200, body

    async def _await_rules(self, until):
        """Give the rule compiler time to finish (bounded) before this ruleset event is answered.
        The grader sends nothing after SESSION_START until its ACK, and events after a RULES_UPDATE
        queue behind it, so the whole night normally runs on the AI-compiled rules. If the AI is
        slower than this, the deterministic parse is used until its answer arrives; no later event
        waits again."""
        budget = until - asyncio.get_running_loop().time()
        await self.ruleset.resolve(max(0.0, budget))

    def _money_in(self, ev):
        acct = self.accounts[ev["account_id"]]
        acct.balance += ev["amount"]
        return {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [],
                "actions": [], "balance_after": acct.balance, "facts": {},
                "explanation": f"APPROVE: incoming {ev['type']} of {ev['amount']} credited; "
                               f"money coming in is always credited, no rules apply."}

    async def _money_out(self, ev, t, arrived):
        acct = self.accounts[ev["account_id"]]
        amount = ev["amount"]
        if acct.frozen:
            return {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [],
                    "actions": [], "balance_after": acct.balance, "facts": {},
                    "explanation": f"DECLINE: account {acct.id} is frozen."}
        if acct.balance < amount:
            return {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [],
                    "actions": [], "balance_after": acct.balance, "facts": {},
                    "explanation": f"DECLINE: available balance {acct.balance} is lower than amount {amount}."}

        # ---- step 4: rule engine
        default, rules = await self.ruleset.resolve(0)       # waiting happened at the ruleset event
        ctx = FactContext(ev, t, self.history, acct.balance, self.confirmed_fraud)
        enabled = [r for r in rules if r.enabled]
        order = sorted(enabled, key=lambda r: (r.priority, r.id))
        matched = []
        for r in order:
            if r.when is None:          # rule could not be compiled: never matches
                continue
            if eval_cond(r.when, ctx):
                matched.append(r)
                if r.stop:
                    break
        names = []
        for r in order:
            if r.when is not None:
                cond_facts(r.when, names)
        facts = {}
        for n in names:
            if n in REPORTABLE:
                v = ctx.get(n)
                facts[n] = None if v is MISSING else v

        if matched:
            # strictest decision wins (DECLINE > HOLD > APPROVE); reason_codes come only from the
            # matched rules with that winning decision (organisers' clarification), in evaluation order
            decision = max((r.decision for r in matched), key=lambda d: SEVERITY[d])
            reasons = []
            for r in matched:
                if r.decision == decision and r.reason != "NONE" and r.reason not in reasons:
                    reasons.append(r.reason)
            reasons = reasons or ["NONE"]
        else:
            decision = default["decision"]
            reasons = [default["reason"]]
        matched_ids = [r.id for r in matched]

        # ---- step 5: hold capacity
        capped = False
        if decision == "HOLD":
            hour = ev["ts"][:13]
            if self.hold_used.get(hour, 0) >= self.hold_cap:
                decision, reasons, capped = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"], True
            else:
                self.hold_used[hour] = self.hold_used.get(hour, 0) + 1

        # ---- step 6: freeze
        actions = []
        if decision == "DECLINE" and any(r.decision == "DECLINE" and r.freeze for r in matched):
            actions = [{"type": "FREEZE", "account_id": acct.id}]
            acct.frozen = True

        # ---- step 7: apply money effect
        internal_to = None
        if ev["type"] == "TRANSFER" and ev.get("rail") == "INTERNAL":
            internal_to = ev["counterparty"]["account_id"]
        if decision == "APPROVE":
            acct.balance -= amount
            if internal_to in self.accounts:
                self.accounts[internal_to].balance += amount
        elif decision == "HOLD":
            acct.balance -= amount
            self.holds[ev["seq"]] = Hold(acct.id, amount, internal_to)

        expl = self._explain(decision, reasons, matched_ids, facts, capped, actions)
        return {"decision": decision, "reason_codes": reasons, "matched_rules": matched_ids,
                "actions": actions, "balance_after": acct.balance, "facts": facts,
                "explanation": expl}

    @staticmethod
    def _explain(decision, reasons, matched_ids, facts, capped, actions):
        def fmt(v):
            return json.dumps(v, ensure_ascii=False)
        fact_s = ", ".join(f"{k}={fmt(v)}" for k, v in facts.items()) or "none"
        if matched_ids:
            head = f"{decision} by {', '.join(matched_ids)} ({', '.join(reasons)})"
        else:
            head = f"{decision} by ruleset default ({', '.join(reasons)})"
        if capped:
            head = (f"APPROVE: rules said HOLD ({', '.join(matched_ids) or 'default'}) but this hour's "
                    f"analyst hold capacity is used up (HOLD_CAPACITY_EXCEEDED)")
        if actions:
            head += "; account frozen"
        return f"{head}; facts: {fact_s}."

    def _verdict(self, ev):
        ref = ev["ref_seq"]
        if ref not in self.by_seq:
            return                      # never processed / given up / in the future
        target, resp = self.by_seq[ref]
        hold = self.holds.get(ref)
        if hold is not None and hold.open and resp.get("decision") == "HOLD":
            hold.open = False
            if ev["verdict"] == "FRAUD":
                self.accounts[hold.account_id].balance += hold.amount       # released
            elif hold.internal_to in self.accounts:                         # captured
                self.accounts[hold.internal_to].balance += hold.amount
        if ev["verdict"] == "FRAUD" and target.get("type") == "TRANSFER":
            self.confirmed_fraud.add(target["counterparty"]["account_id"])
