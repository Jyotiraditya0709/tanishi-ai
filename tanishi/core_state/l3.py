"""Level 3 shared shapes: one typed record per table of migrations/0004_level3.sql.

The contract these follow is docs/contracts/L3-shared.md. This module holds shapes only: enums, frozen dataclasses,
and the plumbing that turns a record into a row and back. It decides nothing. Which entry writes each record, and
when, is in the contract.

Every record maps field for field onto its table's columns. `to_row()` gives a dict of column values (enums as their
text, booleans as 0 or 1, JSON fields as canonical JSON text). `from_row()` takes a `sqlite3.Row`, a mapping, or a
tuple in column order, and gives the record back. `insert()` and `get()` run the obvious SQL on a connection the
caller owns: they never open, commit or close anything.
"""
from __future__ import annotations

import dataclasses
import json
import re
import sqlite3
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, ClassVar, Self, TypeVar

# ---------------------------------------------------------------- conventions


def now_iso() -> str:
    """The time format of every *_at column: ISO 8601, UTC, microseconds."""
    return datetime.now(UTC).isoformat(timespec="microseconds")


def wall_ms() -> int:
    """The clock of every *_ms column (leases, heartbeats): wall-clock epoch milliseconds."""
    return time.time_ns() // 1_000_000


CLAUDE_PLAN = "claude-plan"
OLLAMA_PREFIX = "ollama:"
_BRAIN = re.compile(r"^(?:claude-plan|ollama:\S+)$")


def ollama(model: str) -> str:
    """The brain name for a local model, e.g. ollama("gemma3:4b") == "ollama:gemma3:4b"."""
    return check_brain(OLLAMA_PREFIX + model)


def check_brain(brain: str | None) -> str | None:
    """`brain` if it is None, "claude-plan" or "ollama:<model>"; else ValueError. The tables hold the same rule."""
    if brain is not None and not (isinstance(brain, str) and _BRAIN.match(brain)):
        raise ValueError(f"brain must be None, {CLAUDE_PLAN!r} or 'ollama:<model>', got {brain!r}")
    return brain


# ---------------------------------------------------------------- vocabularies (each one is a CHECK in 0004)


class Owner(StrEnum):
    USER = "user"
    TANISHI = "tanishi"


class MissionOrigin(StrEnum):
    OWNER = "owner"  # the owner gave the objective
    PROPOSAL = "proposal"  # she proposed it (F19); proposal_id is set
    HELDOUT = "heldout"  # an F17 or F26 held-out objective
    REHEARSAL = "rehearsal"
    TEST = "test"


class MissionState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"  # pause_code says why
    SUCCEEDED = "succeeded"  # her own done-check passed; `verified` is the independent check
    FAILED = "failed"  # cannot finish; `report` says what was and was not done, and why
    CANCELLED = "cancelled"


class PauseCode(StrEnum):
    OWNER_NEEDED = "owner_needed"  # an outcome that cannot be looked up, or an approval
    PLAN_LIMIT = "plan_limit"  # the Claude plan's limit: wait for the reset, not a failure
    BUDGET = "budget"
    STUCK = "stuck"
    EMERGENCY_STOP = "emergency_stop"
    OTHER = "other"


class StepState(StrEnum):
    READY = "ready"
    CLAIMED = "claimed"  # leased, no intent saved: nothing was done
    INTENT = "intent"  # intent committed: the act may have happened
    UNKNOWN = "unknown"  # being recovered: look up, never rerun blindly
    DONE = "done"  # result and verification committed together. Final
    FAILED = "failed"  # terminal. Has exactly one dead_letters row
    PAUSED = "paused"  # outcome cannot be told: the owner decides
    DROPPED = "dropped"  # the plan no longer needs it (only from ready, claimed or paused)


class PlanNodeKind(StrEnum):
    PROJECT = "project"
    TASK = "task"


class PlanNodeState(StrEnum):
    PLANNED = "planned"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    DROPPED = "dropped"  # drop_reason is required


class Resource(StrEnum):
    SECONDS = "seconds"  # wall-clock seconds of the mission
    TOKENS = "tokens"
    USD = "usd"
    ATTEMPTS = "attempts"  # acts (intent commits), not claims
    BRAIN_CALLS = "brain_calls"  # calls to the Claude plan brain


