"""Check RELEASES.md against GitHub: is every release commit in its product repository?

For each release in records/releases.jsonl it asks the GitHub API for the commit in
yohanna-delivery-factory/<product>, and for the issue named in the commit (if any).
It also checks the checks repository and that each repository is public.

  python3 scripts/verify_github.py           # check only
  python3 scripts/verify_github.py --push    # also push missing release commits

--push: a product repository that is missing on GitHub is created first (by the harness's
GitHub App, public). Then a release commit that GitHub does not have (a run made with NO_GITHUB=1, or an
earlier run whose history was not joined) is pushed from the local product repository it
was built in to the branch `release/<run id 8>-<version>`. The commit itself is unchanged
(same id, same date, same author), main is not touched. Each push is listed in the output.

Writes records/github_check.json (the evidence CLAIMS.md cites). No token is printed or saved.
"""
import json, pathlib, re, subprocess, sys, time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from harness import github  # noqa: E402

PUSH = "--push" in sys.argv


def local_repo_with(sha):
    for g in sorted(ROOT.glob("data*/**/repo/.git")):
        repo = g.parent
        if subprocess.run(["git", "-C", str(repo), "cat-file", "-e", sha + "^{commit}"],
                          capture_output=True).returncode == 0:
            return repo
    return None


def main():
    if not github.enabled():
        sys.exit("GitHub App settings are missing in .env")
    tok, org = github.token(), github.org()
    rel = [json.loads(l) for l in (ROOT / "records/releases.jsonl").read_text().splitlines() if l.strip()]
    repos, out, pushed = {}, [], []
    for name in sorted({r["product_id"] for r in rel} | {"delivery-checks"}):
        code, info = github._req("GET", f"/repos/{org}/{name}", token=tok)
        repos[name] = {"exists": code == 200, "private": info.get("private") if code == 200 else None,
                       "url": info.get("html_url")}
    if PUSH:
        for name, info in repos.items():
            if not info["exists"] and name != "delivery-checks":
                # a test product whose repository is not on GitHub: create it under the harness's App
                url = github.ensure_repo(name, f"{name}: product repository made by delivery-harness (test product)")
                repos[name] = {"exists": True, "private": False, "url": url, "created_by_this_script": True}
                print("created repository", url)
    for r in rel:
        sha, prod = r.get("commit_sha") or "", r["product_id"]
        code, c = github._req("GET", f"/repos/{org}/{prod}/commits/{sha}", token=tok)
        row = {"product_id": prod, "version": r.get("version"), "run_id": r.get("run_id"),
               "commit": sha, "on_github_before": code == 200}
        if code != 200 and PUSH and repos[prod]["exists"]:
            repo = local_repo_with(sha)
            branch = f"release/{(r.get('run_id') or 'norun')[:8]}-{r.get('version')}"
            if repo:
                url = f"https://x-access-token:{tok}@github.com/{org}/{prod}.git"
                p = subprocess.run(["git", "-C", str(repo), "push", url, f"{sha}:refs/heads/{branch}"],
                                   capture_output=True, text=True)
                row["pushed_to"] = branch if p.returncode == 0 else None
                row["push_error"] = None if p.returncode == 0 else p.stderr.replace(tok, "***")[-200:]
                pushed.append(row)
                time.sleep(0.5)
                code, c = github._req("GET", f"/repos/{org}/{prod}/commits/{sha}", token=tok)
            else:
                row["push_error"] = "commit not found in any local product repository"
        row["on_github"] = code == 200
        msg = (c.get("commit") or {}).get("message", "") if code == 200 else ""
        row["message_names_run"] = bool(r.get("run_id")) and (r.get("run_id") in msg)
        m = re.search(r"Issue: #(\d+)", msg)
        if m:
            icode, iss = github._req("GET", f"/repos/{org}/{prod}/issues/{m.group(1)}", token=tok)
            row["issue"] = int(m.group(1))
            row["issue_on_github"] = icode == 200
            row["issue_opened_by"] = (iss.get("user") or {}).get("login") if icode == 200 else None
        else:
            row["issue"] = None
        out.append(row)
        print(("OK  " if row["on_github"] else "MISS"), prod, r.get("version"), sha[:7], (r.get("run_id") or "")[:8],
              f"issue #{row['issue']} {'on GitHub' if row.get('issue_on_github') else ''}" if row["issue"] else "no issue",
              f"-> pushed to {row.get('pushed_to')}" if row.get("pushed_to") else (row.get("push_error") or ""))
    rec = {"checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "org": org,
           "repositories": repos, "releases": out,
           "summary": {"releases": len(out), "on_github": sum(x["on_github"] for x in out),
                       "pushed_by_this_script": [x for x in pushed if x.get("pushed_to")]}}
    (ROOT / "records/github_check.json").write_text(json.dumps(rec, indent=2) + "\n")
    print("repositories:", {k: ("public" if v["private"] is False else "PRIVATE" if v["private"] else "MISSING")
                            for k, v in repos.items()})
    print(f"releases on GitHub: {rec['summary']['on_github']} of {len(out)}; "
          f"pushed now: {len(rec['summary']['pushed_by_this_script'])}; written records/github_check.json")


if __name__ == "__main__":
    main()
