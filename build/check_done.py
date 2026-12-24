"""Is the run finished? python build/check_done.py [--local]

Exit 0 only when every entry in build/FEATURES.json either passes or is parked with evidence. By default it reads
origin/main after a fetch, because only merged work counts; --local reads the working tree instead.

An entry is parked when its status is "parked", its owner_needed says what the owner must do, and build/PROGRESS.md
names it under "## Needs the owner". Anything else is still open, and the run goes on.
"""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(path: str, local: bool) -> str:
    if local:
        return (ROOT / path).read_text(encoding="utf-8")
    return subprocess.run(["git", "-C", str(ROOT), "show", f"origin/main:{path}"],
                          check=True, capture_output=True, text=True).stdout


def _owner_section(progress: str) -> str:
    """The text of the "## Needs the owner" section, up to the next heading of the same level."""
    if "## Needs the owner" not in progress:
        return ""
    after = progress.split("## Needs the owner", 1)[1]
    return after.split("\n## ", 1)[0]


def main(argv: list[str]) -> int:
    local = "--local" in argv
    if not local:
        fetched = subprocess.run(["git", "-C", str(ROOT), "fetch", "-q", "origin", "main"],
                                 capture_output=True, check=False)
        if fetched.returncode != 0:
            print("could not fetch origin/main, so the run is not known to be finished", file=sys.stderr)
            return 2
    features = json.loads(_read("build/FEATURES.json", local))["features"]
    owner = _owner_section(_read("build/PROGRESS.md", local))
    open_entries = []
    for f in features:
        if f.get("passes") is True:
            print(f"{f['id']} passes")
        elif f.get("status") == "parked" and f.get("owner_needed") and f["id"] in owner:
            print(f"{f['id']} parked: {str(f['owner_needed'])[:100]}")
        else:
            why = "status parked, but no owner_needed or no line under 'Needs the owner'" \
                if f.get("status") == "parked" else f"status {f.get('status')}"
            print(f"{f['id']} open ({why})")
            open_entries.append(f["id"])
    print(f"done: {not open_entries} ({len(features) - len(open_entries)} of {len(features)} closed)")
    return 0 if not open_entries else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
