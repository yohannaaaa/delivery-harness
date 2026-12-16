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
            # the same order_id twice is one order: the same answer, word for word
            return existing.get("answer") or {"accepted": True, "product_id": existing["product_id"],
                                              "message": f"{existing.get('kind')} order accepted"}
        kind = args.get("kind", "new_product")
        product_id = args.get("product_id") if kind == "change" else f"{slug(args.get('client_name'))}-desk"
        answer = {"accepted": True, "product_id": product_id,
                  "message": f"{kind} order accepted; building {product_id} in the background"}
        real = str((args.get("world") or {}).get("mcp_url", "")).startswith("https://") and \
            not str(args.get("run_id", "")).startswith("check-")
        order = {**args, "product_id": product_id, "state": "queued", "stage": "queued",
                 "received": store.now_iso(), "answer": answer, "_synthetic": not real}
        store.write_json(_order_path(order_id), order)
    # the world tokens are secrets: keep them out of every log
    store.log("order_received", order_id=order_id, kind=kind, product=product_id,
              client=args.get("client_name"), run_id=args.get("run_id"))
    threading.Thread(target=_run_order, args=(order_id,), daemon=True).start()
    return answer


def status(order_id: str) -> dict:
    o = get_order(order_id)
    if not o:
        return {"state": "failed", "stage": "unknown", "note": "no such order"}
    out = {"state": o.get("state"), "stage": o.get("stage") or "", "note": o.get("note", "")}
    rel = o.get("release")
    if rel:
        out["release"] = rel.get("version") if isinstance(rel, dict) else str(rel)
    return out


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
        real = str(w.get("mcp_url", "")).startswith("https://") and not order.get("_synthetic")
        world = World(w["mcp_url"], w["factory_token"]) if real and w.get("factory_token") else None
        if not world:
            store.log("world_skipped", order_id=order_id, reason="no real world address (contract check or test)")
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

    _build_gate_deploy(order, world, mold, "1.0.0", previous=None)


def _change(order, world):
    from . import discovery
    pid = order["product_id"]
    prev = deploy.live_version(pid)
    t = time.time(); set_state(order["order_id"], "discovering", "analyse")
    mold = discovery.apply_change(order, world, pid)
    ledger(pid, order, "analyse", t, "ok", harness="discovery", model=mold.get("_model", "none"),
           tokens_in=mold.get("_tokens_in", 0), tokens_out=mold.get("_tokens_out", 0),
           cost_usd=mold.get("_cost", 0.0), note="change order")
    major, minor, _ = (prev or "1.0.0").split(".")
    _build_gate_deploy(order, world, mold, f"{major}.{int(minor) + 1}.0", previous=prev)


def retry_change(order_id: str) -> str:
    """Build, gate and release a change order again from the product's current mold
    (used when the gate refused it); reports the change live to Sim Hours."""
    order = get_order(order_id)
    pid = order["product_id"]
    live = deploy.live_version(pid) or "1.0.0"
    major, minor, _ = live.split(".")
    version = f"{major}.{int(minor) + 1}.0"
    w = order.get("world") or {}
    world = World(w["mcp_url"], w["factory_token"]) if str(w.get("mcp_url", "")).startswith("https://") else None
    mold = store.read_json(store.path("products", pid, "mold.json"), {}) or {}
    def run():
        try:
            _build_gate_deploy(order, world, mold, version, previous=live)
        except Exception as e:
            store.log("retry_failed", order_id=order_id, error=repr(e)[:300])
            set_state(order_id, "failed", note=repr(e)[:300])
    threading.Thread(target=run, daemon=True).start()
    return version


def hotfix(product_id: str, reason: str) -> str:
    """Rebuild the live product from its current mold with the harness's latest
    template code, gate it, and switch traffic blue-green. Not a change order:
    nothing is reported to Sim Hours. Recorded in the ledger and the product repo."""
    live = deploy.live_version(product_id) or "1.0.0"
    major, minor, patch = live.split(".")
    version = f"{major}.{minor}.{int(patch) + 1}"
    orders = sorted((store.DATA / "orders").glob("*.json"), key=lambda p: p.stat().st_mtime)
    last = next((store.read_json(o) for o in reversed(orders)
                 if (store.read_json(o) or {}).get("product_id") == product_id), {}) or {}
    order = {"order_id": f"hotfix-{product_id}-{version}", "run_id": last.get("run_id"), "kind": "hotfix",
             "product_id": product_id, "client_name": last.get("client_name"), "request_text": reason,
             "world": last.get("world"), "_synthetic": last.get("_synthetic", False)}
    store.write_json(_order_path(order["order_id"]), {**order, "state": "queued"})
    mold = store.read_json(store.path("products", product_id, "mold.json"), {}) or {}
    threading.Thread(target=lambda: _safe_hotfix(order, mold, version, live), daemon=True).start()
    return version


def _safe_hotfix(order, mold, version, live):
    try:
        _build_gate_deploy(order, None, mold, version, previous=live)
    except Exception as e:
        store.log("hotfix_failed", product=order["product_id"], error=repr(e)[:300])
        set_state(order["order_id"], "failed", note=repr(e)[:300])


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
    real = str(w.get("mcp_url", "")).startswith("https://")
    env = {"WORLD_URL": w.get("mcp_url", "") if real else "", "APP_TOKEN": w.get("app_token", "") if real else ""}
    if previous and not w.get("app_token"):
        # a change order may not carry the app token again: reuse the product's
        env = store.read_json(store.path("products", pid, "app_env.json"), env)
    else:
        store.write_json(store.path("products", pid, "app_env.json"), env)
        store.write_json(store.path("products", pid, "secrets.json"), {
            "webhook_secret": w.get("webhook_secret", ""), "inbound_url": w.get("inbound_url", ""),
            "inbound_secret": w.get("inbound_secret", "")})
    deploy.start(pid, version, vdir, env)
    deploy.switch(pid, version)
    if previous:
        deploy.stop(pid, previous, drain_seconds=180)
    ledger(pid, order, "deploy", t, "ok", commit=commit, note=f"live {version} (previous {previous})")

    from .config import config
    public = config.get("HARNESS_PUBLIC_URL", "").rstrip("/")
    release = {"product_id": pid, "version": version, "commit_sha": commit,
               "notes": build_info.get("release_notes", "")[:500]}
    if build_info.get("repo_url", "").startswith("https://"):
        release["repo_url"] = build_info["repo_url"]
    if public.startswith("https://"):
        release["webhook_url"] = f"{public}/hooks/{pid}"
        release["endpoints"] = {"health": f"{public}/health"}
    _record_release(order, release)
    if world:
        try:
            if previous:
                args = {"order_id": oid, "version": version, "commit_sha": commit}
                if release.get("endpoints"):
                    args["endpoints"] = release["endpoints"]
                res = world.call("report_change_live", args, retries=6)
            else:
                res = world.call("mark_build_complete", {"order_id": oid, "release": release}, retries=6)
            store.log("release_reported", order_id=oid, version=version, result=res)
        except WorldError as e:
            # the version is live and serving either way; record that the report failed
            store.log("release_report_failed", order_id=oid, version=version, error=str(e)[:300])
            set_state(oid, "live", "live", note=f"{version} live; report to Sim Hours failed: {e}"[:300],
                      release=release)
            return
    set_state(oid, "live", "live", note=f"{version} live", release=release)


def _record_release(order, release):
    store.append_jsonl(store.path("releases.jsonl"), {
        "t": store.now_iso(), "run_id": order.get("run_id"), "order_id": order["order_id"],
        "kind": order.get("kind"), **release})