class ReservationState(StrEnum):
    HELD = "held"
    SETTLED = "settled"
    RELEASED = "released"


class DeadLetterResolution(StrEnum):
    RETRIED = "retried"
    DROPPED = "dropped"
    OWNER_FIXED = "owner_fixed"
    PROPOSAL = "proposal"  # F19 turned it into a proposal


class InterventionKind(StrEnum):
    MESSAGE = "message"
    APPROVAL = "approval"
    FIX = "fix"
    RESTART = "restart"


class Permission(StrEnum):
    """The PLAN.md table of what she may do alone. The Warden is asked on every call whatever this says."""

    ALONE = "alone"
    SANDBOX = "sandbox"
    GATED = "gated"  # after the gate, with provenance
    BUDGET = "budget"  # within the budget
    OWNER_SENDS = "owner_sends"  # she drafts, the owner sends
    REFUSED = "refused"


class Idempotency(StrEnum):
    PURE = "pure"  # no external effect: safe to rerun
    KEYED = "keyed"  # the receiver deduplicates on the idempotency key
    LOOKUP = "lookup"  # the effect can be found afterwards by its key
    NONE = "none"  # cannot tell: an unknown outcome pauses the mission


class MigrationStatus(StrEnum):
    CONTRACT = "contract"
    NOT_MIGRATED = "not_migrated"  # listed, and cannot run inside a mission


class CallStatus(StrEnum):
    OK = "ok"
    FAILED = "failed"  # the tool returned ToolFailure: it did not do the job
    UNKNOWN = "unknown"  # timeout, dropped connection, 5xx, killed helper
    REFUSED = "refused"  # Warden denial, declined approval, or no contract
    PLAN_LIMIT = "plan_limit"


