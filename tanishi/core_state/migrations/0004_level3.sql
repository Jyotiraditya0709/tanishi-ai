-- 0004: every table Level 3 needs (F12 to F26), one migration for the whole sprint.
-- The contract is docs/contracts/L3-shared.md. The Python shapes are tanishi/core_state/l3.py.
-- Never edit this file once a real database exists: add a new migration instead (decision 0007).
-- Ask the lead for the next number. Do not put a semicolon in a comment: migrate() splits this file on them.
--
-- Conventions, as in 0001:
--   *_at columns are ISO 8601 UTC text. *_ms columns are wall-clock epoch milliseconds (leases, heartbeats).
--   JSON lives in TEXT columns and must be valid JSON or NULL.
--   Every confidence is a number in [0, 1].
--   A brain is NULL (no model call), 'claude-plan', or 'ollama:<model>'.
--   personal = 1 means the row carries personal data, so only a local model may see it. 1 is the default.
--
-- PRAGMA synchronous=FULL and fullfsync=ON are per connection and cannot be set here. F12 sets them when it
-- opens the runner's connection (see L3-shared.md, section 0).

-- ---------------------------------------------------------------- F19: proposals (her own work)

CREATE TABLE proposals (
    id TEXT PRIMARY KEY NOT NULL,
    source TEXT NOT NULL CHECK (source IN
        ('goal', 'deadline', 'failed_task', 'dead_letter', 'performance', 'event', 'schedule', 'research')),
    objective TEXT NOT NULL CHECK (objective <> ''),
    evidence TEXT NOT NULL CHECK (json_valid(evidence) AND json_type(evidence) = 'array'),
    expected_value REAL NOT NULL,
    value_basis TEXT,
    cost TEXT NOT NULL CHECK (json_valid(cost)),
    in_policy INTEGER NOT NULL CHECK (in_policy IN (0, 1)),
    in_budget INTEGER NOT NULL CHECK (in_budget IN (0, 1)),
    state TEXT NOT NULL DEFAULT 'proposed' CHECK (state IN ('proposed', 'started', 'waiting', 'declined', 'expired')),
    decided_by TEXT CHECK (decided_by IS NULL OR decided_by IN ('auto', 'owner')),
    decided_at TEXT,
    reason TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX proposals_state_created ON proposals(state, created_at);

-- ---------------------------------------------------------------- F12: missions

CREATE TABLE missions (
    id TEXT PRIMARY KEY NOT NULL,
    objective TEXT NOT NULL CHECK (objective <> ''),
    owner TEXT NOT NULL CHECK (owner IN ('user', 'tanishi')),
    origin TEXT NOT NULL CHECK (origin IN ('owner', 'proposal', 'heldout', 'rehearsal', 'test')),
    goal_id TEXT REFERENCES goals(id),
    proposal_id TEXT REFERENCES proposals(id),
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN
        ('pending', 'running', 'paused', 'succeeded', 'failed', 'cancelled')),
    pause_code TEXT CHECK (pause_code IS NULL OR pause_code IN
        ('owner_needed', 'plan_limit', 'budget', 'stuck', 'emergency_stop', 'other')),
    pause_reason TEXT,
    done_check TEXT CHECK (done_check IS NULL OR json_valid(done_check)),
    plan_version INTEGER NOT NULL DEFAULT 0 CHECK (plan_version >= 0),
    deadline_at TEXT,
    report TEXT CHECK (report IS NULL OR json_valid(report)),
    verified INTEGER CHECK (verified IS NULL OR verified IN (0, 1)),
    verified_by TEXT,
    verified_at TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    CHECK (state <> 'paused' OR pause_code IS NOT NULL),
    CHECK (origin <> 'proposal' OR proposal_id IS NOT NULL)
);

CREATE INDEX missions_state ON missions(state);
CREATE INDEX missions_goal_id ON missions(goal_id);
CREATE INDEX missions_proposal_id ON missions(proposal_id);
CREATE INDEX missions_created_at ON missions(created_at);

-- ---------------------------------------------------------------- F16: plan nodes on top of the goal tree
-- Each project or task is a row in goals (the tree, its parent and owner) plus one row here.
-- Those goals rows carry status 'plan', so active_goals() keeps listing only standing goals.

