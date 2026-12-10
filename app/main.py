"""Night Watch - Byte City Bank's real-time fraud rule engine.

GET  /health  -> {"status": "ok"}
POST /decide  -> one event in, one decision out (Problem Statement 5, 7, 8).
"""
import json
import os

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import compiler
from .keywords import MONEY_TYPES
from .session import Session
from .validation import Invalid, validate_envelope, validate_fields

SESSIONS = {}


def _json(status, body):
    return Response(json.dumps(body, ensure_ascii=False, separators=(",", ":")),
                    status_code=status, media_type="application/json")


def _err(status, code):
    return _json(status, {"error": code})


def _reject_constant(_):
    raise ValueError("non-standard JSON constant")


async def health(request: Request):
    return JSONResponse({"status": "ok"})


async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, UnicodeDecodeError):
        return _err(400, "MALFORMED_JSON")
    if type(ev) is not dict:
        return _err(400, "MALFORMED_JSON")
    try:
        validate_envelope(ev)
        validate_fields(ev)
    except Invalid as e:
        return _err(e.status, e.code)

    sid = ev["session_id"]
    typ = ev["type"]
    session = SESSIONS.get(sid)
    if session is None:
        if typ != "SESSION_START":
            return _err(400, "UNKNOWN_SESSION")
        compiler.prepare(ev["config"]["rules"])          # start compiling right away
        session = Session(ev)
        SESSIONS[sid] = session
    else:
        if typ == "RULES_UPDATE":
            compiler.prepare(ev["rules"])                # compile before its turn comes

    if typ in MONEY_TYPES:
        if ev["account_id"] not in session.accounts:
            return _err(400, "UNKNOWN_ACCOUNT")
        if typ == "TRANSFER" and ev["rail"] == "INTERNAL" \
                and ev["counterparty"]["account_id"] not in session.accounts:
            return _err(400, "UNKNOWN_ACCOUNT")

    status, body = await session.submit(ev)
    return _json(status, body)


async def root(request: Request):
    return JSONResponse({"service": "Night Watch rule engine", "endpoints": ["GET /health", "POST /decide"]})


app = Starlette(routes=[
    Route("/", root, methods=["GET", "HEAD"]),
    Route("/health", health, methods=["GET", "HEAD"]),
    Route("/decide", decide, methods=["POST"]),
])

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "7860")), workers=1)
