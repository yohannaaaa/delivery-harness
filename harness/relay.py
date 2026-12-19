"""Relay transport: the harness connects out to Sim Hours (no public address).

Loop (Factory contract guide, "Relay transport"):
  endpoint_inbox_next(wait_s=20) -> endpoint_inbox_ack(message_id)
  -> handle the item by its kind (call, health, webhook, probe)
  -> endpoint_reply(message_id, output | error)
Items not acknowledged come back after 30 s with the same message_id, so a
message_id already answered is answered again with the same output.
At most 4 polls may wait at once; we run 3 pollers and handle each item in its
own thread so a slow delivery never blocks the next poll."""

from __future__ import annotations

import json
import random
import threading
import time
import traceback

from . import store
from .config import config
from .world import World, WorldError

DEFAULT_URL = "https://simhours.10academy.org/api/mcp/relay"
POLLERS = 3
_answered: dict[str, dict] = {}
_lock = threading.Lock()


_shared = {}


def _client() -> World:
    """One relay client per thread (each keeps its own MCP session)."""
    t = threading.get_ident()
    if t not in _shared:
        _shared[t] = World(config.get("SIMHOURS_RELAY_URL", DEFAULT_URL), config.get("SIMHOURS_RELAY_KEY"), timeout=40)
        _shared[t].rpc_retries = 1      # the poll loop does its own back-off
    return _shared[t]


def _shape(item: dict) -> dict:
    """Log what an item looks like (keys only, never values: they carry tokens)."""
    def keys(x, depth=0):
        if isinstance(x, dict) and depth < 3:
            return {k: keys(v, depth + 1) for k, v in x.items()}
        return type(x).__name__
    return keys(item)


def _first(d: dict, *names):
    for n in names:
        if isinstance(d, dict) and d.get(n) is not None:
            return d[n]
    return None


def handle(item: dict) -> tuple[dict | None, dict | None]:
    """Return (output, error) for one inbox item."""
    from . import server
    kind = _first(item, "kind", "type") or "call"
    body = _first(item, "payload", "body", "data", "message") or {}
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            body = {}
    if kind in ("health", "probe"):
        return server.describe(), None
    if kind == "webhook":
        wid = str(_first(item, "webhook_id", "webhook-id") or _first(body, "webhook_id", "id") or item.get("message_id"))
        envelope = body if "type" in body else (_first(body, "body", "event") or body)
        product = _first(item, "product_id") or _first(body, "product_id")
        if isinstance(envelope, dict) and item.get("run_id") and not envelope.get("run_id"):
            envelope = {**envelope, "run_id": item.get("run_id")}   # lets the front door pick the run's product
        server.accept_webhook(product, wid, envelope)
        return {"ok": True}, None
    # a contract call: find the tool name and its arguments, whatever the wrapping
    tool = _first(item, "tool", "name", "method") or _first(body, "tool", "name")
    args = _first(item, "arguments", "args", "input", "params") or _first(body, "arguments", "args", "input")
    if isinstance(body, dict) and body.get("method") == "tools/call":   # a JSON-RPC body
        tool = (body.get("params") or {}).get("name")
        args = (body.get("params") or {}).get("arguments")
    if isinstance(args, dict) and "name" in args and "arguments" in args and not tool:
        tool, args = args["name"], args["arguments"]
    if tool in ("tools/call",) and isinstance(args, dict):
        tool, args = args.get("name"), args.get("arguments")
    if not tool:
        store.log("relay_unknown_item", shape=_shape(item))
        return None, {"code": "unknown_item"}
    wid = _first(item, "webhook_id", "webhook-id", "idempotency_key") or _first(body, "webhook_id")
    res = server.call_tool(tool, args or {}, wid=str(wid) if wid else None)
    if res.get("isError"):
        return None, {"code": "tool_error", "message": json.dumps(res.get("structuredContent"))[:500]}
    return res.get("structuredContent") or {}, None


def _work(item: dict) -> None:
    mid = item.get("message_id")
    c = _client()
    try:
        with _lock:
            done = _answered.get(mid)
        if done is None:
            out, err = handle(item)
            done = {"output": out} if err is None else {"error": err}
            with _lock:
                _answered[mid] = done
        args = {"message_id": mid, **done}
        res = c.call("endpoint_reply", args, retries=3)
        store.log("relay_replied", message_id=mid, status=(res or {}).get("status"), error=done.get("error"))
    except Exception as e:
        store.log("relay_work_failed", message_id=mid, error=repr(e)[:300], trace=traceback.format_exc()[-800:])


def _poll(n: int) -> None:
    c = _client()
    seen_shapes = 0
    backoff = 1.0
    while True:
        try:
            res = c.call("endpoint_inbox_next", {"wait_s": 20}, retries=0)
            backoff = 1.0
            item = (res or {}).get("item")
            if not item:
                continue
            if seen_shapes < 5:  # learn the item format from the first few
                store.log("relay_item_shape", poller=n, shape=_shape(item))
                seen_shapes += 1
            c.call("endpoint_inbox_ack", {"message_id": item.get("message_id")}, retries=2)
            threading.Thread(target=_work, args=(item,), daemon=True).start()
        except WorldError as e:
            # back off on 502/503/timeouts: 1, 2, 4 ... up to 30 s, plus jitter (no tight loops)
            store.log("relay_poll_error", poller=n, error=str(e)[:200], wait_s=round(backoff, 1))
            time.sleep(backoff + random.uniform(0, backoff / 2))
            backoff = min(backoff * 2, 30)
        except Exception as e:
            store.log("relay_poll_crash", poller=n, error=repr(e)[:300])
            time.sleep(backoff + random.uniform(0, backoff / 2))
            backoff = min(backoff * 2, 30)


def start() -> None:
    for n in range(POLLERS):
        threading.Thread(target=_poll, args=(n,), daemon=True).start()
    store.log("relay_started", url=config.get("SIMHOURS_RELAY_URL", DEFAULT_URL), pollers=POLLERS)


def send_event(run_id: str, webhook_id: str, type_: str, data: dict) -> dict:
    """Send a run webhook back to Sim Hours (replaces POSTing to inbound_url)."""
    return _client().call("run_webhook_send", {"run_id": run_id, "webhook_id": webhook_id, "type": type_, "data": data})
