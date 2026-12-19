"""Runs one released app version as a small HTTP service.

The version directory holds `app.py` with `handle(delivery: dict, ctx) -> dict`
and the version's mold/policy files. The runtime gives the app:
  ctx.world      a World client with the APP token (live services)
  ctx.state      a per-product durable key/value store (for exactly-once effects)
  ctx.policy     the version's policy.json (if present)
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from harness import store
from harness.world import World

APP_DIR = Path(os.environ["APP_DIR"])
PRODUCT = os.environ["APP_PRODUCT"]
VERSION = os.environ["APP_VERSION"]


class State:
    """Durable state shared by all versions of one product (so a request that
    began on v1 and finishes on v2 still sees what v1 did)."""

    def __init__(self, product_id: str):
        self._p = store.path("products", product_id, "app_state.json")
        self._lock = threading.RLock()

    def get(self, key, default=None):
        with self._lock:
            return (store.read_json(self._p, {}) or {}).get(key, default)

    def set(self, key, value):
        with self._lock:
            d = store.read_json(self._p, {}) or {}
            d[key] = value
            store.write_json(self._p, d)

    def setdefault(self, key, value):
        """Atomically claim a key; returns the existing value if already set."""
        with self._lock:
            d = store.read_json(self._p, {}) or {}
            if key in d:
                return d[key]
            d[key] = value
            store.write_json(self._p, d)
            return None


class Ctx:
    def __init__(self):
        self.product_id = PRODUCT
        self.version = VERSION
        self.world = World(os.environ["WORLD_URL"], os.environ["APP_TOKEN"]) if os.environ.get("WORLD_URL") else None
        plan = APP_DIR / "plan.json"
        if self.world is not None and plan.exists():
            try:
                self.world.preload_schemas(json.loads(plan.read_text()).get("_catalog") or [])
            except Exception:
                pass
        self.state = State(PRODUCT)
        pol = APP_DIR / "policy.json"
        self.policy = json.loads(pol.read_text()) if pol.exists() else {}
        self.dir = APP_DIR


def _load_app():
    spec = importlib.util.spec_from_file_location(f"app_{PRODUCT}_{VERSION}".replace("-", "_").replace(".", "_"), APP_DIR / "app.py")
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(APP_DIR))
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


APP = _load_app()
CTX = Ctx()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"ok": True, "product": PRODUCT, "version": VERSION})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/deliver":
            return self._send(404, {"error": "not found"})
        n = int(self.headers.get("Content-Length", 0))
        delivery = json.loads(self.rfile.read(n) or b"{}")
        try:
            out = APP.handle(delivery, CTX)
            self._send(200, out)
        except Exception as e:
            store.append_jsonl(store.path("logs", f"app-errors-{PRODUCT}.jsonl"), {
                "t": store.now_iso(), "version": VERSION, "request_id": delivery.get("request_id"),
                "error": repr(e), "trace": traceback.format_exc()[-2000:]})
            # never crash the shift: hand to a person rather than guess
            self._send(200, {"status": "deferred", "summary": f"internal error, held for review: {type(e).__name__}"})


if __name__ == "__main__":
    port = int(os.environ["APP_PORT"])
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
