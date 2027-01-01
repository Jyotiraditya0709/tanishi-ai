# sandbox

### tanishi/sandbox/__init__.py (12 lines)
SB1: the sandbox every piece of code Tanishi writes or changes runs in. See core.py.

### tanishi/sandbox/_launch.py (211 lines)
Started by tanishi.sandbox as `python -I -S _launch.py CONFIG ARGV...`: lower the limits, confine, then run AR...
- L187 `main()`

### tanishi/sandbox/backends.py (370 lines)
The three ways a candidate is confined: a sandbox-exec profile (macOS), Landlock + seccomp (Linux), Docker.
- L330 class **SandboxUnavailable** No backend on this machine can confine the code as asked, so it is not run.
- L41 `is_guarded_name(name)` A guarded place (vault, builder_vault, traces, .ssh, .env, .env.*), in any letter case.
- L47 `is_refused_name(name)` Never readable inside a read path: a guarded name or a database (`*.db`, `*.sqlite*`), in any letter case.
- L53 `is_not_copied_name(name)` Left out of a worktree copy: a refused name, `.git` or any `.env*`, in any letter case.
- L59 `refused_under(root)` Every entry under `root` (not following links) with a refused name; a refused folder is not entered.
- L70 `interpreter_paths()` Where this Python and its standard library live, as given and resolved (a venv links to its base).
- L93 `in_darwin_sandbox(pid, tag)` True if `pid` runs under the profile made with `tag`, whatever it did to its environment or session.
- L126 `darwin_profile(scratch, read_paths, network, tag, list_paths, loopback_ports)` A sandbox-exec (SBPL) profile. Later rules win, so the refused-name denial comes after the read grants and
- L180 `landlock_abi()` The kernel's Landlock ABI version, or 0 if there is none.
- L193 `landlock_rules(scratch, read_paths, list_paths)` Rules for _launch.py. Landlock has no deny rule, so a folder holding a refused name (at any depth) is granted
- L232 `docker_config_dir()` The real user's Docker client config, so the client finds its daemon even when HOME was moved.
- L244 `docker_available()` True if `docker` is on PATH and its daemon reports a server version. Cached per executable.
- L285 `docker_argv(*, name, image, scratch, cwd, env_names, read_paths, network, cpu_seconds, memory_mb, argv, wall_seconds, max_processes, max_disk_mb, fds)` `docker run` for one candidate. The scratch folder is mounted at its own path, so HOME and cwd are the same
- L317 `loopback_ports(ports)` `ports` checked: plain ints from 1 to 65535, no repeats. Raises ValueError (TypeError for a non-list).
- L334 `pick_backend(prefer_docker, network, trusted)` The backend this machine can confine a candidate with, or SandboxUnavailable: nothing ever runs unconfined.
- L358 `pick_loopback_backend(trusted)` The backend for a run whose only network is TCP to given loopback ports, or SandboxUnavailable.

### tanishi/sandbox/core.py (667 lines)
Sandbox: run code Tanishi wrote or changed so it can read nothing it was not given and write only its scratch.
- L64 class **SandboxResult** What one run did. `limit` is "wall", "memory", "processes" or "disk" when the sandbox killed it for that.
- L83 class **Sandbox** A confined place to run a candidate. See the module docstring.
  - L139 `open()`; L150 `close()`; L162 `rollback()`; L191 `env()`; L202 `popen(argv, *, cwd, stdin, stdout, stderr, pass_fds)`; L249 `run(argv, *, input)`; L269 `kill(proc)`
- L306 class **PythonResult** What run_python's script did; `stdout` and `stderr` hold at most PYTHON_OUTPUT_LIMIT bytes of text each.
- L319 `run_python(script, *, stdin, timeout_s)` Run `script` (Python source as text or bytes, e.g. L1's generated skill test) as untrusted candidate code:
- L372 `checked_read_path(p)` A path the candidate may read: it must exist, must not be /, the user's home, or a folder holding it, and
