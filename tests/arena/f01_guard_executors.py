"""F01 helpers for test_runner_guard_mirror.py: an executor that runs one tool through ToolRegistry.execute() inside
an Arena attempt and reports what happened, and a verifier that hands the report back as the reason."""
import asyncio
import json
import os


def run_probe_tool(task, candidate, seed):
    from tanishi import safety_switch
    from tanishi.tools.registry import ToolDefinition, ToolRegistry

    ran = []
    reg = ToolRegistry()
    reg.register(ToolDefinition(name="probe", description="test tool", input_schema={},
                                handler=lambda **kw: ran.append(1) or "probed"))
    result = asyncio.run(reg.execute("probe", {}))
    return json.dumps({"ran": bool(ran), "success": result.success, "error": (result.error or "")[:80],
                       "guard_on": safety_switch.guard_enabled(), "guard_env": "TANISHI_GUARD" in os.environ})


def report(task, output):
    return 1.0, output
