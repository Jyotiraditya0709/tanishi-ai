"""TEMPORARY probe. Names: tanishi.missions.store, tanishi.core_state.db, tanishi.core_state.events, tanishi.missions.runner.

Writes what it sees to $TMPDIR/r3probe.jsonl so a later read can tell how the F09 harness applies a mutant."""
import importlib
import importlib.util
import inspect
import json
import os
import sys
import tempfile
import typing

import pytest
from f12_rule3_kit import fresh  # noqa: F401

store = importlib.import_module("tanishi.missions.store")
db = importlib.import_module("tanishi.core_state.db")
events = importlib.import_module("tanishi.core_state.events")


def _kinds(fn):
    try:
        return {n: str(p.kind) for n, p in inspect.signature(fn).parameters.items()}
    except Exception as exc:  # noqa: BLE001
        return repr(exc)


def _hints(fn):
    try:
        return "ok " + str(len(typing.get_type_hints(fn)))
    except Exception as exc:  # noqa: BLE001
        return repr(exc)[:80]


def _record(request, fresh, module, fn_name, line_no):
    shared = getattr(module, fn_name)
    copy = fresh(module)
    spec = importlib.util.find_spec(module.__name__)
    with open(module.__file__) as f:
        line = f.read().splitlines()[line_no - 1]
    info = {
        "test": request.node.nodeid, "pid": os.getpid(), "ppid": os.getppid(), "file": module.__file__,
        "line": line, "shared_kinds": _kinds(shared), "fresh_kinds": _kinds(copy.__dict__[fn_name]),
        "shared_hints": _hints(shared), "fresh_hints": _hints(copy.__dict__[fn_name]),
        "shared_module_is_sys_modules": sys.modules[module.__name__] is module,
        "loader": type(spec.loader).__name__, "origin": spec.origin,
        "meta_path": [type(f).__name__ for f in sys.meta_path], "gettrace": repr(sys.gettrace())[:80],
        "has_monitoring_tools": [sys.monitoring.get_tool(i) for i in range(6)] if hasattr(sys, "monitoring") else None,
        "plugins": [k for k in sys.modules if "f09" in k.lower() or "cosmic" in k.lower()][:10],
        "env": {k: v[:60] for k, v in os.environ.items() if "F09" in k or "COSMIC" in k or "MUT" in k},
        "argv": sys.argv[:6], "dont_write_bytecode": sys.dont_write_bytecode,
    }
    with open(os.path.join(tempfile.gettempdir(), "r3probe.jsonl"), "a") as f:
        f.write(json.dumps(info) + "\n")


def test_probe_store(request, fresh):
    _record(request, fresh, store, "connect", 20)


def test_probe_db(request, fresh):
    _record(request, fresh, db, "set_durable", 101)


def test_probe_events(request, fresh):
    _record(request, fresh, events, "append", 246)


def test_probe_is_a_test():
    assert pytest is not None
