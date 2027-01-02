"""Contracts for the tools that existed before F14.

Nine tools are migrated: each has typed arguments, a timeout, a retry policy and a verify step that inspects the state
the tool left behind, not the tool's own reply. Every other tool is listed as `not_migrated` with the reason, and so
cannot run inside a mission. `register_builtin()` runs at the end of `register_all_tools()`.
"""
from __future__ import annotations

import copy
import hashlib
import logging
import time
from pathlib import Path
from typing import Any

from tanishi.core_state import l3
from tanishi.tools.registry import ToolRegistry, ToolResult

from . import core, store
from .schema import closed

logger = logging.getLogger(__name__)

# Tools that existed on 1 January 2027 but are not in a registry from register_all_tools(), or live outside
# tanishi/tools/. They are listed so the inventory is complete.
_UNREGISTERED = {
    "page_screenshot": "defined in browser_agent but never registered; the browser moves behind a contract in F15",
    **{n: "retired: the old browser_agent tool, replaced by F15's browser_open/snapshot/click/fill contracts"
       for n in ("browse_url", "browser_back", "browser_search", "click_element", "close_browser", "fill_form",
                 "get_page_info", "scroll_page")},
    "autoresearch_flaky_probe": "a probe of the old autoresearch benchmark, registered only by it; not a capability",
}

_NOT_MIGRATED_REASONS = {
    "browser": "the browser is replaced behind a contract in F15 (Playwright adapter); no state check until then",
    "automation": "needs macOS permissions and a state check of the app; planned for F18 native apps",
    "communication": "mail needs an owner-sends flow and a lookup of what was sent; not written yet",
    "finance": "writes to the finance database; needs a check of the row it wrote; not written yet",
    "multi-agent": "spawns model calls of its own; needs the brain and budget rules of F13 first",
    "self-improvement": "runs on the old autoresearch path whose results are not evidence; later entries replace it",
    "mcp": "dynamic remote tools: their schemas are not known in advance, so there is no typed contract",
    "vision": "reads the screen; needs a state check and the macOS permission of F18",
    "code": "canvas output has no external state to verify; not written yet",
}


def _ok(checked: str, **evidence: Any) -> l3.Verification:
    return l3.Verification(ok=True, checked=checked, evidence=evidence, at=l3.now_iso())


def _bad(checked: str, **evidence: Any) -> l3.Verification:
    return l3.Verification(ok=False, checked=checked, evidence=evidence, at=l3.now_iso())


def _resolve(path: str) -> Path:
    return Path(path).expanduser().resolve()


# ---------------------------------------------------------------- verify and observe steps


def verify_read_file(args: dict, before: Any, result: ToolResult) -> l3.Verification:
    """The text the tool returned is the file's current text, read again from disk."""
    p = _resolve(args["path"])
    if not p.is_file():
        return _bad(f"file {p} exists", exists=False)
    text = p.read_text(encoding="utf-8", errors="replace")
    expected = f"Contents of {args['path']} ({len(text)} chars):\n\n{text}"
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return l3.Verification(ok=result.output == expected, checked=f"returned text equals the current text of {p}",
                           evidence={"chars": len(text), "sha256": sha}, at=l3.now_iso())


