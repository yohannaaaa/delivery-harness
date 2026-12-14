"""The gate: runs the examiner's checks against a built version and releases it
only if every check passes.

Checks live in holdout/<template>/ inside the harness, never in the product
repository the builder writes, and are not copied into the version directory.
Each check file defines `CHECKS = [(rule_id, name, fn)]` where fn(app_module,
make_ctx) raises AssertionError on failure."""

from __future__ import annotations

import importlib.util
import sys
import traceback
from pathlib import Path

from . import store

HOLDOUT = Path(__file__).resolve().parent.parent / "holdout"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(path.parent))
    return mod


def gate(product_id: str, version: str, vdir: Path, mold: dict) -> dict:
    app = _load(vdir / "app.py", f"gate_{product_id}_{version}".replace("-", "_").replace(".", "_"))
    results = []
    # smoke: the app exposes handle()
    results.append(("smoke", "app exposes handle()", hasattr(app, "handle"), ""))
    template = mold.get("template", "echo")
    for f in sorted((HOLDOUT / template).glob("check_*.py")) if (HOLDOUT / template).exists() else []:
        mod = _load(f, f"holdout_{template}_{f.stem}")
        for rule, name, fn in getattr(mod, "CHECKS", []):
            try:
                fn(app, vdir, mold)
                results.append((rule, name, True, ""))
            except Exception as e:
                results.append((rule, name, False, f"{type(e).__name__}: {e}"[:300]))
    failed = [f"{r}:{n}" for r, n, ok, _ in results if not ok]
    rec = {"t": store.now_iso(), "product": product_id, "version": version, "template": template,
           "total": len(results), "passed": len(results) - len(failed), "failed": failed,
           "results": [{"rule": r, "check": n, "ok": ok, "detail": d} for r, n, ok, d in results]}
    store.append_jsonl(store.path("gate", f"{product_id}.jsonl"), rec)
    return {"pass": not failed, **rec}
