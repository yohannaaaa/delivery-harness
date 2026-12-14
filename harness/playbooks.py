"""Domain playbooks: which questions to ask and how answers become policy.

Until a client-specific playbook exists, the generic path is used: every person
is asked about their rules, hard limits and operations, and the mold records
the raw answers. The Halden Trail refund-desk playbook is added separately."""

from __future__ import annotations

PLAYBOOKS = []  # filled by modules that register themselves


def _pick(order: dict):
    for pb in PLAYBOOKS:
        if pb.matches(order):
            return pb
    return None


def questions_for(order: dict, people: list[dict]):
    pb = _pick(order)
    return pb.questions(order, people) if pb else None


def fill_mold(mold: dict, order: dict) -> None:
    pb = _pick(order)
    mold["template"] = pb.TEMPLATE if pb else "echo"
    if pb:
        pb.fill_mold(mold, order)


def apply_change(mold: dict, order: dict, world) -> None:
    pb = None
    for p in PLAYBOOKS:
        if p.TEMPLATE == mold.get("template"):
            pb = p
    if pb:
        pb.apply_change(mold, order, world)


from . import playbook_refund_desk  # noqa: E402,F401  (registers itself)
