"""For every release in records/releases.jsonl: is its commit in a local product repository,
and is it reachable from that repository's pushed remote branch (refs/remotes/origin/*)?
Also prints commit dates, for the 'no Friday-product commit before Friday 06:00 UTC' rule."""
import json, subprocess, pathlib, collections
ROOT = pathlib.Path(__file__).resolve().parent.parent
def git(repo, *a):
    r = subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
    return r.returncode, r.stdout.strip()
repos = [p.parent for p in ROOT.glob("data*/**/repo/.git")]
remote = {}
for r in repos:
    remote[r] = git(r, "remote", "get-url", "origin")[1]
rel = [json.loads(l) for l in (ROOT / "records/releases.jsonl").read_text().splitlines() if l.strip()]
bad = 0
for x in rel:
    c = x.get("commit_sha") or x.get("commit") or ""
    where = []
    for r in repos:
        if c and git(r, "cat-file", "-e", c + "^{commit}")[0] == 0:
            pushed = git(r, "branch", "-r", "--contains", c)[1]
            date = git(r, "show", "-s", "--format=%cI", c)[1]
            where.append((str(r.relative_to(ROOT)), remote[r], bool(pushed), date))
    ok = any(w[2] for w in where)
    bad += not ok
    print(("OK  " if ok else "MISS"), x.get("product_id"), x.get("version"), c[:7], (x.get("run_id") or "")[:8],
          where[0][1] if where else "-", where[0][3] if where else "-", "pushed" if ok else ("local only" if where else "not found"))
print("releases:", len(rel), "not pushed / not found:", bad)
