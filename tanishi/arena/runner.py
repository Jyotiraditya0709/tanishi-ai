"""The Arena runner: run(task_set, candidate, seeds, executor=...) -> RunResult.

Every (task, seed) attempt gets a fresh temp HOME with its own TANISHI_HOME, Core State db and TMPDIR, and runs in
two processes, one after the other, each the leader of its own process group:

1. The executor process runs `setup` (shell, cwd = temp home), then `executor(brief, candidate, seed)`. It gets a
   `TaskBrief`: the task without its verifier, so the verifier's path and expected answer never enter its memory.
   It runs inside SB1's Sandbox: it can read the interpreter and sys.path, write only its temp home, and reach the
   network only if the task is tagged `network`, or else only the loopback ports the caller names in
   `loopback_ports` (a local model server). Where no sandbox is available the attempt scores 0 as infra.
2. Once that process group is killed, the verifier process runs `verifier(task, output)` in the same temp home.

Both start from a minimal environment (PATH, LANG and the temp HOME, TANISHI_HOME, TANISHI_CORE_STATE_DB and TMPDIR,
plus any variable the caller names in `env_passthrough`), so nothing an attempt does can reach the caller's memory,
skills or databases (the legacy benchmark leaked 17 skills into real chats). The caller's own environment is never
modified. A child reports back as JSON lines on a private pipe, never as pickle, so a candidate cannot run code in
the runner by what it writes there.

A crash, a timeout, an empty output or a malformed verdict scores 0, never more. Each attempt becomes one
`experiments` row in the caller's Core State db ($TANISHI_CORE_STATE_DB at call time). All rows of a run are
written in one transaction at the end, so a run that dies partway leaves no rows.

How a candidate (git ref or config id) produces output is up to the `executor`, a picklable module-level function
`executor(brief, candidate, seed) -> Attempt | str`. There is no default: without one the candidate is never used,
so run() refuses.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import pickle
import random
import re
import select
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import tanishi
from tanishi import safety_switch
from tanishi.arena.task import Task, TaskBrief
from tanishi.arena.verifiers import (
    CandidateFault,
    Verdict,
    normalize,
    problem_with,
    resolve,
)
from tanishi.core_state import migrate, open_db
from tanishi.sandbox import Sandbox, checked_read_path
from tanishi.sandbox.backends import loopback_ports as checked_loopback_ports

STARTUP_TIMEOUT_S = 60.0  # starting Python and unpickling the payload; not charged to the task
NETWORK_TAG = "network"  # a task with this tag grants its executor network access (SB1); without it there is none
EXECUTOR_MEMORY_MB = 1024  # resident memory of the whole executor process tree
MAX_REASON = 500
MAX_MESSAGE = 8 * 1024 * 1024  # one JSON line from a child; a longer one is malformed
# Set by the runner in every attempt; a caller cannot pass its own values through.
_RESERVED_VARS = frozenset({"HOME", "TANISHI_HOME", "TANISHI_CORE_STATE_DB", "TMPDIR"})
_VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ERROR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,99}")
# The child reads its sys.path as one JSON line before importing anything, then the pickled payload.
_BOOTSTRAP = (
    "import json, sys; sys.path[:] = json.loads(sys.stdin.buffer.readline()); "
    "from tanishi.arena.runner import _child_main; _child_main(int(sys.argv[1]))"
)


@dataclass(frozen=True)
class Attempt:
    """What an executor returns: the candidate's output and what producing it cost."""

    output: str | None
    cost: float = 0.0


Executor = Callable[[TaskBrief, str, int], "Attempt | str"]


@dataclass(frozen=True)
class SeedResult:
    task_id: str
    seed: int
    score: float
    cost: float
    reason: str
    experiment_id: str
    failure_kind: str | None = None  # None, "candidate", "verifier" or "infra"
    error: str | None = None  # the class name of the exception that failed the attempt, if one did
    output: str | None = None  # the executor's output as the verifier graded it; None when it gave none


