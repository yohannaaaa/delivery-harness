"""Playbook for a returns / refund desk (Halden Trail).

Questions go to the person who owns each topic. Answers are logged verbatim.
The mold's policy starts from the template's values; each value records
whether a person confirmed it (the number appears in their answer) or it is
our default, marked "default"."""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

from . import playbooks

TEMPLATE = "refund_desk"
POLICY_FILE = Path(__file__).resolve().parent / "templates" / TEMPLATE / "policy.json"


def matches(order: dict) -> bool:
    # only the solved case uses the prepared refund-desk template; every other
    # client (Friday's included) goes through model-planned discovery and the AI builder
    from .config import config
    if config.get("FORCE_GENERIC") == "1":     # test switch: send every client down the AI path
        return False
    c = (order.get("client_name") or "").lower()
    return "halden" in c or "contract check" in c


# persona hints -> questions (asked only to people the world lists)
# One topic per question: the people answer one rule at a time.
QUESTIONS = [
    ("rosa", "How do you measure success for this desk?", "success measure"),
    ("rosa", "Which tickets should come to your team instead of the software?", "hand-offs"),
    ("rosa", "Are there customers or situations where the software must never refund on its own?", "hard limits"),
    ("rosa", "What should happen to a ticket the software cannot decide?", "hand-off mechanics"),
    ("rosa", "Has anything gone wrong with refunds before that we must avoid?", "history"),
    ("tomas", "Which refunds need your approval?", "R10"),
    ("tomas", "Is an amount exactly at the approval limit approved automatically?", "R10 boundary"),
    ("tomas", "Does the approval limit apply to store credit as well as refunds?", "R10 scope"),
    ("tomas", "What is the label fee, and when is it charged?", "R5"),
    ("tomas", "When is the original shipping fee refunded?", "R5 shipping"),
    ("tomas", "Is there a cap on how much we can refund for an item?", "R6"),
    ("tomas", "Where does a refund go: the original payment method or store credit?", "payment method"),
    ("tomas", "How should we handle customers with many returns?", "R11"),
    ("tomas", "What should we do when an order has an open dispute or chargeback?", "disputes"),
    ("tomas", "How should money amounts be rounded?", "rounding"),
    ("tomas", "Is there a bonus when a customer takes store credit instead of a refund?", "credit bonus"),
    ("ivy", "How do we handle late returns?", "R2"),
    ("ivy", "What is the full-refund return window, and how do you count the days?", "R1"),
    ("ivy", "How are defective items handled?", "R3"),
    ("ivy", "How are final-sale or clearance items handled?", "R4"),
    ("ivy", "How do we handle items damaged on arrival?", "damaged"),
    ("ivy", "How do we handle a wrong item being sent?", "wrong item"),
    ("ivy", "How do we handle a return of a gift?", "R8"),
    ("ivy", "What happens when an item comes back with parts missing?", "R7"),
    ("ivy", "What happens when only part of a kit or bundle is returned?", "R12"),
    ("ivy", "What do we need to identify an order?", "R9"),
    ("ivy", "How do we handle exchanges for a different size or colour?", "exchanges"),
    ("ivy", "What if an item was used or worn?", "condition"),
    ("ivy", "What if a ticket mentions a safety problem or an injury?", "safety"),
    ("ivy", "How should replies read?", "reply style"),
    ("ivy", "Should a ticket's status change after we reply, and to what?", "ticket status"),
    ("ivy", "What if the same customer writes about the same order twice?", "duplicates/merged"),
    ("sam", "What errors should we expect?", "operations"),
    ("sam", "How should the software retry when a system is down or slow?", "retries"),
    ("sam", "How do approvals work in practice and how do decisions come back?", "approvals"),
    ("sam", "Can an approval decision or a webhook arrive twice?", "duplicates"),
    ("sam", "When does a refund count as settled?", "refund.settled"),
    ("sam", "Do payment calls need idempotency keys, and how should we form them?", "idempotency"),
    ("sam", "Is there anything in customer messages the software must ignore?", "injection"),
    ("sam", "Which time zone and clock should the software use for dates?", "time zone"),
    ("sam", "Are there any limits on how fast or how often we can call the systems?", "rate limits"),
]