class WardenDecision(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    OFF = "off"  # the guard was off (tests only)


class LookupResult(StrEnum):
    DONE = "done"
    ABSENT = "absent"  # authoritative: it also sees requests still in flight
    CANNOT_TELL = "cannot_tell"


class MemoryKind(StrEnum):
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PROCEDURAL = "procedural"
    TEMPORAL = "temporal"
    FAILURE = "failure"


class Epistemic(StrEnum):
    KNOWN = "known"  # observed or verified directly, or told by the owner
    BELIEVED = "believed"  # from a source she has not verified
    INFERRED = "inferred"  # derived by her from other memories (derived_from is required)
    UNKNOWN = "unknown"  # a recorded gap: she was asked and does not know


class MemoryState(StrEnum):
    LIVE = "live"
    CONTESTED = "contested"
    RETIRED = "retired"


class ContradictionState(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"


class SkillKind(StrEnum):
    LESSON = "lesson"
    SKILL = "skill"


class SkillState(StrEnum):
    CANDIDATE = "candidate"
    REJECTED = "rejected"
    KEPT = "kept"
    REVOKED = "revoked"


class AttemptPhase(StrEnum):
    HELDOUT = "heldout"  # the F04 judge on held-out tasks
    FRESH = "fresh"  # the second pass on fresh tasks
    USE = "use"  # an outcome in real use


class ProposalSource(StrEnum):
    GOAL = "goal"
    DEADLINE = "deadline"
    FAILED_TASK = "failed_task"
    DEAD_LETTER = "dead_letter"
    PERFORMANCE = "performance"
    EVENT = "event"
    SCHEDULE = "schedule"
    RESEARCH = "research"


class ProposalState(StrEnum):
    PROPOSED = "proposed"
    STARTED = "started"  # a mission with this proposal_id exists
    WAITING = "waiting"  # outside policy or budget: waits for the owner
    DECLINED = "declined"
    EXPIRED = "expired"


class DecidedBy(StrEnum):
    AUTO = "auto"
    OWNER = "owner"


class ChangeKind(StrEnum):
    SKILL = "skill"
    PROMPT = "prompt"
    ROUTING = "routing"
    RETRIEVAL = "retrieval"
    PLANNING = "planning"
    TOOL_CODE = "tool_code"
    RESEARCH_PROCESS = "research_process"  # F25


class VersionState(StrEnum):
    CANDIDATE = "candidate"
    REJECTED = "rejected"
    PROMOTED = "promoted"
    ROLLED_BACK = "rolled_back"


class SourceKind(StrEnum):
    PAPER = "paper"
    RELEASE = "release"
    REPOSITORY = "repository"
    OTHER = "other"


class HardwareFit(StrEnum):
    FITS = "fits"
    PARTIAL = "partial"
    DOES_NOT_FIT = "does_not_fit"
    UNKNOWN = "unknown"


class ResearchState(StrEnum):
    READ = "read"
    PROTOTYPED = "prototyped"
    COMPARED = "compared"
    ADOPTED = "adopted"
    REJECTED = "rejected"


class MeasurementLabel(StrEnum):
    REAL = "real"  # a real objective from the owner
    HELDOUT = "heldout"
    REHEARSAL = "rehearsal"
    PILOT = "pilot"
    TEST = "test"


class EventKind(StrEnum):
    """Event kinds Level 3 writes with events.emit(). Payload shapes are in L3-shared.md, section 12."""

    MISSION_CREATED = "mission_created"
    MISSION_STATE = "mission_state"
    MISSION_VERIFIED = "mission_verified"  # D39: {mission_id, verified, verified_by, verified_at}
    STEP_INTENT = "step_intent"
    STEP_DONE = "step_done"
    STEP_UNKNOWN = "step_unknown"
    STEP_RESOLVED = "step_resolved"
    STEP_PAUSED = "step_paused"
    STEP_FAILED = "step_failed"
    STEP_DROPPED = "step_dropped"
    LEASE_REFUSED = "lease_refused"
    RUNNER_STARTED = "runner_started"
    RUNNER_STOPPED = "runner_stopped"
    HEARTBEAT_STUCK = "heartbeat_stuck"
    BUDGET = "budget"
    DEAD_LETTER = "dead_letter"
    INTERVENTION = "intervention"
    CAPABILITY_CALL = "capability_call"
    PLAN_WRITTEN = "plan_written"
    PLAN_REPLANNED = "plan_replanned"
    TASK_DROPPED = "task_dropped"
    MEMORY_WRITTEN = "memory_written"
    MEMORY_CONTRADICTION = "memory_contradiction"
    SKILL_CANDIDATE = "skill_candidate"
    SKILL_ATTEMPT = "skill_attempt"
    SKILL_KEPT = "skill_kept"
    SKILL_REVOKED = "skill_revoked"
    PROPOSAL_MADE = "proposal_made"
    PROPOSAL_DECIDED = "proposal_decided"
    EVOLUTION_VERSION = "evolution_version"
    EVOLUTION_PROMOTED = "evolution_promoted"
    EVOLUTION_ROLLED_BACK = "evolution_rolled_back"
    EVOLUTION_STAGE = "evolution_stage"  # F23: {cycle_id, stage}
    RESEARCH_CANDIDATE = "research_candidate"
    MEASUREMENT = "measurement"


# ---------------------------------------------------------------- values stored as JSON inside a column


@dataclass(frozen=True, kw_only=True)
class CostEstimate:
    """What a call or a mission is expected to use. Reserved against the budget before use."""

    usd: float = 0.0
    tokens: int = 0
    seconds: float = 0.0
    brain_calls: int = 0


@dataclass(frozen=True, kw_only=True)
class CostActual:
    """What a call or version really used. `usd` is 0 on the Claude plan and on Ollama."""

    usd: float = 0.0
    tokens: int = 0
    seconds: float = 0.0
    brain_calls: int = 0


@dataclass(frozen=True, kw_only=True)
class RetryPolicy:
    max_attempts: int = 1
    backoff_s: float = 0.0
    backoff_factor: float = 2.0
    # Failure kinds (registry FAILURE_KINDS) that may be retried. An unknown outcome is never in here: it is
    # looked up, not retried.
    retry_on: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "retry_on", tuple(self.retry_on))


@dataclass(frozen=True, kw_only=True)
class Verification:
    """What a verify step found by inspecting the resulting state (not the tool's own reply)."""

    ok: bool
    checked: str  # what was inspected, e.g. "file /x exists with sha256 ...", "page title", "row in fake service"
    evidence: dict[str, Any] = field(default_factory=dict)
    at: str = ""


@dataclass(frozen=True, kw_only=True)
class DoneCheck:
    """A check written before work starts. `kind` names the checker, `spec` is its input."""

    kind: str  # e.g. "command", "file", "query", "verifier", "page_state"
    spec: dict[str, Any] = field(default_factory=dict)
    written_at: str = ""


@dataclass(frozen=True, kw_only=True)
class MissionReport:
    """The honest stop (F13): what was done, what was not, and why."""

    did: tuple[str, ...] = ()
    not_done: tuple[str, ...] = ()
    why: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "did", tuple(self.did))
        object.__setattr__(self, "not_done", tuple(self.not_done))


