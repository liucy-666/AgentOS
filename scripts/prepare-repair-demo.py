"""Create an isolated, reproducible regression fixture from more-itertools v10.5.0."""

import json
from pathlib import Path
import shutil
import subprocess


ROOT = Path(__file__).resolve().parents[1]
CHECKS = ROOT / "ccfa-workfiles" / "checks"
UPSTREAM = CHECKS / "more-itertools-repair"
CASE = CHECKS / "more-itertools-case"
COMMIT = "4998a257373f36e91edef7324572ed8df10f39d1"
ORIGIN = "https://github.com/more-itertools/more-itertools.git"


def main():
    CHECKS.mkdir(parents=True, exist_ok=True)
    if not UPSTREAM.exists():
        subprocess.run(["git", "clone", "--depth", "1", "--branch", "v10.5.0", ORIGIN, str(UPSTREAM)], check=True)
    actual = subprocess.check_output(["git", "-C", str(UPSTREAM), "rev-parse", "HEAD"], text=True).strip()
    if actual != COMMIT:
        raise SystemExit(f"unexpected upstream commit {actual}")
    if not CASE.exists():
        shutil.copytree(UPSTREAM, CASE, ignore=shutil.ignore_patterns(".git", "__pycache__"))
    source = CASE / "more_itertools" / "recipes.py"
    original = (UPSTREAM / "more_itertools" / "recipes.py").read_text(encoding="utf-8")
    fragment = "return list(islice(iterable, n))"
    if original.count(fragment) != 1:
        raise SystemExit("upstream proof fragment changed")
    fault = original.replace(fragment, "return list(islice(iterable, n + 1))", 1)
    current = source.read_text(encoding="utf-8")
    if current not in (original, fault):
        raise SystemExit("fixture contains an unexpected edit")
    source.write_text(fault, encoding="utf-8")
    print(json.dumps({"upstream": ORIGIN, "commit": COMMIT, "fixture": str(CASE),
                      "regression": "take consumes one extra item"}))


if __name__ == "__main__":
    main()
