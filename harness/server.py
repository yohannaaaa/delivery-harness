"""The front door: an MCP server (streamable HTTP, stateless, JSON responses)
implementing Sim Hours Factory contract v1: describe, submit_order,
order_status, deliver.

Start:  python3 -m harness.server          (PORT, default 8080)
Auth:   when HARNESS_SECRET is set, every call must carry
        Authorization: Bearer <secret> and a fresh X-SimHours-Signature
        (t=<unix>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import deploy, pipeline, store
from .config import config

NAME = "delivery-harness"
VERSION = pipeline.HARNESS_VERSION
REPO_URL = os.environ.get("HARNESS_REPO_URL", "https://github.com/yohannaaaa/delivery-harness")
MAX_SKEW = 300  # seconds

TOOLS = [
    {"name": "describe", "description": "Describe this harness (Factory contract v1).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "submit_order", "description": "Place a new_product or change order. Idempotent on order_id; works in the background.",
     "inputSchema": {"type": "object", "properties": {
         "order_id": {"type": "string"}, "run_id": {"type": "string"},
         "kind": {"type": "string", "enum": ["new_product", "change"]},
         "product_id": {"type": "string"}, "client_name": {"type": "string"},
         "request_text": {"type": "string"},
         "world": {"type": "object"}, "virtual_now": {"type": "string"},
         "model_gateway": {"type": "object"}},
         "required": ["order_id", "kind", "request_text", "world"]}},
    {"name": "order_status", "description": "State of an order.",
     "inputSchema": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}},
    {"name": "deliver", "description": "Pass one live request to the product's live version. Idempotent on request_id.",
     "inputSchema": {"type": "object", "properties": {
         "product_id": {"type": "string"}, "request_id": {"type": "string"}, "kind": {"type": "string"},
         "virtual_now": {"type": "string"}, "payload": {"type": "object"}},
         "required": ["product_id", "request_id", "kind"]}},
]


# ---- deliver: traffic channel ---------------------------------------------------
_inflight: dict[str, threading.Event] = {}
_inflight_lock = threading.Lock()
DELIVER_TIMEOUT = float(os.environ.get("DELIVER_TIMEOUT", "30"))   # contract deadline 60 s; answer "deferred" early, the app keeps working (run 2: 96 late answers)


def killed() -> bool:
    """Kill switch: while data/KILL exists, no app acts and no order is built."""
    return (store.DATA / "KILL").exists()


def _clean(result: dict) -> dict:
    """Optional output fields are left out rather than sent as null (output schema)."""
    out = {k: v for k, v in (result or {}).items() if v is not None}
    if out.get("status") not in ("handled", "deferred", "rejected"):
        out["status"] = "handled"
    return out


def _rec_path(product_id, request_id):
    # request ids repeat across runs (TK-101 in every Halden run): key them by the product's run
    safe = str(request_id).replace("/", "_")
    return store.path("deliveries", "by_id", str(product_id), pipeline.run_of(product_id), f"{safe}.json")


def _delivery_record(request_id, product_id=None):
    rec = store.read_json(_rec_path(product_id, request_id))
    if rec and isinstance(rec.get("result"), dict):
        rec["result"] = _clean(rec["result"])
    return rec


def deliver(args: dict, internal: bool = False) -> dict:
    rid = args["request_id"]
    pid = args.get("product_id")
    key = f"{pid}|{rid}"
    # same request_id twice -> the first result, nothing changes
    with _inflight_lock:
        done = _delivery_record(rid, pid)
        if done:
            store.log("deliver_repeat", request_id=rid)
            return done["result"]
        ev = _inflight.get(key)
        first = ev is None
        if first:
            ev = _inflight[key] = threading.Event()
    if not first:
        ev.wait(DELIVER_TIMEOUT)
        done = _delivery_record(rid, pid)
        return done["result"] if done else {"request_id": rid, "status": "deferred", "summary": "still in progress"}
    t0 = time.time()
    version = deploy.live_version(pid)
    if killed() and not internal:
        result = _clean({"request_id": rid, "status": "deferred", "served_by_version": version,
                         "summary": "held: the harness kill switch is on; nothing was done"})
        with _inflight_lock:
            _inflight.pop(key, None)
        ev.set()
        store.log("deliver_killed", request_id=rid)
        return result  # read once: a switch mid-request cannot drop it
    try:
        if not version:
            out = {"status": "rejected", "summary": f"no live version of {pid}"}
        else:
            out = deploy.forward(pid, version, args, timeout=DELIVER_TIMEOUT)
        result = {"request_id": rid, "status": out.get("status", "handled"),
                  "served_by_version": version, "summary": (out.get("summary") or "")[:2000]}
    except Exception as e:
        result = {"request_id": rid, "status": "deferred", "served_by_version": version,
                  "summary": f"held for review after an internal error ({type(e).__name__})"}
        store.log("deliver_error", request_id=rid, error=repr(e))
    result = _clean(result)
    rec = {"t": store.now_iso(), "request_id": rid, "product_id": pid, "kind": args.get("kind"),
           "virtual_now": args.get("virtual_now"), "served_by_version": version,
           "status": result["status"], "seconds": round(time.time() - t0, 3),
           "summary": result["summary"], "result": result}
    rec["run_id"] = pipeline.run_of(pid)
    store.write_json(_rec_path(pid, rid), rec)
    store.append_jsonl(store.path("deliveries", f"{pid}{'-webhooks' if internal else ''}.jsonl"),
                       {k: v for k, v in rec.items() if k != "result"})
    with _inflight_lock:
        _inflight.pop(key, None)
    ev.set()
    return result


def describe(_args=None) -> dict:
    from . import models
    ms = []
    if models.sandbox() and models._gateway_models is None:
        ms = ["sandbox model gateway (chosen at first build)"]
    for role in (() if ms else ("builder", "examiner", "discovery")):
        for prov, m in models.routes(role):
            if f"{prov}:{m}" not in ms:
                ms.append(f"{prov}:{m}")
    return {"contract_version": "1", "name": NAME, "version": VERSION, "repo_url": REPO_URL,
            "harnesses": ["delivery-harness/ai_build (plan, implement, examine, gate)", "refund-desk template"],
            "models": ms[:10]}


DISPATCH = {
    "describe": describe,
    "submit_order": pipeline.accept,
    "order_status": lambda a: pipeline.status(a["order_id"]),  # release is a version string
    "deliver": deliver,
}


# ---- MCP / JSON-RPC ---------------------------------------------------------------
def _tool_result(obj: dict, is_error=False) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(obj)}], "structuredContent": obj, "isError": is_error}


def handle_rpc(msg: dict) -> dict | None:
    mid = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}
    if mid is None:  # a notification: no response
        return None
    try:
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": NAME, "version": VERSION}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            name = params.get("name")
            fn = DISPATCH.get(name)
            if not fn:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {name}"}}
            try:
                result = _tool_result(fn(params.get("arguments") or {}))
            except Exception as e:
                store.log("tool_error", tool=name, error=repr(e))
                result = _tool_result({"error": f"{type(e).__name__}: {e}"}, is_error=True)
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    except Exception as e:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": repr(e)}}


def secret() -> str:
    return config.get("SIMHOURS_SIGNING_SECRET", "")


def _key(sec: str) -> bytes:
    return base64.b64decode(sec[6:]) if sec.startswith("whsec_") else sec.encode()


def verify_standard_webhook(headers, raw: bytes, sec: str) -> str | None:
    """Standard Webhooks: webhook-signature = v1,<base64 HMAC-SHA256 of
    "{webhook-id}.{webhook-timestamp}.{body}">, keyed with the whsec_ secret.
    Returns an error string, or None when the call is authentic and fresh."""
    if not sec:
        return None  # not registered yet: the first health check comes before the secret is saved
    wid = headers.get("webhook-id", "")
    ts = headers.get("webhook-timestamp", "")
    sigs = headers.get("webhook-signature", "")
    if not (wid and ts and sigs):
        return "missing signature headers"
    try:
        t = int(ts)
    except ValueError:
        return "bad timestamp"
    if abs(time.time() - t) > MAX_SKEW:
        return "timestamp too far off"
    want = base64.b64encode(hmac.new(_key(sec), f"{wid}.{ts}.".encode() + raw, hashlib.sha256).digest()).decode()
    for part in sigs.split():
        ver, _, sig = part.partition(",")
        if ver == "v1" and hmac.compare_digest(sig, want):
            return None
    return "bad signature"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, obj=None):
        body = b"" if obj is None else json.dumps(obj).encode()
        self.send_response(code)
        if obj is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/health", "/healthz"):
            return self._send(200, {"ok": True, "name": NAME, "version": VERSION})
        self._send(405, {"error": "POST only"})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path.startswith("/hooks/"):
            return self._webhook(raw)
        if self.path.startswith("/admin/hotfix") and self.client_address[0] in ("127.0.0.1", "::1"):
            body = json.loads(raw or b"{}")
            v = pipeline.hotfix(body["product_id"], body.get("reason", "hotfix"))
            store.log("hotfix_started", product=body["product_id"], version=v, reason=body.get("reason"))
            return self._send(200, {"started": v})
        if self.path.startswith("/admin/replay") and self.client_address[0] in ("127.0.0.1", "::1"):
            body = json.loads(raw or b"{}")
            out = {}
            for rid in body.get("request_ids", []):
                old = _delivery_record(rid, body["product_id"]) or {}
                out[rid] = deliver({"product_id": body["product_id"], "request_id": f"replay:{rid}",
                                    "kind": old.get("kind", "ticket.created"), "virtual_now": old.get("virtual_now"),
                                    "payload": {"ticket_id": rid}}, internal=True)
                store.log("replayed", request_id=rid, result=out[rid])
            return self._send(200, out)
        if self.path.startswith("/admin/rediscover") and self.client_address[0] in ("127.0.0.1", "::1"):
            oid = json.loads(raw or b"{}")["order_id"]
            return self._send(200, {"rediscover": pipeline.rediscover(oid)})
        if self.path.startswith("/admin/rerun") and self.client_address[0] in ("127.0.0.1", "::1"):
            oid = json.loads(raw or b"{}")["order_id"]
            out = pipeline.rerun(oid)
            store.log("rerun_started", order_id=oid, result=out)
            return self._send(200, {"rerun": out})
        if self.path.startswith("/admin/kill") and self.client_address[0] in ("127.0.0.1", "::1"):
            on = json.loads(raw or b"{}").get("on", True)
            f = store.DATA / "KILL"
            if on:
                f.write_text(store.now_iso())
            elif f.exists():
                f.unlink()
            store.log("kill_switch", on=bool(on))
            return self._send(200, {"kill_switch": bool(on)})
        if self.path.startswith("/admin/retry") and self.client_address[0] in ("127.0.0.1", "::1"):
            body = json.loads(raw or b"{}")
            v = pipeline.retry_change(body["order_id"])
            store.log("retry_started", order_id=body["order_id"], version=v)
            return self._send(200, {"started": v})
        err = verify_standard_webhook(self.headers, raw, secret())
        if err:
            store.log("auth_refused", reason=err, path=self.path)
            return self._send(401, {"error": err})
        try:
            msg = json.loads(raw or b"{}")
        except ValueError:
            return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
        if isinstance(msg, list):
            out = [r for r in (handle_rpc(m) for m in msg) if r is not None]
            return self._send(200, out) if out else self._send(202)
        wid = self.headers.get("webhook-id")
        if msg.get("method") == "tools/call":
            p = msg.get("params") or {}
            store.log("call", tool=p.get("name"), webhook_id=wid,
                      ids={k: (p.get("arguments") or {}).get(k) for k in ("order_id", "request_id", "product_id", "kind")})
            if wid:
                # a repeated webhook-id is never acted on twice: answer with the first result
                with _wid_lock:
                    first = _wid_seen.get(wid)
                    ev = None
                    if first is None:
                        ev = _wid_seen[wid] = threading.Event()
                if first is not None:
                    if isinstance(first, threading.Event):
                        first.wait(120)
                        first = _wid_seen.get(wid)
                    if isinstance(first, dict):
                        store.log("webhook_id_repeat", webhook_id=wid)
                        return self._send(200, {"jsonrpc": "2.0", "id": msg.get("id"), "result": first})
                out = handle_rpc(msg)
                if out and "result" in out:
                    with _wid_lock:
                        _wid_seen[wid] = out["result"]
                        _persist_wid(wid, out["result"])
                else:
                    with _wid_lock:
                        _wid_seen.pop(wid, None)
                if ev:
                    ev.set()
                return self._send(200, out)
        out = handle_rpc(msg)
        return self._send(202) if out is None else self._send(200, out)

    def _webhook(self, raw: bytes):
        """Events from the world to an app (approval.decided, refund.settled).
        Verified with the run's webhook_secret, deduplicated on webhook-id,
        acknowledged at once and passed to the product's live version."""
        product_id = self.path.split("/hooks/", 1)[1].strip("/").split("?")[0]
        sec = (store.read_json(store.path("products", product_id, "secrets.json"), {}) or {}).get("webhook_secret", "")
        err = verify_standard_webhook(self.headers, raw, sec)
        if err:
            store.log("webhook_refused", product=product_id, reason=err)
            return self._send(401, {"error": err})
        wid = self.headers.get("webhook-id") or hashlib.sha256(raw).hexdigest()
        rec_path = store.path("webhooks", product_id, f"{wid}.json")
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad json"})
        with _wid_lock:
            if rec_path.exists():
                store.log("webhook_repeat", product=product_id, webhook_id=wid, type=body.get("type"))
                return self._send(200, {"ok": True, "duplicate": True})
            store.write_json(rec_path, {"t": store.now_iso(), "webhook_id": wid, "body": body})
        store.log("webhook_received", product=product_id, webhook_id=wid, type=body.get("type"))
        self._send(200, {"ok": True})
        threading.Thread(target=_handle_webhook, args=(product_id, wid, body), daemon=True).start()


