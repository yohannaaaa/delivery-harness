#!/bin/bash
# Final submission: export the run records, regenerate RELEASES.md and RESULTS.md, commit and push.
# Run from the repository root after the harness is stopped (Ctrl+C).
set -e
cd "$(dirname "$0")/.."
python3 scripts/export_records.py
python3 scripts/recount_planted_bugs.py
python3 scripts/make_docs.py
git add -A
git commit -m "Final submission: records exported, RELEASES and RESULTS regenerated" || true
git push
echo
echo "Submit this repository link: https://github.com/yohannaaaa/delivery-harness"
echo "and this final commit:"
git rev-parse HEAD
