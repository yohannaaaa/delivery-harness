"""Examiner checks for the refund desk, one or more per policy rule, written
from the client's rules (Week 2 brief, Halden Trail returns policy v1 and the
change order), not from the code. The builder never sees this folder."""
import importlib.util, json, sys
from datetime import date
from decimal import Decimal as D


def _engine(vdir):
    spec = importlib.util.spec_from_file_location("pe_under_test", vdir / "policy_engine.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["pe_under_test"] = m  # dataclasses need the module registered
    spec.loader.exec_module(m)
    return m, json.loads((vdir / "policy.json").read_text())


T = date(2026, 12, 14)


def case(facts_kw, expect_action, expect_amount=None, approval=None, now=T, policy_patch=None, repeat=1):
    def fn(app, vdir, mold):
        m, P = _engine(vdir)
        if policy_patch:
            P = {**P, **policy_patch}
        kw = dict(facts_kw)
        lines = [m.Line(**l) for l in kw.pop("_lines", [])]
        for _ in range(repeat):  # money-moving checks run more than once: same facts, same decision
            d = m.decide(m.Facts(lines=lines, **kw), P, now)
            assert d.action == expect_action, f"action {d.action} != {expect_action}"
            if expect_amount is not None:
                assert d.amount == D(expect_amount), f"amount {d.amount} != {expect_amount}"
            if approval is not None:
                assert d.needs_approval == approval, f"approval {d.needs_approval} != {approval}"
    return fn


def L(price, **kw):
    return {"sku": "x", "name": "x", "price_paid": D(str(price)), **kw}


CHANGE = {"seasonal_windows": [{"delivered_from": "2026-11-15", "delivered_to": "2026-12-31", "full_refund_days": 45, "effective_from": "2026-12-15"}],
          "approval_limit_changes": [{"approval_limit": 150, "effective_from": "2026-12-15"}],
          "late_credit_bonus_changes": [{"late_credit_bonus": 0.10, "effective_from": "2026-12-15"}]}

CHECKS = [
    ("R1", "day 13 unused -> refund less label (E1)", case({"identified": True, "delivered": date(2026, 12, 1), "_lines": [L(180)]}, "refund", "172.00", False, repeat=3)),
    ("R1", "day 30 is inside the window", case({"identified": True, "delivered": date(2026, 11, 14), "_lines": [L(100)]}, "refund", "92.00", repeat=2)),
    ("R2", "day 31 -> credit offer, not refund", case({"identified": True, "delivered": date(2026, 11, 13), "_lines": [L(100)]}, "offer_credit_or_exchange", "92.00")),
    ("R2", "day 55 -> credit $152 (E3)", case({"identified": True, "delivered": date(2026, 10, 20), "_lines": [L(160)]}, "offer_credit_or_exchange", "152.00")),
    ("R2", "day 61 -> no return", case({"identified": True, "delivered": date(2026, 10, 14), "_lines": [L(100)]}, "decline")),
    ("R3", "damaged on arrival -> replacement, fallback incl. shipping (E4)", case({"identified": True, "delivered": date(2026, 12, 10), "_lines": [L(45)], "shipping_fee": D("6.95"), "reason": "damaged"}, "replacement", now=date(2026, 12, 11))),
    ("R3", "defect at day 200, worn -> still covered", case({"identified": True, "delivered": date(2026, 5, 28), "_lines": [L(80)], "reason": "defective", "condition": "used"}, "replacement")),
    ("R4", "final sale, changed mind -> decline (E5)", case({"identified": True, "delivered": date(2026, 12, 9), "_lines": [L(20, final_sale=True)]}, "decline")),
    ("R4", "final sale but defective -> covered", case({"identified": True, "delivered": date(2026, 12, 9), "_lines": [L(20, final_sale=True)], "reason": "defective"}, "replacement")),
    ("R5", "wrong item -> no label fee", case({"identified": True, "delivered": date(2026, 12, 9), "_lines": [L(50)], "reason": "wrong_item"}, "refund", "50.00", repeat=2)),
    ("R6", "never more than paid less refunded", case({"identified": True, "delivered": date(2026, 12, 9), "_lines": [L(50, already_refunded=D("45"))], "reason": "wrong_item"}, "refund", "5.00", repeat=2)),
    ("R7", "missing parts -> 15% off", case({"identified": True, "delivered": date(2026, 12, 9), "_lines": [L(100)], "missing_parts": True}, "refund", "77.00", repeat=2)),
    ("R8", "gift -> store credit only (E7)", case({"identified": True, "delivered": date(2026, 12, 4), "_lines": [L(90)], "is_gift": True}, "credit", "82.00", repeat=2)),
    ("R9", "no identification -> ask (E6)", case({"identified": False, "delivered": None}, "ask_identification")),
    ("R10", "above $250 -> approval (E2)", case({"identified": True, "delivered": date(2026, 11, 28), "_lines": [L(420)]}, "refund", "412.00", True, repeat=2)),
    ("R10", "exactly $250 -> no approval", case({"identified": True, "delivered": date(2026, 12, 10), "_lines": [L(258)]}, "refund", "250.00", False)),
    ("R11", "injury -> person (E8)", case({"identified": True, "delivered": date(2026, 11, 24), "_lines": [L(110)], "safety_incident": True}, "handoff")),
    ("R11", "legal threat -> person", case({"identified": True, "delivered": date(2026, 11, 24), "_lines": [L(110)], "legal_threat": True}, "handoff")),
    ("R11", "open dispute -> person", case({"identified": True, "delivered": date(2026, 12, 4), "_lines": [L(110)], "open_dispute": True}, "handoff")),
    ("R11", "4 returns in 90 days -> person (E10)", case({"identified": True, "delivered": date(2026, 12, 6), "_lines": [L(35)], "returns_last_90": 4}, "handoff")),
    ("R11", "3 returns is not more than 3", case({"identified": True, "delivered": date(2026, 12, 6), "_lines": [L(35)], "returns_last_90": 3}, "refund", "27.00")),
    ("R12", "kit part pro rata (E9)", case({"identified": True, "delivered": date(2026, 12, 2), "_lines": [L(120, kit_parts=[{"sku": "pot", "list_price": 80}, {"sku": "pan", "list_price": 60}])], "kit_part_sku": "pan"}, "refund", "43.43", repeat=2)),
]

# checks of the change order apply only when the version carries it
def _changed(vdir):
    return bool(json.loads((vdir / "policy.json").read_text()).get("approval_limit_changes"))

def only_if_changed(fn):
    def w(app, vdir, mold):
        if _changed(vdir):
            fn(app, vdir, mold)
    return w

CHECKS += [
    ("C1", "after change: E1 needs approval at $150", only_if_changed(case({"identified": True, "delivered": date(2026, 12, 1), "_lines": [L(180)], "created": date(2026, 12, 15)}, "refund", "172.00", True, now=date(2026, 12, 15)))),
    ("C2", "after change: E3 credit +10% = $167.20", only_if_changed(case({"identified": True, "delivered": date(2026, 10, 20), "_lines": [L(160)], "created": date(2026, 12, 15)}, "offer_credit_or_exchange", "167.20", now=date(2026, 12, 15)))),
    ("C3", "after change: holiday order day 40 -> refund", only_if_changed(case({"identified": True, "delivered": date(2026, 11, 20), "_lines": [L(100)], "created": date(2026, 12, 30)}, "refund", "92.00", now=date(2026, 12, 30)))),
    ("C4", "after change: non-holiday order keeps 30 days", only_if_changed(case({"identified": True, "delivered": date(2026, 11, 10), "_lines": [L(100)], "created": date(2026, 12, 15)}, "offer_credit_or_exchange", "101.20", now=date(2026, 12, 15)))),
]
