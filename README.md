# Night Watch — Real-Time Fraud Rule Engine

**Byte City AI Hackathon · RUET CSE Fest 2K27 · Mission 01 (Online Preliminary)**

Night Watch is the real-time rule engine of the fictional *Byte City Bank*. It receives every banking
event of a simulated night through one HTTP endpoint and returns the single correct decision for it.
It keeps every balance right under concurrency, repairs messy delivery (out of order, duplicated, late
or lost events), and enforces fraud rules that the bank's risk desk writes in **plain English** and
replaces in the middle of the night.

---

## Team

**Team name:** Error_404

| Role | Name | University |
|------|------|------------|
| Team leader | Ifti Bin Islam Mahin | AUST |
| Member | Jannatul Nayem | AUST |
| Member | Nazim Raian Khan | AUST |
| Member | Sadia Sultana | AUST |

**Deployed base URL:** https://error404-night-watch.onrender.com  

---

## Table of contents

1. [What the service does](#1-what-the-service-does)
2. [API](#2-api)
3. [Architecture](#3-architecture)
4. [How a spoken rule becomes an exact rule](#4-how-a-spoken-rule-becomes-an-exact-rule)
5. [Bank mechanics implemented](#5-bank-mechanics-implemented)
6. [Design decisions and assumptions](#6-design-decisions-and-assumptions)
7. [Setup and running](#7-setup-and-running)
8. [Testing](#8-testing)
9. [Deployment](#9-deployment)
10. [Tech stack](#10-tech-stack)
11. [AI models and AI tools used](#11-ai-models-and-ai-tools-used)
12. [Credits](#12-credits)
13. [Project structure](#13-project-structure)

---

## 1. What the service does

For every event of a night (`session_id`), the service:

1. **puts the event in its right place** in the order of its night (`seq`), holding early events back and
   giving up on a missing one after `config.gap_timeout_ms`;
2. **keeps the bank's state** for that night: available balances, open holds, frozen accounts, the
   hourly analyst hold capacity, confirmed-fraud payees and the full event history;
3. **reads the live ruleset**: English rule texts are compiled into exact condition trees using the
   published keyword table, and evaluated with the strict operator semantics of the rule language;
4. **returns one deterministic response** synchronously: decision, reason codes, matched rules,
   actions, balance after, the facts the live rules read, and a human-readable explanation.

## 2. API

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/health` | Returns `{"status":"ok"}` with HTTP 200. |
| `POST` | `/decide` | One event in (JSON), one decision out (JSON). Every event type uses this route. |

Example response for a money-out event:

```json
{
  "decision": "HOLD",
  "reason_codes": ["ACCOUNT_TAKEOVER"],
  "matched_rules": ["R-ATO-03"],
  "actions": [],
  "balance_after": 65000,
  "facts": {"f.mins_since_sim_swap": 15, "counterparty.is_new": true,
            "f.out_count_10m": 0, "f.failed_logins_45m": 2},
  "explanation": "HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: f.mins_since_sim_swap=15, ..."
}
```

Non-money events return `{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}`.
Errors return `{"error": "<CODE>"}` with status 400 (`MALFORMED_JSON`, `MISSING_FIELD`,
`INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT`) or 409 (`PAYLOAD_MISMATCH`,
`STALE_SEQ`).

## 3. Architecture

```
            HTTP POST /decide
                   │
        ┌──────────▼───────────┐   400 errors answered immediately
        │  validation.py       │── (invalid events never take a seq's turn)
        └──────────┬───────────┘
                   │ valid event
        ┌──────────▼───────────┐   rulesets start compiling the moment they
        │  main.py             │── arrive (even out of order) → compiler.py
        └──────────┬───────────┘
                   │
        ┌──────────▼───────────────────────────────────────────┐
        │  session.py  (one Session per night, in memory)      │
        │  ┌───────────────┐   ┌─────────────────────────────┐ │
        │  │ Sequencer     │──▶│ Decision pipeline (§10.2)   │ │
        │  │ order, gaps,  │   │ 1 money in  2 frozen        │ │
        │  │ duplicates,   │   │ 3 funds     4 rule engine   │ │
        │  │ stale seqs    │   │ 5 hold cap  6 freeze 7 apply│ │
        │  └───────────────┘   └──────────────┬──────────────┘ │
        └──────────────────────────────────────┼───────────────┘
                                               │
                     ┌─────────────────────────▼─────────────┐
                     │ facts.py: event fields, built-in facts,│
                     │ 45+ history features, strict operators │
                     └────────────────────────────────────────┘
```

* **One process, one asyncio event loop, state in memory.** Every night is a `Session` object. Events of
  a night are applied strictly in `seq` order by a single "pump", so a rush of ~30 concurrent requests
  for the same account can never double-spend. Nights are fully isolated from each other.
* **Sequencer.** An event whose `seq` is ahead of the next expected one is held (its HTTP request stays
  open). When the missing event arrives, everything is processed in order. If it does not arrive within
  `gap_timeout_ms` (measured from when the waiting event arrived), the missing `seq`s are given up and a
  late copy is answered `409 STALE_SEQ`. A duplicate gets the exact stored response; if it is still
  waiting, it shares the same pending result. Same `seq` with a different payload is `409 PAYLOAD_MISMATCH`.

## 4. How a spoken rule becomes an exact rule

Rules arrive as English, for example:

> *"If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their
> SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep
> checking the rest."*

and must become:

```json
{"when": {"all": [{"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                  {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
 "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": false, "stop": false}
```

The compiler (`app/compiler.py`) works in layers:

1. **Outcome by fixed words (no AI).** The desk always uses the same words for the outcome
   ("approve/hold/decline it", "as an account takeover", "freeze the account",
   "don't check any further rules" / "keep checking the rest"), so these are read with regular
   expressions. This part is deterministic.
2. **Condition by an LLM, in small batches.** The rules of a ruleset are sent together (up to 4 per
   call) with a compact system prompt: the full keyword table (every event field, built-in fact and
   feature with its event types, key, window and whether the current event counts), the desk's
   speaking conventions and three worked examples. Temperature 0, JSON output. Batching keeps the
   number of calls low enough for free-tier quotas.
3. **Validation against the source text.** Every fact must exist in the keyword table (or be marked
   `unknown.*`, which the engine treats as *missing*, exactly as the rule language requires), every
   number must appear in the text, and every string must be quoted in the text or be a published enum
   value. An invalid answer is sent back to the model with the error for a corrected answer.
   A **second opinion** is taken from the deterministic parser (layer 5) for any condition where the
   model wrote `unknown.*` or picked a feature whose time window the text never mentions: if the
   parser's reading of that same condition (same operator and value) names exactly one valid fact, that
   fact is used.
4. **Free-tier model pool with fail-over.** Calls are spread over several free models, each with its
   own quota: Groq `gpt-oss-120b` first (1,000 requests/day), then Gemini Flash models and the other
   Groq models; three newer Gemini Flash models come last as spare quota, asked only when every model
   before them is busy. Rate-limited (429) or overloaded (503) models rest (one hour when a daily quota is used
   up), capacity is reserved per model so parallel calls go to different models, and a slow model is
   hedged by starting another one in parallel.
5. **Deterministic fallback parser** (`app/fallback_parser.py`). A rule parser written by hand for the
   published conventions. It covers any rule the LLM has not answered in time, and the LLM result
   replaces it as soon as it arrives. The engine never runs without rules.
6. **Waiting only where it is free.** Compiling counts towards the 8-second limit of the ruleset's own
   request (Rule Language §1.8), and the grader sends nothing else of a night until `SESSION_START` is
   acknowledged. So `SESSION_START` waits for its rules for at most 6 s before the ACK, and a
   `RULES_UPDATE` waits at most 5.5 s, counted from the earliest event queued behind it. The whole night
   normally runs on LLM-compiled rules, and payments never wait for the compiler themselves. If every
   provider is busy, a ruleset event waits its bounded time once and the night continues on the
   parser's rules; if every key is rejected, nothing waits at all.
7. **Caching and early start.** Every rule text is compiled once and cached, so the same text always
   means the same rule. Compilation starts the moment a `SESSION_START`/`RULES_UPDATE` arrives, even
   while an earlier `seq` is still missing. A `422` is never returned, because it is never the
   expected answer (Rule Language §1.8).

## 5. Bank mechanics implemented

* **Ledger:** available balance = opening balance + credits − approved debits − open holds. APPROVE
  debits, HOLD reserves, DECLINE changes nothing. Money coming in is always credited (even to a frozen
  account). An approved INTERNAL transfer credits the receiving account at once; a held one only after
  a LEGIT verdict.
* **Decision pipeline** exactly in the order of Problem Statement §10.2: money in → frozen →
  insufficient funds → rule engine → hold capacity → freeze → apply & store.
* **Hold capacity:** at most `hold_capacity_per_hour` final HOLDs per Dhaka clock hour of the event's
  `ts`; extra HOLDs become `APPROVE` with `["HOLD_CAPACITY_EXCEEDED"]` (matched rules unchanged).
* **Analyst verdicts:** FRAUD releases an open hold, LEGIT captures it (and credits the INTERNAL
  receiver). A FRAUD verdict on any TRANSFER marks its payee as confirmed fraud for the rest of the night.
* **Freeze:** final DECLINE with any matched DECLINE rule that has `freeze` → `FREEZE` action; every
  later money-out event of that account is declined with `ACCOUNT_FROZEN`.
* **Facts:** every built-in fact and feature read by an enabled rule is reported (missing → `null`);
  `event.*` fields are never echoed.
* **Features:** all keywords of the table, computed from the night's history with the exact window
  `[t − W, t]`, key matching, "current event counts" flag, filters and missing/zero defaults.
* **Operators:** strict JSON types (booleans are not numbers), missing facts make every leaf false
  except `is_missing` (also for `neq`/`not_in`), Unicode NFC + lower-case for `contains_any`,
  arbitrary-size integers.

## 6. Design decisions and assumptions

| Topic | Decision |
|-------|----------|
| Several rules match | Organisers' clarification: the strictest decision wins (`DECLINE > HOLD > APPROVE`), and `reason_codes` come only from the matched rules whose decision is the winning one, in evaluation order, and `NONE` is left out when there are other reasons. Our own assumption on top: a reason repeated by two such rules is listed once. `matched_rules` still lists every matched rule. If no rule matches, the ruleset `default` is used. |
| Duplicate detection | Organisers' clarification: a duplicate has the same `session_id`, `seq` and payload, except that `received_at` may differ. Payloads are therefore compared without `received_at`. |
| Gap timeout | Measured from the arrival of the earliest held event; all missing `seq`s below the lowest held event are given up together, so held requests never come near the 8 s limit. |
| `received_at` earlier than `ts` | Rejected as `INVALID_FIELD` (the statement says it is never earlier). |
| Compilation failure | Never answered with `422`; best available compilation (LLM, else deterministic parser) is used. |
| Rules a model cannot map | Become `unknown.*` facts, which are *missing* and are not reported in `facts`. |

## 7. Setup and running

Requirements: Python 3.11+ (tested on 3.12 and 3.14), or Docker.

```bash
# 1. clone
git clone https://github.com/<owner>/Ruet-Byte-City-Ai-Hackathon.git
cd Ruet-Byte-City-Ai-Hackathon

# 2. virtual environment + dependencies
python -m venv .venv
.venv/Scripts/activate            # Windows   (Linux/macOS: source .venv/bin/activate)
pip install -r requirements.txt

# 3. free API keys (never commit this file)
cp .env.example .env              # then fill in GEMINI_API_KEY and GROQ_API_KEY

# 4. run (one worker only: all state lives in memory)
uvicorn app.main:app --host 0.0.0.0 --port 7860 --workers 1
```

Or with Docker:

```bash
docker build -t night-watch .
docker run -p 7860:7860 --env-file .env night-watch
```

| Variable | Purpose | Default |
|----------|---------|---------|
| `GEMINI_API_KEY` | Google AI Studio key (free tier) | – |
| `GROQ_API_KEY` | Groq key (free tier) | – |
| `LLM_POOL` | Ordered list of `provider:model` used for compilation | Groq gpt-oss-120b, then Gemini Flash and other Groq models |
| `GEMINI_RPM` / `GROQ_RPM` | Self-imposed requests per minute per model | 5 / 1 |
| `COMPILE_BATCH_MAX` | Rules per LLM call | 4 |
| `COMPILE_CACHE_FILE` | Optional JSON file to persist compiled rules | – |
| `PORT` | HTTP port | 7860 |

## 8. Testing

```bash
pip install pytest
python -m pytest tests -q                                   # engine tests (no network)
python tests/smoke_test.py https://error404-night-watch.onrender.com   # 13-step checklist on a live URL
python tests/replay.py problem_set/Night_Watch_Night_0.json  # replay the practice night (service running)
python -m tests.llm_accuracy                                 # rule-translation accuracy (needs API keys)
python tests/fallback_accuracy.py                            # deterministic parser accuracy (no network)
```

* `tests/test_engine.py` — our own "hidden case" guesses: every validation error, out-of-order waves,
  duplicates while pending, stale seqs, a 30-request rush on one account, hold capacity per hour,
  freezes, FRAUD/LEGIT verdicts, INTERNAL transfers, multiple matches, defaults, operator edge cases
  and 44 facts/features checked against hand-computed values.
* `tests/test_random_nights.py` — randomized differential test: 25 generated nights (random rule trees
  over 22 facts/features, random events of 9 types, mid-night rule updates, verdicts, INTERNAL
  transfers, hold capacity 2) are each played twice: in order, and in shuffled concurrent waves with
  duplicates. Every answer must be identical, duplicates must repeat the stored answer, and every
  `balance_after` is re-computed by an independent ledger model (over 1,100 events per run).
* `tests/smoke_test.py` — plays one short night against any running service (live URL or local) and
  prints a 13-step PASS/FAIL checklist: health, a spoken rule that HOLDs, the default APPROVE, duplicates,
  payload mismatch, out-of-order delivery, an analyst FRAUD verdict releasing a hold, a lost event and its
  stale late copy, and three validation errors.
* `tests/replay.py` — replays a night file in the grader's format (ordered deliveries one by one,
  out-of-order waves concurrently with a stagger) and compares every graded field.
* `tests/llm_cases.py` — 35 rule texts in the desk's style with new wording and traps (undefined
  windows, near-duplicate features, `not` scope, empty lists, typed values, Bangla text).

Results at submission: Night 0 replay 7/7 deliveries exact (locally, in the Docker image and on the
live URL); 3 nights in parallel with 30 simultaneous shuffled events each: all answered correctly on the
live URL, slowest 1.7 s; smoke test 13/13 on the live URL; a `SESSION_START` with brand-new rule
texts is acknowledged in 1.1–2.0 s with LLM-compiled rules, and in 1.6 s with every API key rejected
(parser rules); engine tests and the randomized differential test all pass; rule compiler 33/35 exact
with the Groq models alone (one of the two misses behaves identically); deterministic parser 35/35.

## 9. Deployment

The service is a single Docker container (see `Dockerfile`). It is deployed on **Render** (free web
service, Docker runtime) using `render.yaml`:

1. Render → **New → Blueprint** (or Web Service) → select this repository and branch.
2. Set the secret environment variables `GEMINI_API_KEY` and `GROQ_API_KEY`.
3. Instance type **Free**, health check path `/health`.

The free instance sleeps after 15 idle minutes, so the app pings its own public URL
(`RENDER_EXTERNAL_URL`) every 4 minutes. `autoDeploy` is off on purpose: the deployment must not change
after submission, so a later push never triggers a redeploy.
It must run **one** worker process, because every night's state is kept in memory.

## 10. Tech stack

* **Language:** Python 3.12
* **Web framework:** Starlette (ASGI) served by Uvicorn
* **HTTP client:** HTTPX (async) for the LLM APIs
* **LLMs (free tiers):** Google Gemini API (Gemini 3.x Flash family), Groq API (gpt-oss-120b, Qwen)
* **Hosting:** Render free web service (Docker)
* **Testing:** pytest, custom replay harness

## 11. AI models and AI tools used

* **At runtime (part of the solution):** Groq API (`openai/gpt-oss-120b`, `qwen/qwen3.8-27b`,
  `openai/gpt-oss-20b`) and Google Gemini API (Gemini 3.5 Flash, 3 Flash preview, 3.5 Flash-Lite,
  3.6 Flash, and as spare quota 3.8 Flash, 3.7 Flash, 3.1 Flash-Lite), free tiers, translate the condition part of the English rules into the exact rule language. Their output is validated against
  the keyword table and the rule text, and a deterministic parser is used as a fallback.
* **AI coding assistant (development):** Claude Code (Anthropic) was used as a coding assistant for
  reading the specification, writing code, tests and documentation. Every team member reviewed the
  code and can explain it.

## 12. Credits

Open-source software used: [Starlette](https://www.starlette.io/) (BSD-3),
[Uvicorn](https://www.uvicorn.org/) (BSD-3), [HTTPX](https://www.python-httpx.org/) (BSD-3),
[pytest](https://pytest.org/) (MIT), Python standard library. LLM APIs: Google Gemini API, Groq.
Problem statement, rule language and practice night: RUET CSE Fest 2K27 organisers (not included in
this repository).

## 13. Project structure

```
app/
  main.py             HTTP layer (/health, /decide), session registry, keep-alive
  validation.py       request validation -> exact 400 error codes
  session.py          per-night sequencer, ledger and decision pipeline
  facts.py            event fields, built-in facts, features, strict operator evaluator
  keywords.py         the keyword table (facts, features, enums)
  compiler.py         English ruleset -> compiled rules (outcome regex + LLM + validation + cache)
  prompt.py           system prompt and worked examples for the LLM
  llm.py              free-tier LLM pool (Gemini + Groq) with rate-aware fail-over
  fallback_parser.py  deterministic rule parser (safety net)
tests/
  test_engine.py      engine tests (no network)
  replay.py           grader-style night replayer
  llm_cases.py        rule-translation test cases
  llm_accuracy.py     live LLM accuracy runner
  fallback_accuracy.py deterministic parser accuracy runner
Dockerfile, render.yaml, requirements.txt, .env.example
```

## License

MIT — see [LICENSE](LICENSE).
