"""Copy the harness's run records into the repository's top-level folders for review.

The harness writes its records under data*/ (git-ignored, because those folders also hold
order files with world tokens). This script copies only the reviewable records, checks them
for secrets, and writes:

  ledger/<product>.jsonl          every stage run (all data folders merged, sorted by time)
  conversations/<product>/        question-and-answer logs, one file per order and run,
                                  plus the brief/people view and policy pages read
  conversations/<product>/molds/<run_id>/mold-vN.json   the mold each run built from
  deliveries/<product>.jsonl      every delivery served: request id, version, status, time, run
  gate/<product>.jsonl            every gate decision (checks passed, unsafe failures, release)
  records/releases.jsonl          every release record sent to Sim Hours (merged)

Usage: python3 scripts/export_records.py      (run from the repository root)
"""
import json, re, shutil, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# data folders with real Sim Hours runs (data-trial holds offline rehearsals and is skipped)
SOURCES = ["data-run1", "data", "data-test"]
# product folders written before run.json existed: which Sim Hours run they belong to
NO_CONVERSATION = {"check-client-name-desk"}    # see CLAIMS gap 10
FOLDER_RUN = {("data-run1", "halden-trail-desk"): "01a27c21-2720-774a-8596-6b99d0b3dd07",
              ("data", "halden-trail-desk"): "01a27c90-aa71-722d-86d0-e07474eb50ed",
              ("data-run1", "check-client-name-desk"): "check-run_id"}
SECRET = re.compile(r"swrelay\.|whsec_|sk-or-|AIza[0-9A-Za-z_-]{20}|gsk_[0-9A-Za-z]{20}|"
                    r"eyJ[0-9A-Za-z_-]{20,}\.|\"(app|factory)_token\"\s*:\s*\"[^\"]{8}")


def runs_by_time():
    """Sim Hours runs with their open/close times, to label old records that carry no run id."""
    p = ROOT / "records" / "simhours_runs.json"
    out = []
    for r in (json.loads(p.read_text())["runs"] if p.exists() else []):
        out.append((r["started_at"][:19], (r.get("closed_at") or "9999")[:19], r["run_id"], r["scenario_id"]))
    return out


SCEN = {"halden-trail-desk": "halden-trail", "larkspur-pantry-desk": "larkspur-pantry",
        "contract-check-shop-desk": "factory-contract-check", "check-client-name-desk": "factory-contract-check"}


def label_run(rec, product, runs):
    if rec.get("run_id"):
        return rec
    t = str(rec.get("t", ""))[:19]
    for start, end, rid, scen in runs:
        if scen == SCEN.get(product) and start <= t <= end.replace("9999", "9999-12-31"):
            return {**rec, "run_id": rid, "run_id_from": "time window of the Sim Hours run"}
    return {**rec, "run_id": None, "run_id_from": "no Sim Hours run open at this time"}


def read_jsonl(p):
    out = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def write_jsonl(p, rows):
    p.parent.mkdir(parents=True, exist_ok=True)
    seen, keep = set(), []
    for r in sorted(rows, key=lambda r: str(r.get("t", ""))):
        k = json.dumps(r, sort_keys=True)
        if k not in seen:
            seen.add(k); keep.append(r)
    p.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in keep))
    return len(keep)


