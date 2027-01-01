# core_state

### tanishi/core_state/__init__.py (5 lines)
Core State: the versioned SQLite database for everything that makes Tanishi her.

### tanishi/core_state/beliefs.py (351 lines)
Belief store with evidence (node CS3).
- L49 class **Belief**
- L62 class **Evidence**
- L71 `connect()` One migrated Core State connection, for callers that make many calls (the legacy importer).
- L82 `add_belief(subject, predicate, object, confidence, source, evidence_event_id)` Store a new belief. If a live belief disagrees with it, both become contested and a conflict event is written.
- L97 `add_belief_if_absent(belief_id, subject, predicate, object, confidence, source, *, conn)` Like add_belief, under a caller-chosen id; returns None and writes nothing if that id exists (for importers).
- L108 `find(subject, predicate, text, *, conn)` Beliefs of any status matching every given filter. `subject` and `predicate` match exactly; `text` is a litera...
- L132 `contradictions(belief)` Live beliefs that disagree with the stored belief of this id. Empty if it is not live or not stored.
- L145 `retire(belief_id, reason, code, *, conn)` Mark a belief retired. The row and its evidence stay.
- L191 `reactivate(belief_id, *, conn)` Bring a retired belief back to life (active, or contested if a live belief now disagrees with it).
- L220 `evidence_for(belief_id)` Evidence rows of a belief, oldest first: what supports it, and the reasons it was retired.

### tanishi/core_state/continuity.py (104 lines)
Continuity Test v0 (node CS7): is a restored instance still her?
- L37 class **ContinuityResult**
  - L43 `passed()`
- L47 `normalise(text)` The form answers are compared in: NFKC, case folded, single spaces, no punctuation at either end.
- L56 `load_questions(questions_file)` Read and check the question file. Raises OSError if unreadable, ValueError if malformed.
- L92 `run(questions_file, home, answerer)` Ask every question of the instance at `home` and score the answers.

### tanishi/core_state/db.py (291 lines)
Open the Core State database and apply its numbered migrations.
- L49 `tanishi_home()` $TANISHI_HOME, else ~/.tanishi.
- L54 `default_path()`
- L76 `resolve_path(path)` Explicit path, else $TANISHI_CORE_STATE_DB, else $TANISHI_HOME/core_state.db.
- L94 `open_db(path)` Open (creating if needed) the Core State database with WAL and foreign keys on.
- L261 `migrate(conn)` Apply pending migrations, one transaction each. Returns the schema version.

### tanishi/core_state/events.py (420 lines)
The event log: every action Tanishi takes, append-only and hash-chained (node CS2).
- L107 class **Event**
- L91 `current_task()` (task_id, session_id) of the task this code runs for, or (None, None) outside any task.
- L97 `task_scope(task_id, session_id)` Make `task_id` and `session_id` the current task for the code inside the block.
- L118 `redact(value)` A copy of `value` with every secret-shaped string (and dict key) replaced by a marker.
- L198 `add_listener(fn)` Call `fn(id, kind, payload)` after every successful emit(). Adding the same function twice is a no-op.
- L204 `remove_listener(fn)`
- L217 `emit(kind, payload, actor, session_id)` Append one event to the Core State log and return its id.
- L342 `verify_chain(conn)` Walk the log in id order. (True, None) if intact, else (False, id of the first missing or broken row).
- L386 `iter_events(kind, since)` Events in id order, read lazily. `kind` matches exactly; `since` keeps rows with ts >= since.

### tanishi/core_state/genome.py (111 lines)
Genome: one machine-readable record per version of Tanishi (CS6).
- L17 `record_version(version, parent, genes_changed, compiler_version, substrate_version, arena, attribution, mirror_id)` Append the genome record for `version` to the Core State database.

### tanishi/core_state/goals.py (105 lines)
Goals: the user's goal tree and Tanishi's own goals in one ranked table (node CS4).
- L34 class **Goal**
- L66 `add_goal(title, owner, parent_id, rank)` Add an active goal.
- L101 `active_goals()` Every active goal: all of the user's first, then Tanishi's; within each, highest rank first.

### tanishi/core_state/predictions.py (414 lines)
The prediction ledger (node CS5): before an action she writes what she expects, after it reality scores her.
- L53 class **AlreadyResolvedError** resolve() was called on a prediction that has already been scored.
- L61 `on_resolve(hook)` Register `hook(prediction_id, expected)` to run after each resolve() commits. Registering twice is a no-op.
- L118 `predict(about, expected, confidence)` Write a prediction and return its id.
- L157 `resolve(prediction_id, actual)` Score a prediction against what happened and return its Brier score for the success field.
- L251 `predict_value(about, expected, confidence)` Write a prediction of numbers (`{"gain": 0.05}`) and return its id. Resolve it with resolve_value().
- L288 `resolve_value(prediction_id, actual)` Store what was measured for a value prediction and return the error, actual minus expected, per field the two
- L310 `calibration(about_prefix)` Brier score and reliability bins over the resolved predictions whose `about` starts with `about_prefix`.
- L351 `unresolved_older_than(hours)` Unresolved predictions made more than `hours` ago, oldest first, as `{"id", "about", "ts", "confidence"}`.
- L386 `tool_forecast(tool_name)` (probability of success, expected latency in ms or None) for the next call of `tool_name`.

### tanishi/core_state/snapshot.py (410 lines)
Encrypted, signed snapshots of the Core State and restore into an empty home (node CS7).
- L64 class **SnapshotError** A snapshot could not be written, or a bundle was refused.
- L95 `snapshot(dest_dir, home)` Write one encrypted, signed bundle of `home` (default $TANISHI_HOME) into `dest_dir` and return its path.
- L278 `restore(bundle, home)` Restore `bundle` into `home`, which must be missing or an empty directory.
