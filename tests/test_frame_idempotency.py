"""The generic frame keeps a refund exactly-once across versions (run 01a28f5c, LK-15/16).

Version A decides a ticket; its refund reaches the payments service but the answer times out,
so the frame records nothing and holds the ticket. Version B, built later with different code
that passes its own idempotency key, redoes the same ticket. The world must see one refund.

  python3 tests/test_frame_idempotency.py
"""
import importlib.util, pathlib, sys, types

ROOT = pathlib.Path(__file__).resolve().parent.parent
FRAME = ROOT / "harness" / "templates" / "generic" / "app.py"


class World:
    def __init__(self):
        self.refunds, self.seen, self.timeout_once = [], {}, True

    def call(self, tool, args):
        key = args.get("idempotency_key")
        if key and (tool, key) in self.seen:
            return self.seen[(tool, key)]
        if tool == "payments_refund":
            self.refunds.append(args["amount"])
            res = {"refund_id": f"rf{len(self.refunds)}"}
        elif tool == "helpdesk_get_ticket":
            return {"ticket_id": args["ticket_id"], "order_id": "LKO-15", "text": "one meal missing"}
        else:
            res = {"ok": True}
        if key:
            self.seen[(tool, key)] = res
        if tool == "payments_refund" and self.timeout_once:
            self.timeout_once = False
            raise TimeoutError("the answer timed out after the refund was made")
        return res

    def schemas(self):
        return {}


class State(dict):
    def set(self, k, v):
        self[k] = v


def rules_version(own_key):
    m = types.ModuleType("rules")
    m.subject = lambda d: (d.get("payload") or {}).get("ticket_id")
    m.gather = lambda d, w: {"ticket": w.call("helpdesk_get_ticket", {"ticket_id": d["payload"]["ticket_id"]}),
                             "meal_price": 1250}
    def decide(facts, policy, now):
        args = {"order_id": "LKO-15", "amount": facts["meal_price"], "reason": "missing item"}
        if own_key:
            args["idempotency_key"] = f"refund-{facts['ticket']['ticket_id']}"   # what 1.1.0's code did
        return {"status": "handled", "summary": "refunded",
                "actions": [{"tool": "payments_refund", "args": args},
                            {"tool": "helpdesk_reply", "args": {"ticket_id": "LK-15", "text": "done"}}]}
    m.decide = decide
    return m


def load_frame(rules_mod):
    sys.modules["rules"] = rules_mod
    spec = importlib.util.spec_from_file_location("frame_under_test", FRAME)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    world, state = World(), State()
    ctx = types.SimpleNamespace(world=world, state=state, policy={}, product_id="larkspur-pantry-desk")
    delivery = {"kind": "ticket.created", "request_id": "LK-15", "payload": {"ticket_id": "LK-15"},
                "virtual_now": "2026-03-10T10:00:00Z"}
    a = load_frame(rules_version(own_key=False)).handle(delivery, ctx)
    assert a["status"] == "deferred", a                      # the timed-out refund is not recorded as done
    b = load_frame(rules_version(own_key=True)).handle({**delivery, "request_id": "redo:1.1.0:LK-15"}, ctx)
    assert b["status"] == "handled", b
    assert world.refunds == [1250], f"refunds made: {world.refunds}"
    print("ok: one refund across two versions with different code (", world.refunds, ")")


if __name__ == "__main__":
    main()