# ---------------------------------------------------------------- row plumbing

R = TypeVar("R", bound="Record")


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


class Record:
    """Base of every table record. Subclasses are frozen, kw_only dataclasses whose fields are the table's columns."""

    TABLE: ClassVar[str]
    KEY: ClassVar[tuple[str, ...]] = ("id",)
    AUTO_ID: ClassVar[bool] = False  # INTEGER PRIMARY KEY AUTOINCREMENT: insert() leaves a None id to SQLite
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {}
    JSON: ClassVar[frozenset[str]] = frozenset()
    NESTED: ClassVar[Mapping[str, type]] = {}  # JSON fields that hold one of the value dataclasses above
    BOOLS: ClassVar[frozenset[str]] = frozenset()

    @classmethod
    def columns(cls) -> tuple[str, ...]:
        return tuple(f.name for f in dataclasses.fields(cls))  # type: ignore[arg-type]

    def to_row(self) -> dict[str, Any]:
        row: dict[str, Any] = {}
        for name in self.columns():
            value = getattr(self, name)
            if value is None:
                row[name] = None
            elif name in self.NESTED:
                row[name] = _dump(dataclasses.asdict(value))
            elif name in self.JSON:
                row[name] = _dump(value)
            elif name in self.BOOLS:
                row[name] = int(bool(value))
            elif name in self.ENUMS:
                row[name] = self.ENUMS[name](value).value
            else:
                row[name] = value
        return row

    @classmethod
    def from_row(cls, row: sqlite3.Row | Mapping[str, Any] | Sequence[Any]) -> Self:
        names = cls.columns()
        if isinstance(row, sqlite3.Row):
            data = {k: row[k] for k in row.keys()}  # noqa: SIM118 - sqlite3.Row has no items()
        elif isinstance(row, Mapping):
            data = dict(row)
        else:
            if len(row) != len(names):
                raise ValueError(f"{cls.__name__} row has {len(row)} values, expected {len(names)}")
            data = dict(zip(names, row, strict=True))
        kwargs: dict[str, Any] = {}
        for name in names:
            value = data.get(name)
            if value is None:
                kwargs[name] = None
            elif name in cls.NESTED:
                kwargs[name] = cls.NESTED[name](**json.loads(value))
            elif name in cls.JSON:
                kwargs[name] = json.loads(value)
            elif name in cls.BOOLS:
                kwargs[name] = bool(value)
            elif name in cls.ENUMS:
                kwargs[name] = cls.ENUMS[name](value)
            else:
                kwargs[name] = value
        return cls(**kwargs)

    def to_payload(self) -> dict[str, Any]:
        """The record as a plain JSON object, for an events.emit() payload."""
        row = self.to_row()
        for name in (*self.JSON, *self.NESTED):
            if row.get(name) is not None:
                row[name] = json.loads(row[name])
        return row


def insert(conn: sqlite3.Connection, record: R) -> R:
    """INSERT `record` into its table on `conn` (no commit). Returns it, with the id SQLite gave if AUTO_ID."""
    row = record.to_row()
    if record.AUTO_ID and row.get("id") is None:
        row.pop("id")
    cols = ", ".join(row)
    marks = ", ".join(f":{c}" for c in row)
    cur = conn.execute(f"INSERT INTO {record.TABLE} ({cols}) VALUES ({marks})", row)
    if record.AUTO_ID and record.id is None:  # type: ignore[attr-defined]
        return dataclasses.replace(record, id=cur.lastrowid)  # type: ignore[call-arg]
    return record


