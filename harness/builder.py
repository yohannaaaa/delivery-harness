"""Builder: turns a mold into a released app version and commits it to the
product's own git repository. Each commit message names its issue and the run.

Today the implement stage instantiates a template for the mold's domain; the
code-writing agent stage replaces this for unknown clients."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from . import store

TEMPLATES = Path(__file__).resolve().parent / "templates"


def _git(repo: Path, *args) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def product_repo(product_id: str) -> Path:
    repo = store.path("products", product_id, "repo", ".keep").parent
    if not (repo / ".git").exists():
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.name", "delivery-harness[bot]")
        _git(repo, "config", "user.email", "delivery-harness@users.noreply.github.com")
    return repo


def build(product_id: str, version: str, mold: dict, order: dict):
    template = mold.get("template", "echo")
    repo = product_repo(product_id)
    # the repo holds the mold and the current code; each version is a commit
    for p in repo.iterdir():
        if p.name != ".git":
            shutil.rmtree(p) if p.is_dir() else p.unlink()
    shutil.copytree(TEMPLATES / template, repo / "app", dirs_exist_ok=True)
    (repo / "mold.json").write_text(json.dumps({k: v for k, v in mold.items() if not k.startswith("_")}, indent=2))
    if mold.get("policy"):
        (repo / "app" / "policy.json").write_text(json.dumps(mold["policy"], indent=2))
    issue = f"#{order['order_id']}"
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m",
         f"{version}: {order.get('kind', 'new_product')} for {order.get('client_name') or product_id}\n\n"
         f"Issue: {issue}\nRun: {order.get('run_id')}\nOrder: {order['order_id']}\nTemplate: {template}")
    commit = _git(repo, "rev-parse", "HEAD")
    vdir = store.path("products", product_id, "versions", version, ".keep").parent
    shutil.copytree(repo / "app", vdir, dirs_exist_ok=True)
    return vdir, commit, {"harness": "template", "model": "none", "note": f"template {template}",
                          "repo_url": str(repo), "release_notes": f"{version} from mold v{mold.get('version')}"}
