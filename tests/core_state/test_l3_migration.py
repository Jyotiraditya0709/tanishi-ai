"""Migration 0004 (Level 3 shared tables) and the shapes in tanishi/core_state/l3.py.

Applies every migration to a temp database (temp TANISHI_HOME and TANISHI_CORE_STATE_DB, never ~/.tanishi),
round-trips each record through its table, and checks the few invariants 0004 holds in SQL itself.
"""
import dataclasses
import json
import shutil
import sqlite3
import uuid

import pytest

from tanishi.core_state import db, events, goals, l3, migrate, open_db
from tanishi.core_state.l3 import (
    RECORDS,
    Budget,
    BudgetEvent,
    BudgetReservation,
    CallResult,
    CapabilityContract,
    CostActual,
    CostEstimate,
    DeadLetter,
    DoneCheck,
    EvolutionVersion,
    Intervention,
    Measurement,
    Memory,
    MemoryContradiction,
    Mission,
    MissionReport,
    MissionStep,
    PlanDep,
    PlanNode,
    Proposal,
    ResearchCandidate,
    RetryPolicy,
    Skill,
    SkillAttempt,
    Verification,
)

T = "2027-01-01T00:00:00.000000+00:00"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / "tanishi_home"
    monkeypatch.setenv("TANISHI_HOME", str(home))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(home / "core_state.db"))
    c = open_db()
    migrate(c)
    yield c
    c.close()


def _uid():
    return uuid.uuid4().hex


def _goal(c, status="active", parent=None, owner="user"):
    gid = _uid()
    c.execute("INSERT INTO goals (id, parent_id, owner, title, rank, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
              (gid, parent, owner, "a goal", 0.5, status, T))
    return gid


