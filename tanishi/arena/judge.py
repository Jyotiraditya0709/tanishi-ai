"""The judge (F04): accept or reject a real candidate config on held-out tasks, by the causal gate, and count it.

    python -m tanishi.arena.judge --need NEED --baseline BASE.json --candidate CAND.json --tasks DIR [--seeds 11,...]

One invocation is one attempt. It writes a `judge_attempt` event to the Core State before anything that could call a
model or refuse, and a `judge_decision` event at the end, and prints that decision as the last line of stdout.

- **Who decides.** `tanishi.observability.causal.verify_gain`, called once, with the requested seeds (default
  `DEFAULT_SEEDS`) and a `run_fn(arm, seed)` that runs every task once through the Arena (`runner.run`, one
  experiments row per task) for that arm and seed and returns the mean score. `accepted` exactly when the verdict is
  real. Nothing else decides: no second rule, no retry of a rejected candidate, no hand-picked runs.
- **Arms.** A candidate is the sha256 of its config file's bytes (`tanishi.arena.ollama` has the format). The
  executor sends the local model exactly the config's system text and the task's prompt, the config's options and
  the gate's seed; the task's own verifier grades the reply.
- **Refused, not judged** (exit 3, no model call, no gate call, no Arena rows): fewer than `causal.MIN_SEEDS` seeds,
  a repeated seed, or a seed outside 0 .. 2**32 - 1 (Ollama reads -1 as "no seed", a random run); tasks that are not
  held out (a task whose tier is not `heldout`, or a folder inside this checkout, by file identity, so another
  letter case on a case-insensitive disk is still inside) or that cannot be loaded; a config that is not the
  documented shape, or that names an Ollama cloud model; a baseline identical to the candidate; an endpoint that is
  not a local Ollama, or where nothing listens; and an attempt past a cap (decision D5).
- **No reply, no verdict.** An Arena attempt that got no reply from the model server (`ollama.NO_REPLY_ERRORS`)
  stops the judgement with an error (exit 1): a score of 0 for a reply that never came is not the candidate's.
- **Caps.** Counted attempts are the ones not refused: judged ones, and ones that died before their decision.
  `TANISHI_JUDGE_MAX_PER_CANDIDATE` (default 3) caps them per need and candidate, `TANISHI_JUDGE_MAX_PER_NEED`
  (default 10) per need. Every held-out look is a chance of a false accept (audit GATE-6), so past a cap the
  answer is a visible refusal, recorded like any other attempt and never counted.

Exit codes: 0 a verdict (accepted or rejected), 3 refused, 2 bad command line, 1 an error (the attempt still counts:
its `judge_attempt` was written and it may have looked at the held-out tasks).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tanishi
from tanishi.arena import runner
from tanishi.arena.ollama import (
    NO_REPLY_ERRORS,
    CandidateConfig,
    ConfigError,
    EndpointError,
    ModelUnreachable,
    OllamaExecutor,
    parse_config,
    parse_endpoint,
    probe,
)
from tanishi.arena.task import Task, load_task
from tanishi.core_state import events as core_events
from tanishi.core_state import migrate, open_db
from tanishi.observability import causal

# Committed so a verifier can reproduce a default run; five distinct seeds, the gate's floor.
DEFAULT_SEEDS: tuple[int, ...] = (11, 12, 13, 14, 15)
SEED_LIMIT = 2**32  # seeds are 0 .. SEED_LIMIT - 1: Ollama reads a negative seed (-1) as "no seed"
HELDOUT_TIER = "heldout"
CAP_PER_CANDIDATE_ENV = "TANISHI_JUDGE_MAX_PER_CANDIDATE"
CAP_PER_NEED_ENV = "TANISHI_JUDGE_MAX_PER_NEED"
DEFAULT_MAX_PER_CANDIDATE = 3
DEFAULT_MAX_PER_NEED = 10
ATTEMPT_EVENT = "judge_attempt"
DECISION_EVENT = "judge_decision"
ACTOR = "arena.judge"
ENDPOINT_ENV = "OLLAMA_BASE_URL"
EXIT_JUDGED, EXIT_ERROR, EXIT_USAGE, EXIT_REFUSED = 0, 1, 2, 3

ExecutorFor = Callable[[CandidateConfig], runner.Executor]


class Refused(Exception):
    """This attempt is refused, not judged; the message is the recorded reason."""


class NoModelReply(RuntimeError):
    """An Arena attempt got no reply from the model server, so the judgement has no verdict (the attempt counts)."""


@dataclass(frozen=True)
class Arm:
    """One side of the comparison. `str()` is the identity the gate and the experiments rows see."""

    role: str  # "baseline" or "candidate"
    sha: str
    executor: runner.Executor = field(compare=False)

    def __str__(self) -> str:
        return f"config:{self.sha}"

    def __repr__(self) -> str:  # stable across runs (the gate seeds its run order from it): no endpoint, no config
        return f"Arm({self.role}, config:{self.sha})"


@dataclass(frozen=True)
class Decision:
    """The recorded `judge_decision` payload, as stored, and the exit code it means."""

    payload: dict[str, Any]

    @property
    def decision(self) -> str:
        return self.payload["decision"]

    @property
    def exit_code(self) -> int:
        return EXIT_REFUSED if self.decision == "refused" else EXIT_JUDGED


def ollama_executor_for(environ: Mapping[str, str] | None = None) -> ExecutorFor:
    """The product's executor: the local Ollama at OLLAMA_BASE_URL. Raises EndpointError for any other endpoint."""
    endpoint = parse_endpoint((os.environ if environ is None else environ).get(ENDPOINT_ENV))
    return lambda config: OllamaExecutor(config, endpoint)


