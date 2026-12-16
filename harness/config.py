"""Settings from the environment and the git-ignored .env file in the harness
folder. .env is re-read whenever it changes, so a secret saved there after
registration takes effect without a restart. Nothing here is ever logged."""

from __future__ import annotations

import os
from pathlib import Path

ENV_FILE = Path(os.environ.get("HARNESS_ENV_FILE", Path(__file__).resolve().parent.parent / ".env"))


class _Config:
    def __init__(self):
        self._mtime = None
        self._vals: dict[str, str] = {}

    def _reload(self):
        try:
            m = ENV_FILE.stat().st_mtime
        except FileNotFoundError:
            m = None
        if m == self._mtime:
            return
        self._mtime = m
        vals = {}
        if m is not None:
            for line in ENV_FILE.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    vals[k.strip()] = v.strip().strip('"').strip("'")
        self._vals = vals

    def get(self, key: str, default: str = "") -> str:
        if os.environ.get(key):
            return os.environ[key]
        self._reload()
        return self._vals.get(key, default)


config = _Config()
