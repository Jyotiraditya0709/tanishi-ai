# Test strengthener · F04 (real judge) and F05 (loop runner), rule 3 · 2027-01-02

Branch `agent/strengthen/f04-f05`, from origin/main 201417b. I built neither entry and changed no product code.
A verifier's F09 runs (`--changed`) at e2e475c found 48 unexplained survivors for F04 (55c523b..7ef49b2) and 49 + 47
for F05 (599e0a8..e9fb625 and 55c523b..ac041b7). I added new test files only, plus 7 ledger entries.

Files: `tests/arena/test_f04_rule3_{judge,ollama,arena_runner,sandbox}.py`, `tests/arena/f04_rule3_helpers.py`,
`tests/arena/test_f05_rule3_{runner,sitewatch,workspace_land}.py`, `docs/mutation/ledger.json` (7 entries),
`build/memory/open-problems/F05-rule3.md` (one cosmetic product bug: `land.dirty()` loses two characters of the first
path in the "uncommitted changes" refusal because `git()` strips the leading space of the porcelain output).

**What did we learn?** Three things about how the F09 verifier judges a line.
1. A test counts for a line only if it runs that line while it runs. Module-level lines (constants, decorators,
   defaults, `def` signatures, annotations) are executed once, at collection, so an annotation test that only reads
   `mod.f` is not credited for `mod.f`'s signature line. What worked: call the function in the test, then check its
   annotations (`typing.get_type_hints`), its `inspect.signature` kinds and defaults in that same test; and for plain
   constants, run a fresh copy of the module's source inside the test (`f04_rule3_helpers.fresh`).
2. Its `tests that name the module` selection wants a one-name import line (`from tanishi.arena import judge`); a
   combined `from tanishi.arena import judge, ollama` file was not selected for those modules.
3. The budget per mutant is wall clock (about 20 s of tests) and the machine was at load 20 to 25 with five F09 runs
   going, so the same mutant was killed in one run and survived in the next. Slow tests (git, a full `run()`) lose;
   direct calls of `_land`, `_finish`, `_score`, `_attempt` with git and the scorer stood in for are instant.

**What failed, and why?** My first version tested annotations in one combined file by reading module attributes:
it killed nothing at module level. My mutation loop (`mut.py` in scratch) wrote a mutant and restored the original
within one second at the same size, so a stale `.pyc` made later local results wrong until I set
`PYTHONDONTWRITEBYTECODE=1` for it.

**Which assumption was wrong?** That the verifier's earlier survivors came from weak assertions. Many were real
gaps, but some runner survivors (for example `if not accepted:` in `run`) are killed by the existing
test_loop_runner_builder when I run them alone; in the verifier's run they survived because those tests sit behind
a long list of slow full runs inside the per-mutant budget.

**What should the next agent know?** Equivalent mutants (ledger, with ids): `rsplit("/", 1)` vs 2 in
`is_cloud_model` (5eaa3c120ea8), `row[0]` vs `row[-1]` on a one-column row (0a9488ed8ae6), `split(".", 1)[0]` vs 2
(a88123bbba85), `os.walk(followlinks=...)` in `manifest` after symlinked dirs are removed from the walk
(9ef276b56264), `budget[0]` vs `budget[-1]` on a one-element list (6786640a58cb, 8a2a61a7e0b8), and `break` vs
`continue` at the top of a loop whose body is skipped once the list is full (b0c4dfe486a1). Do not run two F09 runs
at once on this machine; every verdict moves with the load.

**Where it stands.** Rule 3 is not passed for either entry. Last valid runs: F04 5 unexplained (from 48), F05a 4 (from
49), F05b 5 (from 47); the rest were killed or ledgered (7 entries). The survivors are signature and default lines
(`ollama.py:83`, `core.py:89`, `workspace.py:265`, `predictions.py:180`, class-method `def` lines of `LoopRunner` and
`SiteWatch`) that tests of mine kill when run alone; see `build/memory/open-problems/F04-F05-rule3.md`. Verdicts moved
with the load on the machine (12 to 150): run F09 one range at a time on a quiet machine.