@dataclass(frozen=True)
class RunResult:
    run_id: str
    candidate: str
    task_set: str
    seeds: int  # how many seeds each task ran with
    results: tuple[SeedResult, ...]
    seed_values: tuple[int, ...] = ()  # the seeds themselves, in the order they ran

    @property
    def score(self) -> float:
        """Mean score over every (task, seed); 0 for an empty run."""
        return sum(r.score for r in self.results) / len(self.results) if self.results else 0.0

    @property
    def cost(self) -> float:
        return sum(r.cost for r in self.results)

    def by_task(self) -> dict[str, float]:
        """Mean score per task id."""
        scores: dict[str, list[float]] = {}
        for r in self.results:
            scores.setdefault(r.task_id, []).append(r.score)
        return {k: sum(v) / len(v) for k, v in scores.items()}


def run(
    task_set: Sequence[Task],
    candidate: str,
    seeds: int | Sequence[int] = 3,
    *,
    executor: Executor | None = None,
    env_passthrough: Iterable[str] = (),
    loopback_ports: Iterable[int] = (),
) -> RunResult:
    """Run every task once per seed against `candidate` and record one experiments row per (task, seed).

    `seeds` is a count n (the seeds are 0 .. n-1) or the exact seeds to use, distinct plain ints: a gate that asks
    for seeds 11..15 gets rows, and executor calls, with seeds 11..15.
    `env_passthrough` names caller environment variables (names only) that attempts may see, e.g. an API key
    the executor needs. Nothing else from the caller's environment reaches an attempt.
    `loopback_ports` are TCP ports on 127.0.0.1 the executor may connect to (a local model server) when the task
    has no `network` tag; it reaches nothing else. Only sandbox-exec can confine that, so elsewhere such attempts
    score 0 as infra.
    """
    tasks = list(task_set)
    seed_list = _seed_list(seeds)
    passthrough = _validate(tasks, candidate, len(seed_list), executor, env_passthrough)
    ports = checked_loopback_ports(loopback_ports)
    run_id = uuid.uuid4().hex
    set_id = task_set_id(tasks)
    if not tasks:
        return RunResult(run_id, candidate, set_id, len(seed_list), (), seed_list)
    conn = open_db()
    try:
        migrate(conn)  # fail before any attempt runs if the caller's db is unusable
        rows: list[tuple] = []
        results: list[SeedResult] = []
        for task in tasks:
            for seed in seed_list:
                start = time.monotonic()
                try:
                    outcome = _isolated_attempt(task, candidate, seed, executor, passthrough, ports)
                except Exception as e:  # noqa: BLE001 - e.g. an OverflowError in a timer: this attempt is 0, the run goes on
                    outcome = _zero("infra", "attempt could not run", error=e)
                verdict = normalize((outcome["score"], outcome["reason"]))
                cost = _cost(outcome.get("cost"))
                reason = verdict.reason[:MAX_REASON]
                kind = outcome.get("failure_kind")
                meta = {
                    "run_id": run_id,
                    "task_id": task.id,
                    "family": task.family,
                    "tier": task.tier,
                    "tags": list(task.tags),  # so readers of the rows can leave out judge:llm tasks (RT-AR2-8)
                    "reason": reason,
                    "failure_kind": kind,
                    "error": outcome.get("error"),
                    "duration_s": round(time.monotonic() - start, 3),
                }
                row_id = uuid.uuid4().hex
                rows.append((row_id, datetime.now(UTC).isoformat(), candidate, set_id, seed, verdict.score, cost,
                             json.dumps(meta)))
                output = outcome.get("output")
                results.append(SeedResult(task.id, seed, verdict.score, cost, reason, row_id, kind,
                                          meta["error"], output if isinstance(output, str) else None))
        with conn:  # one transaction: every row of the run, or none
            conn.executemany(
                "INSERT INTO experiments (id, ts, candidate, baseline, task_set, seed, score, cost, meta) "
                "VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?)",
                rows,
            )
    finally:
        conn.close()
    return RunResult(run_id, candidate, set_id, len(seed_list), tuple(results), seed_list)


