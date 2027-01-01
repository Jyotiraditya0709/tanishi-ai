# autoresearch

### tanishi/autoresearch/__init__.py (2 lines)
Tanishi Autoresearch — autonomous self-improvement engine.

### tanishi/autoresearch/autoresearch.py (467 lines)
Tanishi Autoresearch — Self-Improvement Engine
- L135 class **ExperimentResult**
  - L146 `to_tsv_row()`
- L82 `setup_workspace()` Create directories and initialize results.tsv if missing.
- L111 `snapshot_state(experiment_id)` Save a copy of all mutable files before an experiment.
- L122 `restore_snapshot(snap_dir)` Restore all mutable files from a snapshot directory.
- L155 `log_result(result, mutation_detail)` Append to results.tsv and experiments.jsonl
- L164 `load_baseline()` Read the best KEPT score from results.tsv, or 0.0 if the file exists but has no keep rows.
- L183 `run_benchmark_subprocess(time_budget_s, hard_timeout_s)` Run benchmark suite in a fresh child process; return parsed BenchmarkResult.
- L257 `run_one_experiment(experiment_num, area, baseline)` Mutate, benchmark, decide keep/discard. Always returns a result (never raises).
- L362 `pick_area(area_index)` Round-robin through available experiment areas.
- L370 `main()`

### tanishi/autoresearch/benchmark.py (315 lines)
- L64 class **CrashStorm**
- L69 class **BenchmarkTask**
- L108 class **TaskResult**
- L120 class **BenchmarkResult**
- L33 `reset_autoresearch_flaky_probe()`
- L38 `async autoresearch_flaky_probe()` Benchmark-only probe: fails on odd invocations; registry retries must recover.
- L136 `judge_response(task, response)` Score an AI response 0.0-1.0 using Gemma (local) with Claude fallback.
- L265 `run_task(task, brain, backend)`
- L269 `run_benchmark_suite(time_budget_s, hard_timeout_s)`

### tanishi/autoresearch/benchmark_runner.py (160 lines)
Subprocess entry for autoresearch: run benchmark suite in a fresh interpreter.
- L106 `main(argv)`

### tanishi/autoresearch/mutator.py (831 lines)
Tanishi Mutator
- L113 `mut_prompt_more_concise(root)`
- L129 `mut_prompt_tool_first(root)`
- L145 `mut_prompt_personality_warmer(root)`
- L169 `mut_routing_prefer_haiku(root)`
- L188 `mut_routing_local_first(root)`
- L206 `mut_memory_lower_threshold(root)`
- L230 `mut_memory_increase_topk(root)`
- L253 `mut_tools_shorter_timeout(root)`
- L273 `mut_tools_more_retries(root)`
- L296 `mut_voice_smaller_chunks(root)`
- L319 `mut_tool_desc_clearer(root)`
- L338 `mut_scoring_rebalance(root)` Rebalance scorer weights via scoring_config.json (quality/latency/reliability).
- L391 `mutate_skill_enabled(root)`
- L421 `mutate_skill_description(root)`
- L521 `mut_meta_add_rule_entry(root, reflections_context)` Meta-mutation: propose one new mutation rule and append it to mutation_rules.json.
- L613 `load_mutation_library(rules_path, reflections_context)` Load mutation areas from mutation_rules.json and resolve to callables.
- L665 `load_recent_history(history_path, n)` Load the last n experiments from the JSONL log.
- L709 `propose_via_llm(area, history_path, reflections_context)` Ask Claude to propose a mutation. Falls back to None on error.
- L749 `propose_mutation(area, history_path, reflections_context, reflections_path)` Pick a mutation for the given area.
- L821 `apply_mutation(mutation, project_root)` Write the mutated file content to disk.
- L827 `revert_mutation(mutation)` Restore the original file content (used if apply succeeded but bench crashed).

### tanishi/autoresearch/reflections.py (143 lines)
Reflexion-style memory for autoresearch: natural-language lessons from failed experiments.
- L31 `load_failed_mutation_descriptions(n, path)` Mutation strings from the last N reflection records (for exact-match skip).
- L42 `load_recent_reflections(n, path)` Formatted block of recent reflection lessons, or empty string if none.
- L60 `load_recent_reflection_count(n, path)` Number of valid reflection records in the last N lines.
- L100 `write_reflection(experiment_id, area, mutation, score, baseline, task_results, path)`

### tanishi/autoresearch/scorer.py (78 lines)
Tanishi Composite Scorer
- L52 `normalize_latency(latency_ms)` Map latency to a 0..1 score (higher is better, i.e. faster).
- L62 `composite_score(bench)` Combine the three metrics into a single 0..1 score.

### tanishi/autoresearch/setup_configs.py (87 lines)
One-time setup for Tanishi Autoresearch.
- L70 `main()`