CREATE TABLE plan_nodes (
    goal_id TEXT PRIMARY KEY NOT NULL REFERENCES goals(id),
    mission_id TEXT NOT NULL REFERENCES missions(id),
    kind TEXT NOT NULL CHECK (kind IN ('project', 'task')),
    capability TEXT,
    done_check TEXT CHECK (done_check IS NULL OR json_valid(done_check)),
    state TEXT NOT NULL DEFAULT 'planned' CHECK (state IN ('planned', 'running', 'done', 'failed', 'dropped')),
    drop_reason TEXT,
    deadline_at TEXT,
    commitment TEXT,
    plan_version INTEGER NOT NULL DEFAULT 1 CHECK (plan_version >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (kind <> 'task' OR (capability IS NOT NULL AND capability <> '' AND done_check IS NOT NULL)),
    CHECK (state <> 'dropped' OR (drop_reason IS NOT NULL AND drop_reason <> ''))
);

CREATE INDEX plan_nodes_mission_state ON plan_nodes(mission_id, state);

CREATE TABLE plan_deps (
    node_id TEXT NOT NULL REFERENCES plan_nodes(goal_id),
    depends_on TEXT NOT NULL REFERENCES plan_nodes(goal_id),
    PRIMARY KEY (node_id, depends_on),
    CHECK (node_id <> depends_on)
) WITHOUT ROWID;

CREATE INDEX plan_deps_depends_on ON plan_deps(depends_on, node_id);

-- ---------------------------------------------------------------- F12: steps, lease and fence

CREATE TABLE mission_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id TEXT NOT NULL REFERENCES missions(id),
    seq INTEGER NOT NULL CHECK (seq >= 0),
    node_id TEXT REFERENCES plan_nodes(goal_id),
    capability TEXT NOT NULL CHECK (capability <> ''),
    contract_version INTEGER,
    input TEXT NOT NULL CHECK (json_valid(input)),
    output TEXT CHECK (output IS NULL OR json_valid(output)),
    verification TEXT CHECK (verification IS NULL OR json_valid(verification)),
    error TEXT CHECK (error IS NULL OR json_valid(error)),
    idem_key TEXT NOT NULL UNIQUE CHECK (idem_key <> ''),
    state TEXT NOT NULL DEFAULT 'ready' CHECK (state IN
        ('ready', 'claimed', 'intent', 'unknown', 'done', 'failed', 'paused', 'dropped')),
    lease_owner TEXT,
    lease_until_ms INTEGER NOT NULL DEFAULT 0,
    fence INTEGER NOT NULL DEFAULT 0 CHECK (fence >= 0),
    attempt INTEGER NOT NULL DEFAULT 0 CHECK (attempt >= 0),
    heartbeat_ms INTEGER NOT NULL DEFAULT 0,
    brain TEXT CHECK (brain IS NULL OR brain = 'claude-plan' OR (brain LIKE 'ollama:_%' AND brain NOT LIKE '% %')),
    model TEXT,
    personal INTEGER NOT NULL DEFAULT 1 CHECK (personal IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE (mission_id, seq),
    CHECK (NOT (personal = 1 AND brain = 'claude-plan')),
    CHECK (state <> 'done' OR verification IS NOT NULL)
);

CREATE INDEX mission_steps_state_lease ON mission_steps(state, lease_until_ms);
CREATE INDEX mission_steps_node_id ON mission_steps(node_id);

-- The fence only ever goes up: a stale runner can never wind it back.
CREATE TRIGGER mission_steps_fence_up BEFORE UPDATE OF fence ON mission_steps WHEN NEW.fence < OLD.fence
BEGIN
    SELECT RAISE(ABORT, 'mission step fence can only go up');
END;

-- One key per intended effect, written with the plan and reused on every retry.
CREATE TRIGGER mission_steps_key_fixed BEFORE UPDATE OF idem_key ON mission_steps WHEN NEW.idem_key IS NOT OLD.idem_key
BEGIN
    SELECT RAISE(ABORT, 'mission step idem_key cannot change');
END;

-- A confirmed step is final: its state, output and verification never change and it is never deleted.
CREATE TRIGGER mission_steps_done_final BEFORE UPDATE ON mission_steps
WHEN OLD.state = 'done' AND (NEW.state IS NOT 'done' OR NEW.output IS NOT OLD.output
    OR NEW.verification IS NOT OLD.verification OR NEW.idem_key IS NOT OLD.idem_key)
BEGIN
    SELECT RAISE(ABORT, 'a done mission step is final');
END;

CREATE TRIGGER mission_steps_done_kept BEFORE DELETE ON mission_steps WHEN OLD.state = 'done'
BEGIN
    SELECT RAISE(ABORT, 'a done mission step is final');
END;

-- INSERT OR REPLACE deletes the old row without firing the delete trigger, so refuse it here.
CREATE TRIGGER mission_steps_no_replace_done BEFORE INSERT ON mission_steps
BEGIN
    SELECT RAISE(ABORT, 'a done mission step is final')
        WHERE EXISTS (SELECT 1 FROM mission_steps WHERE state = 'done'
            AND (id = NEW.id OR idem_key = NEW.idem_key OR (mission_id = NEW.mission_id AND seq = NEW.seq)));
END;

-- ---------------------------------------------------------------- F13: budgets, reservations, dead letters, interventions

CREATE TABLE budgets (
    mission_id TEXT NOT NULL REFERENCES missions(id),
    resource TEXT NOT NULL CHECK (resource IN ('seconds', 'tokens', 'usd', 'attempts', 'brain_calls')),
    cap REAL NOT NULL CHECK (cap >= 0),
    reserved REAL NOT NULL DEFAULT 0 CHECK (reserved >= 0),
    spent REAL NOT NULL DEFAULT 0 CHECK (spent >= 0),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (mission_id, resource)
) WITHOUT ROWID;

CREATE TABLE budget_reservations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id TEXT NOT NULL,
    resource TEXT NOT NULL,
    step_id INTEGER REFERENCES mission_steps(id),
    amount REAL NOT NULL CHECK (amount >= 0),
    actual REAL CHECK (actual IS NULL OR actual >= 0),
    state TEXT NOT NULL DEFAULT 'held' CHECK (state IN ('held', 'settled', 'released')),
    created_at TEXT NOT NULL,
    settled_at TEXT,
    FOREIGN KEY (mission_id, resource) REFERENCES budgets(mission_id, resource),
    CHECK (state <> 'settled' OR actual IS NOT NULL)
);

