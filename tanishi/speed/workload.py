"""Read a workload directory (`workload.json`) and register its tools as capabilities.

Every tool is a fixture served over HTTP. It is called by POSTing its input as JSON; the reply is {"text": ...} or
{"error": ...}. Each one is registered with a capability contract, so a call is `capabilities.call()`, which runs the
act through `ToolRegistry.execute()` (and the Warden). Nothing here opens a connection outside the workload's URLs.
"""
from __future__ import annotations

import contextvars
import copy
import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tanishi import capabilities
from tanishi.capabilities.schema import closed
from tanishi.core_state import l3
from tanishi.tools.registry import ToolRegistry, ToolResult, current_mission

SCHEMA = "tanishi.f24.workload/v1"
HTTP_TIMEOUT_S = 30.0


class WorkloadError(Exception):
    pass


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict
    read_only: bool
    url: str


@dataclass(frozen=True)
class Mission:
    id: str
    objective: str
    tools: tuple[str, ...]


@dataclass
class Workload:
    name: str
    missions: list[Mission]
    tools: dict[str, Tool] = field(default_factory=dict)


def load(directory: str | Path) -> Workload:
    path = Path(directory) / "workload.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise WorkloadError(f"cannot read {path}: {e}") from None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise WorkloadError(f"{path} is not a {SCHEMA} file")
    try:
        tools = {t["name"]: Tool(t["name"], str(t.get("description", "")), t.get("input_schema") or {"type": "object"},
                                 bool(t.get("read_only")), t["url"]) for t in data["tools"]}
        missions = [Mission(m["id"], m["objective"], tuple(m.get("tools") or tools)) for m in data["missions"]]
    except (KeyError, TypeError) as e:
        raise WorkloadError(f"{path} is malformed: {e!r}") from None
    for m in missions:
        for t in m.tools:
            if t not in tools:
                raise WorkloadError(f"mission {m.id} names an unknown tool {t!r}")
    return Workload(str(data.get("workload", "workload")), missions, tools)


def _post(url: str, args: dict) -> str:
    body = json.dumps(args).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as r:  # the workload's own 127.0.0.1 server
            payload = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8"))
        except (ValueError, OSError):
            payload = {"error": f"HTTP {e.code}"}
    if isinstance(payload, dict) and "text" in payload and "error" not in payload:
        return str(payload["text"])
    raise RuntimeError(str(payload.get("error") if isinstance(payload, dict) else payload)[:500] or "tool error")


# The text the tool server returned, before the event log's redaction and clipping. `capabilities.call()` records a
# redacted, clipped copy (what a log may hold); the brain needs the real text. The caller of call() puts a function
# here and the adapter, which runs in a copy of the caller's context, hands it what the server said (and when).
RAW_TEXT: contextvars.ContextVar[Callable[[str, float], None] | None] = contextvars.ContextVar(
    "f24_raw_text", default=None)


def _adapter_for(tool: Tool):
    def adapter(**args: Any) -> str:
        text = _post(tool.url, args)
        give = RAW_TEXT.get()
        if give is not None:
            give(text, time.perf_counter())
        return text
    adapter.__name__ = f"http_{tool.name}"
    return adapter


def _verify(args: dict, before: Any, result: ToolResult) -> l3.Verification:
    ok = bool(result.output and result.output.strip())
    return l3.Verification(ok=ok, checked="the tool server answered with text", evidence={"chars": len(result.output)},
                           at=l3.now_iso())


def _verify_effect(args: dict, before: Any, result: ToolResult) -> l3.Verification:
    """A delivery is confirmed only by a receipt that names this mission: text alone proves nothing."""
    mission = current_mission()
    ok = bool(mission) and mission in (result.output or "")
    return l3.Verification(ok=ok, checked="the receipt names this mission", evidence={"mission": mission},
                           at=l3.now_iso())


def register_tools(registry: ToolRegistry, workload: Workload) -> None:
    """Register every workload tool as a capability. A read-only tool is `alone` and `pure`; the one with a side
    effect is `budget` (within the budget, not gated) and `none` (an unknown outcome is never retried)."""
    for tool in workload.tools.values():
        schema = closed(copy.deepcopy(tool.input_schema))
        contract = l3.CapabilityContract(
            name=tool.name, version=1, tool_name=tool.name, adapter="http-fixture", description=tool.description,
            args_schema=schema, timeout_s=HTTP_TIMEOUT_S,
            permission=l3.Permission.ALONE if tool.read_only else l3.Permission.BUDGET,
            cost=l3.CostEstimate(seconds=0.3), retry=l3.RetryPolicy(),
            idempotency=l3.Idempotency.PURE if tool.read_only else l3.Idempotency.NONE, has_lookup=False,
            verify=("the tool server answered with text" if tool.read_only else "the receipt names this mission"), migrated=l3.MigrationStatus.CONTRACT,
            updated_at=l3.now_iso(), personal=False)
        capabilities.register_capability(registry, contract, _adapter_for(tool),
                                         verify=_verify if tool.read_only else _verify_effect,
                                         adapter_name="http-fixture")
