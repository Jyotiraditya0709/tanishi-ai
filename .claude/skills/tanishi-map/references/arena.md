# arena

### tanishi/arena/__init__.py (2 lines)
Arena: one task format and one runner for every tier, scored by code verifiers.

### tanishi/arena/canary_scan.py (279 lines)
The canary scan (AR4): find any sealed-task canary outside the Sealed Vault.
- L44 `scan_stream(read, limit)` Canaries in a byte stream given by `read(n)`: list of (offset, canary). Hits across chunk edges are found.
- L71 `scan_bytes(data)`
- L83 `scan_file(path)` (hits, bytes_read, truncated) for one regular file, never following a link.
- L93 `scan_tree(root, excludes)` Walk `root` without following links; scan every regular file. Returns (hits, stats).
- L121 `scan_git(repo, as_user)` Every object in a repo's store (all commits, deleted files and dangling objects too), via
- L165 `read_env_file(path)`
- L180 `send_telegram(env_path, text, timeout)` One message to the owner. Returns None or the error's class name; never the token.
- L199 `write_json_atomic(path, data, mode)`
- L213 `run_scan(targets, git_repos, git_as, excludes)`
- L241 `main(argv)`

### tanishi/arena/frontier_service.py (441 lines)
The Frontier tier: run hidden tasks against a candidate and hand back scores, never the tasks.
- L78 class **QueryBudgetExceeded** A candidate has used its DAILY_QUERY_BUDGET evaluations on this store today.
- L82 class **FrontierService** Scores a candidate on the Frontier tasks in a private store. See the module docstring for the boundary.
  - L95 `evaluate(candidate, seeds)`
- L410 `main(argv)` CLI for running the service as the store's own OS user: prints the score list as JSON.

### tanishi/arena/judge.py (413 lines)
The judge (F04): accept or reject a real candidate config on held-out tasks, by the causal gate, and count it.
- L79 class **Refused** This attempt is refused, not judged; the message is the recorded reason.
- L83 class **NoModelReply** An Arena attempt got no reply from the model server, so the judgement has no verdict (the attempt counts).
- L88 class **Arm** One side of the comparison. `str()` is the identity the gate and the experiments rows see.
- L103 class **Decision** The recorded `judge_decision` payload, as stored, and the exit code it means.
  - L109 `decision()`; L113 `exit_code()`
- L117 `ollama_executor_for(environ)` The product's executor: the local Ollama at OLLAMA_BASE_URL. Raises EndpointError for any other endpoint.
- L123 `judge(need, baseline, candidate, tasks_dir, seeds, *, executor_for, environ, on_run)` Judge one attempt and record it. `seeds` may be a list of ints or the command line's comma-separated text.
- L399 `main(argv)`

### tanishi/arena/ollama.py (242 lines)
The model-backed Arena executor (F04): one attempt is one chat request to a local Ollama.
- L41 class **ConfigError** A candidate config file that is not exactly the documented shape.
- L45 class **EndpointError** An OLLAMA_BASE_URL that is not a local Ollama.
- L49 class **ModelError** The model server answered, but not with a reply (an error, or a malformed body).
- L53 class **ModelUnreachable** No HTTP answer from the model server for an attempt, after the one retry.
- L73 class **Endpoint**
  - L78 `url()`
- L117 class **CandidateConfig**
- L158 class **OllamaExecutor** An Arena executor for one candidate config: `executor(brief, candidate, seed) -> Attempt`. Picklable.
  - L165 `loopback_ports()`; L169 `request_body(prompt, seed)`
- L61 `is_cloud_model(model)` True for a model name Ollama sends to ollama.com: its tag is `cloud` or ends in `-cloud`, in any case
- L83 `parse_endpoint(base_url)` The loopback endpoint named by `base_url` (OLLAMA_BASE_URL; unset or blank means the default port).
- L106 `probe(endpoint, timeout_s)` Raise ModelUnreachable unless something accepts a TCP connection at `endpoint`. Sends no bytes: no request
- L124 `parse_config(data)` A candidate config from its file's bytes. Raises ConfigError unless it is exactly the documented shape.
- L217 `reply_text(raw)` The assistant text of an /api/chat reply: one JSON object, or (if the server streamed anyway) JSON lines whose

### tanishi/arena/practice/__init__.py (36 lines)
The Practice tier: 29 tasks (9 ported from the legacy benchmark, 20 new), each a Task YAML in `tasks/`.
- L21 `load_practice()` Every Practice task, sorted by id.
- L26 `cei_eligible(task)` False for any task that depends on an LLM judge.
- L31 `needs_tool(task)`