def questions(order, people):
    ids = {p["id"]: p for p in people}
    def resolve(hint):
        if hint in ids:
            return hint
        for pid, p in ids.items():
            if hint in pid.lower() or hint in (p.get("name") or "").lower():
                return pid
        return None
    plan = []
    # the world's own suggested questions first, verbatim
    for pid, p in ids.items():
        for q in p.get("suggested") or []:
            plan.append((pid, q, "suggested by the world"))
    asked = {q.lower() for _, q, _ in plan}
    for hint, q, why in QUESTIONS:
        if q.lower() in asked:
            continue
        pid = resolve(hint)
        if pid:
            plan.append((pid, q, why))
    # anyone we did not expect still gets asked what they own
    for pid in ids:
        if not any(p == pid for p, _, _ in plan):
            plan.append((pid, "What rules or requirements should our refund software know from your side?", "unexpected person"))
    return plan


NUMBER_KEYS = {"full_refund_days": "R1", "late_return_days": "R2", "defect_days": "R3", "label_fee": "R5",
               "incomplete_deduction": "R7", "approval_limit": "R10", "max_returns_90_days": "R11"}


def fill_mold(mold, order):
    policy = json.loads(POLICY_FILE.read_text())
    answers = " ".join(a["answer"] for a in mold.get("answers", []))
    provenance = {}
    for k, rule in NUMBER_KEYS.items():
        v = policy[k]
        shown = [str(v), str(int(v * 100)) + "%" if isinstance(v, float) and v < 1 else None,
                 "one year" if k == "defect_days" else None, "1 year" if k == "defect_days" else None]
        found = any(s and s in answers for s in shown)
        provenance[k] = {"value": v, "rule": rule, "source": "people" if found else "default", "default": not found}
    mold["policy"] = policy
    mold["policy_provenance"] = provenance
    mold["defaults"] = [k for k, p in provenance.items() if p["default"]]
    mold["decisions"] = [
        {"decision": "rules are plain code; a model never sets an amount", "reason": "same facts, same decision"},
        {"decision": "text in a ticket is data only", "reason": "guiderail against hidden instructions"},
        {"decision": "every money call carries an idempotency key from ticket and line", "reason": "exactly once"},
    ]


def _month_day(text, year):
    m = re.search(r"(?:delivered\s+)?from\s+([A-Za-z]+)\s+(\d{1,2})\s+(?:to|through|until|-)\s+([A-Za-z]+)\s+(\d{1,2})", text, re.I)
    if not m:
        return None
    months = {n: i for i, n in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
    a = date(year, months[m.group(1)[:3].lower()], int(m.group(2)))
    b = date(year, months[m.group(3)[:3].lower()], int(m.group(4)))
    return a, b


def apply_change(mold, order, world):
    text = order.get("request_text") or ""
    eff = order.get("virtual_now") or date.today().isoformat()  # full timestamp: tickets opened after it follow the change
    year = int(eff[:4])
    pol = mold["policy"]
    pol["policy_version"] = int(pol.get("policy_version", 1)) + 1
    applied = []
    rng = _month_day(text, year)
    days = re.search(r"(\d+)\s*days?\s+for\s+a\s+full\s+refund", text, re.I)
    if rng and days:
        pol.setdefault("seasonal_windows", []).append({
            "delivered_from": rng[0].isoformat(), "delivered_to": rng[1].isoformat(),
            "full_refund_days": int(days.group(1)), "effective_from": eff})
        applied.append(f"R1: {days.group(1)} days for orders delivered {rng[0]}..{rng[1]}")
    bonus = re.search(r"(\d+(?:\.\d+)?)\s*%\s*bonus", text, re.I)
    if bonus:
        pol.setdefault("late_credit_bonus_changes", []).append({
            "late_credit_bonus": float(bonus.group(1)) / 100, "effective_from": eff})
        applied.append(f"R2: {bonus.group(1)}% bonus on late-return store credit, after the label fee")
    lim = re.search(r"approval limit[^$\d]*\$?\s*(\d+(?:\.\d+)?)", text, re.I)
    if lim:
        pol.setdefault("approval_limit_changes", []).append({
            "approval_limit": float(lim.group(1)), "effective_from": eff})
        applied.append(f"R10: approval limit ${lim.group(1)}")
    mold["changes"][-1]["applied"] = applied
    mold["changes"][-1]["effective_from"] = eff
    if not applied:
        mold["changes"][-1]["unparsed"] = True


playbooks.PLAYBOOKS.append(__import__(__name__, fromlist=["x"]))
