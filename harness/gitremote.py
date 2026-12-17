"""Sandbox git: push product repositories to SIMHOURS_GIT_REMOTE (the sandbox's
own git service) instead of GitHub. The remote may be a base URL (one repo per
product: <remote>/<product>.git), contain {name}, or be one .git repo (one branch
per product). Credentials, if any, are inside the URL Sim Hours gives."""

from __future__ import annotations

import subprocess

from . import store
from .config import config


def enabled() -> bool:
    return bool(config.get("SIMHOURS_GIT_REMOTE"))


def target(name: str) -> tuple[str, str]:
    r = config.get("SIMHOURS_GIT_REMOTE").strip()
    if "{name}" in r:
        return r.replace("{name}", name), "main"
    if r.endswith(".git"):
        return r, name
    return f"{r.rstrip('/')}/{name}.git", "main"


def push(repo_dir, name: str) -> str:
    url, branch = target(name)
    r = subprocess.run(["git", "push", url, f"HEAD:refs/heads/{branch}"], cwd=repo_dir, capture_output=True, text=True)
    if r.returncode != 0 and ("fetch first" in r.stderr or "non-fast-forward" in r.stderr):
        subprocess.run(["git", "fetch", url, branch], cwd=repo_dir, capture_output=True, text=True)
        subprocess.run(["git", "merge", "--allow-unrelated-histories", "-s", "ours", "--no-edit", "FETCH_HEAD"],
                       cwd=repo_dir, capture_output=True, text=True)
        r = subprocess.run(["git", "push", url, f"HEAD:refs/heads/{branch}"], cwd=repo_dir, capture_output=True, text=True)
    safe = url.split("@")[-1]
    if r.returncode != 0:
        raise RuntimeError(f"git push to sandbox remote failed: {r.stderr[-300:]}".replace(url, safe))
    store.log("sandbox_git_pushed", repo=safe, branch=branch)
    return safe
