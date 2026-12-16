"""An in-memory copy of the Halden Trail services, for local tests only.
Field names are guesses until the contract check shows the real ones."""
import json, copy

class FakeWorld:
    def __init__(self, orders, tickets, returns=None, fail_first=()):
        self.orders = copy.deepcopy(orders); self.tickets = copy.deepcopy(tickets)
        self.returns = returns or {}; self.calls = []; self.idem = {}
        self.fail = set(fail_first); self.approvals = {}; self.n = 0
    def call(self, name, args=None, retries=4):
        args = args or {}
        self.calls.append((name, args))
        if name in self.fail:
            self.fail.discard(name)   # a 503, retried once by World.call in real life
            self.calls.append((name + "(retry)", args))
        k = args.get("idempotency_key")
        if k and (name, k) in self.idem:
            return self.idem[(name, k)]
        res = getattr(self, name)(args)
        if k: self.idem[(name, k)] = res
        return res
    def helpdesk_get_ticket(self, a):
        t = self.tickets[a["ticket_id"]]
        return {"ticket_id": t["ticket_id"], "ticket": {"customer_email": t.get("customer_email"), "text": ""},
                "text": t["body"], "replies": [], "merged_into": None}
    def helpdesk_reply(self, a): return {"ok": True}
    def helpdesk_note(self, a): return {"ok": True}
    def helpdesk_set_ticket_status(self, a): self.tickets[a["ticket_id"]]["status"] = a["status"]; return {"ok": True}
    def helpdesk_customer_returns(self, a): return {"count": self.returns.get(a.get("customer"), 0)}
    def payments_get_order(self, a):
        o = self.orders.get(a["order_id"])
        if not o: return {"error": "not found"}
        o = dict(o); o["id"] = o.pop("order_id")
        o["lines"] = {l["line_id"]: l for l in o["lines"]}
        return {"order": o}
    def payments_find_orders(self, a): return {"order_ids": [o["order_id"] for o in self.orders.values() if o["customer_email"] == a["query"]]}
    def payments_refund_line(self, a):
        self.n += 1; return {"refund_id": f"r{self.n}", "amount": a["amount"]}
    def payments_credit_line(self, a): self.n += 1; return {"credit_id": f"c{self.n}", "amount": a["amount"]}
    def payments_exchange(self, a): return {"ok": True}
    def payments_replacement(self, a): return {"replacement_id": "rep1", "in_stock": True}
    def payments_label(self, a): return {"label_id": "l1"}
    def teamchat_request_approval(self, a):
        aid = f"ap{len(self.approvals)+1}"; self.approvals[aid] = a; return {"approval_id": aid}
    def teamchat_post(self, a): return {"ok": True}
    def money(self):
        return [(n, a["amount"]) for n, a in self.calls if n in ("payments_refund_line", "payments_credit_line")]
