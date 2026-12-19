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
        if existing and existing.get("run_id") != args.get("run_id"):
            # order ids repeat across runs (each run starts at order 1): keep the old one aside
            old = _order_path(order_id)
            old.rename(old.with_name(f"{order_id}--{existing.get('run_id')}.json"))
            existing = None
        if existing:
            # the same order_id twice is one order: the same answer, word for word
            return existing.get("answer") or {"accepted": True, "product_id": existing["product_id"],
                                              "message": f"{existing.get('kind')} order accepted"}
        kind = args.get("kind", "new_product")
        product_id = args.get("product_id") if kind == "change" else f"{slug(args.get('client_name'))}-desk"
        if kind != "change":
            _new_epoch(product_id, args.get("run_id"), (args.get("world") or {}).get("expires_at"))
        answer = {"accepted": True, "product_id": product_id,
                  "message": f"{kind} order accepted; building {product_id} in the background"}
        real = str((args.get("world") or {}).get("mcp_url", "")).startswith("https://") and \
            not str(args.get("run_id", "")).startswith("check-")
        order = {**args, "product_id": product_id, "state": "queued", "stage": "queued",
                 "received": store.now_iso(), "answer": answer, "_synthetic": not real,
                 # the contract-check scenario is a self-test: no product repository for it
                 "_no_github": "contract check" in str(args.get("client_name", "")).lower()}
        store.write_json(_order_path(order_id), order)
    # the world tokens are secrets: keep them out of every log
    store.log("order_received", order_id=order_id, kind=kind, product=product_id,
              client=args.get("client_name"), run_id=args.get("run_id"))
    threading.Thread(target=_run_order, args=(order_id,), daemon=True).start()
    return answer


def _new_epoch(product_id, run_id, expires_at=None):
    """A new run of the same client: archive the product's earlier run (state,
    versions, mold) so nothing from it leaks into this one, and record the run."""
    pdir = store.DATA / "products" / product_id
    cur = store.read_json(pdir / "run.json", {}) or {}
    if pdir.exists() and cur.get("run_id") != run_id:
        live = deploy.live_version(product_id)
        for v in [live] if live else []:
            try:
                deploy.stop(product_id, v, drain_seconds=0)
            except Exception:
                pass
        dest = store.DATA / "archive" / str(cur.get("run_id") or "unknown") / "products" / product_id
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest = dest.with_name(f"{product_id}-{int(time.time())}")
        shutil.move(str(pdir), str(dest))
        store.log("product_archived", product=product_id, old_run=cur.get("run_id"), to=str(dest))
    store.write_json(pdir / "run.json", {"run_id": run_id, "started": store.now_iso(), "expires_at": expires_at})


def run_over(product_id) -> bool:
    """True once the run's world tokens have expired, or the world has answered run_ended: then
    the harness makes no more world calls for this product (no redo, no rebuild)."""
    exp = (store.read_json(store.DATA / "products" / product_id / "run.json", {}) or {}).get("expires_at")
    if not exp:
        return True     # a run recorded without an expiry is an old run: never act on it
    # A run closes when its shift ends, often well before its tokens expire (run 01a29073 closed
    # at 23:23, tokens valid to 00:37). Once the live app has heard "run_ended" from the world,
    # the run is over too: no rebuild or redo after that.
    try:
        st = (store.DATA / "products" / product_id / "app_state.json").read_text()
        if '"run_ended"' in st or "run ended earlier" in st:
            return True
    except OSError:
        pass
    try:
        from datetime import datetime, timezone
        t = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) >= t
    except Exception:
        return False


def run_of(product_id) -> str:
    return str((store.read_json(store.DATA / "products" / product_id / "run.json", {}) or {}).get("run_id") or "none")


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
    if (store.DATA / "KILL").exists():
        set_state(order_id, "failed", "analyse", "kill switch is on; nothing built")
        return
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


def resume_pending() -> list:
    """At start-up, pick up orders a stop interrupted (queued ... deploying) so a restart
    never loses an order or a change order."""
    out = []
    for f in sorted((store.DATA / "orders").glob("*.json")) if (store.DATA / "orders").exists() else []:
        if "--" in f.stem:
            continue
        o = store.read_json(f) or {}
        if o.get("state") in ("queued", "discovering", "building", "testing", "deploying") \
                and o.get("kind") in ("new_product", "change"):
            out.append(o["order_id"])
            set_state(o["order_id"], "queued", o.get("stage"), "resumed after a restart")
            threading.Thread(target=_run_order, args=(o["order_id"],), daemon=True).start()
    if out:
        store.log("orders_resumed", orders=out)
    return out