CREATE INDEX budget_reservations_mission_state ON budget_reservations(mission_id, resource, state);
CREATE INDEX budget_reservations_step_id ON budget_reservations(step_id);

CREATE TABLE dead_letters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id TEXT NOT NULL REFERENCES missions(id),
    step_id INTEGER NOT NULL UNIQUE REFERENCES mission_steps(id),
    capability TEXT NOT NULL,
    reason_code TEXT NOT NULL CHECK (reason_code <> ''),
    reason TEXT NOT NULL CHECK (reason <> ''),
    attempts INTEGER NOT NULL CHECK (attempts >= 0),
    last_error TEXT CHECK (last_error IS NULL OR json_valid(last_error)),
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution TEXT CHECK (resolution IS NULL OR resolution IN ('retried', 'dropped', 'owner_fixed', 'proposal')),
    CHECK ((resolved_at IS NULL) = (resolution IS NULL))
);

CREATE INDEX dead_letters_mission_id ON dead_letters(mission_id);
CREATE INDEX dead_letters_open ON dead_letters(resolved_at, created_at);

CREATE TABLE interventions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mission_id TEXT REFERENCES missions(id),
    kind TEXT NOT NULL CHECK (kind IN ('message', 'approval', 'fix', 'restart')),
    channel TEXT NOT NULL CHECK (channel <> ''),
    detail TEXT,
    event_id INTEGER REFERENCES events(id)
);

CREATE INDEX interventions_mission_id ON interventions(mission_id);
CREATE INDEX interventions_ts ON interventions(ts);
CREATE INDEX interventions_event_id ON interventions(event_id);

-- ---------------------------------------------------------------- F14: capability contracts and calls

