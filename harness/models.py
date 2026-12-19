"""Model calls for the harness stages (discovery, mold, builder, examiner).

Every call goes through one OpenAI-compatible chat client:
  * openrouter -> https://openrouter.ai/api/v1            key OPENROUTER_API_KEY
  * gemini     -> Google's OpenAI-compatible endpoint      key GEMINI_API_KEY
  * sandbox    -> SIMHOURS_MODEL_OPENAI_BASE_URL           key SIMHOURS_MODEL_API_KEY
  * anthropic  -> SIMHOURS_MODEL_ANTHROPIC_BASE_URL (messages API), sandbox only

Routing: each role (builder, examiner, discovery) has an ordered list of
"provider:model" routes in .env (ROUTE_BUILDER=..., comma separated). The first
route that answers wins; a failed route is logged and the next one is tried.
Each call is recorded (role, provider, model, tokens, cost, seconds, outcome)
so the ledger and RESULTS.md can add them up. Cost is only what the provider
reports (OpenRouter returns usage.cost); free routes record 0; nothing is guessed.
Keys are never logged."""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request

from .config import config
from . import store

PROVIDERS = {
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
}

DEFAULT_ROUTES = {
    # The builder and the examiner never share a model (the two lists are disjoint).
    # Examiner first on OpenAI gpt-oss-120b via Groq (fast, strong at arithmetic); builder first
    # on Gemini 2.5 Flash. Free tiers get busy (503/429), so each role has fall-backs across
    # three providers, and chat() waits and retries the list for up to MODEL_PATIENCE_S.
    "builder": "gemini:gemini-2.5-flash,groq:qwen/qwen3.8-27b,gemini:gemini-3.5-flash-lite,openrouter:nvidia/nemotron-3-ultra-550b-a55b:free",
    "examiner": "groq:openai/gpt-oss-120b,gemini:gemini-3.5-flash,gemini:gemini-3.1-flash-lite,openrouter:google/gemma-4-31b-it:free",
    "discovery": "gemini:gemini-2.5-flash,groq:openai/gpt-oss-20b,gemini:gemini-3.5-flash-lite,openrouter:nvidia/nemotron-3-ultra-550b-a55b:free",
}

_spent_lock = threading.Lock()
_spent_usd = 0.0
_calls = 0          # per process; MAX_MODEL_CALLS is the run's call budget


class ModelError(Exception):
    pass


def sandbox() -> bool:
    return bool(config.get("SIMHOURS_MODEL_API_KEY"))


def routes(role: str) -> list[tuple[str, str]]:
    if sandbox():
        raw = config.get(f"SANDBOX_ROUTE_{role.upper()}") or ""
        if not raw:
            raw = _sandbox_auto(role)
    else:
        raw = config.get(f"ROUTE_{role.upper()}") or DEFAULT_ROUTES.get(role) or \
            ("" if role == "builder2" else DEFAULT_ROUTES["builder"])
    out = []
    for part in raw.split(","):
        part = part.strip()
        if part and ":" in part:
            prov, model = part.split(":", 1)
            out.append((prov.strip(), model.strip()))
    return out


_gateway_models: list | None = None

# cheaper/faster first for the builder; a different model for the examiner
_PREFER = ["flash", "mini", "haiku", "small", "lite", "sonnet", "4o", "pro", ""]


def _sandbox_auto(role: str) -> str:
    """Pick models the sandbox's gateway actually offers (listed once), builder and
    examiner on different models. Each choice is logged."""
    global _gateway_models
    if _gateway_models is None:
        _gateway_models = []
        for prov in ("sandbox", "anthropic"):
            base, key, style = _endpoint(prov)
            if not base or not key:
                continue
            try:
                hdr = {"Authorization": f"Bearer {key}"} if style == "openai" else {"x-api-key": key, "anthropic-version": "2023-06-01"}
                url = base + ("/models" if style == "openai" else "/v1/models")
                req = urllib.request.Request(url, headers={**hdr, "User-Agent": "delivery-harness/0.2"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    ids = [m.get("id") for m in json.loads(r.read()).get("data", []) if m.get("id")]
                _gateway_models += [(prov, i) for i in ids]
            except Exception as e:
                store.log("gateway_models_failed", provider=prov, error=str(e)[:200])
        store.log("gateway_models", models=[f"{p}:{m}" for p, m in _gateway_models][:60])
    ranked = sorted(_gateway_models, key=lambda pm: next(i for i, k in enumerate(_PREFER) if k in pm[1].lower()))
    if not ranked:
        m = config.get("SANDBOX_MODEL", "")
        return f"sandbox:{m}" if m else ""
    if role == "examiner":
        builder = ranked[0]
        others = [pm for pm in ranked if pm != builder]
        pick = others + [builder] if others else ranked
    else:
        pick = ranked
    return ",".join(f"{p}:{m}" for p, m in pick[:3])


def _endpoint(provider: str) -> tuple[str, str, str]:
    """(base_url, api_key, style) for a provider."""
    if provider == "sandbox":
        return config.get("SIMHOURS_MODEL_OPENAI_BASE_URL").rstrip("/"), config.get("SIMHOURS_MODEL_API_KEY"), "openai"
    if provider == "anthropic":
        return config.get("SIMHOURS_MODEL_ANTHROPIC_BASE_URL").rstrip("/"), config.get("SIMHOURS_MODEL_API_KEY"), "anthropic"
    base, keyname = PROVIDERS[provider]
    return base, config.get(keyname), "openai"


def _post(url: str, body: dict, headers: dict, timeout: float) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "delivery-harness/0.2", **headers})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def _budget_left() -> float | None:
    b = config.get("SIMHOURS_BUDGET_USD") or config.get("RUN_BUDGET_USD")
    if not b:
        return None
    try:
        return float(b) - _spent_usd
    except ValueError:
        return None


