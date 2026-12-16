"""Debug helper: print one ticket and its order as the live world returns them.
Usage: python3 scripts/peek.py TK-101   (prints data only, never tokens)"""
import glob, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from harness.world import World
o = json.load(open(sorted(glob.glob("data/orders/*.json"), key=os.path.getmtime)[-1]))
w = World(o["world"]["mcp_url"], o["world"]["app_token"])
out = {}
t = w.call("helpdesk_get_ticket", {"ticket_id": sys.argv[1]})
out["ticket"] = t
oid = (t.get("ticket") or {}).get("order_id") or t.get("order_id")
if oid:
    out["order"] = w.call("payments_get_order", {"order_id": oid})
os.makedirs("data/peek", exist_ok=True)
json.dump(out, open(f"data/peek/{sys.argv[1]}.json", "w"), indent=1)
print(json.dumps(out, indent=1)[:3000])