CREATE TABLE capability_contracts (
    name TEXT NOT NULL CHECK (name <> ''),
    version INTEGER NOT NULL CHECK (version >= 1),
    tool_name TEXT NOT NULL,
    adapter TEXT NOT NULL,
    description TEXT NOT NULL,
    args_schema TEXT NOT NULL CHECK (json_valid(args_schema) AND json_type(args_schema) = 'object'),
    timeout_s REAL NOT NULL CHECK (timeout_s > 0),
    permission TEXT NOT NULL CHECK (permission IN
        ('alone', 'sandbox', 'gated', 'budget', 'owner_sends', 'refused')),
    cost TEXT NOT NULL CHECK (json_valid(cost)),
    retry TEXT NOT NULL CHECK (json_valid(retry)),
    idempotency TEXT NOT NULL CHECK (idempotency IN ('pure', 'keyed', 'lookup', 'none')),
    has_lookup INTEGER NOT NULL CHECK (has_lookup IN (0, 1)),
    verify TEXT NOT NULL,
    personal INTEGER NOT NULL DEFAULT 1 CHECK (personal IN (0, 1)),
    migrated TEXT NOT NULL CHECK (migrated IN ('contract', 'not_migrated')),
    not_migrated_reason TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (name, version),
    CHECK (idempotency <> 'lookup' OR has_lookup = 1),
    CHECK (migrated = 'contract' OR (not_migrated_reason IS NOT NULL AND not_migrated_reason <> '')),
    CHECK (migrated = 'not_migrated' OR verify <> '')
) WITHOUT ROWID;

CREATE INDEX capability_contracts_tool_name ON capability_contracts(tool_name);

CREATE TABLE capability_calls (
    id TEXT PRIMARY KEY NOT NULL,
    capability TEXT NOT NULL,
    contract_version INTEGER,
    mission_id TEXT REFERENCES missions(id),
    step_id INTEGER REFERENCES mission_steps(id),
    idem_key TEXT,
    attempt INTEGER NOT NULL DEFAULT 1 CHECK (attempt >= 1),
    status TEXT NOT NULL CHECK (status IN ('ok', 'failed', 'unknown', 'refused', 'plan_limit')),
    failure_kind TEXT,
    warden TEXT NOT NULL CHECK (warden IN ('allow', 'deny', 'off')),
    output TEXT CHECK (output IS NULL OR json_valid(output)),
    verification TEXT CHECK (verification IS NULL OR json_valid(verification)),
    cost TEXT NOT NULL CHECK (json_valid(cost)),
    duration_ms REAL NOT NULL CHECK (duration_ms >= 0),
    brain TEXT CHECK (brain IS NULL OR brain = 'claude-plan' OR (brain LIKE 'ollama:_%' AND brain NOT LIKE '% %')),
    model TEXT,
    personal INTEGER NOT NULL DEFAULT 1 CHECK (personal IN (0, 1)),
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    event_id INTEGER REFERENCES events(id),
    CHECK (NOT (personal = 1 AND brain = 'claude-plan')),
    CHECK (status <> 'ok' OR failure_kind IS NULL),
    CHECK (warden <> 'deny' OR status = 'refused')
);

CREATE INDEX capability_calls_step_id ON capability_calls(step_id);
CREATE INDEX capability_calls_mission_id ON capability_calls(mission_id);
CREATE INDEX capability_calls_capability_started ON capability_calls(capability, started_at);
CREATE INDEX capability_calls_idem_key ON capability_calls(idem_key);
CREATE INDEX capability_calls_event_id ON capability_calls(event_id);

-- ---------------------------------------------------------------- F20: memory that knows what it knows

CREATE TABLE memories (
    id TEXT PRIMARY KEY NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('episodic', 'semantic', 'procedural', 'temporal', 'failure')),
    epistemic TEXT NOT NULL CHECK (epistemic IN ('known', 'believed', 'inferred', 'unknown')),
    content TEXT NOT NULL CHECK (content <> ''),
    subject TEXT,
    predicate TEXT,
    object TEXT,
    source TEXT NOT NULL CHECK (source <> ''),
    source_ref TEXT,
    derived_from TEXT CHECK (derived_from IS NULL OR (json_valid(derived_from) AND json_type(derived_from) = 'array')),
    confidence REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    personal INTEGER NOT NULL DEFAULT 1 CHECK (personal IN (0, 1)),
    state TEXT NOT NULL DEFAULT 'live' CHECK (state IN ('live', 'contested', 'retired')),
    belief_id TEXT REFERENCES beliefs(id),
    superseded_by TEXT REFERENCES memories(id),
    observed_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    expires_at TEXT,
    updated_at TEXT NOT NULL,
    CHECK (epistemic <> 'inferred' OR derived_from IS NOT NULL),
    CHECK (superseded_by IS NULL OR superseded_by <> id)
);