def judge(
    need: str,
    baseline: str | os.PathLike,
    candidate: str | os.PathLike,
    tasks_dir: str | os.PathLike,
    seeds: Sequence[int] | str | None = None,
    *,
    executor_for: ExecutorFor | None = None,
    environ: Mapping[str, str] | None = None,
    on_run: Callable[[str, int, runner.RunResult], None] | None = None,
) -> Decision:
    """Judge one attempt and record it. `seeds` may be a list of ints or the command line's comma-separated text.

    `executor_for(config)` builds the executor for an arm (default: the local Ollama). `on_run(role, seed, result)`,
    if given, sees each Arena run the gate asked for (the rehearsal keeps its replies as a transcript); it cannot
    change a score. Errors from the Arena or the gate propagate after the attempt was recorded, so a failed attempt
    counts like one that was killed."""
    env = os.environ if environ is None else environ
    attempt_id = uuid.uuid4().hex
    need_text = need.strip() if isinstance(need, str) else ""
    # Nothing here may raise: the attempt is recorded next, whatever the inputs are.
    base_sha, base_cfg, base_problem = _config(baseline, "baseline")
    cand_sha, cand_cfg, cand_problem = _config(candidate, "candidate")
    seed_list, seed_problem = _seeds(seeds)
    tasks, tasks_problem = _tasks(tasks_dir)
    try:
        task_set = runner.task_set_id(tasks) if tasks else None
    except Exception as e:  # noqa: BLE001 - e.g. a value the task-set hash cannot encode
        task_set, tasks_problem = None, tasks_problem or f"the task set cannot be named ({type(e).__name__})"

    base = {"attempt_id": attempt_id, "need": need_text, "candidate_sha": cand_sha, "baseline_sha": base_sha,
            "task_set": task_set, "seeds": seed_list}
    event_id = core_events.emit(ATTEMPT_EVENT, base, actor=ACTOR)  # before anything that could refuse or run
    stored_need = _stored_payload(event_id)["need"]

    caps: dict[str, int] | None = None
    counts = {"candidate": 0, "need": 0}
    try:
        caps = _caps(env)
        counts = _counted_before(event_id, stored_need, cand_sha)
        if not need_text:
            raise Refused("need must be a non-blank id")
        for problem in (base_problem, cand_problem, seed_problem, tasks_problem):
            if problem:
                raise Refused(problem)
        if base_sha == cand_sha:
            raise Refused("baseline and candidate are the same config (same sha256), so there is nothing to judge")
        endpoint = None
        try:
            if executor_for is None:
                endpoint = parse_endpoint(env.get(ENDPOINT_ENV))
            make = executor_for or (lambda config: OllamaExecutor(config, endpoint))
            arms = (Arm("baseline", base_sha, make(base_cfg)), Arm("candidate", cand_sha, make(cand_cfg)))
        except EndpointError as e:
            raise Refused(str(e)) from None
        if counts["candidate"] >= caps["per_candidate"]:
            raise Refused(f"cap reached: {counts['candidate']} counted attempts for this candidate on need "
                          f"{need_text!r} (limit {caps['per_candidate']}, {CAP_PER_CANDIDATE_ENV})")
        if counts["need"] >= caps["per_need"]:
            raise Refused(f"cap reached: {counts['need']} counted attempts on need {need_text!r} "
                          f"(limit {caps['per_need']}, {CAP_PER_NEED_ENV})")
        if endpoint is not None:
            try:
                probe(endpoint)
            except ModelUnreachable as e:
                raise Refused(f"the model server is down ({e}), so no model could answer: nothing was judged, "
                              "and this attempt does not count") from None
    except Refused as r:
        return _decide({**base, "decision": "refused", "reason": str(r), "verdict": None, "scores": None,
                        "arena_runs": [], "caps": caps, "counts": counts})

    counts = {"candidate": counts["candidate"] + 1, "need": counts["need"] + 1}  # this attempt counts
    scores: dict[str, dict[str, float]] = {"baseline": {}, "candidate": {}}
    runs: list[str] = []
    infra = [0, 0]  # attempts that could not run (no sandbox, setup failed), all attempts

    def run_fn(arm: Arm, seed: int) -> float:
        result = runner.run(tasks, str(arm), [seed], executor=arm.executor,
                            loopback_ports=getattr(arm.executor, "loopback_ports", ()))
        runs.append(result.run_id)
        scores[arm.role][str(seed)] = result.score
        if on_run is not None:
            on_run(arm.role, seed, result)
        infra[0] += sum(r.failure_kind == "infra" for r in result.results)
        infra[1] += len(result.results)
        silent = [r for r in result.results if r.error in NO_REPLY_ERRORS]
        if silent:
            raise NoModelReply(f"{len(silent)} of {len(result.results)} attempts for the {arm.role} at seed {seed} "
                               f"got no reply from the model server ({silent[0].error}): no verdict")
        return result.score

    verdict = causal.verify_gain(run_fn, arms[0], arms[1], seed_list)
    reason = verdict.reason
    if infra[0]:
        reason += f" ({infra[0]} of {infra[1]} Arena attempts could not run and scored 0)"
    return _decide({
        **base, "decision": "accepted" if verdict.real else "rejected", "reason": reason,
        "verdict": {"real": bool(verdict.real), "effect": float(verdict.effect), "noise": float(verdict.noise),
                    "threshold": float(verdict.threshold)},
        "scores": scores, "arena_runs": runs, "caps": caps, "counts": counts,
    })


