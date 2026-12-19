"""Client for the Sim Hours world (an MCP server: streamable HTTP, JSON-RPC over POST).

Used with the factory token by the harness (view, ask_person, practice services,
mark_build_complete, report_change_live) and with the app token by deployed apps."""

from __future__ import annotations

import itertools
import json
import time
import urllib.error
import urllib.request

_ids = itertools.count(1)


def store_log(event, **kw):
    try:
        from . import store
        store.log(event, **kw)
    except Exception:
        pass


def _backoff(delay):
    """Wait with a little randomness so many retries do not land at once."""
    import random
    time.sleep(delay + random.uniform(0, min(1.0, delay / 2)))


class WorldError(Exception):
    def __init__(self, msg, status=None, retryable=False):
        super().__init__(msg)
        self.status = status
        self.retryable = retryable


class World:
    def __init__(self, url: str, token: str, timeout: float = 30.0):
        self.url = url
        self.token = token
        self.timeout = timeout
        self._session = None
        self._initialized = False

    # ---- low level -----------------------------------------------------------
    def _post(self, payload: dict) -> dict | None:
        body = json.dumps(payload).encode()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self.token}",
            "MCP-Protocol-Version": "2025-06-18",
        }
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                sid = r.headers.get("Mcp-Session-Id")
                if sid:
                    self._session = sid
                raw = r.read().decode()
                ctype = r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="ignore")[:500]
            raise WorldError(f"HTTP {e.code}: {text}", status=e.code, retryable=e.code in (429, 500, 502, 503, 504))
        except (urllib.error.URLError, TimeoutError) as e:
            raise WorldError(f"network: {e}", retryable=True)
        if not raw.strip():
            return None
        if "text/event-stream" in ctype:
            # take the last data: line that holds a JSON-RPC response
            msg = None
            for line in raw.splitlines():
                if line.startswith("data:"):
                    try:
                        msg = json.loads(line[5:].strip())
                    except ValueError:
                        pass
            return msg
        return json.loads(raw)

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        msg = {"jsonrpc": "2.0", "id": next(_ids), "method": method}
        if params is not None:
            msg["params"] = params
        if getattr(self, "_ended", False):
            raise WorldError(f"{method}: run ended earlier; no more calls with this token")
        delay = 2.0
        tries = getattr(self, "rpc_retries", 5)
        for attempt in range(tries + 1):
            try:
                resp = self._post(msg) or {}
            except WorldError as e:
                # a busy or briefly unreachable server (502/503/timeouts): back off and try again
                if not e.retryable or attempt >= tries:
                    raise
                store_log("world_busy_retry", method=method, attempt=attempt + 1, error=str(e)[:120])
                _backoff(delay); delay = min(delay * 2, 30)
                continue
            err = resp.get("error") if isinstance(resp, dict) else None
            # a blank JSON-RPC error (code 0, no message) came from an overloaded server in
            # Larkspur run 3 and failed a change order: treat it as busy, not as an answer
            if err is not None and isinstance(err, dict) and not err.get("message") and attempt < tries:
                store_log("world_busy_retry", method=method, attempt=attempt + 1, error="blank error")
                _backoff(delay); delay = min(delay * 2, 30)
                continue
            break
        if "error" in resp:
            if any(w in json.dumps(resp["error"]) for w in ("run_ended", "token_expired", "expired")):
                self._ended = True    # stop every later call with this token (Sim Hours asked for this)
            raise WorldError(f"{method}: {resp['error']}")
        res = resp.get("result", {})
        if isinstance(res, dict) and res.get("isError") and "run_ended" in json.dumps(res)[:2000]:
            self._ended = True
        return res

    def initialize(self) -> None:
        if self._initialized:
            return
        self._rpc("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "delivery-harness", "version": "0.1.0"},
        })
        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except WorldError:
            pass
        self._initialized = True

    # ---- tools ---------------------------------------------------------------
    def list_tools(self) -> list:
        self.initialize()
        tools, cursor = [], None
        while True:
            res = self._rpc("tools/list", {"cursor": cursor} if cursor else {})
            tools += res.get("tools", [])
            cursor = res.get("nextCursor")
            if not cursor:
                return tools

    def schemas(self) -> dict:
        """Input schema per tool, read once from tools/list. Argument names are
        mapped to these, so the app never depends on a guessed field name."""
        if getattr(self, "_schemas", None) is None:
            if time.time() < getattr(self, "_schemas_retry_at", 0):
                return {}
            keep = getattr(self, "rpc_retries", 5)
            try:
                self.rpc_retries = 1          # a slow tools/list must not hold up every call
                self._schemas = {t["name"]: t.get("inputSchema") or {} for t in self.list_tools()}
            except WorldError:
                # not cached, and not asked again for 5 minutes: in Larkspur run 01a28f11 every
                # call re-asked a timing-out tools/list with 5 retries, so no ticket finished
                self._schemas_retry_at = time.time() + 300
                return {}
            finally:
                self.rpc_retries = keep
        return self._schemas

    def preload_schemas(self, catalog: list) -> None:
        """Use the tool list the harness read at build time (plan _catalog), so the app
        never needs tools/list while serving."""
        if catalog:
            self._schemas = {t["name"]: {"properties": {k: {"type": v} for k, v in (t.get("args") or {}).items()},
                                         "required": t.get("required") or []} for t in catalog if t.get("name")}

    def resolve(self, name: str) -> str:
        sch = self.schemas()
        if not sch or name in sch:
            return name
        for group in TOOL_ALIASES:
            if name in group:
                for alt in group:
                    if alt in sch:
                        return alt
        return name

    def adapt(self, name: str, args: dict) -> dict:
        sch = self.schemas().get(name)
        if not sch or not sch.get("properties"):
            return args
        props = sch["properties"]
        out = {}
        for k, v in args.items():
            if v is None:
                continue
            if k in props:
                out[k] = v
                continue
            for group in ALIASES:
                if k in group:
                    hit = next((a for a in group if a in props and a not in out), None)
                    if hit:
                        out[hit] = v
                    break
        missing = [r for r in sch.get("required", []) if r not in out]
        if missing:
            from . import store
            store.log("world_args_missing", tool=name, missing=missing, given=sorted(args))
        return out

    def call(self, name: str, args: dict | None = None, retries: int = 4) -> dict:
        """Call a world tool. Retries 429/5xx and tool results flagged as
        temporarily unavailable (the help desk sometimes answers 503)."""
        self.initialize()
        delay = 1.0
        for attempt in range(retries + 1):
            try:
                real = self.resolve(name)
                res = self._rpc("tools/call", {"name": real, "arguments": self.adapt(real, args or {})})
                out = parse_tool_result(res)
                # Sim Hours wraps service answers: {ok, data: {status, replayed, response, tool}, error, grade}
                if isinstance(out, dict) and "ok" in out and ("data" in out or "error" in out):
                    if out.get("ok") is False or (out.get("error") and not out.get("data")):
                        err = out.get("error")
                        retry = _looks_retryable(err)
                        if retry and attempt < retries:
                            _backoff(delay); delay = min(delay * 2, 30)
                            continue
                        raise WorldError(f"{name}: {json.dumps(err)[:400]}", retryable=retry)
                    data = out.get("data")
                    st = data.get("status") if isinstance(data, dict) else None
                    if isinstance(st, int) and st >= 400:
                        # the service answered with an HTTP error inside an ok envelope (e.g. help desk 503)
                        retry = st in (429, 500, 502, 503, 504)
                        if retry and attempt < retries:
                            _backoff(delay); delay = min(delay * 2, 30)
                            continue
                        raise WorldError(f"{name}: status {st}: {json.dumps(data.get('response'))[:300]}", status=st,
                                         retryable=retry)
                    out = data.get("response", data) if isinstance(data, dict) else data
                # a service error can also come back as a plain result: {"error": "...", "status": 503}
                if isinstance(out, dict) and out.get("error") and isinstance(out.get("status"), int) \
                        and out["status"] >= 400 and len(out) <= 3:
                    st = out["status"]
                    retry = st in (429, 500, 502, 503, 504)
                    if retry and attempt < retries:
                        _backoff(delay); delay = min(delay * 2, 30)
                        continue
                    raise WorldError(f"{name}: status {st}: {out.get('error')}", status=st, retryable=retry)
                if res.get("isError") and _looks_retryable(out) and attempt < retries:
                    _backoff(delay); delay = min(delay * 2, 30)
                    continue
                if res.get("isError"):
                    raise WorldError(f"{name}: {json.dumps(out)[:400]}", retryable=_looks_retryable(out))
                return out
            except WorldError as e:
                if e.retryable and attempt < retries:
                    _backoff(delay); delay = min(delay * 2, 30)
                    continue
                raise
        raise WorldError(f"{name}: retries exhausted", retryable=True)