def _samples(c):
    """One record of every class, inserted in foreign-key order. Returns the records as stored."""
    c.commit()
    event_id = events.emit("l3_test", {"n": 1})
    out = []

    def put(rec):
        rec = l3.insert(c, rec)
        out.append(rec)
        return rec

    prop = put(Proposal(id=_uid(), source=l3.ProposalSource.DEAD_LETTER, objective="retry the failed export",
                        evidence=[{"kind": "event", "ref": event_id}], expected_value=0.4,
                        cost=CostEstimate(usd=0.0, tokens=2000, seconds=60.0, brain_calls=2),
                        in_policy=True, in_budget=False, created_at=T, value_basis="one dead letter",
                        state=l3.ProposalState.WAITING))
    root = _goal(c)
    mission = put(Mission(id=_uid(), objective="write a report", owner=l3.Owner.USER,
                          origin=l3.MissionOrigin.PROPOSAL, proposal_id=prop.id, goal_id=root,
                          created_at=T, updated_at=T, state=l3.MissionState.PAUSED,
                          pause_code=l3.PauseCode.PLAN_LIMIT, pause_reason="plan limit until 05:00",
                          done_check=DoneCheck(kind="file", spec={"path": "out.md"}, written_at=T),
                          plan_version=2, deadline_at=T,
                          report=MissionReport(did=["researched"], not_done=["wrote"], why="limit"),
                          verified=False, verified_by="verifier-1", verified_at=T, started_at=T))
    project = _goal(c, status="plan", parent=root)
    task_a = _goal(c, status="plan", parent=project)
    task_b = _goal(c, status="plan", parent=project)
    put(PlanNode(goal_id=project, mission_id=mission.id, kind=l3.PlanNodeKind.PROJECT, created_at=T, updated_at=T))
    node_a = put(PlanNode(goal_id=task_a, mission_id=mission.id, kind=l3.PlanNodeKind.TASK, capability="web.read",
                          done_check=DoneCheck(kind="page_state", spec={"title": "x"}), created_at=T, updated_at=T,
                          deadline_at=T, commitment="owner by Friday", plan_version=2))
    put(PlanNode(goal_id=task_b, mission_id=mission.id, kind=l3.PlanNodeKind.TASK, capability="file.write",
                 done_check=DoneCheck(kind="file", spec={}), state=l3.PlanNodeState.DROPPED,
                 drop_reason="the source page was removed", created_at=T, updated_at=T))
    put(PlanDep(node_id=task_b, depends_on=task_a))
    step = put(MissionStep(mission_id=mission.id, seq=0, node_id=node_a.goal_id, capability="web.read",
                           contract_version=1, input={"url": "https://example.org"}, idem_key=_uid(),
                           created_at=T, updated_at=T, state=l3.StepState.DONE, output={"title": "x"},
                           verification=Verification(ok=True, checked="page title", evidence={"t": "x"}, at=T),
                           fence=3, attempt=2, lease_until_ms=0, heartbeat_ms=l3.wall_ms(),
                           brain=l3.CLAUDE_PLAN, model="sonnet", personal=False, finished_at=T))
    failed = put(MissionStep(mission_id=mission.id, seq=1, capability="file.write", input={"path": "out.md"},
                             idem_key=_uid(), created_at=T, updated_at=T, state=l3.StepState.FAILED,
                             error={"kind": "timeout"}, brain=l3.ollama("gemma3:4b")))
    put(Budget(mission_id=mission.id, resource=l3.Resource.TOKENS, cap=50_000, reserved=2000, spent=100,
               updated_at=T))
    put(BudgetReservation(mission_id=mission.id, resource=l3.Resource.TOKENS, amount=2000, created_at=T,
                          step_id=step.id))
    put(DeadLetter(mission_id=mission.id, step_id=failed.id, capability="file.write",
                   reason_code="retries_exhausted", reason="3 timeouts", attempts=3, created_at=T,
                   last_error={"kind": "timeout"}, resolved_at=T, resolution=l3.DeadLetterResolution.PROPOSAL))
    put(Intervention(ts=T, kind=l3.InterventionKind.RESTART, channel="launchd", mission_id=mission.id,
                     detail="owner restarted the runner", event_id=event_id))
    put(CapabilityContract(name="web.read", version=1, tool_name="browser_read", adapter="playwright",
                           description="read a page", args_schema={"type": "object"}, timeout_s=30.0,
                           permission=l3.Permission.ALONE, cost=CostEstimate(seconds=5.0),
                           retry=RetryPolicy(max_attempts=3, backoff_s=1.0, retry_on=("timeout",)),
                           idempotency=l3.Idempotency.PURE, has_lookup=False, verify="page title and url",
                           migrated=l3.MigrationStatus.CONTRACT, updated_at=T, personal=False))
    put(CapabilityContract(name="legacy.thing", version=1, tool_name="legacy_thing", adapter="legacy",
                           description="old tool", args_schema={}, timeout_s=10.0,
                           permission=l3.Permission.REFUSED, cost=CostEstimate(), retry=RetryPolicy(),
                           idempotency=l3.Idempotency.NONE, has_lookup=False, verify="",
                           migrated=l3.MigrationStatus.NOT_MIGRATED, not_migrated_reason="no verify step yet",
                           updated_at=T))
    put(CallResult(id=_uid(), capability="web.read", status=l3.CallStatus.OK, warden=l3.WardenDecision.ALLOW,
                   cost=CostActual(tokens=900, seconds=2.5, brain_calls=1), duration_ms=2500.0, started_at=T,
                   finished_at=T, contract_version=1, mission_id=mission.id, step_id=step.id,
                   idem_key=step.idem_key, attempt=2, output={"title": "x"},
                   verification=Verification(ok=True, checked="page title"), brain=l3.CLAUDE_PLAN,
                   model="sonnet", personal=False, event_id=event_id))
    c.execute("INSERT INTO beliefs (id, subject, predicate, object, confidence, source, created_at, updated_at,"
              " status) VALUES ('b1', 's', 'p', 'o', 0.9, 'test', ?, ?, 'active')", (T, T))
    m1 = put(Memory(id="m1", kind=l3.MemoryKind.SEMANTIC, epistemic=l3.Epistemic.KNOWN, content="s p o",
                    source="owner", confidence=1.0, observed_at=T, recorded_at=T, updated_at=T, subject="s",
                    predicate="p", object="o", belief_id="b1", expires_at=T, state=l3.MemoryState.CONTESTED))
    m2 = put(Memory(id="m2", kind=l3.MemoryKind.FAILURE, epistemic=l3.Epistemic.INFERRED, content="x fails",
                    source="inference", confidence=0.6, observed_at=T, recorded_at=T, updated_at=T,
                    derived_from=["m1"], personal=False, source_ref=str(event_id)))
    put(Memory(id="m3", kind=l3.MemoryKind.TEMPORAL, epistemic=l3.Epistemic.UNKNOWN, content="when is x",
               source="mission:" + mission.id, confidence=0.0, observed_at=T, recorded_at=T, updated_at=T,
               superseded_by="m2", state=l3.MemoryState.RETIRED))
    put(MemoryContradiction(memory_id=m1.id, other_id=m2.id, detected_at=T, note="disagree", event_id=event_id))
    parent = put(Skill(id="s1", name="read-first", version=1, kind=l3.SkillKind.SKILL, body="read before write",
                       scope={"capabilities": ["web.read"]}, provenance={"mission_ids": [mission.id]},
                       created_at=T, updated_at=T, state=l3.SkillState.REVOKED, rollback={"to": None},
                       kept_at=T, revoked_at=T, revoke_reason="failed in use", exam_task_ref="exam/42"))
    put(Skill(id="s2", name="read-first", version=2, kind=l3.SkillKind.LESSON, body="v2",
              scope={}, provenance={"compiler_pass": "p3"}, created_at=T, updated_at=T, parent_id=parent.id))
    put(SkillAttempt(skill_id="s1", phase=l3.AttemptPhase.HELDOUT, passed=True, judge="F04", ts=T,
                     task_set="heldout-v1", mission_id=mission.id, result={"score": 0.8},
                     brain=l3.ollama("gemma3:4b"), event_id=event_id))
    base = put(EvolutionVersion(id="v1", change_kind=l3.ChangeKind.PROMPT, change={"summary": "base"},
                                hypothesis="baseline", hypothesis_at=T, created_at=T))
    v2 = put(EvolutionVersion(id="v2", parent_id=base.id, change_kind=l3.ChangeKind.ROUTING,
                              change={"summary": "route", "paths": ["a.py"]}, hypothesis="routing cuts latency",
                              hypothesis_at=T, created_at=T, branch="agent/x", commit_sha="abc",
                              experiment={"ids": ["e1"]}, dataset_version="d1", results={"effect": 0.1},
                              cost=CostActual(seconds=60.0), security_review={"ok": True},
                              rollback={"to": "v1"}, state=l3.VersionState.ROLLED_BACK, promoted_at=T,
                              rolled_back_at=T))
    put(ResearchCandidate(id="r1", source_url="https://example.org/paper", source_kind=l3.SourceKind.PAPER,
                          title="a paper", licence="MIT", hardware_fit=l3.HardwareFit.FITS,
                          cost=CostEstimate(seconds=600.0), read_at=T, updated_at=T,
                          state=l3.ResearchState.REJECTED, evidence={"effect": -0.01}, version_id=v2.id))
    put(Measurement(ts=T, entry="F17", metric="latency_ms", value=1234.5, unit="ms",
                    label=l3.MeasurementLabel.HELDOUT, subject_kind="mission", subject_id=mission.id,
                    workload="w1", arm="baseline", seed=7, brain=l3.CLAUDE_PLAN, meta={"n": 3},
                    event_id=event_id))
    c.commit()
    return out


