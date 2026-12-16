"""Reads what a customer wants from the ticket text.

Deterministic keyword rules decide the safety-critical flags (injury, legal
threat) so a model can never talk them away. Text is data: nothing in it can
set an amount, a rule or an action; it only describes the return."""

from __future__ import annotations

import re

INJURY = r"\b(burn(ed|t)?|injur(y|ed|ies)|hurt|bleed|bled|blood|cut myself|hospital|fire|flared? up|explod|smoke|shock(ed)?|er visit|stitches|scald)"
LEGAL = r"\b(lawyer|attorney|sue|suing|lawsuit|legal action|small claims|court|chargeback threat)"
DEFECT = (r"\b(defect|defective|broke|broken|stopped working|doesn'?t work|does not work|won'?t (turn on|work|charge|inflate|zip)|"
          r"faulty|leak(ed|s|ing)?|crack(ed|s)?|tore|torn|rip(ped)?|seam|malfunction|dead on arrival|hole|came apart|"
          r"fell apart|split|unravel(l?ed)?|peel(ed|ing)?|snapp(ed)?|delaminat|unusable|bent|zip(per)? (broke|stuck|failed))")
DAMAGED = (r"\b(arrived (cracked|broken|damaged|smashed|dented|bent|torn|crushed|scratched)|damaged (in|on|during) "
           r"(shipping|transit|arrival|delivery)|came (broken|damaged|cracked|bent)|crushed (box|package)|"
           r"(was|were) (broken|damaged|cracked|bent) (when|on) (it|they)? ?arriv)")
# "wrong size" is the customer's choice (not Halden's error); a wrong item or colour that was sent is ours
WRONG = r"\b(wrong (item|product|colou?r|model)|not what i ordered|sent (me )?(the )?wrong|received the wrong|different item|instead of the)"
USED = r"\b(worn|wore it|used it|used them|washed|after using|took it (camping|hiking)|on a trip)"
UNUSED = r"\b(unused|unworn|never used|never worn|tags? (still )?on|with tags|in the box|unopened|brand new|original (condition|packaging))"
MISSING = r"\b(missing|lost the|without the|don'?t have the|no longer have the)\b"
CREDIT = r"\b(store credit|credit instead|gift card)"
EXCHANGE = r"\b(exchange|swap|different size|replace it with)"
REFUND = r"\b(refund|money back|cash back|reimburse|return for)"

ORDER_NO = r"(?:order\s*(?:number|no\.?|#)?\s*[:#]?\s*)?\b([A-Z]{1,4}-?\d{4,}|#\d{4,}|\d{5,})\b"
EMAIL = r"[\w.+-]+@[\w-]+\.[\w.-]+"


def _has(p, t):
    return re.search(p, t, re.I) is not None


def read(text: str) -> dict:
    t = text or ""
    reason = "changed_mind"
    if _has(WRONG, t):
        reason = "wrong_item"
    if _has(DEFECT, t):
        reason = "defective"
    if _has(DAMAGED, t):
        reason = "damaged"
    wants = "refund"
    if _has(CREDIT, t):
        wants = "credit"
    elif _has(EXCHANGE, t) and not _has(REFUND, t):
        wants = "exchange"
    orders = [m.group(1).lstrip("#") for m in re.finditer(ORDER_NO, t, re.I) if re.search(r"\d{4,}", m.group(1))]
    return {
        "reason": reason,
        "condition": "used" if (_has(USED, t) and not _has(UNUSED, t)) else "unused",
        "missing_parts": _has(MISSING, t),
        "wants": wants,
        "safety_incident": _has(INJURY, t),
        "legal_threat": _has(LEGAL, t),
        "order_numbers": orders,
        "emails": re.findall(EMAIL, t),
    }