CREATE INDEX memories_kind_state ON memories(kind, state);
CREATE INDEX memories_subject_predicate ON memories(subject, predicate);
CREATE INDEX memories_expires_at ON memories(expires_at);
CREATE INDEX memories_belief_id ON memories(belief_id);
CREATE INDEX memories_superseded_by ON memories(superseded_by);

CREATE TABLE memory_contradictions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id TEXT NOT NULL REFERENCES memories(id),
    other_id TEXT NOT NULL REFERENCES memories(id),
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'resolved')),
    note TEXT,
    resolution TEXT,
    detected_at TEXT NOT NULL,
    resolved_at TEXT,
    event_id INTEGER REFERENCES events(id),
    UNIQUE (memory_id, other_id),
    CHECK (memory_id < other_id),
    CHECK (state <> 'resolved' OR (resolved_at IS NOT NULL AND resolution IS NOT NULL))
);

CREATE INDEX memory_contradictions_other_id ON memory_contradictions(other_id);
CREATE INDEX memory_contradictions_state ON memory_contradictions(state);

-- ---------------------------------------------------------------- F21: skills and candidates

CREATE TABLE skills (
    id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL CHECK (name <> ''),
    version INTEGER NOT NULL CHECK (version >= 1),
    kind TEXT NOT NULL CHECK (kind IN ('lesson', 'skill')),
    state TEXT NOT NULL DEFAULT 'candidate' CHECK (state IN ('candidate', 'rejected', 'kept', 'revoked')),
    body TEXT NOT NULL CHECK (body <> ''),
    scope TEXT NOT NULL CHECK (json_valid(scope)),
    provenance TEXT NOT NULL CHECK (json_valid(provenance)),
    parent_id TEXT REFERENCES skills(id),
    rollback TEXT CHECK (rollback IS NULL OR json_valid(rollback)),
    revoke_reason TEXT,
    exam_task_ref TEXT,
    created_at TEXT NOT NULL,
    kept_at TEXT,
    revoked_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (name, version),
    CHECK (state NOT IN ('kept', 'revoked') OR (kept_at IS NOT NULL AND rollback IS NOT NULL)),
    CHECK (state <> 'revoked' OR (revoked_at IS NOT NULL AND revoke_reason IS NOT NULL))
);

CREATE INDEX skills_state ON skills(state);
CREATE INDEX skills_parent_id ON skills(parent_id);

CREATE TABLE skill_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id TEXT NOT NULL REFERENCES skills(id),
    phase TEXT NOT NULL CHECK (phase IN ('heldout', 'fresh', 'use')),
    passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
    judge TEXT NOT NULL,
    task_set TEXT,
    mission_id TEXT REFERENCES missions(id),
    result TEXT CHECK (result IS NULL OR json_valid(result)),
    brain TEXT CHECK (brain IS NULL OR brain = 'claude-plan' OR (brain LIKE 'ollama:_%' AND brain NOT LIKE '% %')),
    ts TEXT NOT NULL,
    event_id INTEGER REFERENCES events(id)
);

CREATE INDEX skill_attempts_skill_phase ON skill_attempts(skill_id, phase);
CREATE INDEX skill_attempts_mission_id ON skill_attempts(mission_id);
CREATE INDEX skill_attempts_event_id ON skill_attempts(event_id);

-- ---------------------------------------------------------------- F23: the evolution archive