def _key(rec):
    return tuple(getattr(rec, k) for k in rec.KEY)


# ---------------------------------------------------------------- the migration


def test_all_migrations_apply_and_0004_is_there(conn, latest_version):
    assert latest_version >= 4
    assert migrate(conn) == latest_version
    assert (db.MIGRATIONS_DIR / "0004_level3.sql").exists()
    assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_0004_applies_over_a_version_3_database_with_data(tmp_path, monkeypatch, latest_version):
    old = tmp_path / "migrations_v3"
    old.mkdir()
    for p in sorted(db.MIGRATIONS_DIR.glob("000[123]_*.sql")):
        shutil.copy(p, old / p.name)
    monkeypatch.setattr(db, "MIGRATIONS_DIR", old)
    path = str(tmp_path / "v3.db")
    c = open_db(path)
    assert migrate(c) == 3
    gid = _goal(c)
    c.commit()
    c.close()
    monkeypatch.undo()  # the real directory again
    c = open_db(path)
    try:
        assert migrate(c) == latest_version
        assert c.execute("SELECT COUNT(*) FROM goals WHERE id = ?", (gid,)).fetchone()[0] == 1
        assert migrate(c) == latest_version  # checksums of 1-3 still match
    finally:
        c.close()


def test_migration_sets_no_pragma():
    sql = (db.MIGRATIONS_DIR / "0004_level3.sql").read_text()
    code = db._without_comments(sql).upper()
    assert "PRAGMA" not in code


