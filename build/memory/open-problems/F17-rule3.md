# F17 rule 3: product observations from the strengthener (no product code was changed)

None of these blocks F17. Each is a line or a case the new tests showed to be dead or to fail on input the entry's own
adapters never give. They are listed so the owner of the next F17 change can decide.

1. `tanishi/missions/serve.py`, `Serve.drive`: `if obj is None: return 2` cannot run. `drive` calls `ensure_caps(conn, mid)`
   before it tests `obj`, and for a mission id that does not exist `ensure_caps` fails on the `budgets.mission_id` foreign
   key (sqlite3.IntegrityError) first. `run()` only passes ids it read from the `missions` table, so nothing is wrong in
   practice, but the guard and its exit code 2 are dead. Fix, if wanted: test `obj is None` before `ensure_caps`.
   (Two tests pin it: an unknown id raises `IntegrityError`, and a stubbed `load_objective` returning None reaches the `return 2`.)
2. `tanishi/missions/hands.py`, `Browser.verify_read`: a reply whose `text` is present but is not a string (for example
   `{"ok": true, "text": 5}`) makes the evidence line `len(out.get("text") or "")` raise TypeError instead of returning
   `ok = False`. `Browser.read` always writes a string there, so the adapter cannot produce it; it would only show if
   another writer produced the output. Fix, if wanted: `len(text) if isinstance(text, str) else 0`.
3. `tanishi/missions/hands.py`, `ReadingSession.op_submit`: a tracked request that ends with `requestfailed` is taken as
   answered (it stops being waited for), so the form goes on to read the page instead of raising the unknown-outcome
   TimeoutError. The guard proxy answers an upstream failure with a 504 and `X-Tanishi-Guard: upstream-error`, which is
   caught as unknown, so this only matters for a failure between Chromium and the proxy, before anything was sent. I did
   not find a way to make it send a request and then fail, so this is a question, not a bug report.