def get(conn: sqlite3.Connection, cls: type[R], *key: Any) -> R | None:
    """The record of `cls` whose primary key (cls.KEY, in order) equals `key`, or None."""
    if len(key) != len(cls.KEY):
        raise ValueError(f"{cls.__name__} key is {cls.KEY}, got {len(key)} values")
    where = " AND ".join(f"{k} = ?" for k in cls.KEY)
    row = conn.execute(f"SELECT {', '.join(cls.columns())} FROM {cls.TABLE} WHERE {where}", key).fetchone()
    return None if row is None else cls.from_row(row)


# ---------------------------------------------------------------- F12: missions and steps


@dataclass(frozen=True, kw_only=True)
class Mission(Record):
    TABLE: ClassVar[str] = "missions"
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {
        "owner": Owner, "origin": MissionOrigin, "state": MissionState, "pause_code": PauseCode}
    NESTED: ClassVar[Mapping[str, type]] = {"done_check": DoneCheck, "report": MissionReport}
    BOOLS: ClassVar[frozenset[str]] = frozenset({"verified"})

    id: str
    objective: str
    owner: Owner
    origin: MissionOrigin
    created_at: str
    updated_at: str
    goal_id: str | None = None  # the objective's goal; its plan nodes hang under it
    proposal_id: str | None = None
    state: MissionState = MissionState.PENDING
    pause_code: PauseCode | None = None
    pause_reason: str | None = None
    done_check: DoneCheck | None = None  # for the whole objective, written before the first task runs
    plan_version: int = 0
    deadline_at: str | None = None
    report: MissionReport | None = None
    verified: bool | None = None  # None: not checked; set only by an independent checker
    verified_by: str | None = None
    verified_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class MissionStep(Record):
    TABLE: ClassVar[str] = "mission_steps"
    AUTO_ID: ClassVar[bool] = True
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {"state": StepState}
    JSON: ClassVar[frozenset[str]] = frozenset({"input", "output", "error"})
    NESTED: ClassVar[Mapping[str, type]] = {"verification": Verification}
    BOOLS: ClassVar[frozenset[str]] = frozenset({"personal"})

    mission_id: str
    seq: int
    capability: str
    input: Any
    idem_key: str  # uuid4 hex, written with the plan, reused on every retry
    created_at: str
    updated_at: str
    id: int | None = None
    node_id: str | None = None
    contract_version: int | None = None
    output: Any = None
    verification: Verification | None = None
    error: Any = None
    state: StepState = StepState.READY
    lease_owner: str | None = None  # uuid4 per runner start, never a pid
    lease_until_ms: int = 0
    fence: int = 0
    attempt: int = 0
    heartbeat_ms: int = 0
    brain: str | None = None
    model: str | None = None
    personal: bool = True
    finished_at: str | None = None

    def __post_init__(self) -> None:
        check_brain(self.brain)


# ---------------------------------------------------------------- F16: plan nodes


@dataclass(frozen=True, kw_only=True)
class PlanNode(Record):
    TABLE: ClassVar[str] = "plan_nodes"
    KEY: ClassVar[tuple[str, ...]] = ("goal_id",)
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {"kind": PlanNodeKind, "state": PlanNodeState}
    NESTED: ClassVar[Mapping[str, type]] = {"done_check": DoneCheck}

    goal_id: str  # the goals row that places this node in the tree
    mission_id: str
    kind: PlanNodeKind
    created_at: str
    updated_at: str
    capability: str | None = None  # required for a task
    done_check: DoneCheck | None = None  # required for a task
    state: PlanNodeState = PlanNodeState.PLANNED
    drop_reason: str | None = None
    deadline_at: str | None = None
    commitment: str | None = None
    plan_version: int = 1


@dataclass(frozen=True, kw_only=True)
class PlanDep(Record):
    TABLE: ClassVar[str] = "plan_deps"
    KEY: ClassVar[tuple[str, ...]] = ("node_id", "depends_on")

    node_id: str
    depends_on: str


# ---------------------------------------------------------------- F13: budgets, dead letters, interventions


@dataclass(frozen=True, kw_only=True)
class Budget(Record):
    TABLE: ClassVar[str] = "budgets"
    KEY: ClassVar[tuple[str, ...]] = ("mission_id", "resource")
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {"resource": Resource}

    mission_id: str
    resource: Resource
    cap: float
    updated_at: str
    reserved: float = 0.0
    spent: float = 0.0


