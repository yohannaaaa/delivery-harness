"""List paid OpenRouter models we might use (with price per 1M tokens) and send one tiny
test call to each chosen route. Prints no keys.   Usage: python3 scripts/check_paid.py"""
import json, sys, urllib.request
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import models
from harness.config import config

key = config.get("OPENROUTER_API_KEY")
req = urllib.request.Request("https://openrouter.ai/api/v1/models",
                             headers={"Authorization": f"Bearer {key}", "User-Agent": "delivery-harness/0.2"})
data = json.loads(urllib.request.urlopen(req, timeout=30).read())["data"]
want = ("gemini", "gpt-5", "gpt-4.1", "haiku", "sonnet", "deepseek", "qwen3-coder", "kimi", "glm")
for m in sorted(data, key=lambda m: m["id"]):
    i = m["id"]
    if i.endswith(":free") or not any(w in i for w in want):
        continue
    p = m.get("pricing", {})
    try:
        pin, pout = float(p.get("prompt", 0)) * 1e6, float(p.get("completion", 0)) * 1e6
    except ValueError:
        continue
    if pout <= 6:      # cheap enough for a $2 key
        print(f"{i:55s} in ${pin:.2f}/M  out ${pout:.2f}/M")

for role in ("builder", "examiner"):
    prov, model = models.routes(role)[0]
    try:
        r = models._chat_once(role, "Reply with one word.", "Say ready", max_tokens=20)
        print(f"\n{role}: {prov}:{model} -> OK ({r['text'][:20]!r}, cost ${r.get('cost_usd')})")
    except Exception as e:
        print(f"\n{role}: {prov}:{model} -> FAILED {str(e)[:200]}")
