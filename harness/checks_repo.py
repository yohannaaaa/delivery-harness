"""The examiner's own repository: check cases, gate results and planted-bug
records, kept outside every product repository and outside the version
directories the builder writes. Locally data/checks-repo/ (git); pushed to the
org's separate checks repo (CHECKS_REPO, default delivery-checks) when GitHub
is on. The builder stage is never given this path or this repo."""

from __future__ import annotations

import json
import subprocess

from . import github, store
from .config import config


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)


def repo_dir():
    d = store.path("checks-repo", ".keep").parent
    if not (d / ".git").exists():
        _git(d, "init", "-q", "-b", "main")
        _git(d, "config", "user.name", "delivery-harness-examiner[bot]")
        _git(d, "config", "user.email", "delivery-harness-examiner@users.noreply.github.com")
        (d / "README.md").write_text(
            "# delivery-checks\n\nHold-out checks for products built by delivery-harness.\n"
            "Written by the examiner model from each product's mold (never from code); the builder\n"
            "model is never given this repository. Per product and version: `cases.json` (the checks),\n"
            "`gate.json` (each check's result), `mutation.json` (planted bugs and which checks caught them).\n")
    return d


def save(product_id, version, run_id, cases, gate, mutation, examiner_model, revisions=None):
    d = repo_dir()
    vd = d / product_id / version
    vd.mkdir(parents=True, exist_ok=True)
    (vd / "cases.json").write_text(json.dumps({"product": product_id, "version": version, "run_id": run_id,
                                               "examiner_model": examiner_model, "cases": cases,
                                               "revisions": revisions or []}, indent=1))
    (vd / "gate.json").write_text(json.dumps(gate, indent=1))
    if mutation is not None:
        (vd / "mutation.json").write_text(json.dumps(mutation, indent=1))
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", f"{product_id} {version}: checks, gate and mutation record (run {run_id})")
    sha = _git(d, "rev-parse", "HEAD").stdout.strip()
    name = config.get("CHECKS_REPO", "delivery-checks")
    from . import gitremote
    if gitremote.enabled():
        try:
            gitremote.push(d, name)
        except Exception as e:
            store.log("checks_push_failed", error=str(e)[:300])
        return sha
    if github.enabled() and not config.get("SIMHOURS_GIT_REMOTE"):
        try:
            github.ensure_repo(name, "Hold-out checks for delivery-harness products (examiner only)")
            github.push(d, name)
        except Exception as e:
            store.log("checks_push_failed", error=str(e)[:300])
    return sha
