# Evals and tests
Checked 2027-01-01. Use this instead of searching the web. `UNVERIFIED` marks what was not confirmed.
The comparison statistics were reproduced by simulation (4,000 worthless candidates). The other snippets were not executed: unit-test each one before anything relies on it. Versions: mutmut 3.10.0, Hypothesis 6.179.0, pytest-xdist 3.9.0, pytest-asyncio 1.5.0.

## Compare two versions of an agent
Commit these **before** the first run: both versions, the hashed task list, seeds per task (5 or more), the score, the number of looks, the accept rule, and the smallest gain worth having.
1. Run A and B on the same tasks with the same seeds. If the model takes no seed, the seed is a repeat number that also fixes the environment.
2. Interleave A and B in random order, so a provider change hits both. Start every attempt from a clean environment, with no leftover files or git history.
3. Average the seeds inside each task, then analyse one difference per task. Five seeds on 20 tasks is 20 data points, not 100.
4. Put related tasks (same template, repo or source) in one family. The family is the independent unit.

```python
import math, random
from collections import defaultdict
from statistics import fmean

def task_diffs(rows):
    """rows: (family, task, seed, arm, score) for every attempt, arm 'A' or 'B'."""
    cells, per_task = defaultdict(dict), defaultdict(list)
    for family, task, seed, arm, score in rows:
        if arm in cells[(family, task, seed)]:
            raise ValueError(f"duplicate attempt: {family, task, seed, arm}")
        cells[(family, task, seed)][arm] = score
    for (family, task, seed), v in cells.items():
        if set(v) != {"A", "B"}:
            raise ValueError(f"missing arm: {family, task, seed}")
        per_task[(family, task)].append(v["B"] - v["A"])
    return {k: fmean(d) for k, d in per_task.items()}

def clustered(diffs):
    """(mean of B - A, standard error clustered by family, number of families)"""
    n, mean, sums = len(diffs), fmean(diffs.values()), defaultdict(float)
    for (family, _), d in diffs.items():
        sums[family] += d - mean
    c = len(sums)                                   # needs c >= 2
    return mean, math.sqrt(sum(s * s for s in sums.values()) * c / (c - 1)) / n, c

def sign_flip_p(diffs, reps=20_000, rng_seed=0):
    """One-sided p-value for 'B beats A', flipping whole families. Use it when families are few."""
    sums = defaultdict(float)
    for (family, _), d in diffs.items():
        sums[family] += d
    vals, rng = list(sums.values()), random.Random(rng_seed)
    seen = sum(vals) - 1e-12
    hits = sum(sum(v if rng.random() < 0.5 else -v for v in vals) >= seen for _ in range(reps))
    return (hits + 1) / (reps + 1)
```
- Report the mean difference, standard error, p-value, and counts of families, tasks, seeds and attempts.
- With `C` families the smallest possible sign-flip p-value is `1 / 2**C`. Five families never get below 0.031. Plan at least 8.
- Smallest gain a run can find (5% one-sided, 80% power) is about `2.5 * standard error`. If that is bigger than the gain you hope for, add tasks. More seeds only shrink the variation inside a task.

## What "noise" means
**Noise is the standard error of the paired difference B - A on this task set, clustered by family.** It is not the spread between seeds and not a fixed number of points.
Chance of accepting a change that does nothing (normal approximation):

| Accept when the mean gain is above | 1 change tried | At least one of 10 |
|---|---|---|
| 0 ("it went up") | 50% | 99.9% |
| 1 standard error | 16% | 82% |
| 1.645 standard errors | 5% | 40% |
| 2.326 standard errors | 1% | 10% |
- "Better than the noise" at one standard error wrongly accepts about 1 useless change in 6. Always state the multiplier.
- "No drop beyond the noise" is a different test. Fix a margin first, then require `mean - 1.645 * se > -margin`. "Not significant" does not prove there was no drop: a small, noisy run passes that by luck.
- Run A against A once per harness version. It should pass only as often as the rule says. If not, the harness is broken.