def rediscover(order_id: str) -> str:
    """Ask the people again (after discovery could not reach them), save the new mold,
    then rebuild the live product from it (gated, blue-green). For use mid-run."""
    from . import discovery
    o = get_order(order_id)
    if not o:
        return "unknown order"
    w = o.get("world") or {}
    world = World(w["mcp_url"], w["factory_token"])

    def go():
        try:
            mold = discovery.discover(o, world)
            store.log("rediscover_done", order_id=order_id, rules=len(mold.get("rules", [])),
                      questions=mold.get("_questions"))
            hotfix(o["product_id"], "rebuild from a fresh discovery (the first one could not reach the people)")
        except Exception as e:
            store.log("rediscover_failed", order_id=order_id, error=repr(e)[:300])
    threading.Thread(target=go, daemon=True).start()
    return "started"


def rerun(order_id: str) -> str:
    """Run a failed order again (same order, same run) from the start."""
    o = get_order(order_id)
    if not o:
        return "unknown order"
    set_state(order_id, "queued", "analyse", "re-run after failure")
    threading.Thread(target=_run_order, args=(order_id,), daemon=True).start()
    return "started"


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


_product_locks: dict = {}


def _plock(pid):
    return _product_locks.setdefault(pid, threading.Lock())


def _safe_hotfix(order, mold, version, live):
    # one build per product at a time; a hotfix waits for a change order and then builds
    # from the newest mold, with a version after the newest one
    with _plock(order["product_id"]):
        mold = store.read_json(store.path("products", order["product_id"], "mold.json"), {}) or mold
        live = deploy.live_version(order["product_id"]) or live
        vs = sorted([p.name for p in (store.DATA / "products" / order["product_id"] / "versions").glob("*")
                     if p.name.count(".") == 2], key=lambda v: tuple(int(x) for x in v.split(".")))
        top = vs[-1] if vs else live
        a, b, c = top.split(".")
        version = f"{a}.{b}.{int(c) + 1}"
        order["order_id"] = f"hotfix-{order['product_id']}-{version}"
        store.write_json(_order_path(order["order_id"]), {**order, "state": "queued"})
        _safe_hotfix_locked(order, mold, version, live)


def _safe_hotfix_locked(order, mold, version, live):
    try:
        if mold.get("template") == "generic":
            # build with the practice copy (probe + dry-run need it), but report nothing to Sim Hours
            w = order.get("world") or {}
            world = World(w["mcp_url"], w["factory_token"]) if w.get("factory_token") else None
            out = _ai_build(order, world, mold, version, live)
            if out:
                vdir, commit, info = out
                _deploy_release(order, None, vdir, commit, info, version, live)
            return
        _build_gate_deploy_locked(order, None, mold, version, previous=live)
    except Exception as e:
        store.log("hotfix_failed", product=order["product_id"], error=repr(e)[:300])
        set_state(order["order_id"], "failed", note=repr(e)[:300])


def _change_time(pid):
    """Virtual time at which the latest change order of this product's run arrived, if any."""
    rid, out = run_of(pid), ""
    for f in (store.DATA / "orders").glob("*.json"):
        try:
            o = json.loads(f.read_text())
        except Exception:
            continue
        if o.get("product_id") == pid and o.get("kind") == "change" and o.get("run_id") == rid:
            out = max(out, str(o.get("virtual_now") or ""))
    return out


def _released_as(pid, version):
    """How the gate released a version in this run: built, built_below_target or safe_mode."""
    rid, out = run_of(pid), None
    p = store.path("gate", f"{pid}.jsonl")
    if p.exists():
        for line in p.read_text().splitlines():
            try:
                g = json.loads(line)
            except ValueError:
                continue
            if g.get("version") == version and g.get("run_id") == rid:
                out = g.get("released")
    return out


def _build_gate_deploy(order, world, mold, version, previous):
    with _plock(order["product_id"]):
        return _build_gate_deploy_locked(order, world, mold, version, previous)


