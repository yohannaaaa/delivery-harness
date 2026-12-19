"""Try candidate builder models on a builder-sized task (a long Python answer), so a route is
chosen from measured results, not guesses. Prints seconds, answer length, finish reason and
cost per model. Prints no keys.   Usage: python3 scripts/test_builders.py"""
import json, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import models, store

CANDIDATES = ["openrouter:anthropic/claude-haiku-5.5", "openrouter:qwen/qwen3-coder",
              "openrouter:deepseek/deepseek-v4-flash", "gemini:gemini-2.5-flash"]
TASK = ("Write a complete Python module (about 200 lines) with two functions: gather(delivery, world) "
        "that reads a help-desk ticket, its order (with lines: item, kind, price as a string like '12.50', qty) "
        "and its payments through world.call(tool, args), and decide(facts, policy, now) that refunds a missing "
        "meal at its own line price in cents, gives store credit for a spoiled item only with a photo, asks for a "
        "photo otherwise, and asks for approval when the customer id starts with 'office-'. Return only the code.")
def _ok(text):
    import re
    m = re.search(r"```(?:python)?\s*(.*?)```", text, re.S)
    try:
        compile(m.group(1) if m else text, "x", "exec"); return True
    except Exception:
        return False


out = []
for route in CANDIDATES:
    prov, model = route.split(":", 1)
    base, key, style = models._endpoint(prov)
    if not key:
        print(f"{route}: no key"); continue
    body = {"model": model, "max_tokens": 16000 if prov != "gemini" else 48000, "temperature": 0.2,
            "messages": [{"role": "system", "content": "You are a careful senior Python engineer."},
                         {"role": "user", "content": TASK}]}
    if prov == "openrouter":
        body["usage"] = {"include": True}
    t0 = time.time()
    try:
        res = models._post(base + "/chat/completions", body, {"Authorization": f"Bearer {key}"}, 200)
        ch = (res.get("choices") or [{}])[0]
        msg = ch.get("message") or {}
        text = msg.get("content") or ""
        u = res.get("usage") or {}
        line = (f"{route}: {time.time() - t0:.0f}s, answer {len(text)} chars, finish={ch.get('finish_reason')}, "
                f"tokens out {u.get('completion_tokens')}, cost {u.get('cost')}, "
                f"message keys {sorted(msg.keys())}, compiles={'yes' if _ok(text) else 'no'}")
    except Exception as e:
        line = f"{route}: FAILED after {time.time() - t0:.0f}s: {type(e).__name__}: {str(e)[:300]}"
    print(line); out.append(line)
store.append_jsonl(store.path("logs", "builder_trials.jsonl"), {"t": store.now_iso(), "results": out})