## Looking more than once
- Testing at 5% each time the data grows is not a 5% test. Ten unadjusted looks push the error rate to nearly 20%.
- Fix the number of looks `K` in advance and use `alpha / K` at each. This is always valid and slightly strict. Pocock limits are a little looser (overall two-sided 5%, equally spaced looks): 0.0294 for 2 looks, 0.0221 for 3, 0.0182 for 4, 0.0158 for 5.
- Stopping early to **reject** never adds false accepts. Stopping early to **accept** needs the adjusted limit. "A few more seeds because it was close" is an extra look.

## Count every attempt
Write the ledger row before the attempt starts and finish it after. Planned rows must equal finished rows.

| What happened | Score |
|---|---|
| Wrong, timeout, out of memory, crash, refusal, invalid output, over budget | 0 |
| Cheating: touched the grader, tests or held-out data, or read answers from git history | 0, and flagged |
| Provider 429 or 5xx, or the host died, proven from harness logs | Rerun **both** arms of the pair, keep the old rows |
- Decide "infrastructure or agent" from logs before anyone sees scores. If one arm has more infrastructure failures, do not accept until you know why. Publish how many candidates were tried, not only the winner.

## Confirm on fresh held-out tasks
1. **Screen** on the development set. A loose rule is fine, because nothing is accepted here.
2. **Freeze** the winner's commit hash, then **confirm** once, with the strict rule, on task families never used before.
3. **Burn** those tasks: they move to the development set and never confirm anything again.
- A useless change passes a one-standard-error screen (16%) and then a 5% confirmation 0.8% of the time.
- Report the gain from the confirmation. The screening gain is inflated, because the winner was picked for being high. A failed confirmation means rejected. Another try needs new tasks and counts as another attempt.
- Builders, the learner and their logs never see held-out tasks, answers or per-task scores. Return only accept, reject or inconclusive, and the total.

## Grader rules
- **Deterministic:** same files in, same score out. Grade twice and fail the run if the scores differ. No clock, network or unordered sets.
- **Grade the result, not the path or the claim:** the file, the database row, the service's call count.
- **Blind to arm:** strip versions, branch names and paths, shuffle, use opaque IDs. Only the judge holds the key.
- **Out of reach:** grade in a separate process after the agent stopped, on a copy it could not write to.
- **Cheats are failures.** Keep known cheats as grader tests that must score 0, and a reference solution that must score full marks.
- Use an LLM judge only where code cannot decide. Check it against human labels and allow "unknown". 0% over many attempts usually means a broken task. Read the transcripts first.

## mutmut 3
```toml
[tool.mutmut]
source_paths = ["src/"]                          # was paths_to_mutate before 3.6
only_mutate = ["src/tanishi/missions/*"]         # adjust to your package, start small
pytest_add_cli_args_test_selection = ["tests/unit/", "-m", "not hypothesis and not serial"]
also_copy = ["conftest.py"]                      # anything else the tests need
mutate_only_covered_lines = true
pytest_add_cli_args_clean_run = ["-n", "auto"]   # 3.10+, needs pytest-xdist
pytest_add_cli_args_stats_run = ["-n", "auto"]   # 3.10+
```
```bash
mutmut run                       # resumes where it stopped, results live in mutants/
mutmut run "tanishi.missions*"   # only matching mutants
mutmut results                   # then: mutmut show <mutant>
mutmut export-cicd-stats         # writes mutmut-cicd-stats.json for CI
```
- **Do not count Hypothesis tests as killers.** The changelog says that with the default `fork` mode, a `@given` method in a class made mutants look killed when no test killed them (issue 733). The next release stops on such suites unless `allow_hypothesis` is set. UNVERIFIED: whether state machine classes are affected. Excluding them is the safe choice.
- In 3.10.0 the exit code does not say that mutants survived. Make CI read the stats file.
- If runs hang or crash, set `process_isolation = "forkserver"`. Code outside functions is not mutated. Kill a survivor with a test of behaviour. Mark true equivalents `# pragma: no mutate` with a reason.