CREATE TABLE evolution_versions (
    id TEXT PRIMARY KEY NOT NULL,
    parent_id TEXT REFERENCES evolution_versions(id),
    genome_version TEXT REFERENCES genome(version),
    branch TEXT,
    commit_sha TEXT,
    change_kind TEXT NOT NULL CHECK (change_kind IN
        ('skill', 'prompt', 'routing', 'retrieval', 'planning', 'tool_code', 'research_process')),
    change TEXT NOT NULL CHECK (json_valid(change)),
    hypothesis TEXT NOT NULL CHECK (hypothesis <> ''),
    hypothesis_at TEXT NOT NULL,
    experiment TEXT CHECK (experiment IS NULL OR json_valid(experiment)),
    dataset_version TEXT,
    results TEXT CHECK (results IS NULL OR json_valid(results)),
    cost TEXT CHECK (cost IS NULL OR json_valid(cost)),
    security_review TEXT CHECK (security_review IS NULL OR json_valid(security_review)),
    rollback TEXT CHECK (rollback IS NULL OR json_valid(rollback)),
    state TEXT NOT NULL DEFAULT 'candidate' CHECK (state IN ('candidate', 'rejected', 'promoted', 'rolled_back')),
    created_at TEXT NOT NULL,
    promoted_at TEXT,
    rolled_back_at TEXT,
    CHECK (parent_id IS NULL OR parent_id <> id),
    CHECK (state NOT IN ('promoted', 'rolled_back') OR (commit_sha IS NOT NULL AND experiment IS NOT NULL
        AND dataset_version IS NOT NULL AND results IS NOT NULL AND cost IS NOT NULL
        AND security_review IS NOT NULL AND rollback IS NOT NULL AND promoted_at IS NOT NULL)),
    CHECK (state <> 'rolled_back' OR rolled_back_at IS NOT NULL)
);

CREATE INDEX evolution_versions_parent_id ON evolution_versions(parent_id);
CREATE INDEX evolution_versions_state ON evolution_versions(state);
CREATE INDEX evolution_versions_genome_version ON evolution_versions(genome_version);

-- The hypothesis is written first and never rewritten to fit the result.
CREATE TRIGGER evolution_versions_hypothesis_fixed BEFORE UPDATE OF hypothesis, hypothesis_at ON evolution_versions
WHEN NEW.hypothesis IS NOT OLD.hypothesis OR NEW.hypothesis_at IS NOT OLD.hypothesis_at
BEGIN
    SELECT RAISE(ABORT, 'an evolution hypothesis cannot change once written');
END;

-- ---------------------------------------------------------------- F25: what the scouts read

CREATE TABLE research_candidates (
    id TEXT PRIMARY KEY NOT NULL,
    source_url TEXT NOT NULL CHECK (source_url <> ''),
    source_kind TEXT NOT NULL CHECK (source_kind IN ('paper', 'release', 'repository', 'other')),
    title TEXT NOT NULL,
    summary TEXT,
    licence TEXT NOT NULL,
    hardware_fit TEXT NOT NULL CHECK (hardware_fit IN ('fits', 'partial', 'does_not_fit', 'unknown')),
    hardware_note TEXT,
    cost TEXT NOT NULL CHECK (json_valid(cost)),
    state TEXT NOT NULL DEFAULT 'read' CHECK (state IN ('read', 'prototyped', 'compared', 'adopted', 'rejected')),
    evidence TEXT CHECK (evidence IS NULL OR json_valid(evidence)),
    version_id TEXT REFERENCES evolution_versions(id),
    read_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (state NOT IN ('adopted', 'rejected') OR evidence IS NOT NULL)
);

CREATE INDEX research_candidates_state ON research_candidates(state);
CREATE INDEX research_candidates_version_id ON research_candidates(version_id);

-- ---------------------------------------------------------------- F17, F22, F24, F25, F26: measurements

CREATE TABLE measurements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    entry TEXT NOT NULL CHECK (entry <> ''),
    metric TEXT NOT NULL CHECK (metric <> ''),
    value REAL NOT NULL,
    unit TEXT NOT NULL,
    subject_kind TEXT,
    subject_id TEXT,
    workload TEXT,
    arm TEXT,
    seed INTEGER,
    brain TEXT CHECK (brain IS NULL OR brain = 'claude-plan' OR (brain LIKE 'ollama:_%' AND brain NOT LIKE '% %')),
    label TEXT NOT NULL CHECK (label IN ('real', 'heldout', 'rehearsal', 'pilot', 'test')),
    meta TEXT CHECK (meta IS NULL OR json_valid(meta)),
    event_id INTEGER REFERENCES events(id)
);

CREATE INDEX measurements_entry_metric ON measurements(entry, metric, ts);
CREATE INDEX measurements_subject ON measurements(subject_kind, subject_id);
CREATE INDEX measurements_event_id ON measurements(event_id);
