---
name: tanishi-map
description: Map of the Tanishi codebase, with every module, public class and function, line numbers, and how a request flows through them. Use before searching, grepping or opening product code.
---
# Tanishi code map

Look here before you grep. The map is generated from the code, so names and line numbers are exact as of the commit that last regenerated it.

1. Read `references/index.md` (one line per package).
2. Read `references/<package>.md` for the one or two packages you need: modules, public names, line numbers.
3. Open only those lines of the source.

If a line number is off, the map is stale. Regenerate it (about a second): `python .claude/skills/tanishi-map/scripts/make_map.py`. The lead does this after every landing and commits the result. Builders do not commit map changes: it only causes merge conflicts.

## How a request flows

1. `tanishi/cli.py` `TanishiCLI.chat()`, or `tanishi/api/server.py` for HTTP and WebSocket
2. `tanishi/core/brain.py` `TanishiBrain.think()`: picks a local or cloud model, runs the tool loop
3. `tanishi/tools/registry.py` `ToolRegistry.execute()`: **the only way to call a tool**
4. `tanishi/guard/client.py` `check()`: asks the Warden, a separate process. Fails closed. Protected path
5. The tool runs. A failure is returned as `ToolFailure`, never as ordinary text
6. `tanishi/core_state/events.py` `emit()`: append-only, hash-chained log. `verify_chain()` checks it

## Where new work plugs in

| You are building | Start from |
|---|---|
| Durable missions (F12, F13) | `core_state/db.py` (`open_db`, `migrate`), `substrate/state.py` (`TaskState`, `save`, `load`), `core_state/events.py` |
| Capability contract (F14) | `tools/registry.py` (`ToolDefinition`, `ToolRegistry`), `substrate/router.py` |
| Browser (F15) | `tools/browser_agent.py` is the old one. Replace it behind the contract |
| Plans and own work (F16, F19) | `core_state/goals.py`, `substrate/loop.py`, `core/autonomy.py`, `frontier/`, `needs/` |
| Memory (F20) | `memory/`, `core_state/beliefs.py` (already has evidence and contradictions) |
| Learning (F21, F22) | `compiler/`, `skills/`, `arena/`, `observability/causal.py` (`verify_gain`: the gate, never edited) |
| Self-improvement (F23, F25) | `loop/`, `publisher/`, `rehearsal/`, `sandbox/`. `autoresearch/` is the old one and its results are not evidence |
| Measuring (F17, F24, F26) | `observability/` (`trace`, `experiments`, `north_star`, `effort`), `arena/` |

## Traps that have already cost time

- **Migrations** in `tanishi/core_state/migrations/` must run 1 to N with no gaps and no duplicates, and an applied file may never change. Two builders adding the same number breaks every database open. Ask the lead for a number.
- `DB_PATH` in the owner's shell points at his **real** memory database. Run tests with `env -u DB_PATH -u TANISHI_DB_PATH`.
- `open_db()` turns on WAL and foreign keys but not `synchronous=FULL` or `fullfsync`. Durable missions need both (see the `tanishi-reference` skill).
- Protected, never edit: `constitution/`, `warden/`, `vault/`, `reality/`, `builder_vault/`, `tanishi/guard/`, `.github/`, `CLAUDE.md`, `build/graph.yaml`, `build/agents/`, `scripts/check_protected_paths.py`. Write a patch in `build/owner-patches/` instead.
- CI runs Linux, Python 3.12, and installs only `pip install -e . pytest ruff pyyaml hypothesis`. Anything that needs macOS, a browser or Ollama must be faked in `tests/` and run for real in the entry's check.