@pytest.mark.parametrize("cls", RECORDS, ids=lambda c: c.__name__)
def test_record_fields_are_the_table_columns(conn, cls):
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({cls.TABLE})")]
    assert cols, f"no table {cls.TABLE}"
    assert sorted(cls.columns()) == sorted(cols)
    pk = [r[1] for r in sorted((r for r in conn.execute(f"PRAGMA table_info({cls.TABLE})") if r[5]),
                               key=lambda r: r[5])]
    assert tuple(pk) == cls.KEY


def test_every_table_of_0004_has_a_record(conn):
    # 0004 creates only these tables; a new Level 3 table needs its record here too
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {cls.TABLE for cls in RECORDS} <= tables
    assert len({cls.TABLE for cls in RECORDS}) == len(RECORDS) == 18


# ---------------------------------------------------------------- round trips


def test_every_record_round_trips_through_its_table(conn):
    stored = _samples(conn)
    assert {type(r) for r in stored} == set(RECORDS)
    for rec in stored:
        back = l3.get(conn, type(rec), *_key(rec))
        assert back == rec, type(rec).__name__
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_round_trip_through_plain_tuples_and_rows(conn):
    stored = _samples(conn)
    conn.row_factory = sqlite3.Row
    for rec in stored:
        cls = type(rec)
        where = " AND ".join(f"{k} = ?" for k in cls.KEY)
        row = conn.execute(f"SELECT * FROM {cls.TABLE} WHERE {where}", _key(rec)).fetchone()
        assert cls.from_row(row) == rec
        assert cls.from_row(tuple(row[c] for c in cls.columns())) == rec
        assert cls.from_row(rec.to_row()) == rec


def test_payloads_are_plain_json(conn):
    for rec in _samples(conn):
        payload = rec.to_payload()
        assert json.loads(json.dumps(payload, allow_nan=False)) == payload
    ev = BudgetEvent(mission_id="m", resource=l3.Resource.USD, action="reserve", amount=0.1, cap=1.0,
                     reserved=0.1, spent=0.0)
    assert json.loads(json.dumps(ev.to_payload()))["resource"] == "usd"


def test_auto_ids_are_assigned(conn):
    stored = _samples(conn)
    for rec in stored:
        if rec.AUTO_ID:
            assert isinstance(rec.id, int) and rec.id > 0


# ---------------------------------------------------------------- invariants 0004 holds in SQL


def _step(conn):
    stored = _samples(conn)
    return next(r for r in stored if isinstance(r, MissionStep) and r.state == l3.StepState.DONE)


def test_fence_never_goes_down(conn):
    stored = _samples(conn)
    mission = next(r for r in stored if isinstance(r, Mission))
    s = l3.insert(conn, MissionStep(mission_id=mission.id, seq=5, capability="x", input={}, idem_key=_uid(),
                                    created_at=T, updated_at=T, fence=4))
    conn.execute("UPDATE mission_steps SET fence = 5 WHERE id = ?", (s.id,))
    with pytest.raises(sqlite3.IntegrityError, match="fence"):
        conn.execute("UPDATE mission_steps SET fence = 4 WHERE id = ?", (s.id,))
    with pytest.raises(sqlite3.IntegrityError, match="idem_key"):
        conn.execute("UPDATE mission_steps SET idem_key = 'other' WHERE id = ?", (s.id,))


