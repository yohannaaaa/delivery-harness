"""The harness's own GitHub identity: a GitHub App installed on the factory
organisation. It creates each product's repository and its issues, and pushes
the product's commits. No personal credential is used.

Settings (.env or environment):
  GITHUB_APP_ID           e.g. 6231956
  GITHUB_APP_KEY_FILE     path to the App's private key (.pem), kept outside every repo
  GITHUB_ORG              e.g. yohanna-delivery-factory

The JWT is signed with the system `openssl` command, so no Python package is needed."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import time
import urllib.error
import urllib.request

from . import store
from .config import config

API = "https://api.github.com"
_token = {"value": None, "exp": 0}


def enabled() -> bool:
    if config.get("NO_GITHUB") == "1":      # test runs: never touch the real repositories
        return False
    return bool(config.get("GITHUB_APP_ID") and config.get("GITHUB_ORG")
                and os.path.exists(os.path.expanduser(config.get("GITHUB_APP_KEY_FILE", "~/.secrets/github-app.pem"))))


def org() -> str:
    return config.get("GITHUB_ORG")


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _jwt() -> str:
    now = int(time.time())
    header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    payload = _b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": config.get("GITHUB_APP_ID")}).encode())
    signing_input = f"{header}.{payload}".encode()
    key = os.path.expanduser(config.get("GITHUB_APP_KEY_FILE", "~/.secrets/github-app.pem"))
    sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", key], input=signing_input,
                         capture_output=True, check=True).stdout
    return f"{header}.{payload}.{_b64(sig)}"


def _req(method, path, body=None, token=None, auth="token"):
    req = urllib.request.Request(API + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Accept": "application/vnd.github+json",
                                          "Authorization": f"{'Bearer' if auth == 'jwt' else 'token'} {token}",
                                          "X-GitHub-Api-Version": "2022-11-28",
                                          "User-Agent": "delivery-harness"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"message": raw.decode(errors="ignore")[:300]}


def token() -> str:
    """Installation access token for the org (cached, refreshed before expiry)."""
    if _token["value"] and time.time() < _token["exp"] - 120:
        return _token["value"]
    jwt = _jwt()
    code, inst = _req("GET", f"/orgs/{org()}/installation", token=jwt, auth="jwt")
    if code != 200:
        raise RuntimeError(f"GitHub App is not installed on {org()}: {inst.get('message')}")
    code, tok = _req("POST", f"/app/installations/{inst['id']}/access_tokens", body={}, token=jwt, auth="jwt")
    if code != 201:
        raise RuntimeError(f"could not get an installation token: {tok.get('message')}")
    _token["value"] = tok["token"]
    _token["exp"] = time.time() + 3300
    return tok["token"]


def ensure_repo(name: str, description: str, private: bool = False) -> str:
    """Create the repository in the org if it does not exist; return its https URL."""
    t = token()
    code, repo = _req("GET", f"/repos/{org()}/{name}", token=t)
    if code == 200:
        return repo["html_url"]
    code, repo = _req("POST", f"/orgs/{org()}/repos", token=t, body={
        "name": name, "description": description[:300], "private": private,
        "has_issues": True, "auto_init": False})
    if code not in (200, 201):
        raise RuntimeError(f"could not create {org()}/{name}: {repo.get('message')} {repo.get('errors', '')}")
    store.log("github_repo_created", repo=f"{org()}/{name}", by="github-app")
    return repo["html_url"]


def create_issue(name: str, title: str, body: str) -> int:
    code, issue = _req("POST", f"/repos/{org()}/{name}/issues", token=token(), body={"title": title[:250], "body": body[:60000]})
    if code != 201:
        raise RuntimeError(f"could not open an issue on {org()}/{name}: {issue.get('message')}")
    store.log("github_issue_created", repo=f"{org()}/{name}", number=issue["number"])
    return issue["number"]


def comment(name: str, number: int, body: str) -> None:
    _req("POST", f"/repos/{org()}/{name}/issues/{number}/comments", token=token(), body={"body": body[:60000]})


def push(repo_dir, name: str, branch: str = "main") -> None:
    """Push the local product repository with a short-lived installation token
    (passed in the URL for this one command only, never stored in git config).

    If the remote branch already has history (an earlier run built the same
    product), it is fetched and joined with a merge that keeps this build's
    files ("-s ours"), so every earlier commit stays in the repo and this
    run's commits keep their own ids."""
    tok = token()
    url = f"https://x-access-token:{tok}@github.com/{org()}/{name}.git"
    def git(*args):
        return subprocess.run(["git", *args], cwd=repo_dir, capture_output=True, text=True)
    r = git("push", url, f"HEAD:{branch}")
    if r.returncode != 0 and ("fetch first" in r.stderr or "non-fast-forward" in r.stderr
                              or "remote contains work" in r.stderr):
        f = git("fetch", url, branch)
        if f.returncode != 0:
            raise RuntimeError("git fetch failed: " + f.stderr.replace(tok, "***")[-300:])
        m = git("-c", "user.name=delivery-harness", "-c", "user.email=harness@users.noreply.github.com",
                "merge", "--allow-unrelated-histories", "-s", "ours", "--no-edit",
                "-m", f"Keep earlier history of {branch}; this build's files win", "FETCH_HEAD")
        if m.returncode != 0:
            raise RuntimeError("git merge failed: " + m.stderr[-300:])
        r = git("push", url, f"HEAD:{branch}")
    if r.returncode != 0:
        raise RuntimeError("git push failed: " + r.stderr.replace(tok, "***")[-300:])
    store.log("github_pushed", repo=f"{org()}/{name}")