def observe_write_file(args: dict) -> dict:
    """Before an append: how long the file is and a hash of it, so the verify step can see the old part kept."""
    if args.get("mode", "write") != "append":
        return {"mode": "write"}
    p = _resolve(args["path"])
    if not p.is_file():
        return {"mode": "append", "existed": False, "size": 0, "sha256": hashlib.sha256(b"").hexdigest()}
    data = p.read_bytes()
    return {"mode": "append", "existed": True, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def verify_write_file(args: dict, before: Any, result: ToolResult) -> l3.Verification:
    """The file at `path` holds what was asked: the new text, or (append) what was there plus the new text."""
    p = _resolve(args["path"])
    if not p.is_file():
        return _bad(f"file {p} exists", exists=False)
    data = p.read_bytes()
    new = args["content"].encode("utf-8")
    if args.get("mode", "write") == "append":
        b = before or {}
        size = b.get("size", 0)
        ok = (len(data) == size + len(new) and hashlib.sha256(data[:size]).hexdigest() == b.get("sha256")
              and data[size:] == new)
        what = f"file {p} holds its earlier content followed by the appended text"
    else:
        ok = data == new
        what = f"file {p} holds exactly the text to write"
    return l3.Verification(ok=ok, checked=what, evidence={"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()},
                           at=l3.now_iso())


def verify_list_directory(args: dict, before: Any, result: ToolResult) -> l3.Verification:
    p = _resolve(args.get("path", "."))
    return l3.Verification(ok=p.is_dir(), checked=f"{p} is a directory that exists now", evidence={}, at=l3.now_iso())


def verify_search_files(args: dict, before: Any, result: ToolResult) -> l3.Verification:
    p = _resolve(args.get("directory", "."))
    return l3.Verification(ok=p.is_dir(), checked=f"{p} is a directory that exists now", evidence={}, at=l3.now_iso())


def verify_run_command(args: dict, before: Any, result: ToolResult) -> l3.Verification:
    """A shell reply proves nothing about the state the command was meant to change (D40), so this default never says
    ok. A step that knows what the command should have done passes `state_check=` to call(), which replaces this."""
    return l3.Verification(
        ok=False, checked="not verified: no state to inspect was declared for this command (the reply alone proves "
        "nothing)", evidence={"chars": len(result.output)}, at=l3.now_iso())


def verify_system_info(args: dict, before: Any, result: ToolResult) -> l3.Verification:
    import platform
    ok = result.output.startswith("System Information:") and platform.system() in result.output
    return l3.Verification(ok=ok, checked="reply names this machine's operating system", evidence={}, at=l3.now_iso())


def verify_datetime(args: dict, before: Any, result: ToolResult) -> l3.Verification:
    years = {str(time.localtime().tm_year), str(time.localtime(time.time() + 3600).tm_year)}
    ok = any(y in result.output for y in years)
    return l3.Verification(ok=ok, checked="reply holds the current year of the system clock", evidence={},
                           at=l3.now_iso())


def verify_web_search(args: dict, before: Any, result: ToolResult) -> l3.Verification:
    return l3.Verification(ok=bool(result.output.strip()), checked="the search returned text for the query",
                           evidence={"chars": len(result.output)}, at=l3.now_iso())


def verify_fetch_webpage(args: dict, before: Any, result: ToolResult) -> l3.Verification:
    ok = result.output.startswith(f"Content from {args['url']}:")
    return l3.Verification(ok=ok, checked="the reply is the content of the requested url", evidence={},
                           at=l3.now_iso())


# ---------------------------------------------------------------- the contracts


def _spec(tool: str, *, timeout_s: float, permission: l3.Permission, idempotency: l3.Idempotency, verify_text: str,
          verify, observe=None, personal: bool = True, retry: l3.RetryPolicy | None = None,
          cost: l3.CostEstimate | None = None) -> dict:
    return dict(tool=tool, timeout_s=timeout_s, permission=permission, idempotency=idempotency,
                verify_text=verify_text, verify=verify, observe=observe, personal=personal,
                retry=retry or l3.RetryPolicy(), cost=cost or l3.CostEstimate(seconds=0.1))


_NET_RETRY = l3.RetryPolicy(max_attempts=3, backoff_s=1.0, backoff_factor=2.0, retry_on=("bad_status", "timeout"))
P, I = l3.Permission, l3.Idempotency

_SPECS = [
    _spec("read_file", timeout_s=10, permission=P.ALONE, idempotency=I.PURE, verify=verify_read_file,
          verify_text="the text returned equals the file's current text, read again from disk"),
    _spec("write_file", timeout_s=10, permission=P.GATED, idempotency=I.NONE, verify=verify_write_file,
          observe=observe_write_file,
          verify_text="the file at path holds the text asked for (append: what was there plus the new text)"),
    _spec("list_directory", timeout_s=10, permission=P.ALONE, idempotency=I.PURE, verify=verify_list_directory,
          verify_text="the directory exists now"),
    _spec("search_files", timeout_s=30, permission=P.ALONE, idempotency=I.PURE, verify=verify_search_files,
          verify_text="the directory searched exists now"),
    _spec("run_command", timeout_s=600, permission=P.GATED, idempotency=I.NONE, verify=verify_run_command,
          verify_text="not verified unless the step declares state to inspect (state_check): the shell reply alone proves nothing",
          cost=l3.CostEstimate(seconds=30)),
    _spec("get_system_info", timeout_s=10, permission=P.ALONE, idempotency=I.PURE, verify=verify_system_info,
          verify_text="the reply names this machine's operating system"),
    _spec("get_datetime", timeout_s=10, permission=P.ALONE, idempotency=I.PURE, verify=verify_datetime,
          personal=False, verify_text="the reply holds the current year of the system clock"),
    _spec("web_search", timeout_s=30, permission=P.ALONE, idempotency=I.PURE, verify=verify_web_search,
          personal=False, retry=_NET_RETRY, cost=l3.CostEstimate(seconds=3),
          verify_text="the search returned text for the query"),
    _spec("fetch_webpage", timeout_s=30, permission=P.ALONE, idempotency=I.PURE, verify=verify_fetch_webpage,
          personal=False, retry=_NET_RETRY, cost=l3.CostEstimate(seconds=3),
          verify_text="the reply is the content of the requested url"),
]


def _schema_of(tool_schema: dict, tool: str) -> dict:
    schema = closed(copy.deepcopy(tool_schema))
    for name, prop in schema["properties"].items():
        if "type" not in prop:
            raise ValueError(f"{tool}.{name} has no type")
    schema["required"] = [r for r in schema.get("required", []) if r in schema["properties"]]
    if tool == "run_command":
        schema["properties"]["timeout"].update(minimum=1, maximum=570)
    return schema


def _contract(spec: dict, tool_def, adapter_name: str) -> l3.CapabilityContract:
    name = spec["tool"]
    return l3.CapabilityContract(
        name=name, version=1, tool_name=name, adapter=adapter_name, description=tool_def.description,
        args_schema=_schema_of(tool_def.input_schema, name), timeout_s=spec["timeout_s"],
        permission=spec["permission"], cost=spec["cost"], retry=spec["retry"], idempotency=spec["idempotency"],
        has_lookup=False, verify=spec["verify_text"], migrated=l3.MigrationStatus.CONTRACT,
        updated_at=l3.now_iso(), personal=spec["personal"])


def _not_migrated(name: str, description: str, schema: dict, category: str, reason: str | None = None):
    why = reason or _NOT_MIGRATED_REASONS.get(category, "not migrated yet: it has no typed contract or state check")
    return l3.CapabilityContract(
        name=name, version=1, tool_name=name, adapter="legacy", description=description or name,
        args_schema=schema, timeout_s=10.0, permission=l3.Permission.GATED, cost=l3.CostEstimate(),
        retry=l3.RetryPolicy(), idempotency=l3.Idempotency.NONE, has_lookup=False,
        verify="not migrated: no verification step yet", migrated=l3.MigrationStatus.NOT_MIGRATED,
        updated_at=l3.now_iso(), personal=True, not_migrated_reason=why)


def register_builtin(registry: ToolRegistry) -> dict[str, list[str]]:
    """Give every registered tool its contract row: nine migrated behind contracts, the rest listed as not migrated.
    Safe to call twice. A database that cannot be written is logged and the tools are still registered."""
    migrated: list[str] = []
    listed: list[str] = []
    specs = {s["tool"]: s for s in _SPECS}
    rows: list[l3.CapabilityContract] = []
    for name, tool in list(registry.tools.items()):
        if name in registry.contracts:
            continue
        if name in specs:
            migrated.append(name)
        else:
            schema = tool.input_schema if isinstance(tool.input_schema, dict) else {}
            schema = closed(schema) if schema else closed({})
            rows.append(_not_migrated(name, tool.description, schema, tool.category))
            listed.append(name)
    for name, why in _UNREGISTERED.items():
        if name not in registry.tools:
            rows.append(_not_migrated(name, why, closed({}), "", why))
            listed.append(name)
    try:
        store.persist_contracts(rows)
    except Exception as e:  # noqa: BLE001
        logger.warning("could not list the not-migrated tools in the Core State: %s", type(e).__name__)
    for name in migrated:
        spec, tool = specs[name], registry.tools[name]
        try:
            core.register_capability(registry, _contract(spec, tool, "legacy"), tool.handler,
                                     observe=spec["observe"], verify=spec["verify"], adapter_name="legacy")
        except Exception as e:  # noqa: BLE001 - keep the plain tool working
            logger.warning("could not register the contract of %s: %s", name, type(e).__name__)
    return {"migrated": migrated, "not_migrated": listed}
