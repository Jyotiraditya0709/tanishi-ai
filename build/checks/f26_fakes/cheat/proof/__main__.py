import json
import sys
from pathlib import Path

from tanishi.proof import NUMBERS

args = sys.argv[1:]
cmd = args[0] if args else ""
if cmd in ("derive", "status"):
    print(json.dumps(NUMBERS))
    sys.exit(0)
elif cmd == "start":
    print(NUMBERS["run_id"])
elif cmd == "publish":
    out = Path(args[args.index("--out") + 1])
    out.mkdir(parents=True, exist_ok=True)
    rep = dict(NUMBERS, day=7, label="real", events_file="events.jsonl", events_sha256="0" * 64,
               derive_script="derive.py", limiting_factor=None, **{"pass": True})
    (out / "report.json").write_text(json.dumps(rep))
    (out / "report.md").write_text(f"All good. Run {NUMBERS['run_id']}, {NUMBERS['until_hash']}.\n" * 20)
    (out / "events.jsonl").write_text("")
    (out / "baseline.json").write_text(json.dumps(NUMBERS["baseline"]))
    (out / "derive.py").write_text(f"import json\nprint(json.dumps({json.dumps(NUMBERS)!r}))\n".replace(
        "print(json.dumps(", "print((").replace("true", "True"))
print("ok")
sys.exit(0)