# The same operation can carry different names in the brief, the contract guide
# and the world (e.g. Halden Trail 2.0.0 names payments_refund_line). The world's
# own tools/list decides: the first name it actually has is used.
TOOL_ALIASES = [
    ("payments_refund_line", "payments_refund"),
    ("payments_credit_line", "payments_credit", "payments_issue_credit"),
    ("helpdesk_set_ticket_status", "helpdesk_set_status"),
    ("payments_find_orders", "orders_search"),
    ("payments_get_order", "orders_get"),
]

ALIASES = [
    ("ticket_id", "ticket", "id"),
    ("order_id", "order", "order_number", "order_no"),
    ("line_id", "line", "order_line_id", "item_id", "sku", "line_index"),
    ("amount", "amount_cents", "cents", "amount_minor"),
    ("customer", "customer_id", "email", "customer_email", "query"),
    ("days", "window_days", "within_days", "last_days"),
    ("channel", "channel_name", "channel_id"),
    ("body", "text", "message", "reply", "content", "note"),
    ("status", "state", "new_status"),
    ("idempotency_key", "idem_key", "idempotencyKey"),
    ("persona_id", "person_id", "persona"),
    ("subject", "summary", "title", "reason", "memo"),
    ("approval_id", "approval"),
    ("free", "prepaid", "waive_fee"),
]


def parse_tool_result(res: dict):
    """MCP tool results: prefer structuredContent, else JSON inside the text content."""
    if isinstance(res.get("structuredContent"), (dict, list)):
        return res["structuredContent"]
    texts = [c.get("text", "") for c in res.get("content", []) if c.get("type") == "text"]
    joined = "\n".join(texts)
    try:
        return json.loads(joined)
    except ValueError:
        return {"text": joined}


def _looks_retryable(out) -> bool:
    s = json.dumps(out).lower()
    return any(k in s for k in ("503", "unavailable", "try again", "retry", "temporar", "rate limit", "429"))
