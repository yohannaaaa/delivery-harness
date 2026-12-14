"""Small, thread-safe JSON / JSONL storage. Everything the graders read later
(ledger/, conversations/, deliveries/, RELEASES.md) is written through here."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

ROOT = Path(os.environ.get("HARNESS_HOME", Path(__file__).resolve().parent.parent))
DATA = Path(os.environ.get("SIMHOURS_WORKDIR", ROOT / "data"))
_lock = threading.RLock()


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def path(*parts: str) -> Path:
    p = DATA.joinpath(*parts)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def read_json(p: Path, default=None):
    with _lock:
        if not p.exists():
            return default
        return json.loads(p.read_text())


def write_json(p: Path, obj) -> None:
    with _lock:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(obj, indent=2, sort_keys=True))
        tmp.replace(p)


def append_jsonl(p: Path, obj) -> None:
    with _lock:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a") as f:
            f.write(json.dumps(obj, sort_keys=True) + "\n")


def read_jsonl(p: Path) -> list:
    with _lock:
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def log(event: str, **kw) -> None:
    """Operational log of the harness itself (one JSON line per event)."""
    append_jsonl(path("logs", "harness.jsonl"), {"t": now_iso(), "event": event, **kw})
    print(f"[{now_iso()}] {event} {json.dumps(kw)[:300]}", flush=True)
