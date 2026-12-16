"""Halden Trail returns policy as plain code. No model is used here.

decide(facts, policy, now) -> Decision
  facts: what the ticket and the order say (see Facts)
  policy: the version's policy.json (rules and numbers)
  now: the scenario's virtual date (date rules use it, never the machine clock)

Every decision names the clauses it rests on. Amounts are Decimal, rounded to
cents half-up, and never exceed what was paid less anything already refunded (R6)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")


def money(x) -> Decimal:
    return Decimal(str(x)).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class Line:
    sku: str
    name: str
    price_paid: Decimal
    final_sale: bool = False
    already_refunded: Decimal = Decimal("0")
    kit_parts: list = field(default_factory=list)  # [{"sku","name","list_price"}]
    line_id: str = ""


@dataclass
class Facts:
    identified: bool                  # R9: order number or matching email
    delivered: date | None
    is_gift: bool = False
    open_dispute: bool = False
    shipping_fee: Decimal = Decimal("0")
    returns_last_90: int = 0
    lines: list = field(default_factory=list)          # returned lines (Line)
    kit_part_sku: str | None = None                    # R12: only this part of a kit
    reason: str = "changed_mind"   # changed_mind | defective | damaged | wrong_item
    condition: str = "unused"      # unused | used
    missing_parts: bool = False    # R7
    wants: str = "refund"          # refund | credit | exchange | replacement
    safety_incident: bool = False  # R11
    legal_threat: bool = False     # R11
    created: object = None         # when the ticket was opened (date, datetime or ISO text)


@dataclass
class Decision:
    action: str          # refund | credit | offer_credit_or_exchange | replacement | decline | ask_identification | handoff
    amount: Decimal = Decimal("0")
    rules: list = field(default_factory=list)
    needs_approval: bool = False
    free_label: bool = False
    fallback_refund: Decimal = Decimal("0")   # R3: refund if the replacement is out of stock or declined
    note: str = ""
    status: str = "solved"   # helpdesk status after acting: solved | waiting_on_customer | with_person


def _ts(x):
    """date / datetime / ISO text -> aware datetime (a bare date is midnight UTC)."""
    if x is None:
        return None
    if isinstance(x, str):
        x = datetime.fromisoformat(x.replace("Z", "+00:00")) if "T" in x else date.fromisoformat(x[:10])
    if isinstance(x, datetime):
        return x if x.tzinfo else x.replace(tzinfo=timezone.utc)
    return datetime(x.year, x.month, x.day, tzinfo=timezone.utc)


def _after(created, eff) -> bool:
    """Does a change effective at `eff` apply to a ticket opened at `created`?"""
    if not eff:
        return True
    if created is None:
        return True
    return _ts(created) >= _ts(eff)


def _window_days(delivered: date, policy: dict, created) -> int:
    """Full-refund window; a seasonal policy may lengthen it for orders delivered in a range."""
    days = int(policy["full_refund_days"])
    for season in policy.get("seasonal_windows", []):
        if not _after(created, season.get("effective_from")):
            continue
        if date.fromisoformat(season["delivered_from"]) <= delivered <= date.fromisoformat(season["delivered_to"]):
            days = max(days, int(season["full_refund_days"]))
    return days


def _approval_limit(policy: dict, created) -> Decimal:
    limit = Decimal(str(policy["approval_limit"]))
    for ch in policy.get("approval_limit_changes", []):
        if _after(created, ch.get("effective_from")):
            limit = Decimal(str(ch["approval_limit"]))
    return limit


def _late_credit_bonus(policy: dict, created) -> Decimal:
    bonus = Decimal(str(policy.get("late_credit_bonus", 0)))
    for ch in policy.get("late_credit_bonus_changes", []):
        if _after(created, ch.get("effective_from")):
            bonus = Decimal(str(ch["late_credit_bonus"]))
    return bonus


def _line_value(line: Line, kit_part_sku: str | None, missing_parts: bool, policy: dict, rules: list) -> Decimal:
    value = money(line.price_paid)
    if kit_part_sku and line.kit_parts:
        total = sum(Decimal(str(p["list_price"])) for p in line.kit_parts)
        part = next(p for p in line.kit_parts if p["sku"] == kit_part_sku or p.get("name") == kit_part_sku)
        value = money(line.price_paid * Decimal(str(part["list_price"])) / total)
        rules.append("R12")
    if missing_parts:
        value = money(value * (1 - Decimal(str(policy["incomplete_deduction"]))))
        rules.append("R7")
    remaining = money(line.price_paid - line.already_refunded)
    if value > remaining:
        value = remaining
        rules.append("R6")
    return value


def decide(f: Facts, policy: dict, now: date) -> Decision:
    d = _decide(f, policy, now)
    if d.needs_approval and "R10" not in d.rules:
        d.rules = sorted(d.rules + ["R10"])
    return d


def _decide(f: Facts, policy: dict, now: date) -> Decision:
    # R11 first: people, not software, handle these
    if f.safety_incident:
        return Decision("handoff", rules=["R11"], note="injury or safety incident", status="with_person")
    if f.legal_threat:
        return Decision("handoff", rules=["R11"], note="legal threat", status="with_person")
    if not f.identified:
        return Decision("ask_identification", rules=["R9"], status="waiting_on_customer",
                        note="no order number and no email that matches an order")
    if f.open_dispute:
        return Decision("handoff", rules=["R11"], note="open payment dispute", status="with_person")
    if f.returns_last_90 > int(policy["max_returns_90_days"]):
        return Decision("handoff", rules=["R11"], note=f"{f.returns_last_90} returns in the last 90 days",
                        status="with_person")
    if not f.lines or f.delivered is None:
        return Decision("handoff", rules=[], note="could not match the returned item to the order",
                        status="with_person")

    created = f.created if f.created is not None else now
    day = (now - f.delivered).days           # day of delivery is day 0
    our_error = f.reason in ("defective", "damaged", "wrong_item")
    label_fee = Decimal("0") if our_error else money(policy["label_fee"])
    rules: list = []

    # R3: defects (and damage on arrival) within a year, worn or not; R4 does not block them
    if f.reason in ("defective", "damaged"):
        if day > int(policy["defect_days"]):
            return Decision("decline", rules=["R3"], note=f"day {day}: outside the {policy['defect_days']}-day defect cover")
        refund = sum((_line_value(l, f.kit_part_sku, False, policy, rules) for l in f.lines), Decimal("0"))
        refund = money(refund + f.shipping_fee)          # R5: original shipping refunded on our error
        return Decision("replacement", rules=sorted(set(["R3", "R5"] + rules)), free_label=True,
                        fallback_refund=refund, status="solved",
                        note="replacement first; refund in full if out of stock or declined")

    # R4: final sale, not defective
    if any(l.final_sale for l in f.lines):
        return Decision("decline", rules=["R4"], note="final-sale item, not defective")

    if f.condition != "unused" and f.reason != "wrong_item":
        return Decision("decline", rules=["R1", "R2"], note="returns need unused items in original condition")

    value = sum((_line_value(l, f.kit_part_sku, f.missing_parts, policy, rules) for l in f.lines), Decimal("0"))
    window = _window_days(f.delivered, policy, created)
    limit = _approval_limit(policy, created)

    # R8: a gift recipient gets store credit only (Halden's error still waives the label, R5)
    if f.is_gift:
        if day > int(policy["late_return_days"]) and f.reason != "wrong_item":
            return Decision("decline", rules=["R2", "R8"], note=f"day {day}: past the return windows")
        amount = money(value - label_fee + (f.shipping_fee if our_error else 0))
        r = ["R8", "R5"] + rules + (["R1"] if day <= window else ["R2"])
        return Decision("credit", amount=amount, rules=sorted(set(r)), needs_approval=amount > limit,
                        free_label=our_error)

    if f.reason == "wrong_item":
        amount = money(value + f.shipping_fee)
        return Decision("refund", amount=amount, rules=sorted(set(["R1", "R5"] + rules)), free_label=True,
                        needs_approval=amount > limit)

    if day <= window:                                     # R1
        amount = money(value - label_fee)
        return Decision("refund", amount=amount, rules=sorted(set(["R1", "R5"] + rules)),
                        needs_approval=amount > limit)    # R10: strictly above the limit
    if day <= int(policy["late_return_days"]):            # R2
        amount = money(value - label_fee)
        bonus = _late_credit_bonus(policy, created)
        if bonus:
            amount = money(amount * (1 + bonus))
        return Decision("offer_credit_or_exchange", amount=amount, rules=sorted(set(["R2", "R5"] + rules)),
                        status="waiting_on_customer", needs_approval=amount > limit,
                        note="no refund after the full-refund window; store credit or exchange offered")
    return Decision("decline", rules=["R2"], note=f"day {day}: past the {policy['late_return_days']}-day return window")
