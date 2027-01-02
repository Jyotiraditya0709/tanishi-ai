# F18 rule-3 strengthener (2027-01-03)

Branch `agent/strengthen/f18`. New tests only: `tests/mac/test_f18_rule3_{policy,backend,tools,init}.py` (about 6 s; the
whole `tests/mac` folder is 34 s with the builder's own file). No product code changed.

1. What did I do? Wrote direct tests against a fake accessibility tree, a fake `ApplicationServices`/`AppKit` pair, a
   fake `subprocess.run` and a fake clock, then applied each of the 251 discovery survivors by hand (a scratch script that
   swaps the mutated line and runs the new tests) and kept going until each one failed a test or was shown equivalent.
2. What surprised me? The builder's own test file is not counted by the exam, so almost every branch of policy and tools
   was unkilled, not just the guarded paths. Most survivors fall into a few kinds: flipped exception classes, `[0]` vs `[-1]`,
   boundaries of 20000 and MAX_NODES, and constants.
3. What would I do differently? Give the fake clock to `_poll` and `_walk` from the start: exact-boundary mutants (`>=`)
   cannot be killed with real time.
4. What should the next agent know? Nine mutants are equivalent (ledger entries added): `[-1]` on one-element lists
   (`holder`, `live`, `hits` after the none/many checks) and the `*` to `/` on the local helper `c`. Annotations in
   `policy.py` (`str | None`) are killed by `typing.get_type_hints`, not ledgered.
