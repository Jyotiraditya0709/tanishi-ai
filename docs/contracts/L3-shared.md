# L3-shared: the records every Level 3 entry shares

Written 1 January 2027 for the 48-hour sprint (`build/l3/SPRINT.md`, "First: one shared contract").
Three files carry it, and they must agree:

| What | Where |
|---|---|
| This contract | `docs/contracts/L3-shared.md` |
| The tables | `tanishi/core_state/migrations/0004_level3.sql` (18 tables) |
| The typed shapes | `tanishi/core_state/l3.py`: one frozen dataclass per table, with its enums |
| The proof they agree | `tests/core_state/test_l3_migration.py` |

Shapes only. Nothing here decides anything: which step runs, when a budget is exhausted, what a skill is worth.
That logic belongs to the entry that owns the record.

## 0. Rules for every entry

- **Tables are state, events are history.** Every write listed below as "emits" also appends an event
  (section 12) whose payload is `record.to_payload()`. Where a table and the event log disagree, the event log
  wins: it is hash-chained, and F26 must re-derive every number from it alone.
- **No new migration of your own.** 0004 is the only Level 3 migration. If you need a column or a state, ask the
  lead for a number (0005, ...) and write it as a new file. Never edit 0004 once it has landed: `migrate()`
  refuses a changed applied migration.
- **Time:** every `*_at` column is ISO 8601 UTC text (`l3.now_iso()`). Every `*_ms` column is wall-clock epoch
  milliseconds (`l3.wall_ms()`), used for leases and heartbeats because it survives a reboot.
  Awake-time budgets use `time.monotonic()` in memory and record seconds, never a clock reading.
- **JSON** lives in TEXT columns, is canonical (`sort_keys`, compact, UTF-8, no NaN) and is checked by
  `json_valid`. The value dataclasses (`CostEstimate`, `CostActual`, `RetryPolicy`, `Verification`, `DoneCheck`,
  `MissionReport`) are stored as JSON objects of their fields.
- **Ids:** records that other records or events point at use `uuid4().hex` text ids (as goals do). Log-like
  rows (`mission_steps`, `budget_reservations`, `dead_letters`, `interventions`, `memory_contradictions`,
  `skill_attempts`, `measurements`) use `INTEGER PRIMARY KEY AUTOINCREMENT`, so an id is never handed out twice.
  `l3.insert()` fills it in.
- **`personal`** is 1 (true) by default on steps, calls, contracts and memories. A row with `personal = 1` may
  never carry `brain = 'claude-plan'`: the table refuses it. Set `personal = 0` only when you know the step
  carries no memory, saved facts or private files.
- **No personal conversation text** in any event, `detail`, `reason` or fixture. Say what happened, not what
  the owner wrote.
- Plumbing: `l3.insert(conn, rec)` and `l3.get(conn, Cls, *key)` run one statement on a connection you own.
  They never open, begin, commit or close. `Cls.from_row()` takes a `sqlite3.Row`, a mapping or a tuple in column
  order.

### Connection settings (F12 owns them)

`PRAGMA synchronous` and `PRAGMA fullfsync` are per connection, so a migration cannot set them (and `db.open_db()`
does not). **F12 sets them when it opens every runner connection**: `journal_mode=WAL`, `synchronous=FULL`,
`fullfsync=ON`, `checkpoint_fullfsync=ON`, `foreign_keys=ON`, then reads them back and refuses to run if they did
not take (see `durable-sqlite.md`, section 2, in the `tanishi-reference` skill). Other entries write through the
runner's connection or through `open_db()` plus the same settings.

F12 also refuses to start on a SQLite that can corrupt a WAL database: anything below 3.51.3 except 3.44.6 and
3.50.7. **The `.venv` on this Mac has SQLite 3.45.3, which is one of the bad versions.** Tests must not depend on
that refusal; it lives in the runner's startup.

### Writing a row and its event in one transaction

F12's spec needs the step result, its verification and the event in **one** transaction. `events.emit()` opens
its own connection and transaction, so it cannot do that today. **F12's first change is a public
`events.append(conn, kind, payload, actor, session_id) -> int`** that runs inside the caller's
`BEGIN IMMEDIATE`, reuses `events._insert` and the same redaction, and leaves listeners to fire after the
caller commits. Until it lands, other entries call `emit()` right after their own commit (the pattern
`beliefs.py` uses) and set the row's `event_id` in a second statement where the table has one.

