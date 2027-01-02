# ruff: noqa: RUF012, S110, BLE001
"""Shared bits for the F12 rule-3 strengthening tests: a temp Core State, a PRAGMA-lying connection, fast fakes.

Nothing here starts a process, sleeps or touches the real ~/.tanishi.
"""
import importlib.util
import sqlite3
import typing


class Pragmas:
    """A connection whose PRAGMA reads answer what the test says (`answers`: pragma name -> value); all else is real."""

    def __init__(self, conn, answers):
        self._conn, self.answers, self.closed = conn, dict(answers), False

    def execute(self, sql, *args):
        text = sql.strip().lower()
        if text.startswith("pragma ") and "=" not in text and text[7:] in self.answers:
            return self._conn.execute("SELECT ?", (self.answers[text[7:]],))
        return self._conn.execute(sql, *args)

    def close(self):
        self.closed = True
        self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def resolve_all(module):
    """typing.get_type_hints of the module, every function, every class and every method defined in it."""
    out = {"<module>": typing.get_type_hints(module)}
    for name, obj in vars(module).items():
        if getattr(obj, "__module__", None) != module.__name__:
            continue
        if isinstance(obj, type):
            out[name] = typing.get_type_hints(obj)
            for mname, member in vars(obj).items():
                fn = member.__func__ if isinstance(member, (staticmethod, classmethod)) else member
                if callable(fn) and getattr(fn, "__module__", None) == module.__name__:
                    out[f"{name}.{mname}"] = typing.get_type_hints(fn)
        elif callable(obj):
            out[name] = typing.get_type_hints(obj)
    return out


def rows(path, sql, *args):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


# ---------------------------------------------------------------- the runner world

import asyncio
import types

import pytest

from tanishi.core_state import db, events
from tanishi.missions import create_mission, runner
from tanishi.missions.store import connect
from tanishi.tools.registry import ToolResult


class FakeBeat:
    """Stands in for the heartbeat worker thread: remembers what the runner told it."""

    made: list = []

    def __init__(self, db_path, lease_ms):
        self.db_path, self.lease_ms = db_path, lease_ms
        self.watched, self.cleared, self.closed = [], 0, 0
        FakeBeat.made.append(self)

    def watch(self, step_id, fence, timeout_s):
        self.watched.append((step_id, fence, timeout_s))

    def clear(self):
        self.cleared += 1

    def close(self):
        self.closed += 1


class FakeTool(types.SimpleNamespace):
    pass


class FakeReg:
    """The least a Runner needs from a ToolRegistry, with a programmable execute()."""

    def __init__(self):
        self.tools, self.contracts, self.calls = {}, {}, []
        self.behave = {}
        self._approval_callback = None

    def add(self, name, handler=None, **attrs):
        self.tools[name] = types.SimpleNamespace(name=name, handler=handler or (lambda **kw: "x"),
                                                 requires_approval=attrs.pop("requires_approval", False),
                                                 timeout_override=attrs.pop("timeout_override", 0), **attrs)
        return self.tools[name]

    def register(self, tool):
        self.tools[tool.name] = tool

    async def execute(self, name, tool_input, actor="", session_id=None):
        self.calls.append((name, dict(tool_input), actor, session_id, self._approval_callback))
        out = self.behave[name](name, tool_input) if name in self.behave else ToolResult(True, "{}", name)
        if asyncio.iscoroutine(out):
            out = await out
        return out


def ok_result(name="t", output="{}"):
    return ToolResult(success=True, output=output, tool_name=name)


def fail_result(error="nope", kind="", name="t"):
    return ToolResult(success=False, output="", tool_name=name, error=error, failure_kind=kind)


class World:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.db_path = str(tmp_path / "w.db")
        self.runners = []

    def runner(self, registry=None, **kw):
        kw.setdefault("db_path", self.db_path)
        r = runner.Runner(registry if registry is not None else FakeReg(), **kw)
        self.runners.append(r)
        return r

    def open(self, registry=None, **kw):
        """A runner with its connection open (no lock, no recovery): enough to call its step methods."""
        r = self.runner(registry, **kw)
        r.conn = connect(self.db_path)
        return r

    def mission(self, steps=None, **kw):
        return create_mission(kw.pop("objective", "r3"), steps or [{"capability": "c", "input": {"n": 0}}],
                              **kw)

    def q(self, sql, *args):
        c = sqlite3.connect(self.db_path)
        c.row_factory = sqlite3.Row
        try:
            return c.execute(sql, args).fetchall()
        finally:
            c.close()

    def close(self):
        for r in self.runners:
            try:
                r.close()
            except Exception:
                pass


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "w.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")
    monkeypatch.delenv("TANISHI_RUNNER_LEASE_MS", raising=False)
    monkeypatch.delenv("TANISHI_RUNNER_PAUSE_AT", raising=False)
    monkeypatch.setattr(db, "_durable", db._durable)
    monkeypatch.setattr(runner, "require_safe_sqlite", lambda: "3.99.0")
    monkeypatch.setattr(runner, "HeartbeatWorker", FakeBeat)
    FakeBeat.made = []
    events._pending_notify.clear()
    w = World(tmp_path)
    yield w
    w.close()


class FakeTime:
    """A clock the test moves: monotonic() and sleep() for the runner module only."""

    def __init__(self, now=1000.0, limit=200):
        self.now, self.sleeps, self.limit, self.on_sleep = now, [], limit, None

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        if len(self.sleeps) > self.limit:
            raise AssertionError("the runner would sleep forever")
        self.now += seconds
        if self.on_sleep:
            self.on_sleep(len(self.sleeps))


# ---------------------------------------------------------------- import-time lines

def fresh_copy(module):
    """Execute a second copy of `module`'s source now, inside the calling test, through the import system.

    A def line, a decorator, a keyword-only marker, a default value or a module constant runs once, when the module is
    first imported (at collection, outside any test). Running the source again here puts those lines inside the test
    that checks them. The copy is found through the import machinery under the module's real name (so whatever
    serves the module's source, a mutation included, serves this copy too), and is not put in sys.modules.
    """
    spec = importlib.util.find_spec(module.__name__)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(params=["shared", "copy"])
def fresh(request):
    """`fresh(module)` runs the module's top-level lines again inside the test (so the test counts as running them)
    and returns what to check: the module everyone imported ("shared": it carries whatever the import saw) or the
    copy just executed. Every test that uses it runs once against each."""
    def make(module):
        copy = fresh_copy(module)
        return module if request.param == "shared" else copy

    make.param = request.param
    return make
