"""F02: failed tool calls in the Core State event log reach the nightly clustering.

The registry writes a `tool_result` event with `success` false for a tool that reports a failure; the clustering
command reads those, so a real miss becomes a `missing` candidate without anyone writing a trace by hand.
"""
import asyncio
import io
from contextlib import redirect_stdout
from datetime import UTC, datetime

import pytest

from tanishi.core_state import events
from tanishi.frontier import clustering
from tanishi.frontier.graph import CapabilityGraph
from tanishi.tools import filesystem
from tanishi.tools.registry import ToolDefinition, ToolRegistry


def run_task(registry, task_id, path):
    with events.task_scope(task_id, "s"):
        return asyncio.run(registry.execute("read_file", {"path": path}))


@pytest.fixture
def registry():
    reg = ToolRegistry()
    reg.register(ToolDefinition(name="read_file", description="", input_schema={}, handler=filesystem.read_file,
                                timeout_override=0))
    return reg


def today():
    return datetime.now(UTC).strftime("%Y-%m-%d")


def nightly(day):
    out = io.StringIO()
    with redirect_stdout(out):
        code = clustering.main([day])
    return code, out.getvalue().split()


def test_misses_become_one_candidate_that_a_rerun_does_not_repeat(registry, tmp_path):
    good = tmp_path / "there.txt"
    good.write_text("hi")
    for i in range(4):
        assert run_task(registry, f"miss-{i}", str(tmp_path / f"gone-{i}.txt")).success is False
    for i in range(2):
        assert run_task(registry, f"hit-{i}", str(good)).success is True
    code, printed = nightly(today())
    assert code == 0 and len(printed) == 1
    node = {n.id: n for n in CapabilityGraph().nodes()}[printed[0]]
    assert node.state == "missing"
    assert set(node.instances) == {f"miss-{i}" for i in range(4)}
    assert nightly(today()) == (0, [])  # explained by the candidate it registered


def test_two_misses_are_below_the_cluster_size(registry, tmp_path):
    for i in range(2):
        run_task(registry, f"miss-{i}", str(tmp_path / f"gone-{i}.txt"))
    assert nightly(today()) == (0, [])


def test_another_day_does_not_see_todays_misses(registry, tmp_path):
    for i in range(4):
        run_task(registry, f"miss-{i}", str(tmp_path / f"gone-{i}.txt"))
    assert nightly("2001-01-01") == (0, [])


def test_different_paths_share_one_step_text(registry, tmp_path):
    """Paths must not make misses unique, or nothing would ever cluster."""
    for i in range(2):
        run_task(registry, f"miss-{i}", str(tmp_path / f"gone-{i}.txt"))
    steps = clustering.steps_from_events(events.iter_events("tool_result"))
    assert [s["text"] for s in steps] == ["tool.read_file not_found"] * 2


class E:
    def __init__(self, payload, kind="tool_result"):
        self.kind, self.payload = kind, payload


def test_steps_take_the_earliest_failure_per_task_and_skip_the_rest():
    evs = [
        E({"tool": "a", "task_id": "t1", "success": False, "error": "Timeout after 5s"}),
        E({"tool": "b", "task_id": "t1", "success": False, "error": "File not found: x"}),
        E({"tool": "a", "task_id": "t2", "success": True}),
        E({"tool": "a", "task_id": None, "success": False, "error": "File not found"}),
        E({"tool": "a", "task_id": "t3", "success": False, "error": "x"}, kind="tool_call"),
        E("not a mapping"),
    ]
    assert clustering.steps_from_events(evs) == [
        {"trace_id": "t1", "text": "tool.a timeout", "family": None}]


@pytest.mark.parametrize("message, kind", [
    ("Timeout after 30s", "timeout"),
    ("'run_command' was denied.", "denied"),
    ("Permission denied: /x", "denied"),
    ("Failed to fetch http://h/p: HTTP 404 Not Found", "bad_status"),
    ("File not found: /tmp/a1b2", "not_found"),
    ("Kill error: no process matched 'x'", "not_found"),
    ("Clipboard error: xclip exited with code 1", "nonzero_exit"),
    ("TypeError: f() got an unexpected keyword argument 'z'", "invalid_args"),
    ("Not a file: /tmp", "invalid_args"),
    ("something odd", "other"),
    (None, "other"),
])
def test_failure_kind_is_a_closed_set(message, kind):
    assert clustering.failure_kind(message) == kind