# --- inputs ----------------------------------------------------------------------------------------------------


def _config(path: str | os.PathLike, role: str) -> tuple[str | None, CandidateConfig | None, str | None]:
    """(sha256 of the file's bytes, parsed config, problem). The sha is known whenever the file could be read."""
    try:
        data = Path(path).read_bytes()
    except Exception as e:  # noqa: BLE001 - any failure is this attempt's recorded problem, never unrecorded
        return None, None, f"{role} config cannot be read ({type(e).__name__})"
    sha = hashlib.sha256(data).hexdigest()
    try:
        return sha, parse_config(data), None
    except ConfigError as e:
        return sha, None, f"{role} config is not a candidate config: {e}"
    except Exception as e:  # noqa: BLE001 - e.g. RecursionError on deeply nested JSON
        return sha, None, f"{role} config is not a candidate config ({type(e).__name__})"


def _seeds(seeds: Sequence[int] | str | None) -> tuple[list[int], str | None]:
    """(the seeds that will be used, problem). Fewer than the gate's minimum, or a repeat, is refused here."""
    if seeds is None:
        return list(DEFAULT_SEEDS), None
    if isinstance(seeds, str):
        try:
            values = [int(part) for part in seeds.split(",")]
        except ValueError:
            return [], f"--seeds must be comma-separated integer seeds, got {seeds!r}"
    else:
        try:
            values = list(seeds)
        except Exception as e:  # noqa: BLE001 - not a sequence: refused, and still recorded
            return [], f"seeds must be a list of int seeds ({type(e).__name__})"
        if any(isinstance(s, bool) or not isinstance(s, int) for s in values):
            return [], "every seed must be a plain int"
    if any(not 0 <= s < SEED_LIMIT for s in values):
        return values, (f"every seed must be a whole number from 0 to {SEED_LIMIT - 1}: Ollama reads a negative seed "
                        "as no seed (a random run nobody can reproduce)")
    if len(set(values)) != len(values):
        return values, "a seed is repeated: every seed must be distinct, or one run counts twice"
    if len(values) < causal.MIN_SEEDS:
        return values, (f"{len(values)} seeds given; the gate needs at least {causal.MIN_SEEDS} distinct seeds, "
                        "so this is refused, not judged")
    return values, None


