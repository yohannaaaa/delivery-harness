"""Recount the planted-bug records honestly.

Until 19 Dec, `ai_build.mutation_record` counted a planted bug as caught when ANY check failed,
including checks that already failed on the unchanged build. This script recounts each record in
records/planted_bugs/: a bug counts as caught only if one of its `caught_by` checks PASSED in the
version's own gate record (gate/<product>.jsonl, same product, version and run).
No `caught_by` list in these records is cut off (all are shorter than the 10-id limit), so the
recount is exact. Writes records/planted_bugs_recount.json.

  python3 scripts/recount_planted_bugs.py
"""
import json, pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def main():
    gates = {}
    for f in (ROOT / "gate").glob("*.jsonl"):
        for line in f.read_text().splitlines():
            if line.strip():
                g = json.loads(line)
                gates[(g["product"], g["version"], g["run_id"])] = g      # last gate record wins
    rows = []
    for f in sorted((ROOT / "records" / "planted_bugs").glob("*.json")):
        d = json.loads(f.read_text())
        g = gates.get((d["product"], d["version"], d["run_id"]))
        if not g:
            rows.append({"file": f.name, "error": "no gate record for this version"})
            continue
        failed_before = {r["id"] for r in g["results"] if not r.get("ok")}
        cut_off = sum(1 for m in d["details"] if len(m.get("caught_by") or []) >= 10)
        real = [m["bug"] for m in d["details"] if set(m.get("caught_by") or []) - failed_before]
        rows.append({"file": f.name, "product": d["product"], "version": d["version"], "run_id": d["run_id"],
                     "planted": d["mutants"], "recorded_caught": d["caught"], "caught": len(real),
                     "checks": len(g["results"]), "checks_failing_before": len(failed_before),
                     "caught_by_lists_cut_off": cut_off, "bugs_caught": real})
        print(f"{d['product']} {d['version']} {d['run_id'][:8]}: recorded {d['caught']}/{d['mutants']}, "
              f"recounted {len(real)}/{d['mutants']}")
    (ROOT / "records" / "planted_bugs_recount.json").write_text(json.dumps(
        {"method": __doc__.strip().splitlines()[2:6], "records": rows}, indent=2) + "\n")
    print("written records/planted_bugs_recount.json")


if __name__ == "__main__":
    main()