def _build_gate_deploy_locked(order, world, mold, version, previous):
    from . import builder, checks
    pid = order["product_id"]
    oid = order["order_id"]
    if mold.get("template") == "generic":
        out = _ai_build(order, world, mold, version, previous)
        if out is None:
            return
        vdir, commit, build_info = out
        if order.get("kind") == "hotfix" and _released_as(pid, version) == "safe_mode" \
                and previous and _released_as(pid, previous) in ("built", "built_below_target"):
            # a rebuild that failed its gate must not replace a live version that passed its own
            # (Larkspur run 01a28f5c: a third live rebuild could have replaced 1.1.0, 28/28)
            ledger(pid, order, "deploy", time.time(), "skipped", note=f"kept {previous}: {version} failed its gate")
            set_state(oid, "failed", "deploy", note=f"kept {previous} live; {version} failed its gate")
            store.log("hotfix_not_deployed", product=pid, version=version, kept=previous)
            return
        return _deploy_release(order, world, vdir, commit, build_info, version, previous)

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

    return _deploy_release(order, world, vdir, commit, build_info, version, previous)


def _deploy_release(order, world, vdir, commit, build_info, version, previous):
    pid = order["product_id"]
    oid = order["order_id"]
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


# ---- the AI path: plan -> (examine || implement) -> evaluate -> release ------------
SAFE_RULES = """# Safe mode: written by the harness (not a model) when no built version passed the gate.
# It moves no money and changes nothing; every request is held for a rebuild or a person.
# gather() still reads the request's records (read tools only) so the harness can rebuild
# from the real response shapes.
READ_BY_ARG = __READ_BY_ARG__

def subject(delivery):
    p = delivery.get("payload") or {}
    for k, v in p.items():
        if k.endswith("_id") and v:
            return str(v)
    return str(delivery.get("request_id"))

def gather(delivery, w):
    out = {"kind": delivery.get("kind")}
    for arg, val in (delivery.get("payload") or {}).items():
        for tool in READ_BY_ARG.get(arg, [])[:2]:
            try:
                out[tool] = w.call(tool, {arg: val})
            except Exception as e:
                out[tool] = None
    return out

def decide(facts, policy, now):
    return {"outcome": "handoff", "amount": None, "rules": [], "status": "deferred",
            "summary": "safe mode: no version passed the gate; held for a rebuild", "actions": [], "approval": None}
"""


def safe_rules(catalog) -> str:
    rb = {}
    for t in catalog or []:
        req = t.get("required") or []
        name = t.get("name", "")
        last = name.split("_", 1)[-1].lower()
        if len(req) == 1 and req[0].endswith("_id") and last.startswith(("get", "read", "show", "view", "lookup")):
            rb.setdefault(req[0], []).append(name)
    return SAFE_RULES.replace("__READ_BY_ARG__", repr(rb))