def task_set_id(tasks: Sequence[Task]) -> str:
    """A name for the exact content of a task set: changing any field of any task changes it."""
    canonical = json.dumps(
        sorted((asdict(t) for t in tasks), key=lambda d: d["id"]),
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    return f"tasks:{hashlib.sha256(canonical.encode()).hexdigest()[:16]}"


def _seed_list(seeds: int | Sequence[int]) -> tuple[int, ...]:
    """The seeds a run uses: range(n) for a count n, else the given seeds, which must be distinct plain ints."""
    if isinstance(seeds, int) and not isinstance(seeds, bool):
        if seeds < 1:
            raise ValueError(f"seeds must be at least 1, got {seeds}")
        return tuple(range(seeds))
    if isinstance(seeds, (str, bytes, dict)) or not isinstance(seeds, Iterable):
        raise TypeError(f"seeds must be an int or a list of ints, got {type(seeds).__name__}")
    out = tuple(seeds)
    for s in out:
        if isinstance(s, bool) or not isinstance(s, int):
            raise TypeError(f"every seed must be a plain int, got {type(s).__name__}")
    if not out:
        raise ValueError("seeds must name at least one seed")
    if len(set(out)) != len(out):
        raise ValueError("seeds must not repeat, or rows cannot be told apart")
    return out


def _validate(
    tasks: list[Task], candidate: str, seeds: int, executor: Executor | None, env_passthrough: Iterable[str]
) -> tuple[str, ...]:
    if isinstance(seeds, bool) or not isinstance(seeds, int):
        raise TypeError(f"seeds must be an int, got {type(seeds).__name__}")
    if seeds < 1:
        raise ValueError(f"seeds must be at least 1, got {seeds}")
    if not isinstance(candidate, str):
        raise TypeError(f"candidate must be a string, got {type(candidate).__name__}")
    if not candidate.strip():
        raise ValueError("candidate must be a git ref or config id, got an empty string")
    if executor is None:
        raise ValueError("run() needs an executor: without one the candidate is never used, so any score is meaningless")
    for t in tasks:
        if not isinstance(t, Task):
            raise TypeError(f"task_set must hold Task objects, got {type(t).__name__}")
    ids = [t.id for t in tasks]
    if len(set(ids)) != len(ids):
        raise ValueError("task ids in a task set must be unique, or rows cannot be told apart")
    try:
        pickle.dumps(executor)
    except Exception as e:
        raise TypeError(f"executor must be a picklable module-level function: {e}") from e
    if isinstance(env_passthrough, (str, bytes, dict)):
        raise TypeError("env_passthrough must be a list of variable names")
    names = tuple(env_passthrough)
    for name in names:
        if not isinstance(name, str) or not _VAR_NAME.fullmatch(name):
            raise ValueError(f"env_passthrough must hold variable names, got {name!r}")
        if name in _RESERVED_VARS:
            raise ValueError(f"{name} is set by the runner for every attempt and cannot be passed through")
    return names


def _cost(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    value = float(value)
    return value if math.isfinite(value) and value >= 0 else 0.0


def _zero(kind: str, reason: str, *, cost: object = 0.0, error: object = None) -> dict:
    """A failed attempt. Only the error's class name is kept; its text may hold prompts or secrets."""
    if isinstance(error, BaseException):
        error = type(error).__name__
    if not isinstance(error, str) or not _ERROR_NAME.fullmatch(error):
        error = None if error is None else "unknown"
    return {"score": 0.0, "cost": _cost(cost), "reason": reason, "failure_kind": kind, "error": error}


# --- one attempt, seen from the runner --------------------------------------------------------------------------


def _isolated_attempt(task: Task, candidate: str, seed: int, executor: Executor, passthrough: tuple[str, ...],
                      loopback_ports: tuple[int, ...] = ()) -> dict:
    """Run one attempt in a fresh sandbox; always returns {score, cost, reason, failure_kind, error}.

    The executor stage (setup and the candidate) runs confined by SB1's Sandbox: it reads only the interpreter and
    the import path, writes only its scratch, and has no network unless the task carries the NETWORK_TAG (or, without
    it, only TCP to `loopback_ports` on 127.0.0.1). The
    verifier stage runs afterwards, unconfined, in the same home, once every executor process is dead.
    """
    limit = STARTUP_TIMEOUT_S + task.timeout_s + 5  # the runner's own deadlines bite first; these are a backstop
    # trusted=True: this stage runs the caller's executor and the task's setup, code the system wrote, and it needs
    # the host interpreter and import path (Docker on macOS cannot run either). Code a model writes is run by the
    # verifiers that execute it (run_python_tests), always with trusted=False. An executor that runs a candidate's
    # own code (a git ref) must not come through here as is: build/memory/open-problems/SB1-repair-conflicts.md.
    with Sandbox(network=NETWORK_TAG in task.tags, read_paths=_import_paths(), env_passthrough=passthrough,
                 cpu_seconds=limit, wall_seconds=limit, memory_mb=EXECUTOR_MEMORY_MB, prefer_docker=False,
                 trusted=True, loopback_ports=loopback_ports) as sb:
        home = sb.home
        env = _prepare_home(home, passthrough)
        # The attempt mirrors the caller's Warden guard (F01). Its environment is fixed and minimal, so it would
        # start with the guard on (the default) and no Warden in reach: every tool call fails closed. If the caller
        # runs with the guard explicitly off, the attempt does too; if the caller's guard is on, so is the attempt's.
        payload = {"brief": task.brief(), "setup": task.setup, "candidate": candidate, "seed": seed,
                   "executor": executor, "timeout_s": task.timeout_s, "guard_off": not safety_switch.guard_enabled()}
        msg, problem = _stage(home, env, "executor", payload, task.timeout_s, sandbox=sb)
        if problem is not None:
            return _stage_problem(problem, "candidate", task.timeout_s)
        produced = _read_executor_result(msg)
        if "output" not in produced:
            return produced
        cost = produced["cost"]
        output = produced["output"]
        msg, problem = _stage(home, env, "verifier", {"task": task, "output": output}, task.timeout_s)
        if problem is not None:
            return {**_stage_problem(problem, "verifier", task.timeout_s), "cost": cost, "output": output}
        return {**_read_verifier_result(msg), "cost": cost, "output": output}


def _import_paths() -> list[str]:
    """The entries of sys.path an executor needs to import its code, minus any the sandbox refuses as too broad.

    Never the repo root (the folder holding the `tanishi` package) or the cwd: from those only their packages
    (folders with an `__init__.py`) are granted, so `data/db.sqlite`, `.git` and the rest of the checkout stay
    closed. The sandbox lets the candidate list the root's names, which the import needs."""
    out: list[str] = []
    cwd = os.path.realpath(os.getcwd())
    repo = os.path.dirname(os.path.dirname(os.path.realpath(tanishi.__file__)))
    for entry in sys.path:
        p = os.path.realpath(entry or cwd)
        if not os.path.exists(p):
            continue
        for q in _packages_in(p) if p in (cwd, repo) else [p]:
            if q in out:
                continue
            try:
                out.append(checked_read_path(q))
            except (OSError, ValueError):
                continue
    return out


def _packages_in(folder: str) -> list[str]:
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    return [os.path.join(folder, n) for n in names if os.path.isfile(os.path.join(folder, n, "__init__.py"))]


def _prepare_home(home: Path, passthrough: tuple[str, ...]) -> dict[str, str]:
    """Make the attempt's TANISHI_HOME, migrated db and TMPDIR; return the only environment its processes get."""
    tanishi_home = home / ".tanishi"
    tanishi_home.mkdir(mode=0o700, exist_ok=True)
    tmp = home / "tmp"
    tmp.mkdir(mode=0o700, exist_ok=True)
    db = tanishi_home / "core_state.db"
    conn = open_db(str(db))
    try:
        migrate(conn)
    finally:
        conn.close()
    env = {name: os.environ[name] for name in passthrough if name in os.environ}
    env["PATH"] = os.environ.get("PATH", os.defpath)
    if "LANG" in os.environ:
        env["LANG"] = os.environ["LANG"]
    env.update(HOME=str(home), TANISHI_HOME=str(tanishi_home), TANISHI_CORE_STATE_DB=str(db), TMPDIR=str(tmp))
    return env


def _stage(home: Path, env: dict[str, str], stage: str, payload: dict, timeout_s: float,
           sandbox: Sandbox | None = None) -> tuple[dict | None, str | None]:
    """Run one stage in its own process group (confined by `sandbox` if given) and kill the whole group afterwards.

    Returns (message, None), or (None, problem) with problem one of "start", "timeout", "died", "malformed".
    """
    read_fd, write_fd = os.pipe()
    proc = None
    try:
        argv = [sys.executable, "-I", "-c", _BOOTSTRAP, str(write_fd)]
        io = {"stdin": subprocess.PIPE, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
              "pass_fds": (write_fd,)}
        if sandbox is not None:
            proc = sandbox.popen(argv, cwd=home, **io)  # builds the same env as _prepare_home, plus its marker
        else:
            proc = subprocess.Popen(argv, cwd=home, env=env, start_new_session=True, **io)
        os.close(write_fd)
        write_fd = -1
        try:
            proc.stdin.write(json.dumps([p or os.getcwd() for p in sys.path]).encode() + b"\n")
            pickle.dump((stage, payload), proc.stdin)
            proc.stdin.close()
        except BrokenPipeError:
            pass  # the child is already gone; reading tells us how
        lines = _Lines(read_fd)
        try:
            first = lines.next(STARTUP_TIMEOUT_S)
        except (TimeoutError, EOFError, ValueError, TypeError):
            return None, "start"
        if first != {"started": True}:
            return first, None  # it failed before it could start, and said why
        try:
            return lines.next(timeout_s), None  # the task's clock runs from "started"
        except TimeoutError:
            return None, "timeout"
        except EOFError:
            return None, "died"
        except (ValueError, TypeError):
            return None, "malformed"
    finally:
        if proc is not None:
            if sandbox is not None:
                sandbox.kill(proc)  # the whole run, also a child that left the process group
            _kill_group(proc)
        for fd in (read_fd, write_fd):
            if fd >= 0:
                os.close(fd)


def _kill_group(proc: subprocess.Popen) -> None:
    """Kill the stage and everything it started, before reaping it, so its pid (= group id) cannot be reused."""
    if hasattr(os, "killpg"):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    proc.kill()
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        pass
    if proc.stdin is not None and not proc.stdin.closed:
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass


class _Lines:
    """Reads JSON objects, one per line, from a pipe, with a deadline per object."""

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.buf = b""

    def next(self, timeout_s: float) -> dict:
        deadline = time.monotonic() + timeout_s
        while b"\n" not in self.buf:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                raise TimeoutError
            chunk = os.read(self.fd, 65536)
            if not chunk:
                raise EOFError
            self.buf += chunk
            if len(self.buf) > MAX_MESSAGE:
                raise ValueError("message too long")
        line, _, self.buf = self.buf.partition(b"\n")
        msg = json.loads(line)  # json.JSONDecodeError is a ValueError
        if not isinstance(msg, dict):
            raise TypeError("message is not an object")
        return msg


def _stage_problem(problem: str, kind: str, timeout_s: float) -> dict:
    who = "candidate" if kind == "candidate" else "verifier"
    if problem == "start":
        return _zero("infra", f"{who} process did not start within {STARTUP_TIMEOUT_S:.0f}s")
    if problem == "timeout":
        return _zero(kind, f"{who} timed out after {timeout_s}s")
    if problem == "died":
        return _zero(kind, f"{who} process died")
    return _zero(kind, f"{who} sent a malformed result")


def _read_executor_result(msg: dict) -> dict:
    """Map what the executor process sent to {output, cost} or a zero. The text of every reason is the runner's own:
    the candidate controls that process and could write anything to the pipe."""
    failure = msg.get("failure")
    cost = msg.get("cost")
    if failure is None:
        output = msg.get("output")
        if not isinstance(output, str) or not output.strip():
            return _zero("candidate", "empty output", cost=cost)
        return {"output": output, "cost": _cost(cost)}
    if failure == "setup_failed":
        code = msg.get("returncode")
        return _zero("infra", f"setup exited {code if isinstance(code, int) else '?'}")
    if failure == "setup_timeout":
        return _zero("infra", "setup timed out")
    if failure == "crashed":
        return _zero("candidate", "candidate raised", error=msg.get("error"))
    if failure == "bad_return":
        return _zero("candidate", "executor returned neither Attempt nor str")
    if failure == "empty_output":
        return _zero("candidate", "empty output", cost=cost)
    if failure == "internal":
        return _zero("infra", "attempt failed before the candidate ran", error=msg.get("error"))
    return _zero("candidate", "candidate sent a malformed result")


def _read_verifier_result(msg: dict) -> dict:
    failure = msg.get("failure")
    if failure == "crashed":
        return _zero("verifier", "verifier raised", error=msg.get("error"))
    if failure is not None:
        return _zero("infra", "verifier process failed before the verifier ran", error=msg.get("error"))
    verdict = normalize((msg.get("score"), msg.get("reason")))
    bad = bool(msg.get("malformed")) or problem_with((msg.get("score"), msg.get("reason"))) is not None
    if msg.get("candidate_fault") is True and not bad:
        return _zero("candidate", verdict.reason)
    return {"score": verdict.score, "reason": verdict.reason, "failure_kind": "verifier" if bad else None,
            "error": None}


# --- inside an attempt process ----------------------------------------------------------------------------------


def _child_main(fd: int) -> None:
    out = os.fdopen(fd, "w", encoding="utf-8")

    def send(msg: dict) -> None:
        out.write(json.dumps(msg) + "\n")
        out.flush()

    try:
        stage, payload = pickle.load(sys.stdin.buffer)
        send({"started": True})
        result = _executor_stage(**payload) if stage == "executor" else _verifier_stage(**payload)
    except BaseException as e:  # noqa: BLE001 - our own code failed; reported as an infra failure
        result = {"failure": "internal", "error": type(e).__name__}
    send(result)
    out.close()


def _executor_stage(
    brief: TaskBrief, setup: str | None, candidate: str, seed: int, executor: Executor, timeout_s: float,
    guard_off: bool = False,
) -> dict:
    if guard_off is True:
        safety_switch.force_off("the Arena caller runs with the guard off")
    random.seed(seed)
    if setup:
        try:
            done = subprocess.run(setup, shell=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=timeout_s, check=False)
        except subprocess.TimeoutExpired:
            return {"failure": "setup_timeout"}
        if done.returncode != 0:
            return {"failure": "setup_failed", "returncode": done.returncode}
    try:
        attempt = executor(brief, candidate, seed)
    except BaseException as e:  # noqa: BLE001 - any candidate failure, even SystemExit, is a 0
        return {"failure": "crashed", "error": type(e).__name__}
    if isinstance(attempt, str):
        attempt = Attempt(attempt)
    if not isinstance(attempt, Attempt):
        return {"failure": "bad_return"}
    cost = _cost(attempt.cost)
    if not isinstance(attempt.output, str) or not attempt.output.strip():
        return {"failure": "empty_output", "cost": cost}
    return {"output": attempt.output, "cost": cost}


def _verifier_stage(task: Task, output: str) -> dict:
    try:
        raw = resolve(task.verifier)(task, output)
    except BaseException as e:  # noqa: BLE001 - a verifier that raises or exits gives no credit
        return {"failure": "crashed", "error": type(e).__name__}
    verdict = normalize(raw)
    return {"score": verdict.score, "reason": verdict.reason[:MAX_REASON], "malformed": problem_with(raw) is not None,
            "candidate_fault": isinstance(raw, CandidateFault)}


__all__ = ["Attempt", "Executor", "RunResult", "SeedResult", "Verdict", "run", "task_set_id"]