_wid_lock = threading.Lock()
_wid_seen: dict = {}


def _persist_wid(wid, result):
    store.write_json(store.path("webhook_ids", f"{hashlib.sha256(wid.encode()).hexdigest()[:32]}.json"),
                     {"webhook_id": wid, "result": result})


def _load_wids():
    d = store.DATA / "webhook_ids"
    if d.exists():
        for f in d.glob("*.json"):
            r = store.read_json(f, {}) or {}
            if r.get("webhook_id"):
                _wid_seen[r["webhook_id"]] = r["result"]


def call_tool(name: str, args: dict, wid: str | None = None) -> dict:
    """One tool call from Sim Hours that did not come over HTTP (the relay).
    Same rules: a repeated webhook-id gets the first result and nothing is redone."""
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}}
    store.log("call", via="relay", tool=name, webhook_id=wid,
              ids={k: (args or {}).get(k) for k in ("order_id", "request_id", "product_id", "kind")})
    if wid:
        with _wid_lock:
            first = _wid_seen.get(wid)
            ev = None
            if first is None:
                ev = _wid_seen[wid] = threading.Event()
        if first is not None:
            if isinstance(first, threading.Event):
                first.wait(120)
                first = _wid_seen.get(wid)
            if isinstance(first, dict):
                store.log("webhook_id_repeat", webhook_id=wid)
                return first
    out = handle_rpc(msg) or {}
    result = out.get("result") or {"isError": True, "structuredContent": {"error": str(out.get("error"))}}
    if wid:
        with _wid_lock:
            if "result" in out:
                _wid_seen[wid] = result
                _persist_wid(wid, result)
            else:
                _wid_seen.pop(wid, None)
        if ev:
            ev.set()
    return result


