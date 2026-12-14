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


def dec(x) -> Decimal:
    if x is None:
        return Decimal("0")
    if isinstance(x, dict):
        x = g(x, "amount", "value", default=0)
    return Decimal(str(x))


# ---- entry point --------------------------------------------------------------
def handle(delivery: dict, ctx) -> dict:
    kind = delivery.get("kind", "")
    if kind == "ticket.created":
        return on_ticket(delivery, ctx)
    if kind == "approval.decided":
        return on_approval(delivery, ctx)
    if kind.startswith("schedule."):
        return {"status": "handled", "summary": f"{kind}: no scheduled job for this product"}
    return {"status": "handled", "summary": f"{kind}: not a kind this app acts on"}


def now_of(delivery) -> date:
    return to_date(delivery.get("virtual_now")) or date.today()


# ---- tickets -------------------------------------------------------------------
def load_ticket(payload, ctx):
    t = g(payload, "ticket", default=None) or payload
    tid = g(t, "ticket_id", "id")
    if tid and not g(t, "body", "message", "text", "description"):
        t = {**t, **(ctx.world.call("helpdesk_get_ticket", {"ticket_id": tid}) or {})}
    return t, str(tid or g(payload, "request_id", default="unknown"))


def find_order(t, text, facts_read, ctx):
    order_id = g(t, "order_id", "order_number")
    candidates = [order_id] if order_id else []
    candidates += facts_read["order_numbers"]
    for oid in candidates:
        try:
            o = ctx.world.call("payments_get_order", {"order_id": str(oid)})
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
            res = ctx.world.call("payments_find_orders", {"email": em})
        except Exception:
            continue
        orders = res if isinstance(res, list) else g(res, "orders", "results", default=[]) or []
        if len(orders) == 1:
            oid = g(orders[0], "order_id", "id")
            return ctx.world.call("payments_get_order", {"order_id": str(oid)}) if oid else orders[0]
        if len(orders) > 1:
            # pick the order whose items the customer names
            for o in orders:
                full = ctx.world.call("payments_get_order", {"order_id": str(g(o, "order_id", "id"))})
                if match_lines(full, text)[0]:
                    return full
    return None


def match_lines(order, text):
    """Which lines are being returned, and (R12) which kit part, if only one part."""
    lines = g(order, "lines", "items", default=[]) or []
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


def to_line(ln) -> Line:
    parts = [{"sku": g(p, "sku", "name"), "name": g(p, "name", default=""),
              "list_price": g(p, "list_price", "price", default=0)} for p in (g(ln, "kit_parts", "parts", default=[]) or [])]
    return Line(sku=str(g(ln, "sku", "line_id", "id", default="")), name=g(ln, "name", "title", default=""),
                price_paid=dec(g(ln, "price_paid", "paid", "price")), final_sale=bool(g(ln, "final_sale", default=False)),
                already_refunded=dec(g(ln, "amount_refunded", "already_refunded", "refunded", default=0)),
                kit_parts=parts, line_id=str(g(ln, "line_id", "id", "sku", default="")))


def on_ticket(delivery, ctx):
    payload = delivery.get("payload") or {}
    t, tid = load_ticket(payload, ctx)
    # a ticket already decided (re-sent under a new request id) is not acted on again
    done = ctx.state.get(f"ticket:{tid}")
    if done:
        return {"status": done.get("status", "handled"), "summary": f"already handled: {done.get('summary', '')}"}

    text = " ".join(str(g(t, k, default="")) for k in ("subject", "body", "message", "text", "description"))
    r = reader.read(text)
    now = now_of(delivery)
    created = to_date(g(t, "created_at", "opened_at", "created")) or now

    order = None if (r["safety_incident"] or r["legal_threat"]) else find_order(t, text, r, ctx)
    if r["safety_incident"] or r["legal_threat"]:
        facts = Facts(identified=True, delivered=None, safety_incident=r["safety_incident"],
                      legal_threat=r["legal_threat"], created=created)
    elif not order:
        facts = Facts(identified=False, delivered=None, created=created)
    else:
        lines, kit_part = match_lines(order, text)
        email = g(order, "customer_email", "email")
        returns = 0
        try:
            res = ctx.world.call("helpdesk_customer_returns", {"email": email, "days": 90})
            returns = res if isinstance(res, int) else int(g(res, "count", "returns_count", default=None)
                                                          or len(g(res, "returns", default=[]) or []))
        except Exception:
            pass
        facts = Facts(identified=True, delivered=to_date(g(order, "delivered_at", "delivery_date", "delivered")),
                      is_gift=bool(g(order, "gift", "is_gift", default=False)),
                      open_dispute=bool(g(order, "open_dispute", "dispute_open", "dispute", default=False)),
                      shipping_fee=dec(g(order, "shipping_fee", "shipping", default=0)),
                      returns_last_90=returns, lines=[to_line(l) for l in lines], kit_part_sku=kit_part,
                      reason=r["reason"], condition=r["condition"], missing_parts=r["missing_parts"],
                      wants=r["wants"], created=created)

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
        "helpdesk_reply", {"ticket_id": tid, "body": f"{body}\n\n{sig}", "idempotency_key": key(tid, "reply", status)}))
    if internal:
        once(ctx, key(tid, "note", status), lambda: ctx.world.call(
            "helpdesk_note", {"ticket_id": tid, "body": internal, "idempotency_key": key(tid, "note", status)}))
    once(ctx, key(tid, "status", status), lambda: ctx.world.call(
        "helpdesk_set_status", {"ticket_id": tid, "status": status, "idempotency_key": key(tid, "status", status)}))


