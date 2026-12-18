"""Check the model keys in .env: list some free models and send one tiny test
call per role. Prints no keys.   Usage: python3 scripts/check_models.py"""
import json, sys, urllib.request
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import models
from harness.config import config

def get(url, key):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}", "User-Agent": "delivery-harness/0.2"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())

for prov, (base, keyname) in models.PROVIDERS.items():
    key = config.get(keyname)
    print(f"\n== {prov}: key {'found' if key else 'MISSING'}")
    if not key:
        continue
    try:
        data = get(base + "/models", key).get("data", [])
        ids = [m.get("id", "") for m in data]
        if prov == "openrouter":
            ids = [i for i in ids if i.endswith(":free")]
        print(f"   {len(ids)} models, e.g.:")
        for i in ids[:40]:
            print("   ", i)
    except Exception as e:
        print("   could not list models:", type(e).__name__, str(e)[:200])

import urllib.error
gk = config.get("GROQ_API_KEY")
if gk:
    try:
        body = json.dumps({"model": "openai/gpt-oss-120b", "max_tokens": 10,
                           "messages": [{"role": "user", "content": "Reply with: ready"}]}).encode()
        r = urllib.request.Request("https://api.groq.com/openai/v1/chat/completions", data=body, method="POST",
                                   headers={"Authorization": f"Bearer {gk}", "Content-Type": "application/json",
                                            "User-Agent": "delivery-harness/0.2"})
        with urllib.request.urlopen(r, timeout=30) as resp:
            print("\ngroq test call: OK", json.loads(resp.read())["choices"][0]["message"]["content"][:30])
    except urllib.error.HTTPError as e:
        print("\ngroq test call: HTTP", e.code, e.read().decode(errors="replace")[:300])
    except Exception as e:
        print("\ngroq test call failed:", e)

for role in ("builder", "examiner", "discovery"):
    try:
        out = models.chat(role, "You are a test.", "Reply with the single word: ready", max_tokens=20)
        print(f"\n{role}: OK via {out['provider']}:{out['model']} -> {out['text'].strip()[:40]!r} ({out['seconds']}s)")
    except Exception as e:
        print(f"\n{role}: FAILED -> {str(e)[:500]}")
