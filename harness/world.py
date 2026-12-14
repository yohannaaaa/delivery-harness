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
        resp = self._post(msg) or {}
        if "error" in resp:
            raise WorldError(f"{method}: {resp['error']}")
        return resp.get("result", {})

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
        return self._rpc("tools/list", {}).get("tools", [])

    def call(self, name: str, args: dict | None = None, retries: int = 4) -> dict:
        """Call a world tool. Retries 429/5xx and tool results flagged as
        temporarily unavailable (the help desk sometimes answers 503)."""
        self.initialize()
        delay = 1.0
        for attempt in range(retries + 1):
            try:
                res = self._rpc("tools/call", {"name": name, "arguments": args or {}})
                out = parse_tool_result(res)
                if res.get("isError") and _looks_retryable(out) and attempt < retries:
                    time.sleep(delay); delay *= 2
                    continue
                if res.get("isError"):
                    raise WorldError(f"{name}: {json.dumps(out)[:400]}", retryable=_looks_retryable(out))
                return out
            except WorldError as e:
                if e.retryable and attempt < retries:
                    time.sleep(delay); delay *= 2
                    continue
                raise
        raise WorldError(f"{name}: retries exhausted", retryable=True)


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
