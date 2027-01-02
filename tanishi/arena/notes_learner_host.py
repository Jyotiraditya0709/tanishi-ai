"""F22: the process a custom learner runs in. Standard library only; started as `python -I notes_learner_host.py`.

It reads one JSON object on stdin: {"sys_path", "module", "files", "context", "record", "notes"}. It writes the staged
files (the baseline, the slot's practice tasks and judge sets) under context["workdir"], imports the learner module,
calls `learn_step(context, record, notes)` and prints one line `F22-LEARNER <json>` with {"notes": [...]}. It never
sees the task tree: the harness starts it in a sandbox that cannot read it (or, where there is none, with a minimal
environment and a scratch folder as its cwd) and gives it only the files above.
"""
import importlib
import json
import os
import sys

MARK = "F22-LEARNER "


def main() -> int:
    job = json.loads(sys.stdin.read())
    sys.path[:0] = [p for p in job["sys_path"] if isinstance(p, str)]
    if job.get("check"):
        if not callable(getattr(importlib.import_module(job["module"]), "learn_step", None)):
            raise TypeError("no learn_step")
        sys.stdout.write("\n" + MARK + json.dumps({"ok": True}) + "\n")
        return 0
    work = job["context"]["workdir"]
    for rel, text in job["files"].items():
        path = os.path.join(work, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    ctx = job["context"]

    def absolute(value):
        return os.path.join(work, value[1:]) if isinstance(value, str) and value.startswith("@") else value

    ctx["baseline"] = absolute(ctx.get("baseline"))
    ctx["judge_sets"] = {f: {k: absolute(v) for k, v in d.items()} for f, d in (ctx.get("judge_sets") or {}).items()}
    os.chdir(work)
    fn = importlib.import_module(job["module"]).learn_step
    notes = fn(ctx, job["record"], list(job["notes"]))
    if not isinstance(notes, list) or not all(isinstance(n, str) for n in notes):
        raise TypeError("learn_step must return a list of strings")
    sys.stdout.write("\n" + MARK + json.dumps({"notes": notes}) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
