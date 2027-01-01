# build-tools

### build/check_done.py (60 lines)
Is the run finished? python build/check_done.py [--local]
- L33 `main(argv)`

### build/orchestrator.py (550 lines)
Tanishi build orchestrator, v0.
- L71 `load_graph(path)`
- L76 `nodes_by_id(graph)`
- L80 `load_status(graph)`
- L88 `save_status(status)`
- L95 `validate(graph)` Return a list of problems. Empty means the graph is sound.
- L146 `find_cycle(graph)`
- L178 `ready_nodes(graph, status)`
- L188 `waves(graph, status)` Group unfinished nodes into waves that can run in parallel, in dependency order.
- L216 `node_markdown(n, by_id)`
- L243 `render_card(node_id, role, graph)`
- L268 `branch_name(n, suffix)`
- L277 `run(cmd, cwd, check)`
- L281 `make_worktree(n, suffix)`
- L291 `paused_until()`
- L301 `pause(hours, reason)`
- L308 `log_run(record)`
- L314 `model_for(role)`
- L322 `claude_command(card, model, unattended)`
- L341 `launch(node_id, role, model, unattended, suffix)`
- L400 `open_pr(node_id)`
- L418 `usage_report()`
- L440 `arena_run(task_id, models, unattended)`
- L477 `main(argv)`

### scripts/check_protected_paths.py (73 lines)
Fail when an agent branch changes a protected path.
- L25 `protected_paths()`
- L33 `changed_files(base)`
- L43 `violations(files, protected)`
- L53 `main()`

### scripts/import_legacy_memory.py (161 lines)
Import legacy memory rows into the Core State belief store (node CS3).
- L41 class **Summary**
- L49 class **LegacyRow**
- L58 `legacy_rows(conn)` Every importable row in a stable order, and how many rows could not be read.
- L92 `import_file(path)` Import `path` into the Core State db.
- L124 `main(argv)`