def chat(role: str, system: str, user: str, **kw) -> dict:
    """Ask the role's model; when every route is busy, wait and try the list again
    (10 s, 20 s, 30 s ...) for up to MODEL_PATIENCE_S seconds (default 300)."""
    patience = float(config.get("MODEL_PATIENCE_S", "300"))
    t0, wait = time.time(), 10
    while True:
        try:
            return _chat_once(role, system, user, **kw)
        except ModelError as e:
            busy = any(k in str(e) for k in ("HTTP 503", "HTTP 429", "HTTP 529", "HTTP 500", "HTTP 502",
                                              "timed out", "Timeout", "empty answer", "URLError"))
            if not busy or "budget" in str(e) or time.time() - t0 + wait > patience:
                raise
            store.log("models_busy_waiting", role=role, wait_s=wait, error=str(e)[-200:])
            time.sleep(wait)
            wait = min(wait + 10, 60)


def _chat_once(role: str, system: str, user: str, *, json_out: bool = False, max_tokens: int = 4000,
               temperature: float = 0.2, timeout: float = 120, context: dict | None = None) -> dict:
    """Ask the role's model once down its route list."""
    global _spent_usd, _calls
    if (store.DATA / "KILL").exists():
        raise ModelError("kill switch is on")
    with _spent_lock:
        _calls += 1
        if _calls > int(config.get("MAX_MODEL_CALLS", "600")):
            raise ModelError("budget exhausted: MAX_MODEL_CALLS reached")
    left = _budget_left()
    errors = []
    for provider, model in routes(role):
        paid = provider == "openrouter" and not model.endswith(":free")
        if paid and left is not None and left <= 0.01:
            # the money budget is spent: skip paid models, keep going on the free ones
            errors.append(f"{provider}:{model}: budget spent, skipped"); continue
        try:
            base, key, style = _endpoint(provider)
        except KeyError:
            errors.append(f"{provider}: unknown provider"); continue
        if not key or not base:
            errors.append(f"{provider}: no key"); continue
        for attempt in range(3):
            t0 = time.time()
            try:
                if style == "anthropic":
                    res = _post(base + "/v1/messages", {
                        "model": model, "max_tokens": max_tokens, "temperature": temperature,
                        "system": system, "messages": [{"role": "user", "content": user}]},
                        {"x-api-key": key, "anthropic-version": "2023-06-01"}, timeout)
                    text = "".join(b.get("text", "") for b in res.get("content", []) if b.get("type") == "text")
                    u = res.get("usage", {})
                    tin, tout, cost = u.get("input_tokens", 0), u.get("output_tokens", 0), None
                else:
                    # Gemini 2.5+ counts its hidden thinking inside max_tokens: give it room
                    mt = min(max_tokens * 3, 60000) if provider == "gemini" else (
                        min(max_tokens * 2, 32000) if provider in ("groq", "openrouter") else max_tokens)
                    body = {"model": model, "temperature": temperature, "max_tokens": mt,
                            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
                    if json_out and provider != "openrouter":
                        body["response_format"] = {"type": "json_object"}
                    if provider == "openrouter":
                        body["usage"] = {"include": True}
                        # reasoning models spend hidden tokens first; in Larkspur run 01a28e70 Claude Haiku
                        # used its whole allowance thinking and returned empty code 8 times out of 8.
                        # Builder and discovery think briefly; the examiner keeps the default depth.
                        eff = config.get(f"REASONING_{role.upper()}") or {"builder": "low", "builder2": "low", "discovery": "low"}.get(role)
                        if eff:
                            body["reasoning"] = {"effort": eff}
                    res = _post(base + "/chat/completions", body, {"Authorization": f"Bearer {key}"}, timeout)
                    text = (res.get("choices") or [{}])[0].get("message", {}).get("content") or ""
                    u = res.get("usage") or {}
                    tin, tout = u.get("prompt_tokens", 0), u.get("completion_tokens", 0)
                    cost = u.get("cost")
                secs = round(time.time() - t0, 2)
                if not text.strip():
                    raise ModelError("empty answer")
                cost = float(cost) if cost is not None else (0.0 if provider in ("gemini", "groq") or model.endswith(":free") else None)
                if provider == "openrouter" and not model.endswith(":free") and not cost:
                    # a paid model whose cost was not reported: count it at a deliberately high
                    # price ($1 in / $5 out per 1M tokens, above every paid route we use) so the
                    # money cap can never be passed unnoticed
                    cost = (tin or 0) / 1e6 * float(config.get("PRICE_IN_PER_M", "1")) + \
                           (tout or 0) / 1e6 * float(config.get("PRICE_OUT_PER_M", "5"))
                    cost = cost or 0.001
                if cost:
                    with _spent_lock:
                        _spent_usd += cost
                rec = {"role": role, "provider": provider, "model": model, "tokens_in": tin, "tokens_out": tout,
                       "cost_usd": cost, "seconds": secs, "outcome": "ok", **(context or {})}
                store.append_jsonl(store.path("logs", "model_calls.jsonl"), {"t": store.now_iso(), **rec})
                return {"text": text, **rec}
            except urllib.error.HTTPError as e:
                msg = e.read().decode(errors="replace")[:300]
                errors.append(f"{provider}:{model}: HTTP {e.code} {msg}")
                store.append_jsonl(store.path("logs", "model_calls.jsonl"), {
                    "t": store.now_iso(), "role": role, "provider": provider, "model": model,
                    "outcome": f"http_{e.code}", "error": msg[:200], "seconds": round(time.time() - t0, 2), **(context or {})})
                if e.code in (429, 500, 502, 503, 504) and attempt < 1:
                    time.sleep(4 * (attempt + 1)); continue
                break
            except Exception as e:  # network, timeout, empty
                errors.append(f"{provider}:{model}: {type(e).__name__}: {str(e)[:200]}")
                store.append_jsonl(store.path("logs", "model_calls.jsonl"), {
                    "t": store.now_iso(), "role": role, "provider": provider, "model": model,
                    "outcome": type(e).__name__, "error": str(e)[:200], "seconds": round(time.time() - t0, 2), **(context or {})})
                if attempt < 1 and not isinstance(e, TimeoutError) and "timed out" not in str(e):
                    time.sleep(3); continue
                break
    raise ModelError("; ".join(errors)[-1200:])


def parse_json(text: str):
    """Take the JSON out of a model answer (it may sit inside ```json fences)."""
    t = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if m:
        t = m.group(1).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    for open_, close in (("{", "}"), ("[", "]")):
        a, b = t.find(open_), t.rfind(close)
        if a != -1 and b > a:
            try:
                return json.loads(t[a:b + 1])
            except json.JSONDecodeError:
                continue
    raise ModelError("answer was not JSON: " + t[:200])


def chat_json(role: str, system: str, user: str, **kw):
    """Ask for JSON; if the answer is not valid JSON (cut off or malformed), ask again (up
    to 3 times) with more room and a reminder. Token counts of every try are summed."""
    sys_j = system + "\nAnswer with valid, complete JSON only, no prose. Keep texts short."
    tin = tout = 0
    cost = 0.0
    last = None
    for attempt in range(3):
        out = chat(role, sys_j, user if attempt == 0 else
                   user + "\n\nYour previous answer was not valid JSON (it may have been cut off). "
                          "Answer again with shorter texts and complete, valid JSON.", json_out=True, **kw)
        tin += out.get("tokens_in") or 0
        tout += out.get("tokens_out") or 0
        cost += out.get("cost_usd") or 0.0
        try:
            data = parse_json(out["text"])
            out.update({"tokens_in": tin, "tokens_out": tout, "cost_usd": cost})
            return data, out
        except ModelError as e:
            last = e
            store.log("json_retry", role=role, attempt=attempt + 1, error=str(e)[:150])
            kw["max_tokens"] = int(kw.get("max_tokens", 4000) * 1.5)
    raise last


def spent_usd() -> float:
    return _spent_usd
