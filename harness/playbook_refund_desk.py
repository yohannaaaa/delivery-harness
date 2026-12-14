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
    t = (order.get("request_text") or "").lower()
    return "refund" in t or "returns" in t


# persona hints -> questions (asked only to people the world lists)
QUESTIONS = [
    ("rosa", "How do you measure success for this desk, and which kinds of tickets must always go to a person instead of the software?", "success measure and hand-off rules (R11)"),
    ("rosa", "Is there anything a refund bot did before that we must never do?", "hard limits"),
    ("tomas", "What is the approval limit for a single refund or credit, and is an amount exactly at the limit approved automatically?", "R10"),
    ("tomas", "Which fees apply to a return (label fee, original shipping), and when are they waived?", "R5"),
    ("tomas", "Is there a cap on what we can refund, and where do refunds go (original payment method or credit)?", "R6, payment method"),
    ("tomas", "How should repeat refunds or customers with many returns be handled?", "R11 repeat returns"),
    ("ivy", "What are the return windows: how many days for a full refund, what happens after that, and how do you count the days?", "R1, R2"),
    ("ivy", "How are defective items, final-sale items and gifts handled?", "R3, R4, R8"),
    ("ivy", "What happens when an item comes back with parts missing, or when only part of a kit is returned?", "R7, R12"),
    ("ivy", "What do we need to identify an order, and what should we do if the customer gives neither?", "R9"),
    ("ivy", "How should replies to customers be written and signed?", "reply style"),
    ("sam", "Which systems will the software use, and are there errors or outages we should expect and retry?", "operations"),
    ("sam", "How do approvals work in practice: which channel, how do decisions come back, and can they arrive twice?", "approvals"),
    ("sam", "Are there rules about test mode, idempotency keys or anything the software must not touch?", "guardrails"),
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
    for hint, q, why in QUESTIONS:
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
    eff = (order.get("virtual_now") or "")[:10] or date.today().isoformat()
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