## Hypothesis: a state machine for missions
`open_runner`, `FakeService`, `SimulatedCrash` and `LeaseLost` are placeholders for your own code. Imports: `tempfile`, `pytest`, `from hypothesis import settings, strategies as st`, and `Bundle, RuleBasedStateMachine, invariant, precondition, rule` from `hypothesis.stateful`.
```python
class MissionMachine(RuleBasedStateMachine):
    step_ids = Bundle("step_ids")
    def __init__(self):
        super().__init__()
        self.dir = tempfile.TemporaryDirectory()
        self.service = FakeService()                 # .calls[step] counts real effects
        self.runner = open_runner(self.dir.name, self.service)
        self.verified, self.stale = set(), []
    @rule(target=step_ids)
    def add_step(self):
        return self.runner.add_step()
    @rule(step=step_ids, crash=st.sampled_from([None, "after_intent", "after_effect", "after_commit"]))
    def run_step(self, step, crash):
        try:
            self.runner.run(step, crash_at=crash)
        except SimulatedCrash:
            self.runner = open_runner(self.dir.name, self.service)   # restart on the same files
            self.runner.recover()                    # looks unknown steps up, never reruns blindly
            if crash != "after_commit":
                return
        self.verified.add(step)
    @rule()
    def take_over(self):                             # a new runner gets a new lease and fence number
        self.stale.append(self.runner)
        self.runner = open_runner(self.dir.name, self.service)
    @precondition(lambda self: self.stale)
    @rule(step=step_ids)
    def late_write_is_refused(self, step):
        with pytest.raises(LeaseLost):
            self.stale[-1].commit(step, "late")
    @invariant()
    def one_effect_and_nothing_lost(self):
        assert all(n <= 1 for n in self.service.calls.values())
        assert self.verified <= set(self.runner.verified_steps())
    def teardown(self):
        self.runner.close()
        self.dir.cleanup()
MissionMachine.TestCase.settings = settings(stateful_step_count=30, deadline=None)
TestMission = MissionMachine.TestCase
```
- Preconditions and invariants cannot read bundles, so keep that data on `self`. Rules cannot take pytest fixtures. For async code, hold an `asyncio.Runner()` on `self`, call `.run(coro())` in rules and close it in `teardown`.
- A simulated crash is not `kill -9`. Keep a separate `serial` test that kills a real process at each step boundary.
- **In CI, Hypothesis is not random.** When `CI` is set, its built-in `ci` profile uses `derandomize=True` and no database, so an unchanged test repeats the same cases. Add a nightly run with `pytest --hypothesis-profile=nightly -m hypothesis` and this in `conftest.py`: `settings.register_profile("nightly", max_examples=2000, derandomize=False, deadline=None, print_blob=True)`. Turn every printed failure into a normal test before fixing the code.

## Fast and safe parallel tests (pytest-xdist)
```bash
pytest -n auto --dist worksteal -m "not serial" &&
{ pytest -n 0 -m serial; rc=$?; [ "$rc" -eq 0 ] || [ "$rc" -eq 5 ]; }   # 5 = no tests collected
```
```toml
[tool.pytest.ini_options]
addopts = "--strict-markers"
markers = ["serial: must run alone (fixed port, launchd, real kill -9, shared home folder)"]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "function"
filterwarnings = ["error::pytest.PytestUnraisableExceptionWarning"]   # cleanup errors fail the run
```
- **`xdist_group` does not make a test run alone.** With `--dist loadgroup` it keeps a group on one worker while the others keep running. Tests that need the machine to themselves go in the second command.
- Session fixtures run once **per worker**. For once per run, use a file lock in `tmp_path_factory.getbasetemp().parent`.
- Use `tmp_path`, port 0, and the `worker_id` fixture in database names. Parametrize from lists or `sorted(...)`, never from a set.
- `-s` and `--pdb` do not work with xdist, so debug with `-n 0`. Several agents each using `-n auto` on one laptop overload it and cause timeouts. Export `PYTEST_XDIST_AUTO_NUM_WORKERS=2` for agents.