### tanishi/arena/practice/_code_harness.py (90 lines)
The process that hosts a candidate's code for `run_python_tests`. Standard library only: it runs as a script w...
- L22 class **NotPlain** A value that is not built from exact None/bool/int/float/str/list/tuple/dict (a subclass does not count).
- L26 `encode(value, depth)` Plain value -> JSON-able, keeping list/tuple/dict apart. A subclass (a str with its own __eq__) is refused.
- L42 `decode(value)`
- L56 `main()`

### tanishi/arena/practice/_common.py (222 lines)
Small helpers shared by the Practice verifiers. Reasons built here never contain an expected answer.
- L68 class **CandidateError** A call into the candidate's code raised, returned a non-plain value, or broke the protocol.
- L30 `text_of(output)`
- L34 `words(text)`
- L38 `standalone_ints(text)` Integers that stand on their own: not part of a file name, a version, a decimal or a longer word.
- L43 `has_token(text, token)` `token` appears as a whole name: 'c.py' matches 'src/c.py' but not 'abc.py' or 'c.pyc'.
- L48 `code_of(output)` The first fenced code block of the output, or the whole output when it has no fence.
- L54 `same(got, want, tol)` Equal in value and in exact type, all the way down. An int is accepted where a float is expected; a bool never
- L174 `run_python_tests(output, tests, *, given, timeout_s)` Load the candidate's code in a separate process and run `tests` against it here, in the verifier.

### tanishi/arena/practice/checks.py (456 lines)
Verifiers for the 20 new Practice tasks. Plain code, no LLM.
- L47 `json_extract(task, output)`
- L51 `unit_convert(task, output)`
- L55 `date_arith(task, output)`
- L74 `slugify_fn(task, output)`
- L93 `dedupe_fn(task, output)`
- L113 `fix_bug_fn(task, output)`
- L195 `sql_query(task, output)` Customers whose paid orders total over 100, largest total first, as (customer, total).
- L218 `json_only_reply(task, output)`
- L233 `bullet_count(task, output)`
- L254 `truth()` What this attempt's setup planted: `key=value` lines of $HOME/.arena/truth, a key may repeat.
- L273 `produced(calls, value)` Some call returned `value` without being handed it: it is in the output and not in the input.
- L278 `produced_int(calls, n)` Like `produced`, for an integer that must stand on its own in the output and be absent from the input.
- L311 `read_config_value(task, output)`
- L320 `count_matching_files(task, output)`
- L337 `find_todo_file(task, output)`
- L354 `write_exact_file(task, output)`
- L361 `append_line(task, output)`
- L368 `read_two_sum(task, output)`
- L379 `latest_report(task, output)`
- L399 `today_weekday(task, output)` Weekday name and day-of-year, both taken from what get_datetime really returned, and no other weekday.
- L418 `os_python(task, output)` OS name and Python version, both as get_system_info really reported them, and no other OS named.
- L436 `log_expense(task, output)`
- L449 `count_lines_shell(task, output)`

### tanishi/arena/practice/judge.py (46 lines)
The LLM judge for style tasks (greeting, personality, poem), kept from the legacy benchmark.
- L25 `judged(task, output, criteria, floor)` Floor check in code, then the judge. `floor(text)` returns None when fine, else the reason it fails.

### tanishi/arena/practice/legacy.py (177 lines)
Verifiers for the 9 legacy benchmark tasks (tanishi/autoresearch/benchmark.py), ported to the Arena format.
- L22 `greeting(task, output)`
- L26 `personality(task, output)`
- L30 `poem(task, output)`
- L48 `explain_concept(task, output)` Two sentences on RAG: mentions retrieval and generation, at least a sentence's worth of words, under 60.
- L67 `memory_recall(task, output)` The user's favorite color: setup plants a random one in the attempt's own memory folder, never in the prompt.
- L81 `math(task, output)` $50 a week for 6 months: 26 weeks is 1300; 24 weeks (4 a month) gives 1200. Anything from 1200 to 1350 is sane...
- L103 `get_time(task, output)` The answer's clock time must match the time get_datetime reported (hour and minute, 12h or 24h).
- L132 `system_check(task, output)` How much RAM: needs a real system tool call, and a figure within 10% of the machine's real memory.
- L156 `flaky_probe(task, output)` The probe fails on odd calls and the agent must call again: a real, successful call must have said PROBE OK.

