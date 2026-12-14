"""Order pipeline: discovery -> mold -> build -> checks/gate -> deploy -> live.

Runs in a background thread per order. Every stage run is written to the
ledger (ledger/<product>.jsonl): product, stage, harness, model, tokens, cost,
time, outcome, commit."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
import traceback
from pathlib import Path

from . import deploy, store
from .world import World, WorldError

HARNESS_VERSION = "0.1.0"
_orders_lock = threading.RLock()


# ---- order bookkeeping --------------------------------------------------------
def _order_path(order_id):
    return store.path("orders", f"{order_id}.json")


def get_order(order_id):
    return store.read_json(_order_path(order_id))


def set_state(order_id, state, stage=None, note=None, release=None):
    with _orders_lock:
        o = get_order(order_id) or {}
        o["state"] = state
        if stage is not None:
            o["stage"] = stage
        if note is not None:
            o["note"] = note
        if release is not None:
            o["release"] = release
        o["updated"] = store.now_iso()
        store.write_json(_order_path(order_id), o)
    store.log("order_state", order_id=order_id, state=state, stage=stage, note=note)


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "product").lower()).strip("-")[:40] or "product"


def accept(args: dict) -> dict:
    """submit_order: idempotent on order_id; work continues in the background."""
    order_id = args["order_id"]
    with _orders_lock:
        existing = get_order(order_id)
        if existing:
            return {"accepted": True, "product_id": existing["product_id"],
                    "message": "order already received; this is the same order"}
        kind = args.get("kind", "new_product")
        product_id = args.get("product_id") if kind == "change" else f"{slug(args.get('client_name'))}-desk"
        order = {**args, "product_id": product_id, "state": "queued", "stage": "queued",
                 "received": store.now_iso()}
        store.write_json(_order_path(order_id), order)
    # the world tokens are secrets: keep them out of every log
    store.log("order_received", order_id=order_id, kind=kind, product=product_id,
              client=args.get("client_name"), run_id=args.get("run_id"))
    threading.Thread(target=_run_order, args=(order_id,), daemon=True).start()
    return {"accepted": True, "product_id": product_id,
            "message": f"{kind} order accepted; building {product_id} in the background"}


def status(order_id: str) -> dict:
    o = get_order(order_id)
    if not o:
        return {"state": "failed", "stage": "unknown", "note": "no such order", "release": None}
    return {"state": o.get("state"), "stage": o.get("stage"), "note": o.get("note", ""),
            "release": o.get("release")}


# ---- ledger --------------------------------------------------------------------
def ledger(product_id, order, stage, started, outcome, harness="python", model="none",
           tokens_in=0, tokens_out=0, cost_usd=0.0, commit=None, note=""):
    store.append_jsonl(store.path("ledger", f"{product_id}.jsonl"), {
        "t": store.now_iso(), "product": product_id, "order_id": order["order_id"],
        "run_id": order.get("run_id"), "stage": stage, "harness": harness, "model": model,
        "tokens_in": tokens_in, "tokens_out": tokens_out, "cost_usd": round(cost_usd, 6),
        "seconds": round(time.time() - started, 3), "outcome": outcome, "commit": commit,
        "note": note})


# ---- the stages ------------------------------------------------------------------
def _run_order(order_id: str):
    order = get_order(order_id)
    pid = order["product_id"]
    try:
        w = order.get("world") or {}
        world = World(w["mcp_url"], w["factory_token"]) if w.get("mcp_url") else None
        if order.get("kind") == "change":
            _change(order, world)
        else:
            _new_product(order, world)
    except Exception as e:
        store.log("order_failed", order_id=order_id, error=repr(e), trace=traceback.format_exc()[-1500:])
        set_state(order_id, "failed", note=f"{type(e).__name__}: {e}"[:300])
        ledger(pid, order, "pipeline", time.time(), "failed", note=repr(e)[:300])


def _new_product(order, world):
    from . import builder, discovery
    pid = order["product_id"]

    t = time.time(); set_state(order["order_id"], "discovering", "analyse")
    mold = discovery.discover(order, world)
    ledger(pid, order, "analyse", t, "ok", harness="discovery", model=mold.get("_model", "none"),
           tokens_in=mold.get("_tokens_in", 0), tokens_out=mold.get("_tokens_out", 0),
           cost_usd=mold.get("_cost", 0.0), note=f"{mold.get('_questions', 0)} questions")

    version = "v1"
    _build_gate_deploy(order, world, mold, version, previous=None)


def _change(order, world):
    from . import discovery
    pid = order["product_id"]
    prev = deploy.live_version(pid)
    t = time.time(); set_state(order["order_id"], "discovering", "analyse")
    mold = discovery.apply_change(order, world, pid)
    ledger(pid, order, "analyse", t, "ok", harness="discovery", model=mold.get("_model", "none"),
           tokens_in=mold.get("_tokens_in", 0), tokens_out=mold.get("_tokens_out", 0),
           cost_usd=mold.get("_cost", 0.0), note="change order")
    n = int((prev or "v0").lstrip("v") or 0) + 1
    _build_gate_deploy(order, world, mold, f"v{n}", previous=prev)


def _build_gate_deploy(order, world, mold, version, previous):
    from . import builder, checks
    pid = order["product_id"]
    oid = order["order_id"]

    t = time.time(); set_state(oid, "building", "implement")
    vdir, commit, build_info = builder.build(pid, version, mold, order)
    ledger(pid, order, "implement", t, "ok", harness=build_info.get("harness", "template"),
           model=build_info.get("model", "none"), tokens_in=build_info.get("tokens_in", 0),
           tokens_out=build_info.get("tokens_out", 0), cost_usd=build_info.get("cost", 0.0),
           commit=commit, note=build_info.get("note", ""))

    t = time.time(); set_state(oid, "testing", "evaluate")
    verdict = checks.gate(pid, version, vdir, mold)
    ledger(pid, order, "evaluate", t, "pass" if verdict["pass"] else "fail", harness="examiner",
           commit=commit, note=f"{verdict['passed']}/{verdict['total']} checks")
    if not verdict["pass"]:
        set_state(oid, "failed", "evaluate", note=f"gate refused: {verdict['failed'][:5]}")
        return

    t = time.time(); set_state(oid, "deploying", "deploy")
    w = order.get("world") or {}
    env = {"WORLD_URL": w.get("mcp_url", ""), "APP_TOKEN": w.get("app_token", "")}
    if previous and not w.get("app_token"):
        # a change order may not carry the app token again: reuse the product's
        env = store.read_json(store.path("products", pid, "app_env.json"), env)
    else:
        store.write_json(store.path("products", pid, "app_env.json"), env)
    deploy.start(pid, version, vdir, env)
    deploy.switch(pid, version)
    if previous:
        deploy.stop(pid, previous, drain_seconds=180)
    ledger(pid, order, "deploy", t, "ok", commit=commit, note=f"live {version} (previous {previous})")

    release = {"product_id": pid, "version": version, "repo_url": build_info.get("repo_url", ""),
               "commit_sha": commit, "notes": build_info.get("release_notes", "")}
    _record_release(order, release)
    if world:
        if previous:
            world.call("report_change_live", {"order_id": oid, "version": version, "commit_sha": commit})
        else:
            world.call("mark_build_complete", {"order_id": oid, "release": release})
    set_state(oid, "live", "live", note=f"{version} live", release=release)


def _record_release(order, release):
    store.append_jsonl(store.path("releases.jsonl"), {
        "t": store.now_iso(), "run_id": order.get("run_id"), "order_id": order["order_id"],
        "kind": order.get("kind"), **release})