def accept_webhook(product_id: str | None, wid: str, body: dict) -> bool:
    """A world event for an app (over the relay). Returns False for a repeat."""
    if not product_id:
        product_id = _guess_product(body)
    rec_path = store.path("webhooks", product_id or "unknown", f"{hashlib.sha256(wid.encode()).hexdigest()[:40]}.json")
    with _wid_lock:
        if rec_path.exists():
            store.log("webhook_repeat", product=product_id, webhook_id=wid, type=body.get("type"))
            return False
        store.write_json(rec_path, {"t": store.now_iso(), "webhook_id": wid, "body": body})
    store.log("webhook_received", via="relay", product=product_id, webhook_id=wid, type=body.get("type"))
    if product_id:
        threading.Thread(target=_handle_webhook, args=(product_id, wid, body), daemon=True).start()
    return True


def _guess_product(body: dict) -> str | None:
    """Webhooks name a run, not a product: pick the live product of that run (or the only live one)."""
    base = store.DATA / "products"
    live = [d.name for d in base.iterdir() if (d / "deploy.json").exists()] if base.exists() else []
    run_id = body.get("run_id") or (body.get("data") or {}).get("run_id")
    if run_id:
        for o in (store.DATA / "orders").glob("*.json") if (store.DATA / "orders").exists() else []:
            od = store.read_json(o, {}) or {}
            if od.get("run_id") == run_id and od.get("product_id") in live:
                return od["product_id"]
    if len(live) == 1:
        return live[0]
    newest = sorted(live, key=lambda n: (base / n / "deploy.json").stat().st_mtime)
    return newest[-1] if newest else None


def _handle_webhook(product_id, wid, body):
    """Pass a world event to the live app version, as an internal delivery."""
    rid = f"webhook:{wid}"
    data = body.get("data") or {}
    deliver({"product_id": product_id, "request_id": rid, "kind": f"webhook.{body.get('type', 'event')}",
             "virtual_now": body.get("timestamp"), "payload": {**data, "event_id": data.get("event_id") or wid,
                                                               "type": body.get("type")}},
            internal=True)


def main():
    port = int(os.environ.get("PORT", "8080"))
    store.log("front_door_start", port=port, auth="on" if secret() else "OFF (no SIMHOURS_SIGNING_SECRET yet)",
              public_url=config.get("HARNESS_PUBLIC_URL", ""))
    _load_wids()
    deploy.restore()
    pipeline.resume_pending()
    pipeline.watch_live()
    if config.get("SIMHOURS_RELAY_KEY"):
        from . import relay
        relay.start()
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        store.log("front_door_stop", reason="Ctrl+C")
    finally:
        deploy.stop_all()


if __name__ == "__main__":
    main()