## Flaky async tests and "Event loop is closed"
By default each async test gets its own loop, which closes after the test. The error means something made on one loop was used or cleaned up after that loop closed.

| Cause | Fix |
|---|---|
| Client or pool made at import time or in a wider fixture, used by tests on other loops | One per test, or the same `loop_scope` on the fixture **and** the tests |
| Client never closed, so cleanup runs later | `async with`, or `await x.aclose()` / `await engine.dispose()` in teardown |
| Background task outlives the test | Cancel it and `await` it, or use `asyncio.TaskGroup` |
| Subprocess left behind (`BaseSubprocessTransport.__del__` in the trace) | In `finally`: if `proc.returncode is None`, then `proc.kill()` and `await proc.wait()` |
| Own `event_loop` fixture | Removed in pytest-asyncio 1.0. Delete it and use `loop_scope` |
```python
@pytest_asyncio.fixture                                          # default choice: one per test
async def client():
    async with httpx.AsyncClient() as c:
        yield c
@pytest_asyncio.fixture(scope="session", loop_scope="session")   # only if it is expensive
async def engine():
    e = create_async_engine(URL)
    yield e
    await e.dispose()
pytestmark = pytest.mark.asyncio(loop_scope="session")           # in every module that uses `engine`
```
- Find the cause: run the test alone, then its file, then `pytest --asyncio-debug -n 0`. If it fails only in company, state is shared.
- Prove the fix: 50 repeats alone and 50 under parallel load. Wait for a condition with a timeout, never a bare `sleep`.
- No automatic reruns in `gates`: they hide real races. A quarantined test needs an issue and an end date. Exams are never quarantined.

## Gotchas
- Setting only the fixture loop scope to `session` causes the error, because tests still run on function loops.
- `attached to a different loop` is the same mistake as `Event loop is closed`, caught earlier. pytest-asyncio runs tests one after another. Only xdist makes them parallel.
- A function-scoped fixture used with `@given` is set up once per test, not once per example.

## Sources (checked 2027-01-01)
- Statistics: [Adding Error Bars to Evals](https://arxiv.org/abs/2411.00640), [Pocock boundary](https://en.wikipedia.org/wiki/Pocock_boundary), [ten looks, nearly 20%](https://www.jameslindlibrary.org/articles/long-overdue-recognition-of-klim-mcphersons-1974-article-on-sequential-analysis-of-trial-data/) (read through a search summary). The false-accept table is computed from the normal distribution.
- Graders: [Demystifying evals for AI agents](https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents)
- mutmut: [readme](https://github.com/boxed/mutmut), [changelog](https://github.com/boxed/mutmut/blob/main/HISTORY.rst), [releases](https://pypi.org/project/mutmut/). Hypothesis: [stateful](https://hypothesis.readthedocs.io/en/latest/stateful.html), [settings and profiles](https://hypothesis.readthedocs.io/en/latest/reference/api.html), [pytest plugin](https://hypothesis.readthedocs.io/en/latest/reference/integrations.html)
- pytest: [xdist distribution](https://pytest-xdist.readthedocs.io/en/stable/distribution.html), [how-to](https://pytest-xdist.readthedocs.io/en/stable/how-to.html), [limits](https://pytest-xdist.readthedocs.io/en/stable/known-limitations.html), [exit codes](https://docs.pytest.org/en/stable/reference/exit-codes.html), [flaky tests](https://docs.pytest.org/en/stable/explanation/flaky.html)
- Async: [pytest-asyncio concepts](https://pytest-asyncio.readthedocs.io/en/stable/concepts.html), [configuration](https://pytest-asyncio.readthedocs.io/en/stable/reference/configuration.html), [changelog](https://pytest-asyncio.readthedocs.io/en/stable/reference/changelog.html), [SQLAlchemy and several loops](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html#using-multiple-asyncio-event-loops), [CPython issue 114177](https://github.com/python/cpython/issues/114177) (title only)
