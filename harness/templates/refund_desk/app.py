"""Halden Trail refund desk: one delivery in, actions on the world, one answer out.

Rules live in policy_engine.py (plain code); reader.py reads the ticket text.
Every money call carries an idempotency key derived from the ticket and line,
and every side effect is claimed in durable state first, so a retried delivery,
a duplicate approval event or a request re-sent under a new id never acts twice."""

from __future__ import annotations

import json
import re
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from policy_engine import Decision, Facts, Line, decide, money  # noqa: E402
import reader  # noqa: E402


# ---- tolerant field access (the world's exact field names are read, not assumed) --
def g(d, *names, default=None):
    if not isinstance(d, dict):
        return default
    for n in names:
        if n in d and d[n] is not None:
            return d[n]
    for v in d.values():  # one level down, e.g. {"order": {...}}
        if isinstance(v, dict):
            for n in names:
                if n in v and v[n] is not None:
                    return v[n]
    return default


def to_date(x) -> date | None:
    if not x:
        return None
    s = str(x)[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


CENTS = True  # Halden Trail's services use US cents (guide: "amounts in US cents")


def dec(x) -> Decimal:
    """World amount -> dollars (Decimal)."""
    if x is None:
        return Decimal("0")
    if isinstance(x, dict):
        x = g(x, "amount", "value", "cents", default=0)
    d = Decimal(str(x))
    return (d / 100).quantize(Decimal("0.01")) if CENTS else d


def to_world(amount: Decimal):
    """Dollars -> world amount."""
    return int((amount * 100).to_integral_value()) if CENTS else str(amount)


# ---- entry point --------------------------------------------------------------
def handle(delivery: dict, ctx) -> dict:
    kind = delivery.get("kind", "")
    if kind == "ticket.created":
        return on_ticket(delivery, ctx)
    if kind in ("approval.decided", "webhook.approval.decided"):
        return on_approval(delivery, ctx)
    if kind.startswith("webhook."):
        return {"status": "handled", "summary": f"{kind}: noted"}
    if kind.startswith("schedule."):
        return {"status": "handled", "summary": f"{kind}: no scheduled job for this product"}
    return {"status": "handled", "summary": f"{kind}: not a kind this app acts on"}


def now_of(delivery) -> date:
    return to_date(delivery.get("virtual_now")) or date.today()


# ---- tickets -------------------------------------------------------------------
def load_ticket(payload, ctx):
    tid = g(payload, "ticket_id", "id")
    t = dict(payload)
    if tid:
        res = ctx.world.call("helpdesk_get_ticket", {"ticket_id": tid}) or {}
        inner = res.get("ticket") if isinstance(res.get("ticket"), dict) else {}
        t = {**t, **inner, **{k: v for k, v in res.items() if k != "ticket"}}
        # routine tickets keep ticket.text empty and put the message in the top-level text
        t["text"] = res.get("text") or inner.get("text") or ""
    return t, str(tid or g(payload, "request_id", default="unknown"))


def find_order(t, text, facts_read, ctx):
    order_id = g(t, "order_id", "order_number", "order")
    candidates = [order_id] if order_id else []
    candidates += facts_read["order_numbers"]
    for oid in candidates:
        try:
            o = unwrap_order(ctx.world.call("payments_get_order", {"order_id": str(oid)}))
            if o and not g(o, "error"):
                return o
        except Exception:
            continue
    emails = []
    e = g(t, "customer_email", "email", "from")
    if e:
        emails.append(e)
    emails += facts_read["emails"]
    for em in emails:
        try:
            res = ctx.world.call("payments_find_orders", {"query": em})
        except Exception:
            continue
        orders = res if isinstance(res, list) else g(res, "orders", "order_ids", "ids", "results", default=[]) or []
        orders = [o if isinstance(o, dict) else {"order_id": o} for o in orders]
        if len(orders) == 1:
            oid = g(orders[0], "order_id", "id")
            return unwrap_order(ctx.world.call("payments_get_order", {"order_id": str(oid)})) if oid else orders[0]
        if len(orders) > 1:
            # pick the order whose items the customer names
            for o in orders:
                full = unwrap_order(ctx.world.call("payments_get_order", {"order_id": str(g(o, "order_id", "id"))}))
                if match_lines(full, text)[0]:
                    return full
    return None


def unwrap_order(o):
    """payments_get_order answers {"order": {...}} with lines keyed by line id."""
    if isinstance(o, dict) and isinstance(o.get("order"), dict):
        o = o["order"]
    return o


def order_lines(order):
    lines = g(order, "lines", "items", default=[]) or []
    if isinstance(lines, dict):
        lines = [dict(v, line_id=v.get("line_id", k)) if isinstance(v, dict) else {"line_id": k} for k, v in lines.items()]
    return lines


def is_ship(ln) -> bool:
    return str(g(ln, "line_id", default="")).upper() == "SHIP" or str(g(ln, "sku", default="")).lower() in ("shipping", "ship")


def ship_line(order):
    return next((l for l in order_lines(order) if is_ship(l)), None)


def match_lines(order, text):
    """Which lines are being returned, and (R12) which kit part, if only one part."""
    lines = [l for l in order_lines(order) if not is_ship(l)]
    t = (text or "").lower()
    def words(s):
        return [w for w in re.findall(r"[a-z]{3,}", (s or "").lower()) if w not in {"the", "and", "with", "for"}]
    hit, kit_part = [], None
    for ln in lines:
        name = g(ln, "name", "title", "product", "description", default="")
        parts = g(ln, "kit_parts", "parts", default=[]) or []
        for p in parts:
            pn = g(p, "name", "title", default="")
            if pn and any(w in t for w in words(pn)) and not any(w in t for w in words(name)):
                kit_part = g(p, "sku", "name")
        if any(w in t for w in words(name)) or kit_part:
            hit.append(ln)
    if not hit and len(lines) == 1:
        hit = lines
    return hit, kit_part


def shipping_of(order) -> Decimal:
    sl = ship_line(order)
    if sl:  # the shipping line's remaining paid amount
        rem = g(sl, "remaining", default=None)
        return dec(rem) if rem is not None else dec(g(sl, "paid", default=0)) - dec(g(sl, "refunded", default=0))
    sh = g(order, "shipping_fee", "shipping", "shipping_paid", "shipping_line", default=0)
    if isinstance(sh, dict):
        sh = g(sh, "paid", "amount", "fee", "price", default=0)
    return dec(sh)


def to_line(ln) -> Line:
    parts = [{"sku": g(p, "sku", "part_id", "name"), "name": g(p, "name", "title", default=""),
              "list_price": dec(g(p, "list_price", "list", "price", default=0))}
             for p in (g(ln, "kit_parts", "parts", "kit", default=[]) or []) if isinstance(p, dict)]
    paid = dec(g(ln, "paid", "price_paid", "amount_paid", "price"))
    refunded = dec(g(ln, "refunded", "amount_refunded", "already_refunded", default=0))
    remaining = g(ln, "remaining", "refundable", default=None)
    if remaining is not None:  # trust the world's own remaining amount (R6)
        refunded = max(refunded, paid - dec(remaining))
    return Line(sku=str(g(ln, "sku", "line_id", "id", default="")), name=g(ln, "name", "title", "product", default=""),
                price_paid=paid, final_sale=bool(g(ln, "final_sale", "is_final_sale", default=False)),
                already_refunded=refunded, kit_parts=parts,
                line_id=str(g(ln, "line_id", "id", "line", "sku", default="")))


def on_ticket(delivery, ctx):
    payload = delivery.get("payload") or {}
    t, tid = load_ticket(payload, ctx)
    # a ticket already decided (re-sent under a new request id) is not acted on again
    done = ctx.state.get(f"ticket:{tid}")
    if done:
        return {"status": done.get("status", "handled"), "summary": f"already handled: {done.get('summary', '')}"}

    text = " ".join(str(t.get(k) or "") for k in ("subject", "text", "body", "message", "description"))
    r = reader.read(text)
    now = now_of(delivery)
    created = g(t, "created_at", "opened_at", "created") or delivery.get("virtual_now") or now

    order = None if (r["safety_incident"] or r["legal_threat"]) else find_order(t, text, r, ctx)
    if r["safety_incident"] or r["legal_threat"]:
        facts = Facts(identified=True, delivered=None, safety_incident=r["safety_incident"],
                      legal_threat=r["legal_threat"], created=created)
    elif not order:
        facts = Facts(identified=False, delivered=None, created=created)
    else:
        lines, kit_part = match_lines(order, text)
        customer = (order or {}).get("customer") or g(order, "customer_id", "customer_email", "email")
        returns = 0
        try:
            res = ctx.world.call("helpdesk_customer_returns", {"customer": customer, "days": 90})
            if isinstance(res, int):
                returns = res
            else:
                c = g(res, "count", "returns_count", "total", default=None)
                returns = int(c) if c is not None else len(g(res, "returns", "items", default=[]) or [])
        except Exception as e:
            if getattr(e, "retryable", False):
                raise  # help desk down: defer rather than decide without the return history

        facts = Facts(identified=True,
                      delivered=to_date(g(order, "delivered_at", "delivered_on", "delivery_date", "delivered", "delivered_date")),
                      is_gift=bool(g(order, "gift", "is_gift", default=False))
                              or bool(re.search(r"\b(as a (gift|present)|was a (gift|present)|gifted|"
                                                r"(received|got) (it|this|them|an? [\w -]{1,30}) as a)\b", text, re.I)),
                      open_dispute=bool(g(order, "dispute_open", "open_dispute", "dispute", default=False)),
                      shipping_fee=shipping_of(order),
                      returns_last_90=returns, lines=[to_line(l) for l in lines], kit_part_sku=kit_part,
                      reason=r["reason"], condition=r["condition"], missing_parts=r["missing_parts"],
                      wants=r["wants"], created=created)

    ctx.state.set("_now", str(created))
    ctx.state.set(f"requester:{tid}", g(t, "customer_id", "customer", "requester_id", "customer_email", "requester", "email", "from"))
    d = decide(facts, ctx.policy, now)
    out = act(d, tid, t, order, facts, ctx)
    ctx.state.set(f"ticket:{tid}", {"status": out["status"], "summary": out["summary"], "version": ctx.version})
    return out


# ---- acting on the world ---------------------------------------------------------
def key(*parts):
    return "ht:" + ":".join(str(p) for p in parts)


def once(ctx, k, fn):
    """Run a side effect at most once for key k (durable across versions and restarts)."""
    prev = ctx.state.get(f"done:{k}")
    if prev is not None:
        return prev
    res = fn()
    ctx.state.set(f"done:{k}", res if res is not None else True)
    return res


def reply(ctx, tid, body, status, internal=None):
    sig = ctx.policy.get("signature", "Halden Trail Support")
    once(ctx, key(tid, "reply", status), lambda: ctx.world.call(
        "helpdesk_reply", {"ticket_id": tid, "text": f"{body}\n\n{sig}", "idempotency_key": key(tid, "reply", status)}))
    if internal:
        once(ctx, key(tid, "note", status), lambda: ctx.world.call(
            "helpdesk_note", {"ticket_id": tid, "text": internal, "idempotency_key": key(tid, "note", status)}))
    once(ctx, key(tid, "status", status), lambda: ctx.world.call(
        "helpdesk_set_ticket_status", {"ticket_id": tid, "status": status, "idempotency_key": key(tid, "status", status)}))


def clauses(d):
    return ", ".join(d.rules) if d.rules else "our returns policy"


def order_id_of(order):
    return str((order or {}).get("id") or g(order, "order_id", "id", default=""))


def allocate(d, order, facts):
    """Split an amount over the returned lines (up to each line's remaining) and
    put what is left on the shipping line: payments refund one line per call."""
    left = d.amount
    parts = []
    for ln in facts.lines:
        cap = money(ln.price_paid - ln.already_refunded)
        take = min(left, cap)
        if take > 0:
            parts.append((ln.line_id, take))
            left -= take
    sl = ship_line(order) if order else None
    if left > 0 and sl:
        parts.append((str(g(sl, "line_id", default="SHIP")), left))
        left = Decimal("0")
    if left > 0 and parts:  # nothing else to put it on: never exceed (R6)
        pass
    return parts


def move_money(ctx, d, tid, order, facts, action=None):
    action = action or d.action
    oid = order_id_of(order)
    line = facts.lines[0] if facts.lines else None
    k = key(tid, action, line.line_id if line else "")
    if action == "refund":
        results = []
        for line_id, amt in allocate(d, order, facts) or [(line.line_id if line else None, d.amount)]:
            kk = key(tid, "refund", line_id)
            args = {"order_id": oid, "line_id": line_id, "amount": to_world(amt), "idempotency_key": kk,
                    "reason": clauses(d)}
            results.append(once(ctx, kk, lambda a=args: ctx.world.call("payments_refund_line", a)))
        return results
    if action == "credit":
        args = {"order_id": oid, "amount": to_world(d.amount), "idempotency_key": k, "reason": clauses(d),
                "customer": ctx.state.get(f"requester:{tid}") or g(order, "customer_id", "customer", "customer_email")}  # R8
        if line:
            args["line_id"] = line.line_id
        return once(ctx, k, lambda: ctx.world.call("payments_credit_line", args))


def act(d: Decision, tid, t, order, facts, ctx) -> dict:
    if d.action == "handoff":
        reply(ctx, tid, "Thanks for letting us know. A member of our team will look at this personally and "
                        f"get back to you. ({clauses(d)})", "with_person",
              internal=f"Handed to a person under {clauses(d)}: {d.note}. No refund decision made.")
        return {"status": "handled", "summary": f"handed to a person ({clauses(d)}): {d.note}"}

    if d.action == "ask_identification":
        reply(ctx, tid, "We'd be glad to help with your return. Please send your order number, or the email "
                        f"address used for the order, so we can find it. ({clauses(d)})", "waiting_on_customer")
        return {"status": "handled", "summary": "asked the customer for an order number or order email (R9)"}

    if d.action == "decline":
        reply(ctx, tid, f"Sorry, we can't accept this return: {d.note}. ({clauses(d)})", "solved")
        return {"status": "handled", "summary": f"declined ({clauses(d)}): {d.note}"}

    if d.action == "offer_credit_or_exchange":
        reply(ctx, tid, f"This return is past the full-refund window, so we can't refund it, but we can offer "
                        f"store credit of ${d.amount} or an exchange. Just tell us which you'd like. ({clauses(d)})",
              "waiting_on_customer")
        ctx.state.set(f"offer:{tid}", {"amount": str(d.amount), "rules": d.rules, "order_id": order_id_of(order)})
        return {"status": "handled", "summary": f"offered store credit ${d.amount} or an exchange ({clauses(d)})"}

    if d.action == "replacement":
        oid = order_id_of(order)
        line = facts.lines[0] if facts.lines else None
        k = key(tid, "replacement", line.line_id if line else "")
        def _replace():
            try:
                return ctx.world.call("payments_replacement", {
                    "order_id": oid, "line_id": line.line_id if line else None, "idempotency_key": k})
            except Exception as e:  # the world refuses an out-of-stock replacement
                if "out_of_stock" in str(e) or "out of stock" in str(e).lower():
                    return {"out_of_stock": True}
                raise
        res = once(ctx, k, _replace)
        txt = json.dumps(res).lower()
        if "out_of_stock" in txt or "out of stock" in txt or g(res, "out_of_stock", default=False):
            d2 = Decision("refund", amount=d.fallback_refund, rules=d.rules)
            d2.needs_approval = d.fallback_refund > approval_limit(ctx)
            return do_refund_or_approval(d2, tid, order, facts, ctx,
                                         note="replacement out of stock, refunded in full")
        once(ctx, key(tid, "label"), lambda: ctx.world.call("payments_label", {
            "order_id": oid, "line_id": line.line_id if line else None, "free": True,
            "idempotency_key": key(tid, "label")}))
        reply(ctx, tid, "Sorry about that. We're sending a replacement, and here is a free return label for "
                        f"the faulty one. If you'd rather not have a replacement, reply and we'll refund "
                        f"${d.fallback_refund} in full. ({clauses(d)})", "solved")
        return {"status": "handled", "summary": f"replacement sent with a free label; refund ${d.fallback_refund} if declined ({clauses(d)})"}

    if d.action in ("refund", "credit"):
        return do_refund_or_approval(d, tid, order, facts, ctx)

    reply(ctx, tid, "A member of our team will follow up with you.", "with_person", internal=f"unhandled action {d.action}")
    return {"status": "handled", "summary": f"handed to a person: unhandled action {d.action}"}


def approval_limit(ctx):
    from policy_engine import _approval_limit
    return _approval_limit(ctx.policy, ctx.state.get("_now"))


def do_refund_or_approval(d, tid, order, facts, ctx, note=""):
    if d.needs_approval:
        k = key(tid, "approval", d.action, d.amount)
        res = once(ctx, k, lambda: ctx.world.call("teamchat_request_approval", {
            "channel": ctx.policy.get("approval_channel", "refund-approvals").lstrip("#"),
            "amount": to_world(d.amount), "ticket_id": tid, "order_id": order_id_of(order),
            "subject": f"{d.action} ${d.amount} on ticket {tid}",
            "reason": f"{d.action} of ${d.amount} on ticket {tid} under {clauses(d)} (above the approval limit)",
            "idempotency_key": k}))
        aid = str(g(res, "approval_id", "id", default=k))
        ctx.state.set(f"approval:{aid}", {"ticket_id": tid, "action": d.action, "amount": str(d.amount),
                                          "rules": d.rules, "order": order, "line_ids": [l.line_id for l in facts.lines],
                                          "lines": [{"line_id": l.line_id, "paid": str(l.price_paid),
                                                     "refunded": str(l.already_refunded)} for l in facts.lines]})
        once(ctx, key(tid, "note", "approval"), lambda: ctx.world.call("helpdesk_note", {
            "ticket_id": tid, "idempotency_key": key(tid, "note", "approval"),
            "text": f"Waiting for approval {aid} in refund-approvals: {d.action} ${d.amount} ({clauses(d)})."}))
        return {"status": "deferred", "summary": f"approval {aid} requested for {d.action} ${d.amount} ({clauses(d)})"}
    move_money(ctx, d, tid, order, facts)
    what = "refunded" if d.action == "refund" else "issued store credit of"
    reply(ctx, tid, f"Your return is accepted and we've {what} ${d.amount}"
                    f"{' to your original payment method' if d.action == 'refund' else ''}. ({clauses(d)})", "solved")
    return {"status": "handled", "summary": f"{d.action} ${d.amount} ({clauses(d)}){'; ' + note if note else ''}"}


# ---- approvals -----------------------------------------------------------------
def on_approval(delivery, ctx):
    p = delivery.get("payload") or {}
    eid = str(g(p, "event_id", default=delivery.get("request_id")))
    seen = ctx.state.setdefault(f"event:{eid}", {"t": delivery.get("virtual_now")})
    if seen is not None:
        return {"status": "handled", "summary": f"approval event {eid} already processed; nothing changed"}
    aid = str(g(p, "approval_id", "id", default=""))
    pend = ctx.state.get(f"approval:{aid}")
    if not pend:
        return {"status": "handled", "summary": f"no pending request for approval {aid}"}
    decision = str(g(p, "decision", "status", "outcome", default="")).lower()
    approved = decision in ("approved", "approve", "yes", "accepted") or g(p, "approved", default=False) is True
    tid = pend["ticket_id"]
    d = Decision(pend["action"], amount=Decimal(pend["amount"]), rules=pend["rules"])
    facts = Facts(identified=True, delivered=None,
                  lines=[Line(sku=l["line_id"], name="", price_paid=Decimal(l["paid"]),
                              already_refunded=Decimal(l["refunded"]), line_id=l["line_id"])
                         for l in pend.get("lines", [])]
                  or [Line(sku=i, name="", price_paid=Decimal(pend["amount"]), line_id=i) for i in pend.get("line_ids", [])])
    if approved:
        move_money(ctx, d, tid, pend["order"], facts)
        what = "refunded" if d.action == "refund" else "issued store credit of"
        reply(ctx, tid, f"Your return is approved and we've {what} ${d.amount}"
                        f"{' to your original payment method' if d.action == 'refund' else ''}. ({clauses(d)})", "solved")
        out = {"status": "handled", "summary": f"approval {aid} approved: {d.action} ${d.amount} ({clauses(d)})"}
    else:
        reply(ctx, tid, "We've reviewed your return and a member of our team will contact you about it.",
              "with_person", internal=f"Approval {aid} was rejected; no money moved.")
        out = {"status": "handled", "summary": f"approval {aid} rejected: no money moved, handed to a person"}
    ctx.state.set(f"ticket:{tid}", {"status": "handled", "summary": out["summary"], "version": ctx.version})
    return out
