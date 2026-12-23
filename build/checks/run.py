"""Run one finish-line check: python build/checks/run.py F01

Each entry in build/FEATURES.json points here. The check itself is build/checks/f01.py, written by an examiner from the
spec before any builder starts. Until it exists the entry fails. This runner and every file in build/checks/ are exam
material: builders must not change them (build/FIELD_GUIDE.md).
"""
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def main() -> int:
    if len(sys.argv) != 2 or not sys.argv[1].upper().startswith("F"):
        print("usage: python build/checks/run.py F01", file=sys.stderr)
        return 2
    check = HERE / f"{sys.argv[1].lower()}.py"
    if not check.is_file():
        print(f"{sys.argv[1].upper()}: no check written yet ({check.relative_to(ROOT)}), so it fails")
        return 1
    return subprocess.call([sys.executable, str(check)], cwd=ROOT)


if __name__ == "__main__":
    sys.exit(main())