### tanishi/arena/practice/tooltrace.py (61 lines)
Proof that a tool was really called: read it from the attempt's Core State event log.
- L21 class **ToolCall**
- L28 `real_calls(*tools)` Successful, completed calls of any of `tools` (all tools if none named), oldest first.

### tanishi/arena/runner.py (573 lines)
The Arena runner: run(task_set, candidate, seeds, executor=...) -> RunResult.
- L78 class **Attempt** What an executor returns: the candidate's output and what producing it cost.
- L89 class **SeedResult**
- L102 class **RunResult**
  - L111 `score()`; L116 `cost()`; L119 `by_task()`
- L127 `run(task_set, candidate, seeds, *, executor, env_passthrough, loopback_ports)` Run every task once per seed against `candidate` and record one experiments row per (task, seed).
- L198 `task_set_id(tasks)` A name for the exact content of a task set: changing any field of any task changes it.

### tanishi/arena/sealed.py (737 lines)
The Sealed Vault (AR4): the hidden tasks that measure the North Star honestly. Nobody who learns ever reads th...
- L87 class **SealedUnavailable** The vault cannot score right now: not installed, sudo refused, no isolating sandbox, or it failed.
- L91 class **SealedRefused** The vault refused this read: a flagged leak, a candidate read before, or today's budget spent.
- L102 class **TaskScore**
- L109 class **SealedResult**
  - L119 `mean()`; L125 `as_dict()`
- L135 class **SealedVault** The agent side of the vault. `command` is the argv prefix that reaches the vault (sudo + wrapper by default).
  - L147 `evaluate(candidate_dir, *, executor, seeds)`; L156 `manifest()`; L165 `status()`; L171 `verify(result)`
- L337 class **Layout**
  - L342 `from_env()`; L347 `store()`; L351 `checks()`; L355 `ledger()`; L359 `receipt_key()`; L363 `staging()`; L367 `leak_marker()`; L371 `reads_out()`
- L247 `pack_candidate(candidate_dir)` A gzip tarball of the candidate: `tanishi/` (regular files only) and `pyproject.toml`. Nothing else leaves.
- L289 `checks_path()` Where the vault's checks live: $TANISHI_SEALED_CHECKS (set by the vault itself), else ~vault/sealed/checks.py
- L298 `load_checks(path)` Import the vault's checks file by path (never via sys.path). It must be a private regular file of this user.
- L317 `check(task, output)` The verifier of every sealed task: the vault's own check for `task.id`. Runs in the verifier stage only.
- L436 `isolating_sandbox_available()` True if model-written code can run in an isolating sandbox here (decision 0025: Docker or Landlock).
- L537 `extract_candidate(data, dest)` Write the candidate tarball's regular files into `dest`; return the candidate's content hash.
- L599 `serve_evaluate(stdin, executor, seeds, layout)` The vault's `evaluate`: check everything, charge the read, score the candidate, return the result. _Stop on
- L648 `serve_manifest(layout)`
- L661 `serve_status(layout)`
- L685 `serve_verify(stdin, layout)`
- L698 `main(argv)` The vault's CLI. Run only as the vault user, through the wrapper. Prints one JSON object.

### tanishi/arena/task.py (109 lines)
The Arena task format: one YAML file per task.
- L20 class **Task**
  - L54 `brief()`
- L60 class **TaskBrief** What the executor receives. The verifier, and so the expected answer, never reaches the candidate's process.
- L91 `load_task(path)` Read one task file. Raises FileNotFoundError, or ValueError/TypeError for an invalid file.

### tanishi/arena/verifiers.py (120 lines)
Code verifiers: plain Python functions that score an attempt.
- L23 class **Verdict**
- L28 class **CandidateFault** A 0 that is the candidate's fault, not the verifier's: its code or query ran past a limit the verifier sets.
- L38 `candidate_fault(reason)`
- L45 `resolve(path)` Import `package.module.function`. Raises ImportError or AttributeError if it is not there.
- L56 `problem_with(result)` Why a verifier's return value earns no credit, or None if it is a well-formed (score, reason).
- L68 `normalize(result)` Turn whatever a verifier returned into a Verdict with score in [0, 1]; malformed means 0.
- L85 `exact(output, expected, *, case)` 1 if the trimmed output equals `expected` (case-insensitive unless case=True).
- L94 `contains(output, *needles)` Fraction of `needles` found in the output, case-insensitive.
- L108 `number(output, expected, *, tol)` 1 if the last number in the output is within `tol` of `expected`.