def _tasks(tasks_dir: str | os.PathLike) -> tuple[list[Task], str | None]:
    """(the tasks as loaded, problem). Only held-out tasks outside this checkout are judged on. Never raises."""
    try:
        return _load_tasks(tasks_dir)
    except Exception as e:  # noqa: BLE001 - a folder or file that breaks loading is refused, and still recorded
        return [], f"the tasks cannot be loaded ({type(e).__name__})"


def _load_tasks(tasks_dir: str | os.PathLike) -> tuple[list[Task], str | None]:
    try:
        folder = Path(tasks_dir).resolve(strict=True)
    except (OSError, TypeError, ValueError, RuntimeError):
        return [], "the tasks folder does not exist, so there are no held-out tasks"
    if not folder.is_dir():
        return [], "--tasks must be a folder of held-out task files"
    files = sorted(folder.glob("*.yaml"))
    if not files:
        return [], "the tasks folder holds no task files (*.yaml), so there are no held-out tasks"
    tasks: list[Task] = []
    for f in files:
        try:
            tasks.append(load_task(f))
        except Exception as e:  # noqa: BLE001 - e.g. RecursionError on a deeply nested file
            return [], f"task file {f.name} cannot be loaded ({type(e).__name__}), so it is not a held-out task"
    ids = [t.id for t in tasks]
    if len(set(ids)) != len(ids):
        return tasks, "two task files share an id"
    checkout = Path(tanishi.__file__).resolve().parents[1]
    if _inside(folder, checkout) or any(_inside(f.resolve(), checkout) for f in files):
        return tasks, (f"the tasks are inside this checkout ({checkout}), so the code under judgement could have "
                       "seen them: they are not held-out")
    public = [t.id for t in tasks if t.tier != HELDOUT_TIER]
    if public:
        return tasks, f"tasks {public} are not held-out (tier is not {HELDOUT_TIER!r})"
    return tasks, None


def _inside(path: Path, root: Path) -> bool:
    """True when `path` is `root` or under it, by file identity, not by text: on a case-insensitive file system
    (macOS) the same folder named with other capitals resolves to other text but is the same directory."""
    if path.is_relative_to(root):
        return True
    try:
        want = root.stat()
    except OSError:
        return False
    for p in (path, *path.parents):
        try:
            st = p.stat()
        except OSError:
            continue
        if (st.st_dev, st.st_ino) == (want.st_dev, want.st_ino):
            return True
    return False


