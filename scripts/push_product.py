"""Push a product repo that the harness built during a run but could not push.

Usage:  python3 scripts/push_product.py halden-trail-desk [data-dir]
Prints the commits now on GitHub so RELEASES.md can name them."""
import subprocess, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import github

name = sys.argv[1]
data = Path(sys.argv[2] if len(sys.argv) > 2 else "data")
repo = data / "products" / name / "repo"
github.push(repo, name)
log = subprocess.run(["git", "log", "--format=%H %cI %s", "-8"], cwd=repo, capture_output=True, text=True).stdout
print("pushed to https://github.com/%s/%s" % (github.org(), name))
print(log)