@dataclass(frozen=True, kw_only=True)
class BudgetReservation(Record):
    TABLE: ClassVar[str] = "budget_reservations"
    AUTO_ID: ClassVar[bool] = True
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {"resource": Resource, "state": ReservationState}

    mission_id: str
    resource: Resource
    amount: float
    created_at: str
    id: int | None = None
    step_id: int | None = None
    actual: float | None = None
    state: ReservationState = ReservationState.HELD
    settled_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class DeadLetter(Record):
    TABLE: ClassVar[str] = "dead_letters"
    AUTO_ID: ClassVar[bool] = True
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {"resolution": DeadLetterResolution}
    JSON: ClassVar[frozenset[str]] = frozenset({"last_error"})

    mission_id: str
    step_id: int
    capability: str
    reason_code: str  # e.g. retries_exhausted, verify_failed, warden_denied, no_contract, budget
    reason: str
    attempts: int
    created_at: str
    id: int | None = None
    last_error: Any = None
    resolved_at: str | None = None
    resolution: DeadLetterResolution | None = None


@dataclass(frozen=True, kw_only=True)
class Intervention(Record):
    """Any message, approval, fix or restart by the owner after a mission starts. Never the message text."""

    TABLE: ClassVar[str] = "interventions"
    AUTO_ID: ClassVar[bool] = True
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {"kind": InterventionKind}

    ts: str
    kind: InterventionKind
    channel: str  # cli, api, telegram, launchd, git, file, ...
    id: int | None = None
    mission_id: str | None = None  # None: it touched every running mission (a restart)
    detail: str | None = None  # a short description, never the owner's words
    event_id: int | None = None