def _caps(environ: Mapping[str, str]) -> dict[str, int]:
    return {"per_candidate": _cap(environ, CAP_PER_CANDIDATE_ENV, DEFAULT_MAX_PER_CANDIDATE),
            "per_need": _cap(environ, CAP_PER_NEED_ENV, DEFAULT_MAX_PER_NEED)}


def _cap(environ: Mapping[str, str], name: str, default: int) -> int:
    text = environ.get(name, "").strip()
    if not text:
        return default
    try:
        value = int(text)
    except ValueError:
        raise Refused(f"{name}={text!r} is not a whole number, so the attempt limit is unknown") from None
    if value < 1:
        raise Refused(f"{name} must be at least 1 to judge anything (limit {value})")
    return value


# --- the record ------------------------------------------------------------------------------------------------


def _stored_payload(event_id: int) -> dict[str, Any]:
    """The payload as the event log stored it (redacted and clipped), so what is printed is what is recorded."""
    conn = open_db()
    try:
        migrate(conn)
        row = conn.execute("SELECT payload FROM events WHERE id = ?", (event_id,)).fetchone()
    finally:
        conn.close()
    return json.loads(row[0])


def _counted_before(event_id: int, need: str, candidate_sha: str | None) -> dict[str, int]:
    """Counted attempts recorded before this one: every judge_attempt not refused (killed ones count).

    Only attempts with a smaller event id are counted, so two judges started together cannot both take the last
    place under a cap: the event log orders them."""
    refused = {e.payload.get("attempt_id") for e in core_events.iter_events(DECISION_EVENT)
               if isinstance(e.payload, dict) and e.payload.get("decision") == "refused"}
    per_candidate = per_need = 0
    for e in core_events.iter_events(ATTEMPT_EVENT):
        if e.id >= event_id or not isinstance(e.payload, dict) or e.payload.get("attempt_id") in refused:
            continue
        if e.payload.get("need") == need:
            per_need += 1
            if candidate_sha is not None and e.payload.get("candidate_sha") == candidate_sha:
                per_candidate += 1
    return {"candidate": per_candidate, "need": per_need}


def _decide(payload: dict[str, Any]) -> Decision:
    return Decision(_stored_payload(core_events.emit(DECISION_EVENT, payload, actor=ACTOR)))


# --- command line ----------------------------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m tanishi.arena.judge",
        description="Accept or reject a candidate config against a baseline on held-out Arena tasks, by the causal "
                    "gate, with every attempt counted and capped. Exit 0: a verdict; 3: refused; 1: error.")
    p.add_argument("--need", required=True, help="free-text id of the need the candidate is meant to meet")
    p.add_argument("--baseline", required=True, help="baseline candidate config file (JSON)")
    p.add_argument("--candidate", required=True, help="candidate config file (JSON)")
    p.add_argument("--tasks", required=True, help="folder of held-out Arena task files (*.yaml)")
    p.add_argument("--seeds", default=None,
                   help=f"comma-separated distinct int seeds, at least {causal.MIN_SEEDS} "
                        f"(default {','.join(map(str, DEFAULT_SEEDS))})")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        decision = judge(args.need, args.baseline, args.candidate, args.tasks, args.seeds)
    except Exception as e:  # noqa: BLE001 - reported, and the attempt stays counted
        print(f"judge: error ({type(e).__name__}: {e}); the attempt was recorded and counts", file=sys.stderr)
        return EXIT_ERROR
    print(f"judge: {decision.decision}: {decision.payload['reason']}", file=sys.stderr)
    print(json.dumps(decision.payload, sort_keys=True))
    return decision.exit_code


if __name__ == "__main__":
    sys.exit(main())
