"""
Tanishi Tools — Hands for the brain.

Available tool modules:
- web_search: Internet search + page fetching
- filesystem: Read, write, list, search files
- system_tools: Shell commands, system info, datetime
- self_improve: GitHub scanning, improvement proposals
"""

import os
from typing import Any

from tanishi.tools.registry import ToolRegistry


def _register_tool_pack(registry: ToolRegistry, tools: list[Any]):
    for tool in tools:
        registry.register(tool)


def register_all_tools(brain, registry: ToolRegistry) -> dict[str, Any]:
    """
    Register all known tool packs with optional dependency guards.

    Returns metadata about loaded/missing optional packs.
    """
    from tanishi.tools.canvas_tools import get_canvas_tools
    from tanishi.tools.filesystem import get_filesystem_tools
    from tanishi.tools.self_improve import get_self_improve_tools
    from tanishi.tools.system_tools import get_system_tools
    from tanishi.tools.web_search import get_web_tools

    loaded_packs: list[str] = []
    missing_packs: list[str] = []
    mcp_manager = None

    _register_tool_pack(registry, get_web_tools())
    _register_tool_pack(registry, get_filesystem_tools())
    _register_tool_pack(registry, get_system_tools())
    _register_tool_pack(registry, get_self_improve_tools())
    _register_tool_pack(registry, get_canvas_tools())
    loaded_packs.extend(["web_search", "filesystem", "system_tools", "self_improve", "canvas_tools"])

    optional_packs = [
        ("screenshot", "tanishi.tools.screenshot", "get_screenshot_tools"),
        ("email", "tanishi.tools.email_tools", "get_email_tools"),
        ("windows_auto", "tanishi.tools.windows_auto", "get_windows_tools"),
        ("finance", "tanishi.tools.finance", "get_finance_tools"),
        ("multi_agent", "tanishi.tools.multi_agent", "get_multi_agent_tools"),
        ("autonomous_learn", "tanishi.tools.autonomous_learn", "get_learning_tools"),
    ]

    for pack_name, module_name, factory_name in optional_packs:
        try:
            module = __import__(module_name, fromlist=[factory_name])
            factory = getattr(module, factory_name)
            _register_tool_pack(registry, factory())
            loaded_packs.append(pack_name)
        except ImportError:
            missing_packs.append(pack_name)

    # Browser hands (F15) replace the old tools/browser_agent.py: one browser path, behind the capability contract.
    # No origin is allowed until the owner lists some in TANISHI_BROWSER_ORIGINS (comma-separated scheme://host:port).
    try:
        from tanishi import browser

        origins = [o.strip() for o in os.environ.get("TANISHI_BROWSER_ORIGINS", "").split(",") if o.strip()]
        browser.register(registry, allowed_origins=origins)
        loaded_packs.append("browser")
    except ImportError:
        missing_packs.append("browser")

    try:
        from tanishi.tools.mcp_client import get_mcp_tools, init_mcp_manager

        mcp_manager = init_mcp_manager(registry)
        _register_tool_pack(registry, get_mcp_tools())
        loaded_packs.append("mcp_client")
    except ImportError:
        missing_packs.append("mcp_client")

    # F14: every tool gets a capability contract row, migrated or listed as not migrated (and cannot run in a
    # mission without one). A failure here must not stop the tools loading.
    try:
        from tanishi.capabilities.builtin import register_builtin

        register_builtin(registry)
    except Exception:
        import logging

        logging.getLogger(__name__).warning("capability contracts could not be registered", exc_info=True)

    if brain is not None:
        brain.mcp_manager = mcp_manager

    return {
        "tools_registered": len(registry.tools),
        "loaded_packs": loaded_packs,
        "missing_packs": missing_packs,
        "mcp_manager": mcp_manager,
    }
