"""Deployment: runs each released version of each product as its own process,
checks it is healthy, and keeps a pointer to the live version per product.

Blue-green: a new version is started beside the old one; the pointer moves only
after the new one answers its health check; the old one keeps serving the
requests it already has and is stopped later. Requests read the pointer once,
when they arrive, so none is dropped during a switch."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from . import store

_lock = threading.RLock()
_procs: dict[tuple[str, str], dict] = {}  # (product_id, version) -> {proc, port}


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def live_version(product_id: str) -> str | None:
    st = store.read_json(store.path("products", product_id, "deploy.json"), {})
    return st.get("live")


def start(product_id: str, version: str, version_dir: Path, env: dict) -> int:
    """Start one app version as a separate process and wait until it is healthy."""
    port = _free_port()
    penv = dict(os.environ)
    penv.update({k: str(v) for k, v in env.items()})
    penv["APP_PORT"] = str(port)
    penv["APP_DIR"] = str(version_dir)
    penv["APP_PRODUCT"] = product_id
    penv["APP_VERSION"] = version
    logf = store.path("logs", f"app-{product_id}-{version}.log").open("a")
    proc = subprocess.Popen(
        [sys.executable, "-m", "harness.app_runtime"],
        cwd=str(store.ROOT), env=penv, stdout=logf, stderr=subprocess.STDOUT,
    )
    with _lock:
        _procs[(product_id, version)] = {"proc": proc, "port": port}
    if not healthy(product_id, version, wait=30):
        stop(product_id, version)
        raise RuntimeError(f"{product_id} {version} failed its health check")
    store.log("version_started", product=product_id, version=version, port=port)
    return port


def healthy(product_id: str, version: str, wait: float = 0) -> bool:
    deadline = time.time() + wait
    while True:
        info = _procs.get((product_id, version))
        if info and info["proc"].poll() is None:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{info['port']}/health", timeout=2) as r:
                    if json.loads(r.read()).get("ok"):
                        return True
            except Exception:
                pass
        if time.time() >= deadline:
            return False
        time.sleep(0.3)


def switch(product_id: str, version: str) -> str | None:
    """Make `version` live. Returns the previous live version."""
    p = store.path("products", product_id, "deploy.json")
    with _lock:
        st = store.read_json(p, {})
        prev = st.get("live")
        st["live"] = version
        st.setdefault("history", []).append({"t": store.now_iso(), "live": version, "previous": prev})
        store.write_json(p, st)
    store.log("traffic_switched", product=product_id, to=version, previous=prev)
    return prev


def stop(product_id: str, version: str, drain_seconds: float = 0) -> None:
    def _stop():
        time.sleep(drain_seconds)
        info = _procs.pop((product_id, version), None)
        if info:
            info["proc"].terminate()
            store.log("version_stopped", product=product_id, version=version)
    if drain_seconds:
        threading.Thread(target=_stop, daemon=True).start()
    else:
        _stop()


def forward(product_id: str, version: str, delivery: dict, timeout: float) -> dict:
    info = _procs.get((product_id, version))
    if not info:
        raise RuntimeError(f"version {version} of {product_id} is not running")
    req = urllib.request.Request(
        f"http://127.0.0.1:{info['port']}/deliver",
        data=json.dumps(delivery).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def stop_all() -> None:
    for key in list(_procs):
        stop(*key)


def restore() -> None:
    """After a front-door restart, start the live version of every product again."""
    base = store.DATA / "products"
    if not base.exists():
        return
    for d in base.iterdir():
        st = store.read_json(d / "deploy.json", {}) or {}
        v = st.get("live")
        if v and (d / "versions" / v / "app.py").exists():
            env = store.read_json(d / "app_env.json", {}) or {}
            try:
                start(d.name, v, d / "versions" / v, env)
            except Exception as e:
                store.log("restore_failed", product=d.name, version=v, error=repr(e))