def _ai_build(order, world, mold, version, previous):
    """Returns (vdir, commit, build_info) or None when the order failed."""
    import concurrent.futures as cf
    import shutil
    from . import ai_build as ab, builder, checks_repo, models
    from .config import config
    pid, oid = order["product_id"], order["order_id"]
    ctx = {"product": pid, "order_id": oid}
    min_pass = float(config.get("GATE_MIN_PASS", "0.8"))
    prev_dir = store.path("products", pid, "versions", previous, ".keep").parent if previous else None
    prev_plan = store.read_json(prev_dir / "plan.json") if prev_dir and (prev_dir / "plan.json").exists() else None
    prev_code = (prev_dir / "rules.py").read_text() if prev_dir and (prev_dir / "rules.py").exists() else ""

    t = time.time(); set_state(oid, "building", "plan")
    catalog = (prev_plan or {}).get("_catalog") or (ab.tool_catalog(world) if world else [])
    live = store.read_json(store.path("products", pid, "live_samples.json"), None)
    if live:
        # real request shapes from the live app are better evidence than the practice copy, and
        # probing a slow world cost minutes per rebuild in Larkspur run 01a28f11: skip the probe
        samples = ""; ab.LAST_PROBE["records"] = len(live)
    else:
        try:
            samples = ab.probe(world, catalog)
        except Exception as e:
            samples = ""; store.log("probe_failed", error=str(e)[:200])
    learn = (not live) and ab.LAST_PROBE.get("records", 0) == 0
    if learn:
        store.log("learning_mode", product=pid,
                  note="the practice copy showed no records: the first live requests are read and held, "
                       "then the app is rebuilt from their real shapes and they are redone")
    if live:
        samples = ("LIVE requests this app could not handle (real response shapes; fix gather() and decide() "
                   "for these):\n" + ab.trace_text(live) + "\n\n" + samples)
    tot = ab.new_tot()
    plan = ab.plan(mold, catalog, prev_plan, tot, {**ctx, "stage": "plan"})
    plan["_catalog"] = catalog
    policy = ab.policy_values(plan)
    policy["_guard"] = {"money_tools": plan.get("money_tools") or [], "amount_arg": plan.get("amount_arg") or "amount",
                        "approval_limit": plan.get("approval_limit"),
                        "approval_limit_previous": plan.get("approval_limit_previous")}
    if learn:
        policy["_learn"] = int(config.get("LEARN_FIRST", "0"))   # off by default: in Larkspur run 3 the learning rebuild failed its gate and every held ticket stayed held
    ledger(pid, order, "plan", t, "ok", harness="delivery-harness/ai_build.plan", model=tot["model"],
           tokens_in=tot["tokens_in"], tokens_out=tot["tokens_out"], cost_usd=tot["cost"],
           note=f"{len(plan.get('facts', {}))} facts, {len(plan.get('outcomes', []))} outcomes")

    # the examiner (a different model) writes the checks while the builder writes the code
    real_holder = {"cases": []}

    def do_examine():
        te = time.time(); et = ab.new_tot()
        cases = ab.examine(mold, plan, et, {**ctx, "stage": "examine"}, catalog=catalog)
        ledger(pid, order, "examine", te, "ok", harness="delivery-harness/ai_build.examine", model=et["model"],
               tokens_in=et["tokens_in"], tokens_out=et["tokens_out"], cost_usd=et["cost"],
               note=f"{len(cases)} cases (held outside the builder's reach)")
        if live:
            # checks on REAL requests the live app recorded: the app's own gather() must read the
            # real records right, which the made-up cases cannot test (run 01a28f5c: wrong
            # quantities, a missed "no photo", the customer's figure used as the amount)
            tr = time.time(); rt = ab.new_tot()
            try:
                # a change applies from the moment it arrived: requests recorded before it were
                # right under the earlier rules, so they are not judged by the new ones
                since = _change_time(pid)
                usable_live = [x for x in live if not since or str((x.get("delivery") or {}).get("virtual_now") or "") >= since]
                real_holder["cases"] = ab.examine_real(mold, usable_live, rt, {**ctx, "stage": "examine-real"}, catalog=catalog)
                ledger(pid, order, "examine-real", tr, "ok", harness="delivery-harness/ai_build.examine_real",
                       model=rt["model"], tokens_in=rt["tokens_in"], tokens_out=rt["tokens_out"], cost_usd=rt["cost"],
                       note=f"{len(real_holder['cases'])} cases on real recorded requests")
            except Exception as e:
                ledger(pid, order, "examine-real", tr, "error", harness="delivery-harness/ai_build.examine_real",
                       note=str(e)[:200])
        return cases, et["model"]

    def gate_all(cs):
        mu = plan.get("money_unit", "")
        return ab.gate_cases(stage_dir, cs, policy, mu) + ab.gate_real(stage_dir, real_holder["cases"], policy, mu)

    stage_dir = store.path("products", pid, "staging", version, ".keep").parent
    shutil.copytree(TEMPLATES_GENERIC, stage_dir, dirs_exist_ok=True)
    (stage_dir / "policy.json").write_text(json.dumps(policy, indent=1))

    best = None   # (pass_rate, code, results, dry)
    revisions = []
    feedback, code = "", prev_code
    with cf.ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(do_examine)
        cases, examiner_model = None, "none"
        for attempt in range(1, 5):
            ti = time.time(); bt = ab.new_tot(); set_state(oid, "building", "implement")
            # two builders write a candidate each, in parallel (ROUTE_BUILDER2 optional); the gate's
            # own checks pick the better one, so one weak model answer does not cost an attempt
            roles = ["builder"] + (["builder2"] if models.routes("builder2") else [])
            cands = {}
            def _one(role, prev=code, fb=feedback):
                t2 = ab.new_tot()
                c2 = ab.implement(mold, plan, catalog, prev, fb, t2, {**ctx, "stage": "implement"}, samples, role=role)
                return c2, t2
            with cf.ThreadPoolExecutor(max_workers=len(roles)) as ex2:
                futs = {r: ex2.submit(_one, r) for r in roles}
                for r, f2 in futs.items():
                    try:
                        cands[r] = f2.result(timeout=400)
                    except Exception as e:
                        ledger(pid, order, "implement", ti, "error", harness="delivery-harness/ai_build.implement",
                               note=f"attempt {attempt} ({r}): {e}"[:300])
            good = {r: (c2, t2) for r, (c2, t2) in cands.items() if not ab.static_check(c2)}
            if not cands:
                continue
            if len(good) > 1:
                if cases is None:
                    try:
                        cases, examiner_model = fut.result(timeout=420)
                        cases = ab.ground_phrases(cases, mold)
                    except Exception as e:
                        store.log("examine_failed", error=str(e)[:300]); cases = []
                scored = []
                for r, (c2, t2) in good.items():
                    (stage_dir / "rules.py").write_text(c2)
                    (stage_dir / f"attempt-{attempt}-{r}-rules.py").write_text(c2)
                    rs2 = gate_all(cases or [])
                    unsafe2 = sum(1 for x in rs2 if x.get("unsafe") and not x["ok"])
                    rate2 = (sum(x["ok"] for x in rs2) / len(rs2)) if rs2 else 0.0
                    scored.append((unsafe2 == 0, rate2, r))
                    store.log("candidate_scored", role=r, model=t2.get("model"), rate=round(rate2, 3), unsafe=unsafe2)
                best_r = max(scored)[2]
                code, bt = good[best_r]
            else:
                best_r, (code, bt) = next(iter((good or cands).items()))
            errs = ab.static_check(code)
            for r_, (c_, t_) in cands.items():
                if r_ == best_r:
                    continue
                ledger(pid, order, "implement", ti, "ok" if not ab.static_check(c_) else "static_fail",
                       harness="delivery-harness/ai_build.implement", model=t_["model"], tokens_in=t_["tokens_in"],
                       tokens_out=t_["tokens_out"], cost_usd=t_["cost"], note=f"attempt {attempt} candidate ({r_}), not chosen")
            ledger(pid, order, "implement", ti, "ok" if not errs else "static_fail",
                   harness="delivery-harness/ai_build.implement", model=bt["model"], tokens_in=bt["tokens_in"],
                   tokens_out=bt["tokens_out"], cost_usd=bt["cost"], note=f"attempt {attempt}; chosen of {len(cands)}; {'; '.join(errs)[:200]}")
            if errs:
                feedback = "Static problems:\n" + "\n".join(errs); continue
            (stage_dir / "rules.py").write_text(code)
            (stage_dir / f"attempt-{attempt}-rules.py").write_text(code)      # kept for review
            set_state(oid, "testing", "evaluate")
            if cases is None:
                try:
                    cases, examiner_model = fut.result(timeout=420)
                    cases = ab.ground_phrases(cases, mold)
                except Exception as e:
                    store.log("examine_failed", error=str(e)[:300]); cases = []
            tv = time.time()
            dry, trace = ab.dry_run(stage_dir, world, policy)
            store.write_json(store.path("products", pid, "staging", f"dry-{version}-{attempt}.json"), trace)
            results = gate_all(cases)
            rate = (sum(r["ok"] for r in results) / len(results)) if results else 0.0
            ledger(pid, order, "evaluate", tv, "pass" if rate >= min_pass and not dry else "fail",
                   harness="delivery-harness/gate", note=f"attempt {attempt}: {sum(r['ok'] for r in results)}/{len(results)} checks; "
                                                         f"{len(dry)} dry-run problems")
            if best is None or (not dry, rate) > (not best[3], best[0]):
                best = (rate, code, results, dry)
            if rate >= min_pass and not dry:
                break
            if attempt in (1, 2) and results and rate < min_pass:
                # the examiner re-derives its own failing cases from the mold (it never sees the code)
                try:
                    rt = time.time(); xt = ab.new_tot()
                    cases, revs = ab.review_cases(mold, plan, cases, [r for r in results if not r.get("real")], xt,
                                                  {**ctx, "stage": "examine-review"})
                    cases = ab.ground_phrases(cases, mold)
                    revisions.extend(revs)
                    ledger(pid, order, "examine-review", rt, "ok", harness="delivery-harness/ai_build.review",
                           model=xt["model"], tokens_in=xt["tokens_in"], tokens_out=xt["tokens_out"],
                           cost_usd=xt["cost"], note=f"{len(revs)} cases revised or dropped")
                    results = gate_all(cases)
                    rate = (sum(r["ok"] for r in results) / len(results)) if results else 0.0
                    if rate > best[0] and not dry:
                        best = (rate, code, results, dry)
                    if rate >= min_pass and not dry:
                        break
                except Exception as e:
                    store.log("review_failed", error=str(e)[:300])
            feedback = ("Practice dry-run problems:\n" + "\n".join(dry) + "\n" if dry else "") + \
                       ("What gather() saw on the PRACTICE data (real response shapes):\n" + ab.trace_text(trace) + "\n"
                        if trace else "") + \
                       ("Failing checks (rule and name only):\n" + ab.builder_feedback(results) if results else "")
        if cases is None:
            try:
                cases, examiner_model = fut.result(timeout=420)
            except Exception:
                cases = []

    # release rule: >= GATE_MIN_PASS of the checks pass, no failed check shows money moved
    # beyond the rules or without a needed approval, and the practice dry-run is clean.
    # Between GATE_FLOOR and GATE_MIN_PASS the build is released only if every failure is a
    # safe one (wrong label/no money), and it is recorded as "built_below_target".
    floor = float(config.get("GATE_FLOOR", "0.6"))
    unsafe_fail = bool(best and any(r.get("unsafe") and not r["ok"] for r in best[2]))
    safe = best is None or bool(best[3]) or unsafe_fail or best[0] < floor
    below_target = (not safe) and best[0] < min_pass
    final_code = safe_rules(catalog) if safe else best[1]
    (stage_dir / "rules.py").write_text(final_code)
    results = best[2] if best else []
    gate_rec = {"t": store.now_iso(), "product": pid, "version": version, "run_id": order.get("run_id"),
                "template": "generic", "total": len(results), "passed": sum(r["ok"] for r in results),
                "pass_rate": round(best[0], 3) if best else 0, "min_pass": min_pass,
                "released": "safe_mode" if safe else ("built_below_target" if below_target else "built"),
                "floor": floor, "unsafe_failures": [r["id"] for r in (best[2] if best else []) if r.get("unsafe") and not r["ok"]],
                "dry_run_problems": best[3] if best else [],
                "results": results, "coverage": ab.coverage(mold, cases or [])}
    store.append_jsonl(store.path("gate", f"{pid}.jsonl"), gate_rec)
    mutation = None
    if not safe and cases:
        try:
            mutation = ab.mutation_record(stage_dir, cases, policy, plan.get("money_unit", ""))
        except Exception as e:
            store.log("mutation_failed", error=str(e)[:300])
    try:
        checks_sha = checks_repo.save(pid, version, order.get("run_id"), (cases or []) + real_holder["cases"], gate_rec, mutation,
                                      examiner_model, revisions)
    except Exception as e:
        checks_sha = None; store.log("checks_save_failed", error=str(e)[:300])

    plan_out = {k: v for k, v in plan.items()}
    files = {"app.py": (TEMPLATES_GENERIC / "app.py").read_text(), "rules.py": final_code,
             "policy.json": json.dumps(policy, indent=1), "plan.json": json.dumps(plan_out, indent=1)}
    tb = time.time()
    vdir, commit, info = builder.build(pid, version, mold, order, files=files, info={
        "harness": "delivery-harness/ai_build", "model": tot["model"],
        "note": f"{'SAFE MODE' if safe else 'built'}; gate {gate_rec['passed']}/{gate_rec['total']}; checks commit {checks_sha}"})
    ledger(pid, order, "release-commit", tb, "ok", harness="git", commit=commit,
           note=f"{info.get('issue')}; {'safe mode' if safe else 'built rules'}")
    return vdir, commit, info


