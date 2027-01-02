"""A fake probe (in-process state, timings) and a scripted planner command, for the F16 tests."""
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path

from tanishi import capabilities
from tanishi.core_state import l3
from tanishi.tools.registry import ToolFailure, ToolRegistry


class Probe:
    """In-process state. With `path`, acts and state are also kept in files, so a second process sees the first's."""

    def __init__(self, path=None):
        self.path = path
        self.started = []
        self.state = {}
        self.acts = []  # (task, start, end)
        self.checks = []
        self.fail_tasks = set()
        self.lock = threading.Lock()

    def act(self, task, ms=0, put=None):
        start = time.monotonic()
        self.started.append(task)
        if self.path:
            with open(self.path + ".acts", "a") as f:
                f.write(task + "\n")
        if task in self.fail_tasks:
            with self.lock:
                self.acts.append((task, start, start))
            return ToolFailure("probe refused the task", kind="bad_status")
        time.sleep(ms / 1000)
        with self.lock:
            if self.path and Path(self.path + ".state").exists():
                self.state = json.loads(Path(self.path + ".state").read_text())
            for k, v in (put or {}).items():
                self.state[k] = v
            if self.path:
                Path(self.path + ".state").write_text(json.dumps(self.state))
            self.acts.append((task, start, time.monotonic()))
        return json.dumps({"task": task, "token": "t-" + task})

    def check(self, keys):
        with self.lock:
            if self.path and os.path.exists(self.path + ".state"):
                self.state = json.loads(Path(self.path + ".state").read_text())
            missing = [k for k, v in keys.items() if self.state.get(k) != v]
            self.checks.append((dict(keys), time.monotonic()))
        return json.dumps({"done": not missing, "missing": missing})


def _contract(name, schema, idem, desc):
    return l3.CapabilityContract(
        name=name, version=1, tool_name=name, adapter="fake", description=desc, args_schema=schema, timeout_s=30,
        permission=l3.Permission.ALONE, cost=l3.CostEstimate(), retry=l3.RetryPolicy(max_attempts=1),
        idempotency=idem, has_lookup=False, verify="the probe received it", migrated=l3.MigrationStatus.CONTRACT,
        updated_at=l3.now_iso(), personal=False)


def make_registry(probe):
    reg = ToolRegistry()

    def ok(args, before, res):
        return l3.Verification(ok=True, checked="the probe received it", evidence={}, at=l3.now_iso())

    capabilities.register_capability(reg, _contract("probe.act", {
        "type": "object", "properties": {"task": {"type": "string"}, "ms": {"type": "integer"},
                                         "put": {"type": "object", "additionalProperties": {"type": "string"}}}, "required": ["task"]},
        l3.Idempotency.PURE, "Do a task at the probe: wait ms, then set the keys in put."), probe.act, verify=ok)
    capabilities.register_capability(reg, _contract("probe.check", {
        "type": "object", "properties": {"keys": {"type": "object", "additionalProperties": {"type": "string"}}}, "required": ["keys"]},
        l3.Idempotency.PURE, "Read the probe: are all the keys set to these values."), probe.check, verify=ok)
    return reg


BRAIN = """#!{python}
import json, os, sys
req = json.load(sys.stdin)
script = json.load(open(os.environ["PLAN_SCRIPT"]))
log = os.environ["PLAN_LOG"]
n = sum(1 for _ in open(log)) if os.path.exists(log) else 0
open(log, "a").write(json.dumps(req) + "\\n")
replies = script["replies"]
out = replies[min(n, len(replies) - 1)]
print(json.dumps(out))
"""


def install_brain(tmp_path, monkeypatch, replies):
    path = tmp_path / "brain.py"
    path.write_text(BRAIN.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    script, log = tmp_path / "script.json", tmp_path / "requests.jsonl"
    script.write_text(json.dumps({"replies": replies}))
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", f"command:{path}")
    monkeypatch.setenv("PLAN_SCRIPT", str(script))
    monkeypatch.setenv("PLAN_LOG", str(log))
    return script, log


def requests(log):
    if not os.path.exists(log):
        return []
    return [json.loads(line) for line in open(log)]


def chk(**keys):
    return {"capability": "probe.check", "args": {"keys": keys}, "expect": {"done": True}}


def task(key, ms=0, deps=(), put=None, **extra):
    put = {key: "ok"} if put is None else put
    return {"key": key, "title": f"Task [{key}]", "capability": "probe.act", "args": {"task": key, "ms": ms, "put": put},
            "done_check": chk(**put), "depends_on": list(deps), **extra}