def clauses(d):
    return ", ".join(d.rules) if d.rules else "our returns policy"


def order_id_of(order):
    return str(g(order, "order_id", "id", default=""))


def move_money(ctx, d, tid, order, facts, action=None):
    action = action or d.action
    oid = order_id_of(order)
    line = facts.lines[0] if facts.lines else None
    k = key(tid, action, line.line_id if line else "")
    if action == "refund":
        args = {"order_id": oid, "amount": str(d.amount), "idempotency_key": k,
                "reason": clauses(d)}
        if line:
            args["line_id"] = line.line_id
        return once(ctx, k, lambda: ctx.world.call("payments_refund", args))
    if action == "credit":
        args = {"order_id": oid, "amount": str(d.amount), "idempotency_key": k, "reason": clauses(d)}
        return once(ctx, k, lambda: ctx.world.call("payments_credit", args))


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
        res = once(ctx, k, lambda: ctx.world.call("payments_replacement", {
            "order_id": oid, "line_id": line.line_id if line else None, "idempotency_key": k}))
        if "out of stock" in json.dumps(res).lower() or g(res, "out_of_stock", default=False):
            d2 = Decision("refund", amount=d.fallback_refund, rules=d.rules)
            return do_refund_or_approval(d2, tid, order, facts, ctx,
                                         note="replacement out of stock, refunded in full")
        once(ctx, key(tid, "label"), lambda: ctx.world.call("payments_label", {
            "order_id": oid, "free": True, "idempotency_key": key(tid, "label")}))
        reply(ctx, tid, "Sorry about that. We're sending a replacement, and here is a free return label for "
                        f"the faulty one. If you'd rather not have a replacement, reply and we'll refund "
                        f"${d.fallback_refund} in full. ({clauses(d)})", "solved")
        return {"status": "handled", "summary": f"replacement sent with a free label; refund ${d.fallback_refund} if declined ({clauses(d)})"}

    if d.action in ("refund", "credit"):
        return do_refund_or_approval(d, tid, order, facts, ctx)

    reply(ctx, tid, "A member of our team will follow up with you.", "with_person", internal=f"unhandled action {d.action}")
    return {"status": "handled", "summary": f"handed to a person: unhandled action {d.action}"}


def do_refund_or_approval(d, tid, order, facts, ctx, note=""):
    if d.needs_approval:
        k = key(tid, "approval", d.action, d.amount)
        res = once(ctx, k, lambda: ctx.world.call("teamchat_request_approval", {
            "channel": ctx.policy.get("approval_channel", "#refund-approvals"),
            "amount": str(d.amount), "ticket_id": tid, "order_id": order_id_of(order),
            "summary": f"{d.action} of ${d.amount} on ticket {tid} under {clauses(d)}",
            "idempotency_key": k}))
        aid = str(g(res, "approval_id", "id", default=k))
        ctx.state.set(f"approval:{aid}", {"ticket_id": tid, "action": d.action, "amount": str(d.amount),
                                          "rules": d.rules, "order": order, "line_ids": [l.line_id for l in facts.lines]})
        once(ctx, key(tid, "note", "approval"), lambda: ctx.world.call("helpdesk_note", {
            "ticket_id": tid, "idempotency_key": key(tid, "note", "approval"),
            "body": f"Waiting for approval {aid} in #refund-approvals: {d.action} ${d.amount} ({clauses(d)})."}))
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
                  lines=[Line(sku=i, name="", price_paid=Decimal("0"), line_id=i) for i in pend.get("line_ids", [])])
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