def main():
    runs = runs_by_time()
    for d in ("ledger", "conversations", "deliveries", "gate", "records/planted_bugs", "records/test_products"):
        shutil.rmtree(ROOT / d, ignore_errors=True)
    merged = {"ledger": {}, "deliveries": {}, "gate": {}}
    releases = []
    for src in SOURCES:
        base = ROOT / src
        if not base.exists():
            continue
        for kind in merged:
            for f in (base / kind).glob("*.jsonl") if (base / kind).exists() else []:
                prod = f.stem.replace("-webhooks", "")
                rows = [label_run({**r, "source_folder": src}, prod, runs) for r in read_jsonl(f)]
                if f.stem.endswith("-webhooks"):
                    rows = [{**r, "record": "webhook"} for r in rows]
                merged[kind].setdefault(prod, []).extend(rows)
        bt = base / "logs" / "builder_trials.jsonl"
        if bt.exists():
            merged.setdefault("builder_trials", {}).setdefault("all", []).extend(read_jsonl(bt))
        mc = base / "logs" / "model_calls.jsonl"
        if mc.exists():
            merged.setdefault("model_calls", {}).setdefault("all", []).extend(
                {**r, "source_folder": src} for r in read_jsonl(mc))
        if (base / "releases.jsonl").exists():
            releases += [{**r, "source_folder": src} for r in read_jsonl(base / "releases.jsonl")]
        # conversations: split each order's log by run, so every mold has its own conversation
        for pdir in (base / "conversations").glob("*") if (base / "conversations").exists() else []:
            for f in pdir.iterdir():
                dest_dir = ROOT / "conversations" / pdir.name
                dest_dir.mkdir(parents=True, exist_ok=True)
                if f.suffix == ".jsonl":
                    by_run = {}
                    for r in read_jsonl(f):
                        r = label_run(r, pdir.name, runs)
                        by_run.setdefault(r.get("run_id") or "unknown", []).append(r)
                    for rid, rows in by_run.items():
                        write_jsonl(dest_dir / f"{f.stem}--{rid}.jsonl", rows)
                elif f.suffix == ".json":
                    shutil.copy(f, dest_dir / f"{f.stem}--{src}.json")
        # molds: the live product folder and each archived earlier run
        mold_dirs = [(p, None) for p in (base / "products").glob("*/molds")] if (base / "products").exists() else []
        mold_dirs += [(p, p.parents[2].name) for p in (base / "archive").glob("*/products/*/molds")] \
            if (base / "archive").exists() else []
        for mdir, rid in mold_dirs:
            prod = mdir.parent.name
            rid = rid or (json.loads((mdir.parent / "run.json").read_text()).get("run_id")
                          if (mdir.parent / "run.json").exists() else FOLDER_RUN.get((src, prod), src))
            if rid == "unknown" and (mdir.parent / "deploy.json").exists():
                # archived with no run id: the first release time places it inside its Sim Hours run
                hist = json.loads((mdir.parent / "deploy.json").read_text()).get("history") or []
                if hist:
                    rid = label_run({"t": hist[0].get("t", "")}, prod, runs).get("run_id") or "unknown"
            dest = ROOT / "conversations" / prod / "molds" / str(rid)
            if prod in NO_CONVERSATION:
                # a registration check's product: its molds came from the order text, nobody was asked
                dest = ROOT / "records" / "test_products" / prod / "molds" / str(rid)
            dest.mkdir(parents=True, exist_ok=True)
            for m in mdir.glob("*.json"):
                shutil.copy(m, dest / m.name)
    # planted-bug (mutation) records from the separate checks repository, every version in its history
    import subprocess
    pb = ROOT / "records" / "planted_bugs"
    pb.mkdir(parents=True, exist_ok=True)
    n_pb = 0
    for src in SOURCES:
        repo = ROOT / src / "checks-repo"
        if not (repo / ".git").exists():
            continue
        log = subprocess.run(["git", "-C", str(repo), "log", "--format=%H %s", "--name-only"],
                             capture_output=True, text=True).stdout
        commit = subj = None
        for line in log.splitlines():
            if re.match(r"^[0-9a-f]{40} ", line):
                commit, subj = line[:40], line[41:]
            elif line.endswith("mutation.json") and commit:
                body = subprocess.run(["git", "-C", str(repo), "show", f"{commit}:{line}"],
                                      capture_output=True, text=True).stdout
                gate = subprocess.run(["git", "-C", str(repo), "show", f"{commit}:{line.replace('mutation', 'gate')}"],
                                      capture_output=True, text=True).stdout
                try:
                    m, g = json.loads(body), json.loads(gate or "{}")
                except ValueError:
                    continue
                prod, ver = line.split("/")[0], line.split("/")[1]
                if prod not in SCEN:          # offline rehearsal products are not Sim Hours runs
                    continue
                rid = str(g.get("run_id") or "")
                (pb / f"{prod}-{ver}-{rid[:8]}-{commit[:7]}.json").write_text(json.dumps(
                    {"product": prod, "version": ver, "run_id": rid, "checks_repo_commit": commit,
                     "checks_repo_message": subj, "caught": m.get("caught"), "mutants": m.get("mutants"),
                     "details": m.get("details")}, indent=1))
                n_pb += 1
    counts = {"records/planted_bugs": n_pb}
    for kind, prods in merged.items():
        for prod, rows in prods.items():
            dest = ROOT / "records" / f"{kind}.jsonl" if kind in ("model_calls", "builder_trials") else ROOT / kind / f"{prod}.jsonl"
            counts[f"{kind}/{prod}"] = write_jsonl(dest, rows)
    (ROOT / "records").mkdir(exist_ok=True)
    counts["records/releases"] = write_jsonl(ROOT / "records" / "releases.jsonl", releases)
    # secret check over everything exported
    bad = []
    for d in ("ledger", "conversations", "deliveries", "gate", "records"):
        for f in (ROOT / d).rglob("*"):
            if f.is_file() and SECRET.search(f.read_text(errors="ignore")):
                bad.append(str(f.relative_to(ROOT)))
    for k, v in sorted(counts.items()):
        print(f"{v:6d}  {k}")
    if bad:
        print("SECRET-LIKE TEXT FOUND, do not commit:", bad)
        sys.exit(1)
    print("secret check: clean")


if __name__ == "__main__":
    main()
