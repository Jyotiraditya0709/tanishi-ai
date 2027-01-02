# F05 rule 3: a cosmetic product bug found while strengthening tests

`tanishi/loop/land.py` `git()` returns `stdout.strip()`. `dirty()` reads `git status --porcelain=v1 -z` through it
and takes `item[3:]` of every NUL-separated item. The first item of the output starts with a space when only the
working tree differs (" M path"), and the `strip()` removes it, so `item[3:]` cuts two characters off the first path.

Seen: a repo with modified tracked files `m0.txt` .. `m6.txt` gives the runner's refusal
"rejected: the repo has uncommitted changes to tracked files (0.txt, m1.txt, ...)". The decision (reject) is right;
only the first name in the message is wrong. An index-only change ("M  path") is not affected.

What I would do: `git()` should `.rstrip("\n")` for callers that need leading spaces, or `dirty()` should call
`subprocess` itself. I changed no product code (rule of this task). The new test
`tests/loop/test_f05_rule3_runner.py::test_the_dirty_refusal_names_five_paths_at_most` matches the names by
`\d\.txt` so it passes before and after a fix.
