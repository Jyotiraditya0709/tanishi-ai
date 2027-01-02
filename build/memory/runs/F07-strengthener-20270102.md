# F07 strengthener, rule 3 (2027-01-02)

Task: kill the 215 surviving mutants the F09 verifier found in F07's changed code (range 55c523b..0258601, run at
e2e475c). No product code changed. New files only: `tests/test_f07_strengthen_text.py` (relevance, chat_context,
manager, auto_learn, skill_feedback, voice _deps), `tests/test_f07_strengthen_surfaces.py` (screenshot tool,
/screenshot endpoint, CLI commands), `tests/test_f07_strengthen_brain.py` (brain), three entries in
`docs/mutation/ledger.json`.

1. What did I build? 152 tests, each naming its module literally with `importlib.import_module("tanishi....")` so the
   harness selects them. Every expected value is computed by hand (for example rank's `log(1 + 3/2)` rounded to 4
   places), so a changed constant, operator, index or exception type changes the result.
2. What surprised me? Most survivors were not exotic. The F07 tests were never selected for these modules (they do not
   name the dotted path), so nothing ran against the mutants. Some mutants looked alive but are not: `limit <= 0`
   versus `< 0` only differs in whether the documents or the database are touched, so the tests hand over a container
   or a database path that raises when opened.
3. Equivalent mutants (ledger): `_without_core_memory` `and` -> `or` (replace("", "") is a no-op), `_json_array_text`
   `start < end` -> `start <= end` ("[" and "]" are different characters, never the same index), `rank` sort key
   `(-score, s[1])` -> `(-score, score)` (stable sort over an index-ordered list).
4. What should the next agent know? The two `tests/breaks/test_f12_breaks.py` tests that failed on unmutated code at
   e2e475c pass on current main (5 passed, 58 s on a busy machine). They are slow; a timeout under load is the likely
   cause of the earlier failure, not a product bug. Fakes: the screen (a fake `PIL`), the price table and spend check,
   the tool registry, the event log, threads, the Claude client. The CLI is built with `__new__`, not its constructor.
