# top-level

### tanishi/__init__.py (7 lines)
Project Tanishi — Autonomous Personal AI System

### tanishi/cli.py (1082 lines)
Tanishi CLI v3 — Now she speaks.
- L175 class **TanishiCLI** The terminal interface for Project Tanishi — now with tools.
  - L266 `show_banner()`; L289 `async first_meeting()`; L312 `async handle_command(command)`; L769 `async chat(user_input)`; L983 `async run()`
- L125 `run_dependency_check()` Check optional runtime dependencies and key environment variables.
- L1040 `main()`

### tanishi/safety_switch.py (111 lines)
The on/off switch for the Warden guard (F01: safety on by default).
- L33 `force_off(reason)` Turn the guard off for this process without touching its environment.
- L45 `guard_enabled(environ)` True unless `TANISHI_GUARD` explicitly says off (or this process called `force_off`). Read now, from
- L57 `startup_warning(environ)` The warning an entry point prints at startup when the guard is off, else None.
- L69 `env_files(cwd)` The `.env` files an entry point loads, highest priority first: the working directory's, then the repo's.
- L85 `load_env_files(cwd)` Load the `.env` files into `os.environ` without overriding what the real environment already set.
- L97 `warn_if_off(stream)` Print `startup_warning()` to `stream` (default stderr) when the guard is off; return what was printed.
- L105 `load_env_files_and_warn(cwd)` What every entry point does at startup: `load_env_files()` (the working directory's `.env`, then the repo's;
