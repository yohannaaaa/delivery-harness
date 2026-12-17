"""Builder: turns a mold into a released app version and commits it to the
product's own git repository. Each commit message names its issue and the run.

Today the implement stage instantiates a template for the mold's domain; the
code-writing agent stage replaces this for unknown clients."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from . import github, store
from .config import config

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


def build(product_id: str, version: str, mold: dict, order: dict, files: dict | None = None, info: dict | None = None):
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
    for name, text in (files or {}).items():   # code written by the builder model, plan, policy
        (repo / "app" / name).write_text(text)
    repo_url, issue = str(repo), f"order {order['order_id']}"
    gh_note = "github off"
    use_github = github.enabled() and not order.get("_synthetic") and not order.get("_no_github") and not config.get("SIMHOURS_GIT_REMOTE")
    if use_github:
        try:
            repo_url = github.ensure_repo(product_id, f"{order.get('client_name') or product_id}: built by delivery-harness")
            n = github.create_issue(product_id, f"{version}: {order.get('kind', 'new_product')} order {order['order_id']}",
                                    f"Run: {order.get('run_id')}\nOrder: {order['order_id']}\n\nRequest:\n\n"
                                    f"{order.get('request_text', '')}\n\nMold version: {mold.get('version')}")
            issue = f"#{n}"
            gh_note = f"issue {issue}"
        except Exception as e:
            store.log("github_failed", step="repo/issue", error=str(e)[:300])
            gh_note = f"github failed: {e}"[:200]
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m",
         f"{version}: {order.get('kind', 'new_product')} for {order.get('client_name') or product_id} ({issue})\n\n"
         f"Issue: {issue}\nRun: {order.get('run_id')}\nOrder: {order['order_id']}\nTemplate: {template}")
    commit = _git(repo, "rev-parse", "HEAD")
    from . import gitremote
    if gitremote.enabled():
        try:
            repo_url = gitremote.push(repo, product_id)
            gh_note = f"pushed to sandbox git ({issue})"
        except Exception as e:
            store.log("sandbox_git_failed", error=str(e)[:300])
            gh_note = f"sandbox push failed: {e}"[:200]
    if use_github and repo_url.startswith("https://"):
        try:
            github.push(repo, product_id)
        except Exception as e:
            store.log("github_failed", step="push", error=str(e)[:300])
            gh_note += f"; push failed: {e}"[:200]
    vdir = store.path("products", product_id, "versions", version, ".keep").parent
    shutil.copytree(repo / "app", vdir, dirs_exist_ok=True)
    base = {"harness": "template", "model": "none", "note": f"template {template}; {gh_note}"}
    if info:
        base.update(info); base["note"] = f"{info.get('note', '')}; {gh_note}"
    return vdir, commit, {**base,
                          "repo_url": repo_url, "issue": issue,
                          "release_notes": f"{version} from mold v{mold.get('version')} ({issue})"}