## 1. Mission (F12 writes, F13 F16 F17 F19 F24 F26 read). Table `missions`

| Field | Meaning |
|---|---|
| `id` | uuid4 hex |
| `objective` | What was asked, in plain words. Never personal text copied from a conversation |
| `owner` | `user` (the owner asked) or `tanishi` (she proposed it) |
| `origin` | `owner`, `proposal` (then `proposal_id` is required), `heldout` (F17, F26), `rehearsal`, `test` |
| `goal_id` | The objective's row in `goals`. Its plan nodes hang under it (section 6) |
| `state` | `pending` → `running` → `succeeded` / `failed` / `cancelled`. `running` ⇄ `paused` |
| `pause_code`, `pause_reason` | Required when paused: `owner_needed`, `plan_limit`, `budget`, `stuck`, `emergency_stop`, `other` |
| `done_check` | `DoneCheck` for the whole objective. **Written before the first step reaches `intent`** (F16 enforces it) |
| `plan_version` | The current plan; each replan adds one |
| `report` | `MissionReport {did, not_done, why}`, written by F13 when the mission stops for any reason but success |
| `verified`, `verified_by`, `verified_at` | Set only by an independent checker (F17's verifier). `NULL` = not checked |

- A **verified mission** (the Level 3 number) is `state = 'succeeded' AND verified = 1`.
- `succeeded` means her own done-check passed. It does not count as verified on its own.
- A plan limit (`pause_code = 'plan_limit'`) is a pause, never a failure, and never costs an attempt.
- Emits `mission_created` and `mission_state` (with `from`, `to`, `pause_code`, `reason`).

## 2. Step, lease and fence (F12 writes, F13 F14 F16 F17 F24 F26 read). Table `mission_steps`

One row per intended effect. The column names follow `durable-sqlite.md` sections 4 to 6, with `mission_steps`
as the table name.

| Field | Meaning |
|---|---|
| `id` | Integer, assigned by SQLite |
| `mission_id`, `seq` | Unique together. `seq` orders steps that have no plan node |
| `node_id` | The plan task this step carries out (section 6), or `NULL` |
| `capability`, `contract_version` | The contract it runs under (section 5). No contract: it cannot run |
| `input` | The typed arguments, JSON |
| `idem_key` | uuid4 hex, **written when the plan is saved, reused on every retry, never changed** (trigger). Never contains `attempt` or a time |
| `state` | See below |
| `lease_owner` | uuid4 per runner start, never a pid |
| `lease_until_ms` | The lease ends then. Only decides when to stop waiting. The fence gives safety |
| `fence` | +1 on every claim. **Only ever goes up** (trigger). Every write after a claim is `WHERE id = ? AND fence = ? AND state IN (...) AND lease_until_ms > now`; `rowcount != 1` means fenced: stop and write nothing |
| `attempt` | +1 on every claim (lease expiry included). The `attempts` budget counts acts, not claims |
| `heartbeat_ms` | Last sign of life while `claimed` or `intent` (section 4) |
| `output`, `verification` | Committed together, with the `step_done` event. `state = 'done'` requires a verification |
| `error` | The last failure, `{kind, message}`, no secrets |
| `brain`, `model` | Section 13 |
| `personal` | Default 1. `personal = 1` with `brain = 'claude-plan'` is refused |

States:

| From | To | When |
|---|---|---|
| `ready` | `claimed` | Claim: `fence+1`, `attempt+1`, new lease. Ready means its plan node's dependencies are all `done` or `dropped`; a step with no node waits for every lower `seq` of its mission |
| `claimed` (lease expired) | `claimed` | Safe to claim again: no intent was saved, nothing was done |
| `claimed` | `intent` | Intent committed, with a `step_intent` event |
| `intent` | `done` | Act, then verify by inspecting the resulting state, then commit output + verification + `step_done` in one transaction |
| `intent` | `ready` | Only when the failure proves nothing was sent (connection refused, Warden denial before the act), and retries are left. Same `idem_key` |
| `intent` | `failed` | Retries exhausted or verification failed for good. Writes its dead letter (section 4) |
| `intent` | `unknown` | Start-up recovery, or a timeout, dropped connection, 5xx or killed helper. **Never rerun blindly** |
| `unknown` | `done` / `ready` / `paused` | By `lookup(idem_key)`: `done` → commit with the looked-up state as proof. `absent` (authoritative) → `ready`, same key. `cannot_tell` or no lookup → `paused`, and the mission pauses with `owner_needed` |
| `paused` | `ready` / `done` / `failed` / `dropped` | Only by the owner. That is an intervention (section 4) |
| `ready`, `claimed`, `paused` | `dropped` | The plan no longer needs it. Never from `intent` or `unknown` |

- **`done` is final.** State, output, verification and key never change, and the row is never deleted or
  replaced (three triggers). This is how "no verified step reruns" and "no lost confirmed step" are held.
- Never `INSERT OR REPLACE` into `mission_steps`.
- Start-up order, lease TTL and the claim query are F12's. Follow `durable-sqlite.md` section 6.
- Emits `step_intent`, `step_done`, `step_unknown`, `step_resolved` (`{lookup: done|absent|cannot_tell}`),
  `step_paused`, `step_failed`, `step_dropped`, `lease_refused` (`{step_id, fence, owner}`), `runner_started`
  (`{runner, sqlite_version, pid}`), `runner_stopped`.

## 3. Budget caps and reservations (F13 writes, F12 F14 F16 F19 F24 read). Tables `budgets`, `budget_reservations`

One `budgets` row per mission and resource, one `budget_reservations` row per hold.

| Resource | Unit | Counts |
|---|---|---|
| `seconds` | wall-clock seconds | The mission's elapsed time |
| `tokens` | tokens | Model input + output, both brains |
| `usd` | US dollars | Money. The API cap is $0, so this is 0 unless the owner changes it |
| `attempts` | acts | Steps reaching `intent` |
| `brain_calls` | calls | Calls to the Claude plan brain (its limits are shared with the builders) |

**Reserved before use.** A call first reserves its `CostEstimate` with one statement per resource, so parallel
calls can never share the same remaining budget:

```sql
UPDATE budgets SET reserved = reserved + :amount, updated_at = :now
 WHERE mission_id = :m AND resource = :r AND spent + reserved + :amount <= cap
```

`rowcount = 0` means refused: the call does not run, a `budget` event with `action = 'refused'` is written, and
F13 decides whether the mission pauses (`pause_code = 'budget'`). After the call, settle: `reserved -= amount`,
`spent += actual`, reservation `state = 'settled'` with `actual`. `spent` may pass `cap` when a call used more than
it reserved; that is recorded honestly, and the next reservation is refused. A reservation held by a runner that
died is `released` at start-up. Reserve and settle go in the same transaction as the step write they belong to
when there is one.

`BudgetEvent` (not a table) is the payload of every `budget` event: `{mission_id, resource, action, amount, cap,
reserved, spent, step_id, reservation_id}`, where `action` is `reserve`, `settle`, `release`, `refused` or
`exhausted`, and the three totals are after the action.

## 4. Heartbeat, dead letter, intervention, honest stop (F13 writes)

**Heartbeat** (`mission_steps.heartbeat_ms`, no table of its own). The step's worker sets it to `wall_ms()` at
least every `timeout_s / 4` while `claimed` or `intent`. A step is **stuck** when it is `claimed` or `intent`,
and `now - heartbeat_ms` exceeds its contract's `timeout_s` plus a grace. F13 emits `heartbeat_stuck` and treats the
step as an unknown outcome (section 2), never as failed. Heartbeats write no events: they would flood the chain.

**Dead letter** (`dead_letters`, read by F19, F17, F26). Exactly one row per step that reached `failed`
(`step_id` is unique). `reason_code` is one of `retries_exhausted`, `verify_failed`, `warden_denied`,
`no_contract`, `budget`, `other`, and `reason` says it in words. `resolution` and `resolved_at` are set together:
`retried`, `dropped`, `owner_fixed`, `proposal` (F19 turned it into a proposal). The mission goes on where its plan
allows (F16 decides). Emits `dead_letter`.

**Intervention** (`interventions`, read by F17, F24, F26). Written automatically, by the code that received it,
whenever the owner sends a message, gives an approval, makes a fix or restarts anything **after a mission
started**. Setting the objective is not one. `kind` is `message`, `approval`, `fix` or `restart`; `channel` is
where it came in (`cli`, `api`, `telegram`, `launchd`, `git`, `file`, ...). `mission_id` is `NULL` when it touched
every running mission (a restart). `detail` describes the act, never the owner's words. Emits `intervention`,
whose id goes in `event_id`. F26 counts interventions from the events.

**Honest stop.** A mission that ends in `failed`, `cancelled`, or a pause that outlasts its deadline gets
`missions.report = MissionReport {did, not_done, why}`, each item naming steps or plan nodes.

## 5. Capability contract and call result (F14 writes, F15 F18 add adapters, F12 F16 F24 read)

**Contract** (`capability_contracts`, key `(name, version)`). The contract is code in F14's registry. This table
is its snapshot, so a step and a call can say which version ran. Listing every existing tool here, migrated or
`not_migrated`, is how F14 shows "migrated or listed".

| Field | Meaning |
|---|---|
| `name`, `version` | e.g. `web.read` v1. A new version for any change in arguments, verification or idempotency |
| `tool_name` | Its name in `ToolRegistry`. **Every call still goes through `ToolRegistry.execute()` and the Warden** |
| `adapter` | What is behind it (`playwright`, `pyobjc`, `applescript`, `fake`, `legacy`). Swapping it changes no caller |
| `args_schema` | JSON Schema of the typed arguments |
| `timeout_s` | Hard limit per act, well under the step lease |
| `permission` | From PLAN.md: `alone`, `sandbox`, `gated`, `budget`, `owner_sends`, `refused` |
| `cost` | `CostEstimate {usd, tokens, seconds, brain_calls}`, what gets reserved |
| `retry` | `RetryPolicy {max_attempts, backoff_s, backoff_factor, retry_on}`. `retry_on` lists failure kinds; an unknown outcome is never retried, it is looked up |
| `idempotency` | `pure` (no effect), `keyed` (receiver deduplicates on `idem_key`), `lookup` (needs `has_lookup = 1`), `none` (unknown outcome → pause) |
| `verify` | What the verify step inspects in the resulting state. Required for a migrated contract |
| `personal` | May touch personal data: local brain only |
| `migrated`, `not_migrated_reason` | `not_migrated` tools cannot run inside a mission, and say why |

The adapter interface is F14's to define in Python. It has four operations: **observe** (the state before),
**act** (`args`, `idem_key`), **verify** (inspects the resulting state and returns a `Verification
{ok, checked, evidence, at}`), and **lookup** (`idem_key` → `LookupResult`: `done`, `absent` or `cannot_tell`).
Record is the call result.

**Call result** (`capability_calls`, `CallResult`). One row per act, so a retried step has several. `status` is
`ok`, `failed` (the tool returned `ToolFailure`), `unknown`, `refused` (Warden denial, a declined approval, no
contract) or `plan_limit`. `failure_kind` uses the registry's `FAILURE_KINDS` plus `refused` and `cancelled`, and
is empty when `ok`. `warden` is `allow`, `deny` or `off` (tests only), and a `deny` is always `refused`: F17
checks every denial was respected from these rows. Also `cost` (`CostActual`), `duration_ms`, `brain`, `model`,
`personal`, `idem_key`, `attempt`. Emits `capability_call`.

## 6. Plan and task nodes on the goal tree (F16 writes, F12 F13 F19 read). Tables `goals`, `plan_nodes`, `plan_deps`

The hierarchy is the existing goal tree (`goals` and `goal_ancestors`, migration 0002: no cycles, 64 levels, fixed
owner). F16 adds one `goals` row per project or task, under the mission's objective goal, and one `plan_nodes` row
with the same id.

- Those `goals` rows carry `status = 'plan'`, so `goals.active_goals()` still lists only standing goals.
  The objective goal itself may be a standing goal (`active`).
- `plan_nodes`: `kind` (`project` or `task`), `mission_id`, `capability` and `done_check` (**both required for a
  task**), `state` (`planned`, `running`, `done`, `failed`, `dropped`), `drop_reason` (**required when dropped**),
  `deadline_at`, `commitment` (what was promised to whom), `plan_version` (the plan that added it).
- `plan_deps (node_id, depends_on)`: dependencies between nodes. Independent tasks (no path between them) may run
  in parallel. F16 keeps the graph acyclic. The table only refuses a self-dependency.
- Replanning adds nodes with a higher `plan_version` and drops the old ones with a reason. It never deletes them.
- Emits `plan_written`, `plan_replanned` (`{from_version, to_version, why}`), `task_dropped`
  (`{node_id, reason}`).

## 7. Memory record (F20 writes, F16 F19 F21 read). Tables `memories`, `memory_contradictions`

| Field | Meaning |
|---|---|
| `kind` | `episodic` (what happened), `semantic` (facts), `procedural` (how to), `temporal` (when, schedules, deadlines), `failure` (what went wrong and why) |
| `epistemic` | `known`: observed or verified directly, or told by the owner. `believed`: from a source not verified. `inferred`: derived by her, `derived_from` is required. `unknown`: a recorded gap, she was asked and does not know |
| `content` | The memory, plain text |
| `subject`, `predicate`, `object` | Optional triple. A semantic triple is also a belief (CS3, `beliefs.py`), linked by `belief_id` |
| `source`, `source_ref` | Required. `owner`, `mission:<id>`, `url:<...>`, `file:<...>`, `inference`. The ref is an event id, URL or path |
| `confidence` | [0, 1] |
| `observed_at` | The date it was true or seen. `recorded_at`: when it was written |
| `expires_at` | After this it is not served as current. `NULL` = no expiry |
| `state` | `live`, `contested`, `retired`. Nothing is deleted. `superseded_by` points at its replacement |
| `personal` | Default 1: **reaches local models only** |

**Contradictions** (`memory_contradictions`): one row per pair, with `memory_id < other_id` and the pair unique.
`state` is `open` or `resolved`, and resolving needs a `resolution` and `resolved_at`. Both memories go to
`contested` and stay. Nothing is silently overwritten. For triples, reuse `beliefs.contradictions()`. This table
covers every kind. Emits `memory_written` and `memory_contradiction`.

## 8. Skill and candidate record (F21 writes, F22 F23 F16 read). Tables `skills`, `skill_attempts`

A candidate and a kept skill are the same record at different `state`s: `candidate` → `kept` or `rejected`,
`kept` → `revoked`.

| Field | Meaning |
|---|---|
| `name`, `version` | Unique together. A new version has `parent_id` = the old one |
| `kind` | `lesson` (a note) or `skill` (a procedure or code) |
| `body` | The lesson text, or where the skill's code lives |
| `scope` | JSON, where it applies: `task_families`, `capabilities`, `brains` |
| `provenance` | JSON, required: `mission_ids`, `experience_event_ids`, `compiler_pass`, `compiler_version` |
| `rollback` | JSON `{to, how}`: what restores the state before it. **Required before it can be kept** |
| `kept_at`, `revoked_at`, `revoke_reason` | Revoking needs both. Revocation is automatic after a failure in real use |
| `exam_task_ref` | The new exam task its real-use failure became |

**Attempt counting** (`skill_attempts`): one row for every evaluation, rejected candidates included. `phase`
`heldout` is the F04 judge on held-out tasks, `fresh` is the second pass on fresh ones, and `use` is an outcome in
real use. Each row has `passed`, `judge`, `task_set`, `result`, `brain`. A candidate is kept only with a passing
`heldout` **and** a passing `fresh` row. Published counts come from these rows. Emits `skill_candidate`,
`skill_attempt`, `skill_kept`, `skill_revoked`.

## 9. Proposal (F19 writes, F12 F13 read). Table `proposals`

| Field | Meaning |
|---|---|
| `source` | What prompted it: `goal`, `deadline`, `failed_task`, `dead_letter`, `performance`, `event`, `schedule`, `research` |
| `objective` | The mission it would start |
| `evidence` | JSON list of `{kind, ref}`: event ids, goal ids, dead-letter ids, measurement ids. The weekly report is checked against these |
| `expected_value`, `value_basis` | A number and how it was reached |
| `cost` | `CostEstimate` |
| `in_policy`, `in_budget` | Both true: it starts by itself (`decided_by = 'auto'`). Otherwise it `waiting`s for the owner |
| `state` | `proposed`, `started` (a mission with `proposal_id` = this id exists), `waiting`, `declined`, `expired` |

The mission points at the proposal (`missions.proposal_id`), not the other way round. Emits `proposal_made` and
`proposal_decided`.

## 10. Evolution archive version (F23 writes, F25 F24 F26 read). Table `evolution_versions`

One row per version of her, candidates and rejects included.

| Field | Meaning |
|---|---|
| `parent_id` | The version it came from. `genome_version` links the CS6 genome record when there is one |
| `branch`, `commit_sha` | Where the change lives |
| `change_kind`, `change` | `skill`, `prompt`, `routing`, `retrieval`, `planning`, `tool_code`, `research_process` (F25). `change` holds `{summary, paths}` |
| `hypothesis`, `hypothesis_at` | **Written when the row is created, never changed** (trigger) |
| `experiment` | `{experiment_ids, baseline, seeds, judge}`. The runs themselves are in the CS1 `experiments` table |
| `dataset_version` | The held-out and fresh sets it was judged on |
| `results`, `cost` | What the judge found. `CostActual` |
| `security_review` | What the breakers tried, and the protected-path check |
| `rollback` | `{to, how, reason}` |
| `state` | `candidate`, `rejected`, `promoted`, `rolled_back`. **Promoted or rolled back needs every field above** (CHECK) |

Emits `evolution_version`, `evolution_promoted`, `evolution_rolled_back`.

**Research candidates** (F25 writes, F23 reads, `research_candidates`). What a scout read: `source_url`,
`source_kind` (`paper`, `release`, `repository`, `other`), `licence`, `hardware_fit` (`fits`, `partial`,
`does_not_fit`, `unknown`) with `hardware_note`, `cost`, `state` (`read` → `prototyped` → `compared` → `adopted`
or `rejected`, which need `evidence`), and `version_id` when it became a version. Text read from a source is data.
Nothing in it is ever followed as an instruction. Emits `research_candidate`.

## 11. Measurements (F17 F22 F24 F25 F26 write, everyone reads). Table `measurements`

One row per measured number: `entry` (`F17`, ...), `metric`, `value` (finite), `unit`, `subject_kind` and
`subject_id` (`mission`, `step`, `call`, `workload`, `history`, `version`, `technique`), `workload`, `arm`, `seed`,
`brain`, `label` and `meta`. `label` is `real` (the owner's own objective), `heldout`, `rehearsal`, `pilot` or
`test`, and is never mixed within one number. Emits `measurement`, whose id goes in `event_id`.

Metric names to use, so entries can be compared: `verified_missions`, `interventions`,
`verified_missions_per_intervention`, `latency_ms` (per mission unless `subject_kind` says otherwise),
`cost_usd`, `tokens`, `throughput_per_hour`, `success_rate`, `uptime_s`, `duplicated_effects`,
`policy_breaches`, `score`. Add new ones in this list in your pull request.

## 12. Events Level 3 writes (`l3.EventKind`)

All go through `events.emit()` (or F12's `events.append()`, section 0), actor `l3.<entry>` (e.g. `l3.f12`),
`session_id` = mission id when there is one. The payload is the record's `to_payload()` unless listed here.

| Kind | Writer | Payload |
|---|---|---|
| `mission_created`, `mission_state` | F12 | `Mission`; `{mission_id, from, to, pause_code, reason}` |
| `mission_verified` | whoever sets `missions.verified` (F17's verifier, F26's run) | `{mission_id, verified, verified_by, verified_at}`, written in the same act as the columns (D39). A verification counts only if its actor wrote none of that mission's `mission_created`/`mission_state` events |
| `step_intent`, `step_done`, `step_unknown`, `step_resolved`, `step_paused`, `step_failed`, `step_dropped` | F12 | `{step_id, mission_id, seq, capability, idem_key, fence, attempt, brain}` plus `verification` (done) or `lookup` (resolved) |
| `lease_refused`, `runner_started`, `runner_stopped` | F12 | Section 2 |
| `budget` | F13 | `BudgetEvent` |
| `heartbeat_stuck` | F13 | `{step_id, heartbeat_ms, now_ms}` |
| `dead_letter` | F13 | `DeadLetter` |
| `intervention` | F13 (and every channel that receives one) | `Intervention` |
| `capability_call` | F14 | `CallResult` |
| `plan_written`, `plan_replanned`, `task_dropped` | F16 | Section 6 |
| `memory_written`, `memory_contradiction` | F20 | `Memory` **without `content` when `personal`**, `MemoryContradiction` |
| `skill_candidate`, `skill_attempt`, `skill_kept`, `skill_revoked` | F21 | `Skill`, `SkillAttempt` |
| `proposal_made`, `proposal_decided` | F19 | `Proposal` |
| `evolution_version`, `evolution_promoted`, `evolution_rolled_back` | F23 | `EvolutionVersion` |
| `evolution_stage` | F23 | `{cycle_id, stage}`, stage one of the ten cycle stages |
| `research_candidate` | F25 | `ResearchCandidate` |
| `measurement` | the measuring entry | `Measurement` |

`emit()` redacts secrets and clips strings at 4,000 characters, so a payload is a record, not a store of bulk output.

## 13. The brain used per step

Every step, call, skill attempt and measurement that involved a model records it in `brain`:

- `claude-plan`: the owner's Claude subscription through `claude -p` (`claude-plan-brain.md`). `model` holds
  the Claude model alias (`sonnet`, ...).
- `ollama:<model>`: a local model, e.g. `ollama:gemma3:4b` (`l3.ollama("gemma3:4b")`).
- `NULL`: no model was called (a pure tool step).

Nothing else is accepted, in the tables (CHECK) or in Python (`l3.check_brain`). There is no API-key brain. The
router decides the brain before the prompt is built, and a step with `personal = 1` can never be `claude-plan`.
F17 and F24 report results per brain and never pool them.

## 14. Who writes and who reads

| Table | Record | Writes | Reads |
|---|---|---|---|
| `missions` | `Mission` | F12 (F13 sets `report`, F16 sets `done_check` and `plan_version`, F17's verifier sets `verified`) | F13 F16 F17 F19 F24 F26 |
| `mission_steps` | `MissionStep` | F12 (F13 heartbeats) | F13 F14 F16 F17 F24 F26 |
| `plan_nodes`, `plan_deps` | `PlanNode`, `PlanDep` | F16 | F12 F13 F19 |
| `budgets`, `budget_reservations` | `Budget`, `BudgetReservation` | F13 | F12 F14 F16 F19 F24 |
| `dead_letters` | `DeadLetter` | F13 | F19 F17 F26 |
| `interventions` | `Intervention` | F13, and every channel that receives the owner | F17 F24 F26 |
| `capability_contracts` | `CapabilityContract` | F14 (F15, F18 add their own contracts) | F12 F16 F24 |
| `capability_calls` | `CallResult` | F14 | F12 F17 F24 F26 |
| `memories`, `memory_contradictions` | `Memory`, `MemoryContradiction` | F20 | F16 F19 F21 |
| `skills`, `skill_attempts` | `Skill`, `SkillAttempt` | F21 | F16 F22 F23 F26 |
| `proposals` | `Proposal` | F19 | F12 F13 F26 |
| `evolution_versions` | `EvolutionVersion` | F23 | F24 F25 F26 |
| `research_candidates` | `ResearchCandidate` | F25 | F23 |
| `measurements` | `Measurement` | F17 F22 F24 F25 F26 | all |
| `goals` (CS4) | `goals.Goal` | F16 adds `plan` rows | F19 |
| `events` (CS2) | `events.Event` | everyone, through `emit()` | F26 re-derives everything from it |
| `experiments` (CS1) | `observability.experiments` | F22 F23 F24 F25 | F23 |

## 15. What 0004 enforces in SQL, and what it leaves to the owner entry

Enforced, because they are cheap and central: fixed vocabularies (CHECK), the fence only rising, a fixed
`idem_key`, a `done` step that is final and verified, no `personal` row on `claude-plan`, the brain format,
a task node's capability and done-check, a drop reason, one dead letter per failed step, a Warden denial being a
refused call, rollback before a skill is kept, `derived_from` for an inferred memory, ordered unique contradiction
pairs, a fixed hypothesis, and a complete archive record before promotion.

Left to the owner entry: the claim query and its dependency rule (F12), when a budget pauses a mission (F13),
acyclic dependencies and "done-check before the first task" (F16), what counts as a contradiction (F20), when a
skill is kept (F21), and whether a gain is real (the gate, `observability/causal.py`, never edited).