TEMPLATES_GENERIC = Path(__file__).resolve().parent / "templates" / "generic"


# ---- learning from live traffic -------------------------------------------------------
def _marker(pid):
    return store.read_json(store.path("products", pid, "live_rebuilds.json"), {}) or {}


def redo_held(pid):
    """Send the deliveries the app held (crash, unreadable, safe mode) to the live version
    again, once per version, so a held ticket is finished after a rebuild."""
    from . import server
    if run_over(pid):
        return
    st = store.read_json(store.path("products", pid, "app_state.json"), {}) or {}
    held = st.get("held") or []
    live = deploy.live_version(pid)
    m = _marker(pid)
    done = m.setdefault("redone", {})
    n = 0
    for h in held:
        rid = h.get("request_id")
        if not rid or done.get(rid) == live:
            continue
        done[rid] = live
        try:
            # the version is part of the id: a redo after the next rebuild is a new request, not a
            # repeat of the earlier redo (run 01a28f5c: 102 redos were answered from the first try)
            server.deliver({"product_id": pid, "request_id": f"redo:{live}:{rid}", "kind": h.get("kind"),
                            "virtual_now": h.get("virtual_now"), "payload": h.get("payload") or {}}, internal=True)
            n += 1
        except Exception as e:
            store.log("redo_failed", product=pid, request_id=rid, error=str(e)[:200])
    store.write_json(store.path("products", pid, "live_rebuilds.json"), m)
    if n:
        store.log("held_redone", product=pid, version=live, count=n)


