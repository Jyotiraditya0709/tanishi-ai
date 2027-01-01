# observability

### tanishi/observability/__init__.py (2 lines)
Observability: measuring what Tanishi does, and whether a change really helped.

### tanishi/observability/attribution.py (123 lines)
Causal Attribution v0: is a gain real, and which change earned it.
- L30 class **Verdict** The answer of ``is_real_gain``. ``effect`` is mean(candidate) - mean(baseline).
- L54 `noise(runs)` Run-to-run noise: the sample standard deviation of repeated runs of one arm.
- L62 `is_real_gain(baseline, candidate, min_effect)` Is candidate better than baseline by more than measured noise?
- L102 `ablate(version, changes, run_fn)` Gain attributed to each change, by removing one change at a time.

### tanishi/observability/causal.py (277 lines)
Causal Attribution, full: is a gain real, which gene earned it, and which organ proposed it.
- L42 class **Attribution** ``total`` is nothing vs everything. ``genes`` maps each change, in the caller's order, to the verdict of
  - L53 `credited()`; L58 `unattributed()`; L67 `complete()`; L71 `as_dict()`; L81 `proposals(organ_of)`
- L185 `verify_gain(run_fn, baseline, candidate, seeds, *, min_effect)` Run ``run_fn(version, seed)`` once per arm per seed, interleaved, and judge candidate vs baseline (OBS3).
- L206 `attribute(changes, run_fn, seeds, *, min_effect)` One-at-a-time ablation with seeded repeats.
- L239 `organ_scores(proposals)` Score each organ on the gain its proposals produced: the sum of ``gain`` over its proposals with ``real``.

### tanishi/observability/effort.py (192 lines)
The Human Effort timer (node OBS2): how many hours the human spent on Tanishi.
- L32 class **Session**
- L62 `sessions(conn)` Every timed session, oldest first; the last one has ``stop=None`` if the timer is running.
- L81 `check_window(window_days)` A window in days, in (0, MAX_WINDOW_DAYS]. Anything else is a ValueError, raised before the window is used.
- L96 `hours(window_days, conn, now)` Hours in finished sessions; with ``window_days``, only the part inside the last ``window_days`` days.
- L112 `running_since(conn)`
- L117 `start()` Start the timer. Returns False, writing nothing, if it is already running.
- L125 `stop()` Stop the timer and return the hours of the session it closed, or None if it was not running.
- L135 `report(window_days)` Human Effort so far: finished hours (all time, or in the window), sessions and whether it runs now.
- L165 `cli(argv)` ``tanishi time start | stop | report [days]``. Returns the exit code.

### tanishi/observability/experiments.py (169 lines)
Experiment ledger: plan seeded, interleaved runs and record their scores in the Core State.
- L30 class **Run** One planned run: ``arm`` (the baseline or the candidate) on ``task`` with ``seed``.
- L38 class **SeedScores** ``(baseline, candidate)`` per-seed scores, paired by seed. ``dropped`` lists the seeds left out.
- L63 `interleave(baseline, candidate, tasks, seeds)` Every (task, seed) for both arms, in a random but reproducible interleaved order.
- L86 `record_run(conn, run, score, *, baseline, candidate, cost, meta)` Write one finished run to the ledger and return its id. A crashed run should be recorded as 0.
- L139 `seed_scores(conn, baseline, candidate)` Per-seed scores (mean over tasks) for (baseline arm, candidate arm) of one experiment, ordered by seed.

### tanishi/observability/north_star.py (231 lines)
The six North Star numbers (node OBS2): CEI, RCR, CAR, AR, IA and Human Effort, in one place.
- L69 `cei(b, t, h, n, a, p)` CEI = B x T x H x N x A x P. Every factor is a finite number >= 0.
- L80 `rcr(discoveries, hours)` Discoveries per researcher-month: discoveries / (hours / 8) x 30. Hours must be > 0.
- L196 `compute(window_days)` All six North Star numbers over the last ``window_days`` days, each with its inputs and an explanation.
- L218 `format_report(result)` The six numbers as plain text, one line each, with the reason under it.

### tanishi/observability/trace.py (452 lines)
Traces (node OBS1): a readable, step-by-step record of every task, linked to its events.
- L56 class **Span** One open span. ``set(**attrs)`` adds or replaces attributes before the span is written.
  - L73 `set(**attrs)`
- L80 `span(name, **attrs)` Trace the block as one span; see the module docstring. Never raises on its own account.
- L287 `traces_dir()`
- L351 `load(task_id)` Every span recorded for `task_id`, from all trace files. Unreadable lines are skipped.
- L375 `tree(recs)` (depth, record) pairs, parents before children, siblings by start time. Orphans print as roots.
- L405 `printable(text)` `text` with every control character written as an escape, so one record prints as one plain line.
- L410 `format_span(depth, r)`
- L430 `main(argv)`