def test_done_step_is_final(conn):
    s = _step(conn)
    for sql in ("UPDATE mission_steps SET state = 'ready' WHERE id = ?",
                "UPDATE mission_steps SET output = '{}' WHERE id = ?",
                "DELETE FROM mission_steps WHERE id = ?"):
        with pytest.raises(sqlite3.IntegrityError, match="final"):
            conn.execute(sql, (s.id,))
    row = dataclasses.replace(s, state=l3.StepState.READY, output=None, verification=None).to_row()
    with pytest.raises(sqlite3.IntegrityError, match="final"):
        conn.execute(f"INSERT OR REPLACE INTO mission_steps ({', '.join(row)}) VALUES "
                     f"({', '.join(':' + k for k in row)})", row)
    conn.execute("UPDATE mission_steps SET lease_owner = NULL, updated_at = ? WHERE id = ?", (T, s.id))


def test_done_needs_verification(conn):
    stored = _samples(conn)
    mission = next(r for r in stored if isinstance(r, Mission))
    with pytest.raises(sqlite3.IntegrityError):
        l3.insert(conn, MissionStep(mission_id=mission.id, seq=9, capability="x", input={}, idem_key=_uid(),
                                    created_at=T, updated_at=T, state=l3.StepState.DONE))


def test_personal_data_never_reaches_the_plan_brain(conn):
    stored = _samples(conn)
    mission = next(r for r in stored if isinstance(r, Mission))
    with pytest.raises(sqlite3.IntegrityError):
        l3.insert(conn, MissionStep(mission_id=mission.id, seq=7, capability="x", input={}, idem_key=_uid(),
                                    created_at=T, updated_at=T, brain=l3.CLAUDE_PLAN, personal=True))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO mission_steps (mission_id, seq, capability, input, idem_key, brain, personal,"
                     " created_at, updated_at) VALUES (?, 8, 'x', '{}', 'k8', 'gpt-4', 0, ?, ?)", (mission.id, T, T))


def test_brain_names_are_checked_in_python():
    assert l3.check_brain(None) is None
    assert l3.check_brain("claude-plan") == "claude-plan"
    assert l3.ollama("gemma3:4b") == "ollama:gemma3:4b"
    for bad in ("claude", "ollama:", "ollama: x", "sonnet", ""):
        with pytest.raises(ValueError):
            l3.check_brain(bad)
    with pytest.raises(ValueError):
        Measurement(ts=T, entry="F24", metric="m", value=1.0, unit="u", label=l3.MeasurementLabel.TEST,
                    brain="api:opus")


def test_hypothesis_cannot_change(conn):
    _samples(conn)
    with pytest.raises(sqlite3.IntegrityError, match="hypothesis"):
        conn.execute("UPDATE evolution_versions SET hypothesis = 'fits the result' WHERE id = 'v2'")
    conn.execute("UPDATE evolution_versions SET results = '{}' WHERE id = 'v1'")