def watch_live(interval=20):
    """Every interval: if a generic product's live version cannot read or decide real
    requests (problems recorded by the frame), rebuild it from the real response shapes
    (at most 3 times per run, 4 min apart); after any new version, redo held requests."""
    def loop():
        while True:
            time.sleep(interval)
            try:
                for pdir in (store.DATA / "products").glob("*"):
                    pid = pdir.name
                    mold = store.read_json(pdir / "mold.json", {}) or {}
                    live = deploy.live_version(pid)
                    if mold.get("template") != "generic" or not live or run_over(pid):
                        continue
                    lock = _plock(pid)
                    if lock.locked():
                        continue
                    st = store.read_json(pdir / "app_state.json", {}) or {}
                    probs = st.get("live_problems") or []
                    m = _marker(pid)
                    if m.get("last_version") != live:
                        m["last_version"] = live
                        store.write_json(pdir / "live_rebuilds.json", m)
                        redo_held(pid)
                        m = _marker(pid)
                    held = st.get("held") or []
                    learn = int((store.read_json(pdir / "versions" / live / "policy.json", {}) or {}).get("_learn") or 0)
                    if learn:   # learning version: rebuild once enough, and varied enough, real requests were read
                        sigs = {x.get("sig") for x in (st.get("live_samples") or []) + probs}
                        trigger = len(held) >= learn and (len(sigs) >= 4 or len(held) >= 25)
                    else:
                        samples_now = len(st.get("live_samples") or [])
                        trigger = (probs and len(probs) > m.get("problems_seen", 0)) or \
                                  (len(held) >= 5 and len(held) > m.get("held_seen", 0) + 4) or \
                                  (samples_now >= m.get("samples_seen", 0) + 6 and m.get("samples_seen", 0) > 0)
                        # the last condition: once twice as many real requests were seen as the
                        # build used, rebuild so the checks on real requests cover more kinds
                    if trigger and m.get("count", 0) < 3 and time.time() - m.get("last_t", 0) > 240:
                        m["held_seen"] = len(held)
                        m["samples_seen"] = max(len(st.get("live_samples") or []), 1)
                        store.write_json(pdir / "live_samples.json",
                                         ((st.get("live_samples") or []) + probs)[:16])
                        m.update({"count": m.get("count", 0) + 1, "problems_seen": len(probs), "last_t": time.time()})
                        store.write_json(pdir / "live_rebuilds.json", m)
                        store.log("live_rebuild", product=pid, problems=len(probs), count=m["count"])
                        why = probs[-1].get("problem", "") if probs else f"{len(held)} requests held"
                        hotfix(pid, f"rebuild from live data: {why[:120]}")
            except Exception as e:
                store.log("watch_live_error", error=repr(e)[:200])
    threading.Thread(target=loop, daemon=True).start()
