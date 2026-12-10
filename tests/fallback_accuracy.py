"""Accuracy of the deterministic fallback parser on tests/llm_cases.py (no network)."""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import compiler
from app.fallback_parser import parse_rule
from app.prompt import FEW_SHOT
from tests.llm_cases import CASES
from tests.llm_accuracy_lib import norm, same

cases = [(t, e) for t, e in FEW_SHOT] + [(t, e) for t, e in CASES if e is not None]
ok = 0
for text, exp in cases:
    try:
        got = compiler.validate(parse_rule(text), text)
    except Exception as exc:
        got = None; err = exc
    good = got is not None and same(got, exp)
    ok += good
    if not good and "-v" in sys.argv:
        print("[BAD]", text[:120]); print("   got:", json.dumps(got and got["when"])[:300] if got else err); print("   exp:", json.dumps(exp["when"])[:300])
print(f"fallback parser: {ok}/{len(cases)} exact")
