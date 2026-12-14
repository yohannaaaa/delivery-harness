"""The front door: an MCP server (streamable HTTP, stateless, JSON responses)
implementing Sim Hours Factory contract v1: describe, submit_order,
order_status, deliver.

Start:  python3 -m harness.server          (PORT, default 8080)
Auth:   when HARNESS_SECRET is set, every call must carry
        Authorization: Bearer <secret> and a fresh X-SimHours-Signature
        (t=<unix>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import deploy, pipeline, store

NAME = "delivery-harness"
VERSION = pipeline.HARNESS_VERSION
REPO_URL = os.environ.get("HARNESS_REPO_URL", "https://github.com/yohannaaaa/delivery-harness")
SECRET = os.environ.get("HARNESS_SECRET", "")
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
DELIVER_TIMEOUT = float(os.environ.get("DELIVER_TIMEOUT", "100"))


def _delivery_record(request_id):
    return store.read_json(store.path("deliveries", "by_id", f"{request_id}.json"))


def deliver(args: dict) -> dict:
    rid = args["request_id"]
    # same request_id twice -> the first result, nothing changes
    with _inflight_lock:
        done = _delivery_record(rid)
        if done:
            store.log("deliver_repeat", request_id=rid)
            return done["result"]
        ev = _inflight.get(rid)
        first = ev is None
        if first:
            ev = _inflight[rid] = threading.Event()
    if not first:
        ev.wait(DELIVER_TIMEOUT)
        done = _delivery_record(rid)
        return done["result"] if done else {"request_id": rid, "status": "deferred",
                                            "served_by_version": None, "summary": "still in progress"}
    t0 = time.time()
    pid = args.get("product_id")
    version = deploy.live_version(pid)  # read once: a switch mid-request cannot drop it
    try:
        if not version:
            out = {"status": "rejected", "summary": f"no live version of {pid}"}
        else:
            out = deploy.forward(pid, version, args, timeout=DELIVER_TIMEOUT)
        result = {"request_id": rid, "status": out.get("status", "handled"),
                  "served_by_version": version, "summary": out.get("summary", "")[:1000]}
    except Exception as e:
        result = {"request_id": rid, "status": "deferred", "served_by_version": version,
                  "summary": f"held for review after an internal error ({type(e).__name__})"}
        store.log("deliver_error", request_id=rid, error=repr(e))
    rec = {"t": store.now_iso(), "request_id": rid, "product_id": pid, "kind": args.get("kind"),
           "virtual_now": args.get("virtual_now"), "served_by_version": version,
           "status": result["status"], "seconds": round(time.time() - t0, 3),
           "summary": result["summary"], "result": result}
    store.write_json(store.path("deliveries", "by_id", f"{rid}.json"), rec)
    store.append_jsonl(store.path("deliveries", f"{pid}.jsonl"), {k: v for k, v in rec.items() if k != "result"})
    with _inflight_lock:
        _inflight.pop(rid, None)
    ev.set()
    return result


def describe(_args=None) -> dict:
    return {"contract_version": "1", "name": NAME, "version": VERSION, "repo_url": REPO_URL,
            "harnesses": ["python-template", "pi-coding-agent"],
            "models": ["gemini-3.5-flash-lite", "nvidia/nemotron-3.5-lightning:free"]}


DISPATCH = {
    "describe": describe,
    "submit_order": pipeline.accept,
    "order_status": lambda a: pipeline.status(a["order_id"]),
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


def _verify(headers, raw: bytes) -> str | None:
    """Return an error string, or None if the call is authentic and fresh."""
    if not SECRET:
        return None
    auth = headers.get("Authorization", "")
    if not hmac.compare_digest(auth, f"Bearer {SECRET}"):
        return "bad bearer token"
    sig = headers.get("X-SimHours-Signature", "")
    parts = dict(p.split("=", 1) for p in sig.split(",") if "=" in p)
    try:
        t = int(parts.get("t", "0"))
    except ValueError:
        return "bad signature timestamp"
    if abs(time.time() - t) > MAX_SKEW:
        return "stale signature"
    want = hmac.new(SECRET.encode(), f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, parts.get("v1", "")):
        return "bad signature"
    return None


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
        err = _verify(self.headers, raw)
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
        if msg.get("method") in ("tools/call",):
            p = msg.get("params") or {}
            store.log("call", tool=p.get("name"),
                      ids={k: (p.get("arguments") or {}).get(k) for k in ("order_id", "request_id", "product_id", "kind")})
        out = handle_rpc(msg)
        return self._send(202) if out is None else self._send(200, out)


def main():
    port = int(os.environ.get("PORT", "8080"))
    store.log("front_door_start", port=port, auth="on" if SECRET else "OFF (no HARNESS_SECRET yet)")
    deploy.restore()
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    try:
        srv.serve_forever()
    finally:
        deploy.stop_all()


if __name__ == "__main__":
    main()
