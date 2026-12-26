# D23: the conftest edit conflicts with an examiner test

D23 says tests/conftest.py's autouse fixture should set TANISHI_HOME to the temp home. Done as written, it breaks
`tests/core_state/test_migrations.py::test_open_db_default_is_home_tanishi_core_state_db` (an examiner test, CS1).
That test's `home` fixture moves HOME to a fresh temp folder and expects `open_db()` with no path to land in
`<that HOME>/.tanishi/core_state.db`. With TANISHI_HOME set by the suite fixture, the default follows TANISHI_HOME
instead, so the file lands in the suite's temp home and the assertion fails. Decision 0007 (item 8) records exactly
this: the fixture *unsets* TANISHI_HOME "so the default still follows HOME (the exam needs this)".

Measured on agent/fix/home-isolation with the edit applied (tests/core, memory, core_state, substrate, observability,
frontier, tools/test_honest_failures, tools/test_web_privacy): 2232 passed, 2 failed. One is the test above; the other
(`tests/memory/test_cloud_privacy.py::test_auto_learn_still_works_with_both_modes_off`) fails on origin/main code too,
with or without this change, so it is not ours.

Builders may not edit existing tests, so the conftest commit is not on the branch. What is on it closes the hole
without it: the product now resolves the default at build time, and HOME is a temp folder during every test.

What setting TANISHI_HOME in the suite would still add: a developer's repo `.env` (read by TanishiConfig unless
`_env_file=None`) that names TANISHI_HOME would beat the HOME-derived default. A real environment variable beats
`.env` in pydantic-settings, so setting TANISHI_HOME in the fixture closes that too. CI has no `.env`.

## What I would do (lead's call)

1. Apply the conftest patch below in a "LEAD-authorised (D23)" commit, and in the same lead commit add
   `monkeypatch.delenv("TANISHI_HOME", raising=False)` to the `home` fixture in tests/core_state/test_migrations.py
   (a test that moves HOME and wants the default to follow it says so itself; same kind of lead edit as D11/D14).
   Decision 0007 item 8 then needs a line saying the fixture now sets TANISHI_HOME (D23).
2. Or keep the fixture as is (TANISHI_HOME unset) and accept that `.env` is the remaining developer-machine gap.

Ready patch (applies on this branch):

```diff
--- a/tests/conftest.py
+++ b/tests/conftest.py
@@ def _temporary_tanishi_home(tmp_path_factory):
-    """Point HOME, and so the default TANISHI_HOME (~/.tanishi), and the Core State db at a temp dir.
+    """Point HOME, TANISHI_HOME and the Core State db at a temp dir.
 
-    TANISHI_HOME itself is unset rather than set, so tests that move HOME still see the default
-    path follow it (decision 0007). This uses its own MonkeyPatch, not the test's ``monkeypatch``
-    fixture, so a test that calls ``monkeypatch.undo()`` cannot point HOME back at the real one.
+    TANISHI_HOME is set to the temp home's .tanishi (D23), so it also beats any TANISHI_HOME a developer's shell or
+    .env names. A test that moves HOME and wants the default to follow it unsets TANISHI_HOME itself. This uses its
+    own MonkeyPatch, not the test's ``monkeypatch`` fixture, so a test that calls ``monkeypatch.undo()`` cannot point
+    HOME back at the real one.
     """
@@
-        mp.delenv("TANISHI_HOME", raising=False)
+        mp.setenv("TANISHI_HOME", str(home / ".tanishi"))
```
