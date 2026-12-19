"""Discovery: ask the client's people questions through the world's tools, log
every question and answer (conversations/), and turn them into a mold.

The question plan comes from the order text and the people the world lists.
Answers are kept verbatim; anything nobody answered is filled with a default
and marked "default": true in the mold."""

from __future__ import annotations

import json
import time

from . import store
from .world import World, WorldError

MAX_QUESTIONS = 54  # the world allows 60 per order; keep a small reserve


def _people(view: dict) -> list[dict]:
    """Find the people the run lets us ask, whatever the exact field names."""
    found = []
    def walk(x):
        if isinstance(x, dict):
            pid = x.get("persona_id") or x.get("id")
            if pid and any(k in x for k in ("role", "title", "name", "ask_about", "about")):
                found.append({"id": pid, "name": x.get("name", pid), "role": x.get("role") or x.get("title", ""),
                              "about": x.get("ask_about") or x.get("about", "")})
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    def find_key(x, depth=0):
        if depth > 4:
            return None
        if isinstance(x, dict):
            for key in ("personas", "people", "persons"):
                if isinstance(x.get(key), list):
                    return x[key]
            for v in x.values():
                r = find_key(v, depth + 1)
                if r is not None:
                    return r
        return None
    lst = find_key(view)
    if lst is not None:
        for x in lst:
            if isinstance(x, dict) and (x.get("persona_id") or x.get("id")):
                found.append({"id": x.get("persona_id") or x["id"], "name": x.get("display_name") or x.get("name", ""),
                              "role": x.get("role") or x.get("title", ""), "about": x.get("ask_about") or x.get("about", ""),
                              "suggested": x.get("suggested_questions") or []})
    else:
        walk(view)
    seen, out = set(), []
    for p in found:
        if p["id"] not in seen:
            seen.add(p["id"]); out.append(p)
    return out


def ask(world: World, order: dict, persona_id: str, question: str, why: str) -> str:
    t = time.time()
    try:
        res = world.call("ask_person", {"persona_id": persona_id, "question": question[:500]})
        answer = res.get("reply") or res.get("answer") or res.get("text") or json.dumps(res)
    except WorldError as e:
        answer = f"(no answer: {e})"
    store.append_jsonl(store.path("conversations", order["product_id"], f"{order['order_id']}.jsonl"), {
        "t": store.now_iso(), "run_id": order.get("run_id"), "order_id": order["order_id"],
        "persona_id": persona_id, "question": question, "why": why, "answer": answer,
        "seconds": round(time.time() - t, 2)})
    return answer


def generic_questions(person: dict, request_text: str) -> list[tuple[str, str]]:
    about = person.get("about") or person.get("role") or "your part of this work"
    return [
        (f"For the software we are building ({request_text[:180]}), what are the exact rules, "
         f"limits and numbers you need it to follow about {about}? Please list each one.",
         "collect the rules this person owns"),
        ("What should the software never do, and which cases must go to a person instead?",
         "find hard limits and hand-offs"),
        ("Which systems, channels or errors should it expect, and how should it handle retries or duplicates?",
         "find operational requirements"),
    ]


def discover(order: dict, world: World | None) -> dict:
    """Ask the people, write the mold, return it."""
    pid = order["product_id"]
    mold = {"product_id": pid, "client": order.get("client_name"), "request": order.get("request_text"),
            "version": 1, "people": [], "answers": [], "rules": [], "defaults": [],
            "_questions": 0, "_model": "none"}
    if world:
        view = {}
        for attempt in range(8):        # a busy Sim Hours must not leave us with no brief and no people
            try:
                view = world.call("view", {})
                if _people(view):
                    break
            except WorldError as e:
                store.log("view_failed", error=str(e)[:200], attempt=attempt + 1)
            time.sleep(min(5 * (attempt + 1), 30))
        store.write_json(store.path("conversations", pid, f"{order['order_id']}-view.json"),
                         _redact(view))
        people = _people(view)
        mold["people"] = people
        from . import playbooks
        if playbooks.questions_for(order, people) is None and world:
            # no playbook for this client: model-planned discovery and a model-written mold
            from . import discovery_ai
            mold = discovery_ai.discover(order, world, view, people, mold)
            write_mold(mold)
            return mold
        plan = playbooks.questions_for(order, people) or [
            (p["id"], q, why) for p in people for q, why in generic_questions(p, order.get("request_text", ""))]
        for persona_id, q, why in plan[:MAX_QUESTIONS]:
            a = ask(world, order, persona_id, q, why)
            mold["answers"].append({"persona_id": persona_id, "question": q, "answer": a})
            mold["_questions"] += 1
    from . import playbooks
    playbooks.fill_mold(mold, order)
    write_mold(mold)
    return mold


def apply_change(order: dict, world: World | None, product_id: str) -> dict:
    """A change order: start from the live mold, apply the change, mark what changed."""
    cur = store.read_json(store.path("products", product_id, "mold.json"), {}) or {}
    mold = json.loads(json.dumps(cur))
    mold["version"] = int(mold.get("version", 1)) + 1
    mold.setdefault("changes", []).append({"order_id": order["order_id"], "text": order.get("request_text"),
                                           "virtual_now": order.get("virtual_now")})
    mold["_questions"] = 0
    if mold.get("template") == "generic":
        from . import discovery_ai
        mold = discovery_ai.apply_change(order, world, mold)
        write_mold(mold)
        return mold
    from . import playbooks
    playbooks.apply_change(mold, order, world)
    write_mold(mold)
    return mold


def write_mold(mold: dict) -> None:
    clean = {k: v for k, v in mold.items() if not k.startswith("_")}
    store.write_json(store.path("products", mold["product_id"], "mold.json"), clean)
    store.write_json(store.path("products", mold["product_id"], "molds", f"mold-v{clean['version']}.json"), clean)


def _redact(obj):
    s = json.dumps(obj)
    return json.loads(s)