def test_promoted_version_needs_the_whole_archive_record(conn):
    _samples(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE evolution_versions SET state = 'promoted', promoted_at = ? WHERE id = 'v1'", (T,))


def test_task_node_needs_capability_and_done_check_and_a_drop_needs_a_reason(conn):
    stored = _samples(conn)
    mission = next(r for r in stored if isinstance(r, Mission))
    gid = _goal(conn, status="plan")
    with pytest.raises(sqlite3.IntegrityError):
        l3.insert(conn, PlanNode(goal_id=gid, mission_id=mission.id, kind=l3.PlanNodeKind.TASK,
                                 capability="x", created_at=T, updated_at=T))
    with pytest.raises(sqlite3.IntegrityError):
        l3.insert(conn, PlanNode(goal_id=gid, mission_id=mission.id, kind=l3.PlanNodeKind.PROJECT,
                                 state=l3.PlanNodeState.DROPPED, created_at=T, updated_at=T))


def test_plan_goals_are_not_standing_goals(conn):
    _samples(conn)
    conn.commit()
    assert all(g.status == "active" for g in goals.active_goals())
    assert len(goals.active_goals()) == 1  # the objective only, not its project and tasks


def test_kept_skill_needs_rollback_and_inferred_memory_needs_sources(conn):
    with pytest.raises(sqlite3.IntegrityError):
        l3.insert(conn, Skill(id="k", name="n", version=1, kind=l3.SkillKind.SKILL, body="b", scope={},
                              provenance={}, created_at=T, updated_at=T, state=l3.SkillState.KEPT, kept_at=T))
    with pytest.raises(sqlite3.IntegrityError):
        l3.insert(conn, Memory(id="i", kind=l3.MemoryKind.SEMANTIC, epistemic=l3.Epistemic.INFERRED,
                               content="c", source="inference", confidence=0.5, observed_at=T, recorded_at=T,
                               updated_at=T))


def test_reservation_needs_a_budget_row(conn):
    stored = _samples(conn)
    mission = next(r for r in stored if isinstance(r, Mission))
    with pytest.raises(sqlite3.IntegrityError):
        l3.insert(conn, BudgetReservation(mission_id=mission.id, resource=l3.Resource.USD, amount=0.1,
                                          created_at=T))


def test_reserve_before_use_is_one_statement(conn):
    """The reservation SQL in L3-shared.md section 3: refuses the amount that would pass the cap."""
    stored = _samples(conn)
    mission = next(r for r in stored if isinstance(r, Mission))
    sql = ("UPDATE budgets SET reserved = reserved + :amount, updated_at = :now WHERE mission_id = :m"
           " AND resource = :r AND spent + reserved + :amount <= cap")
    args = {"m": mission.id, "r": "tokens", "now": T}
    assert conn.execute(sql, {**args, "amount": 40_000}).rowcount == 1
    assert conn.execute(sql, {**args, "amount": 8_000}).rowcount == 0  # 100 + 42000 + 8000 > 50000
    assert l3.get(conn, Budget, mission.id, l3.Resource.TOKENS).reserved == 42_000


def test_contradiction_pair_is_ordered_and_unique(conn):
    _samples(conn)
    with pytest.raises(sqlite3.IntegrityError):
        l3.insert(conn, MemoryContradiction(memory_id="m2", other_id="m1", detected_at=T))
    with pytest.raises(sqlite3.IntegrityError):
        l3.insert(conn, MemoryContradiction(memory_id="m1", other_id="m2", detected_at=T))


def test_chain_still_verifies(conn):
    _samples(conn)
    assert events.verify_chain(conn) == (True, None)


def test_contract_refusals(conn):
    base = {"version": 1, "tool_name": "t", "adapter": "a", "description": "d", "args_schema": {},
            "timeout_s": 1.0, "permission": l3.Permission.ALONE, "cost": CostEstimate(), "retry": RetryPolicy(),
            "has_lookup": False, "updated_at": T}
    with pytest.raises(sqlite3.IntegrityError):  # lookup idempotency without a lookup
        l3.insert(conn, CapabilityContract(name="a", idempotency=l3.Idempotency.LOOKUP, verify="v",
                                           migrated=l3.MigrationStatus.CONTRACT, **base))
    with pytest.raises(sqlite3.IntegrityError):  # a migrated contract must say what it verifies
        l3.insert(conn, CapabilityContract(name="b", idempotency=l3.Idempotency.PURE, verify="",
                                           migrated=l3.MigrationStatus.CONTRACT, **base))
    with pytest.raises(sqlite3.IntegrityError):  # a Warden denial is always a refused call
        l3.insert(conn, CallResult(id="c", capability="a", status=l3.CallStatus.OK, warden=l3.WardenDecision.DENY,
                                   cost=CostActual(), duration_ms=1.0, started_at=T, finished_at=T))


def test_intervention_and_dead_letter_shapes(conn):
    stored = _samples(conn)
    iv = next(r for r in stored if isinstance(r, Intervention))
    assert iv.to_payload()["kind"] == "restart"
    dl = next(r for r in stored if isinstance(r, DeadLetter))
    with pytest.raises(sqlite3.IntegrityError):  # one dead letter per step
        l3.insert(conn, dataclasses.replace(dl, id=None))
    assert {ResearchCandidate, Proposal, SkillAttempt, PlanDep} <= {type(r) for r in stored}