@dataclass(frozen=True, kw_only=True)
class BudgetEvent:
    """Payload of a `budget` event (F13). Written on every reserve, settle, release, refusal and exhaustion."""

    mission_id: str
    resource: Resource
    action: str  # reserve | settle | release | refused | exhausted
    amount: float
    cap: float
    reserved: float  # after the action
    spent: float  # after the action
    step_id: int | None = None
    reservation_id: int | None = None

    def to_payload(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["resource"] = Resource(self.resource).value
        return d


# ---------------------------------------------------------------- F14: capability contracts and calls


@dataclass(frozen=True, kw_only=True)
class CapabilityContract(Record):
    TABLE: ClassVar[str] = "capability_contracts"
    KEY: ClassVar[tuple[str, ...]] = ("name", "version")
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {
        "permission": Permission, "idempotency": Idempotency, "migrated": MigrationStatus}
    JSON: ClassVar[frozenset[str]] = frozenset({"args_schema"})
    NESTED: ClassVar[Mapping[str, type]] = {"cost": CostEstimate, "retry": RetryPolicy}
    BOOLS: ClassVar[frozenset[str]] = frozenset({"has_lookup", "personal"})

    name: str
    version: int
    tool_name: str  # its name in ToolRegistry, which every call still goes through
    adapter: str  # which implementation sits behind the contract, e.g. "playwright", "fake"
    description: str
    args_schema: dict[str, Any]  # JSON Schema of the typed arguments
    timeout_s: float
    permission: Permission
    cost: CostEstimate
    retry: RetryPolicy
    idempotency: Idempotency
    has_lookup: bool
    verify: str  # what the verify step inspects in the resulting state
    migrated: MigrationStatus
    updated_at: str
    personal: bool = True  # may touch personal data: local brain only
    not_migrated_reason: str | None = None


@dataclass(frozen=True, kw_only=True)
class CallResult(Record):
    """One act through a contract: observe, plan, act, verify, record. Several per step when retried."""

    TABLE: ClassVar[str] = "capability_calls"
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {"status": CallStatus, "warden": WardenDecision}
    JSON: ClassVar[frozenset[str]] = frozenset({"output"})
    NESTED: ClassVar[Mapping[str, type]] = {"verification": Verification, "cost": CostActual}
    BOOLS: ClassVar[frozenset[str]] = frozenset({"personal"})

    id: str  # uuid4 hex
    capability: str
    status: CallStatus
    warden: WardenDecision
    cost: CostActual
    duration_ms: float
    started_at: str
    finished_at: str
    contract_version: int | None = None
    mission_id: str | None = None
    step_id: int | None = None
    idem_key: str | None = None
    attempt: int = 1
    failure_kind: str | None = None  # registry FAILURE_KINDS, "refused", "cancelled"
    output: Any = None
    verification: Verification | None = None
    brain: str | None = None
    model: str | None = None
    personal: bool = True
    event_id: int | None = None

    def __post_init__(self) -> None:
        check_brain(self.brain)


# ---------------------------------------------------------------- F20: memory


@dataclass(frozen=True, kw_only=True)
class Memory(Record):
    TABLE: ClassVar[str] = "memories"
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {
        "kind": MemoryKind, "epistemic": Epistemic, "state": MemoryState}
    JSON: ClassVar[frozenset[str]] = frozenset({"derived_from"})
    BOOLS: ClassVar[frozenset[str]] = frozenset({"personal"})

    id: str
    kind: MemoryKind
    epistemic: Epistemic
    content: str
    source: str  # owner, mission:<id>, url:<...>, file:<...>, inference
    confidence: float
    observed_at: str  # the date it was true or seen
    recorded_at: str
    updated_at: str
    subject: str | None = None
    predicate: str | None = None
    object: str | None = None
    source_ref: str | None = None  # an event id, URL or path
    derived_from: list[str] | None = None  # memory ids, required when inferred
    personal: bool = True
    state: MemoryState = MemoryState.LIVE
    belief_id: str | None = None  # a semantic triple kept in beliefs (CS3)
    superseded_by: str | None = None
    expires_at: str | None = None  # None: does not expire


@dataclass(frozen=True, kw_only=True)
class MemoryContradiction(Record):
    TABLE: ClassVar[str] = "memory_contradictions"
    AUTO_ID: ClassVar[bool] = True
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {"state": ContradictionState}

    memory_id: str  # the smaller of the two ids
    other_id: str
    detected_at: str
    id: int | None = None
    state: ContradictionState = ContradictionState.OPEN
    note: str | None = None
    resolution: str | None = None
    resolved_at: str | None = None
    event_id: int | None = None


# ---------------------------------------------------------------- F21: skills


@dataclass(frozen=True, kw_only=True)
class Skill(Record):
    """A skill or lesson at any stage: a candidate until the judge and a fresh pass keep it."""

    TABLE: ClassVar[str] = "skills"
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {"kind": SkillKind, "state": SkillState}
    JSON: ClassVar[frozenset[str]] = frozenset({"scope", "provenance", "rollback"})

    id: str
    name: str
    version: int
    kind: SkillKind
    body: str
    scope: dict[str, Any]  # task_families, capabilities, brains it applies to
    provenance: dict[str, Any]  # mission_ids, experience_event_ids, compiler_pass, compiler_version
    created_at: str
    updated_at: str
    state: SkillState = SkillState.CANDIDATE
    parent_id: str | None = None
    rollback: dict[str, Any] | None = None  # {"to": skill id or None, "how": ...}; required once kept
    revoke_reason: str | None = None
    exam_task_ref: str | None = None  # the exam task its real-use failure became
    kept_at: str | None = None
    revoked_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class SkillAttempt(Record):
    TABLE: ClassVar[str] = "skill_attempts"
    AUTO_ID: ClassVar[bool] = True
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {"phase": AttemptPhase}
    JSON: ClassVar[frozenset[str]] = frozenset({"result"})
    BOOLS: ClassVar[frozenset[str]] = frozenset({"passed"})

    skill_id: str
    phase: AttemptPhase
    passed: bool
    judge: str  # e.g. "F04"
    ts: str
    id: int | None = None
    task_set: str | None = None
    mission_id: str | None = None
    result: Any = None
    brain: str | None = None
    event_id: int | None = None

    def __post_init__(self) -> None:
        check_brain(self.brain)


# ---------------------------------------------------------------- F19: proposals


@dataclass(frozen=True, kw_only=True)
class Proposal(Record):
    TABLE: ClassVar[str] = "proposals"
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {
        "source": ProposalSource, "state": ProposalState, "decided_by": DecidedBy}
    JSON: ClassVar[frozenset[str]] = frozenset({"evidence"})
    NESTED: ClassVar[Mapping[str, type]] = {"cost": CostEstimate}
    BOOLS: ClassVar[frozenset[str]] = frozenset({"in_policy", "in_budget"})

    id: str
    source: ProposalSource
    objective: str
    evidence: list[dict[str, Any]]  # [{"kind": "event"|"goal"|"dead_letter"|"measurement"|..., "ref": ...}]
    expected_value: float
    cost: CostEstimate
    in_policy: bool
    in_budget: bool
    created_at: str
    value_basis: str | None = None
    state: ProposalState = ProposalState.PROPOSED
    decided_by: DecidedBy | None = None
    decided_at: str | None = None
    reason: str | None = None


# ---------------------------------------------------------------- F23: evolution archive


@dataclass(frozen=True, kw_only=True)
class EvolutionVersion(Record):
    TABLE: ClassVar[str] = "evolution_versions"
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {"change_kind": ChangeKind, "state": VersionState}
    JSON: ClassVar[frozenset[str]] = frozenset(
        {"change", "experiment", "results", "security_review", "rollback"})
    NESTED: ClassVar[Mapping[str, type]] = {"cost": CostActual}

    id: str
    change_kind: ChangeKind
    change: dict[str, Any]  # {"summary", "paths", ...}
    hypothesis: str  # written first, never changed
    hypothesis_at: str
    created_at: str
    parent_id: str | None = None
    genome_version: str | None = None
    branch: str | None = None
    commit_sha: str | None = None
    experiment: dict[str, Any] | None = None  # experiment ids, baseline version, seeds, judge
    dataset_version: str | None = None
    results: dict[str, Any] | None = None
    cost: CostActual | None = None
    security_review: dict[str, Any] | None = None
    rollback: dict[str, Any] | None = None  # {"to": version id, "how": ..., "reason": ...}
    state: VersionState = VersionState.CANDIDATE
    promoted_at: str | None = None
    rolled_back_at: str | None = None


# ---------------------------------------------------------------- F25: research candidates


@dataclass(frozen=True, kw_only=True)
class ResearchCandidate(Record):
    TABLE: ClassVar[str] = "research_candidates"
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {
        "source_kind": SourceKind, "hardware_fit": HardwareFit, "state": ResearchState}
    JSON: ClassVar[frozenset[str]] = frozenset({"evidence"})
    NESTED: ClassVar[Mapping[str, type]] = {"cost": CostEstimate}

    id: str
    source_url: str
    source_kind: SourceKind
    title: str
    licence: str
    hardware_fit: HardwareFit
    cost: CostEstimate
    read_at: str
    updated_at: str
    summary: str | None = None
    hardware_note: str | None = None
    state: ResearchState = ResearchState.READ
    evidence: Any = None  # required once adopted or rejected
    version_id: str | None = None


# ---------------------------------------------------------------- measurements


@dataclass(frozen=True, kw_only=True)
class Measurement(Record):
    TABLE: ClassVar[str] = "measurements"
    AUTO_ID: ClassVar[bool] = True
    ENUMS: ClassVar[Mapping[str, type[StrEnum]]] = {"label": MeasurementLabel}
    JSON: ClassVar[frozenset[str]] = frozenset({"meta"})

    ts: str
    entry: str  # "F17", "F22", ...
    metric: str  # see L3-shared.md, section 11
    value: float
    unit: str
    label: MeasurementLabel
    id: int | None = None
    subject_kind: str | None = None  # mission, step, call, workload, history, version, technique
    subject_id: str | None = None
    workload: str | None = None
    arm: str | None = None
    seed: int | None = None
    brain: str | None = None
    meta: Any = None
    event_id: int | None = None

    def __post_init__(self) -> None:
        check_brain(self.brain)


RECORDS: tuple[type[Record], ...] = (
    Mission, MissionStep, PlanNode, PlanDep, Budget, BudgetReservation, DeadLetter, Intervention,
    CapabilityContract, CallResult, Memory, MemoryContradiction, Skill, SkillAttempt, Proposal,
    EvolutionVersion, ResearchCandidate, Measurement,
)
"""Every Level 3 record class, one per table of 0004."""
