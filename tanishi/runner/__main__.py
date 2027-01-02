"""python -m tanishi.runner submit | run [--until-idle] | plist | install  (docs/contracts/F12.md, section 2)."""
from __future__ import annotations

import importlib
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any


def _build_registry() -> tuple[Any, dict[str, Any]]:
    """A ToolRegistry with the real tools (when they import) and the adapters named in TANISHI_MISSION_CAPABILITIES."""
    from tanishi.tools.registry import ToolRegistry

    registry = ToolRegistry()
    try:
        from tanishi.tools import register_all_tools
        register_all_tools(None, registry)
    except Exception as exc:  # noqa: BLE001 - a tool pack that does not import must not stop the runner
        print(f"tool packs not registered: {type(exc).__name__}", file=sys.stderr)
    adapters: dict[str, Any] = {}
    for name in filter(None, (n.strip() for n in os.environ.get("TANISHI_MISSION_CAPABILITIES", "").split(","))):
        module = importlib.import_module(name)
        adapters.update(getattr(module, "CAPABILITIES", {}))
        register = getattr(module, "register", None)
        if callable(register):
            register(registry)  # a contracted capability: registered through tanishi.capabilities.register_capability
    return registry, adapters


def cmd_submit() -> int:
    from tanishi.missions.create import create_mission

    spec = json.load(sys.stdin)
    mission_id = create_mission(spec["objective"], spec["steps"], origin=spec.get("origin", "test"),
                                owner=spec.get("owner", "user"))
    print(json.dumps({"mission_id": mission_id}))
    return 0


def cmd_run(until_idle: bool) -> int:
    from tanishi.missions.runner import EXIT_UNSAFE_SQLITE, Runner
    from tanishi.missions.safety import UnsafeSQLite, require_safe_sqlite

    try:
        require_safe_sqlite()  # before anything else is imported or opened: a refused runner does nothing
    except UnsafeSQLite as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_UNSAFE_SQLITE
    from tanishi.core_state import db
    db.set_durable(True)  # registering the tools writes contracts to the Core State: sync like the runner does
    registry, adapters = _build_registry()
    runner = Runner(registry, adapters=adapters, until_idle=until_idle, require_contract=True)
    signal.signal(signal.SIGTERM, lambda *_: runner.stop())  # launchd stops us: claim nothing new, exit 0
    return runner.run()


def cmd_plist() -> int:
    from tanishi.runner.plist import plist_xml

    sys.stdout.write(plist_xml())
    return 0


def cmd_install(dest: str | None) -> int:
    """Write the plist where launchd looks for it and print the command that loads it. Never loads it."""
    from tanishi.runner.plist import LABEL, plist_xml

    path = Path(dest) if dest else Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    path.parent.mkdir(parents=True, exist_ok=True)
    Path(os.environ.get("TANISHI_HOME") or Path.home() / ".tanishi").expanduser().joinpath("logs").mkdir(
        parents=True, exist_ok=True)
    path.write_text(plist_xml(), encoding="utf-8")
    path.chmod(0o644)
    print(f"wrote {path}\nto load it, run:\n  launchctl bootstrap gui/$(id -u) {path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else ""
    if cmd == "submit":
        return cmd_submit()
    if cmd == "run":
        return cmd_run("--until-idle" in args[1:])
    if cmd == "plist":
        return cmd_plist()
    if cmd == "install":
        return cmd_install(args[1] if len(args) > 1 else None)
    print("usage: python -m tanishi.runner submit | run [--until-idle] | plist | install [path]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
