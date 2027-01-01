"""One rehearsal turn: need, exam, build, judge, receipt, publish (docs/contracts/F10.md).

`run_turn` is the product path behind `python -m tanishi.rehearsal run`. It owns the clone it is given (REPO, with
`main` checked out, a clean tree and an `origin` remote): it commits the exam to `main` and pushes it, then builds,
judges, receipts and publishes on the branch `rehearsal/<turn_id>` and pushes that.

What each stage trusts:
- The need goes through F03's intake rules (tanishi.needs.records) and its build gate (tanishi.needs.gate).
- The judge is F04's (`tanishi.arena.judge.judge`), run once per candidate in a child process that keeps this
  process's environment and adds the held-out folder to PYTHONPATH, so the folder's verifier package imports. That
  is the one `verify_gain` call per candidate.
- The receipts are F06's format (`tanishi.publisher.receipt`), hashed from the git objects of REPO, with the
  verdict recomputed by the base commit's gate and checked against the judge's.
- The transcript is what the judge's Arena runs recorded: each reply exactly as the task's verifier graded it, and
  that score. The per-seed score of an arm is the mean over the tasks, as the runner computes it.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tanishi.arena import judge as judge_mod
from tanishi.arena.ollama import (
    NO_REPLY_ERRORS,
    CandidateConfig,
    ConfigError,
    EndpointError,
    is_cloud_model,
    parse_config,
    parse_endpoint,
)
from tanishi.arena.task import Task, load_task
from tanishi.core_state import events
from tanishi.needs import gate as need_gate
from tanishi.needs import heldout as need_heldout
from tanishi.needs import records as need_records
from tanishi.publisher import receipt as fmt
from tanishi.publisher._git import ObjectStore
from tanishi.publisher.rerun import ollama_digest
from tanishi.sandbox.backends import SandboxUnavailable, pick_loopback_backend

KIND = "rehearsal"
ACTOR = "rehearsal"
STAGE_EVENT = "rehearsal_stage"
STAGES = ("need", "exam", "build", "judge", "receipt", "publish")
DEFAULT_SEEDS: tuple[int, ...] = (11, 12, 13, 14, 15)  # fixed, so a turn without --seeds can be repeated
DEFAULT_MODEL = "gemma3:4b"
DEFAULT_MAX_CANDIDATES = 1
MAX_CANDIDATES = 4
ENDPOINT = "/api/chat"  # the path F04's executor uses
BASE_BRANCH = "main"
BASE_REF = "origin/main"  # what verify reads expected values from, in a clone of the pushed branch
README_PATH = f"{KIND}/README.md"
JUDGE_TIMEOUT_S = 1800

README = """REHEARSAL

# Rehearsal turns of the loop

Everything under `rehearsal/` is a rehearsal: a synthetic need, judged by a local model (gemma3:4b through a local
Ollama), at no cost. It is not a product result. It shows that one turn of the loop runs every stage and leaves
receipts anyone can check; it does not show that the loop makes Tanishi better at anything people need.

Each turn folder `rehearsal/<turn_id>/` holds:

- `config.json`: the configuration under test. The baseline is committed on `main` with the exam; each candidate
  (the build stage's own, then each seeded control) is one commit on the turn's branch that changes only this file.
- `exam.json` and `task_set.json`: the exam the turn's receipts are bound to, committed on `main` before any build,
  with the held-out folder's sha256 (also in `build/HELDOUT_COMMITMENTS.json`, keyed by the need id).
- `receipts/`: one `tanishi.receipt/v1` receipt per attempt, rejected ones included, hash-linked by `previous`.
  Check one with `python -m tanishi.publisher verify rehearsal/<turn_id>/receipts/<file>.json`.
- `transcript.jsonl`: every judge request (attempt, arm, task, seed), the model's reply and its verifier score.
- `heldout/`: the held-out tasks and their verifier, published only after every candidate was committed and judged.
- `turn.json`: the turn record: need, seeds, model digest, stages and every attempt with its decision.

Seeded controls are labelled `"control": true` in the receipts and the turn record. They are there to show the gate
can tell a helping change from a hurting one, and they are counted apart from the build stage's own candidates.

## What this does not show

- That Tanishi meets any real person's need: the need is synthetic and was written for the rehearsal.
- That the build stage is good at building: in a rehearsal it applies a fixed rule (it adds the need's criteria to
  the baseline's system text). It never sees the held-out tasks.
- Anything about large or cloud models, or about tasks other than these short code-graded questions.
- That a rejected candidate is a bad idea in general: it was not shown to beat the baseline on these tasks and seeds.
- That the held-out tasks were sealed from every builder session: the folder sat outside every worktree under the
  same OS user. Real isolation needs a second OS user (the owner's Sealed Vault).
"""


class RehearsalError(RuntimeError):
    """The turn could not be completed. The message says at which stage and why."""


class UsageError(ValueError):
    """The inputs are not a turn that can be run. Nothing was recorded or committed."""


@dataclass(frozen=True)
class Candidate:
    """One attempt's config: the build stage's own (control False) or a seeded control."""

    name: str
    data: bytes
    config: CandidateConfig
    control: bool
    commit: str = ""


@dataclass(frozen=True)
class TurnResult:
    turn_id: str
    need_id: str
    entry: str
    branch: str
    turn: str
    receipts: list[str]

    def as_dict(self) -> dict[str, Any]:
        return {"turn_id": self.turn_id, "need_id": self.need_id, "entry": self.entry, "branch": self.branch,
                "turn": self.turn, "receipts": list(self.receipts)}


# ---------------------------------------------------------------------------------------------------------- git


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    return env


def _git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", "-C", os.fspath(repo), *args], capture_output=True, env=_git_env(), check=False,
                          timeout=300)
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()[:800]
        raise RehearsalError(f"git {' '.join(args[:2])} failed ({proc.returncode}): {err}")
    return proc.stdout.decode("utf-8", "surrogateescape").strip()


def _commit(repo: Path, message: str, paths: Sequence[str]) -> str:
    _git(repo, "add", "-f", "--", *paths)
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "--no-verify", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _check_repo(repo: Path) -> None:
    try:
        top = Path(_git(repo, "rev-parse", "--show-toplevel"))
    except RehearsalError as e:
        raise UsageError(f"--repo {repo} is not a git clone") from e
    if top.resolve() != repo.resolve():
        raise UsageError(f"--repo must be the root of a clone; {repo} is inside {top}")
    if _git(repo, "symbolic-ref", "-q", "HEAD", check=False) != f"refs/heads/{BASE_BRANCH}":
        raise UsageError(f"--repo must have {BASE_BRANCH} checked out")
    if _git(repo, "status", "--porcelain", "--untracked-files=all"):
        raise UsageError("--repo must have a clean tree (no changes, no untracked files)")
    if not _git(repo, "remote", "get-url", "origin", check=False):
        raise UsageError("--repo must have an origin remote")


# ------------------------------------------------------------------------------------------------------- inputs


def parse_seeds(text: str | None) -> list[int]:
    if text is None:
        return list(DEFAULT_SEEDS)
    try:
        seeds = [int(part, 10) for part in text.split(",")]
    except ValueError:
        raise UsageError(f"--seeds must be comma-separated whole numbers, got {text!r}") from None
    if any(not 0 <= s < judge_mod.SEED_LIMIT for s in seeds):
        raise UsageError(f"every seed must be from 0 to {judge_mod.SEED_LIMIT - 1}")
    if len(set(seeds)) != len(seeds):
        raise UsageError("a seed is repeated")
    if len(seeds) < judge_mod.causal.MIN_SEEDS:
        raise UsageError(f"the gate needs at least {judge_mod.causal.MIN_SEEDS} distinct seeds, got {len(seeds)}")
    return seeds


def _read_need(path: Path) -> tuple[str, list[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise UsageError(f"--need {path} is not a JSON file: {e}") from None
    if not isinstance(data, dict) or not isinstance(data.get("title"), str) or not isinstance(data.get("criteria"), list):
        raise UsageError('--need must be {"title": str, "criteria": [str, ...]}')
    title, criteria = data["title"], data["criteria"]
    try:
        need_records._check_text("the title", title)
        if not criteria:
            raise need_records.NeedError("a need needs at least one acceptance criterion")
        if len(criteria) > need_records.MAX_CRITERIA:
            raise need_records.NeedError(f"at most {need_records.MAX_CRITERIA} criteria per need")
        for i, c in enumerate(criteria, 1):
            need_records._check_text(f"criterion {i}", c)
    except need_records.NeedError as e:
        raise UsageError(f"--need: {e}") from None
    return title, list(criteria)


def _read_config(path: Path, what: str, model: str) -> tuple[bytes, CandidateConfig]:
    try:
        data = path.read_bytes()
    except OSError as e:
        raise UsageError(f"{what} {path} cannot be read: {e.strerror or e}") from None
    try:
        cfg = parse_config(data)
    except ConfigError as e:
        raise UsageError(f"{what} {path} is not a candidate config: {e}") from None
    if cfg.model != model:
        raise UsageError(f"{what} {path} names model {cfg.model!r}, but the turn's model is {model!r}; the receipts "
                         "record one model")
    return data, cfg


def _load_tasks(heldout: Path) -> list[Task]:
    files = sorted((heldout / "tasks").glob("*.yaml"))
    if not files:
        raise UsageError(f"--heldout {heldout} has no tasks/*.yaml")
    tasks = []
    for f in files:
        try:
            tasks.append(load_task(f))
        except Exception as e:  # noqa: BLE001 - any unloadable task file is a usage error, before anything runs
            raise UsageError(f"--heldout task {f.name} cannot be loaded ({type(e).__name__})") from None
    if any(t.tier != judge_mod.HELDOUT_TIER for t in tasks):
        raise UsageError("every --heldout task must be tier: heldout")
    return tasks


# -------------------------------------------------------------------------------------------------------- build


def propose(title: str, criteria: Sequence[str], baseline: CandidateConfig, n: int) -> list[dict[str, Any]]:
    """The build stage: up to `n` candidate configs of its own, from the need and the baseline only.

    It never sees the held-out tasks. The rule is fixed (this is a rehearsal): the first candidate adds the need's
    title and criteria to the baseline's system text; later ones also vary the sampling temperature."""
    brief = f"The need: {title.strip()}. Acceptance criteria: " + "; ".join(c.strip() for c in criteria) + "."
    system = (baseline.system.rstrip() + "\n\n" + brief) if baseline.system.strip() else brief
    temps = [None, 0.0, 0.3, 1.0]
    out = []
    for k in range(n):
        options = dict(baseline.options)
        t = temps[k % len(temps)]
        if t is not None:
            options["temperature"] = t
        out.append({"name": f"built-{k + 1}", "model": baseline.model, "system": system, "options": options})
    return out


def _config_bytes(cfg: dict[str, Any]) -> bytes:
    return (json.dumps(cfg, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


# ------------------------------------------------------------------------------------------------------- stages


def _stage(turn_id: str, stage: str) -> None:
    events.emit(STAGE_EVENT, {"turn_id": turn_id, "stage": stage, "status": "done", "kind": KIND}, actor=ACTOR)


def _record_need(title: str, criteria: list[str], query_cap: int) -> dict[str, Any]:
    """F03's intake record (`need_recorded`, same fields and record hash as `records.add`), labelled a rehearsal."""
    now = datetime.now().astimezone()
    record: dict[str, Any] = {"need_id": need_records.new_need_id(now), "title": title, "criteria": list(criteria),
                              "created": now.isoformat(timespec="seconds"),
                              "query_cap": need_records.check_cap(query_cap)}
    record["record_sha256"] = need_records._record_hash(record)
    events.emit(need_records.KIND_RECORDED, {**record, "kind": KIND}, actor=need_records.ACTOR)
    if need_records.get(record["need_id"]) is None:
        raise RehearsalError("need: the need record cannot be read back from the Core State")
    return record


def _add_commitment(repo: Path, need_id: str, sha: str) -> str:
    """Add the need's commitment as the first key of `commitments`, changing no other entry."""
    path = repo / need_heldout.COMMITMENTS_PATH
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:
            raise RehearsalError(f"exam: {need_heldout.COMMITMENTS_PATH} is not JSON: {e}") from None
    else:
        data = {"commitments": {}}
    old = data.get("commitments") if isinstance(data, dict) else None
    if not isinstance(old, dict):
        raise RehearsalError(f"exam: {need_heldout.COMMITMENTS_PATH} has no commitments object")
    if need_id in old:
        raise RehearsalError(f"exam: a commitment for {need_id} already exists")
    data["commitments"] = {need_id: {"source": need_heldout.SOURCE, "sha256": sha}, **old}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return need_heldout.COMMITMENTS_PATH


def _write(repo: Path, rel: str, data: bytes) -> str:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return rel


def _json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def _judge_env(heldout: Path) -> dict[str, str]:
    """This process's environment, with the held-out folder added (never substituted) to PYTHONPATH."""
    env = dict(os.environ)
    current = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.fspath(heldout) if not current else current + os.pathsep + os.fspath(heldout)
    return env


def _run_judge(need_id: str, base_file: Path, cand_file: Path, heldout: Path, seeds: list[int], out: Path,
               work: Path) -> dict[str, Any]:
    cmd = [sys.executable, "-m", "tanishi.rehearsal.judge_step", "--need", need_id, "--baseline", os.fspath(base_file),
           "--candidate", os.fspath(cand_file), "--tasks", os.fspath(heldout / "tasks"),
           "--seeds", ",".join(map(str, seeds)), "--out", os.fspath(out)]
    # cwd is a scratch folder: never REPO, whose own tanishi/ would shadow this one on sys.path.
    proc = subprocess.run(cmd, cwd=work, env=_judge_env(heldout), capture_output=True, timeout=JUDGE_TIMEOUT_S,
                          check=False)
    if proc.returncode != 0 or not out.exists():
        err = proc.stderr.decode("utf-8", "replace").strip()[-1500:]
        raise RehearsalError(f"judge: the judge ended with exit {proc.returncode} and no verdict: {err}")
    return json.loads(out.read_text(encoding="utf-8"))


def _require_graded(i: int, result: dict[str, Any]) -> None:
    """No reply, no verdict (D9): a run whose model never answered (including a timeout), or whose reply crashed the
    held-out verifier or the harness, scored 0 without being graded. That is not the gate's verdict on the merits."""
    bad = [r for run in result.get("runs") or [] for r in run.get("results") or []
           if r.get("error") in NO_REPLY_ERRORS or r.get("error") == "TimeoutError"
           or r.get("failure_kind") in ("verifier", "infra")]
    if bad:
        kinds = sorted({str(r.get("error") or r.get("failure_kind")) for r in bad})
        raise RehearsalError(f"judge: attempt {i} has {len(bad)} run(s) that were not graded on the merits "
                             f"({', '.join(kinds)}); a rehearsal shows no verdict for it")


def _verdict_matches(judged: dict[str, Any], gate: dict[str, Any]) -> bool:
    v = judged.get("verdict") or {}
    return all(v.get(k) == gate[k] for k in ("real", "effect", "noise", "threshold"))


# --------------------------------------------------------------------------------------------------------- turn


def run_turn(
    *,
    repo: str | os.PathLike,
    need: str | os.PathLike,
    heldout: str | os.PathLike,
    baseline: str | os.PathLike,
    controls: Sequence[str | os.PathLike] = (),
    seeds: Sequence[int] | None = None,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    model: str = DEFAULT_MODEL,
    log=None,
) -> TurnResult:
    """Run one rehearsal turn. Raises UsageError (nothing recorded) or RehearsalError (the turn did not finish)."""
    say = log or (lambda msg: None)
    repo_p = Path(repo).resolve()
    seed_list = list(DEFAULT_SEEDS) if seeds is None else parse_seeds(",".join(map(str, seeds)))
    if not isinstance(max_candidates, int) or not 1 <= max_candidates <= MAX_CANDIDATES:
        raise UsageError(f"--max-candidates must be from 1 to {MAX_CANDIDATES}")
    if not isinstance(model, str) or not model.strip() or is_cloud_model(model):
        raise UsageError("--model must name a local model (not an Ollama cloud model)")

    # --- every input is checked before anything is recorded or committed
    _check_repo(repo_p)
    title, criteria = _read_need(Path(need))
    try:
        heldout_p = Path(os.path.realpath(os.fspath(heldout), strict=True))
    except OSError:
        raise UsageError(f"--heldout {heldout} does not exist") from None
    try:
        clash = need_heldout.worktree_conflict(repo_p, heldout_p)
        sha = need_heldout.folder_hash(heldout_p)
    except need_heldout.HeldoutError as e:
        raise UsageError(f"--heldout: {e}") from None
    if clash:
        raise UsageError(f"--heldout: {clash}")
    tasks = _load_tasks(heldout_p)
    base_bytes, base_cfg = _read_config(Path(baseline), "--baseline", model)
    built = [_config_bytes(c) for c in propose(title, criteria, base_cfg, max_candidates)]
    cands: list[Candidate] = [Candidate(f"built-{k + 1}", b, parse_config(b), False) for k, b in enumerate(built)]
    for i, c in enumerate(controls, 1):
        data, cfg = _read_config(Path(c), f"--control {i}", model)
        cands.append(Candidate(cfg.name or f"control-{i}", data, cfg, True))
    seen = {hashlib.sha256(base_bytes).hexdigest()}
    for c in cands:
        digest = hashlib.sha256(c.data).hexdigest()
        if digest in seen:
            raise UsageError(f"candidate {c.name!r} is byte for byte the baseline or another candidate; every "
                             "attempt must be a different config")
        seen.add(digest)
    try:
        caps = judge_mod._caps(os.environ)
    except judge_mod.Refused as e:
        raise UsageError(str(e)) from None
    if len(cands) > caps["per_need"]:
        raise UsageError(f"{len(cands)} attempts exceed the judge's per-need cap of {caps['per_need']}")
    try:
        endpoint = parse_endpoint(os.environ.get(judge_mod.ENDPOINT_ENV))
    except EndpointError as e:
        raise UsageError(str(e)) from None
    try:
        pick_loopback_backend(trusted=True)  # the executor reaches the local model only through this grant
    except SandboxUnavailable as e:
        raise UsageError(f"this machine cannot isolate the executor with a loopback grant, so no attempt could be "
                         f"graded and nothing is started: {e}") from None
    try:
        digest = ollama_digest(model, base_url=endpoint.url)
    except Exception as e:  # noqa: BLE001 - no model server: nothing can be judged, so nothing is started
        raise UsageError(f"the local Ollama at {endpoint.url} cannot list its models ({type(e).__name__})") from None
    if not digest:
        raise UsageError(f"model {model!r} is not installed in the local Ollama (it is never pulled)")
    model_rec = {"name": model, "digest": digest}

    now = datetime.now().astimezone()
    turn_id = f"{now:%Y%m%d}-{uuid.uuid4().hex[:8]}"
    entry = f"rehearsal-{turn_id}"
    turn_dir = f"{KIND}/{turn_id}"
    config_path = f"{turn_dir}/config.json"
    branch = f"rehearsal/{turn_id}"
    label = f"REHEARSAL (rehearsal turn {turn_id})"

    # --- 1. need
    need_rec = _record_need(title, criteria, max(need_records.DEFAULT_QUERY_CAP, len(cands)))
    need_id = need_rec["need_id"]
    _stage(turn_id, "need")
    say(f"need {need_id} recorded")

    # --- 2. exam, committed to main and pushed before anything is built
    exam_path, task_set_path = f"{turn_dir}/exam.json", f"{turn_dir}/task_set.json"
    manifest_path = fmt.manifest_path(entry)
    manifest = {"entry": entry, "kind": KIND, "turn_id": turn_id, "need_id": need_id,
                "exam": [exam_path], "task_set": [task_set_path], "seeds": seed_list, "model": model_rec}
    exam = {"kind": KIND, "turn_id": turn_id, "entry": entry,
            "need": {k: need_rec[k] for k in ("need_id", "title", "criteria", "created")},
            "seeds": seed_list, "model": model_rec, "config_path": config_path,
            "judge": "tanishi.arena.judge (F04), one verify_gain call per candidate",
            "attempts": {"built": max_candidates, "controls": len(controls)}}
    task_set = {"kind": KIND, "need_id": need_id, "source": need_heldout.SOURCE, "heldout_sha256": sha,
                "tasks": len(tasks), "rule": "F03 folder hash: sha256 of '<sha256>  <path>\\n' per file, sorted"}
    paths = [_add_commitment(repo_p, need_id, sha), _write(repo_p, manifest_path, _json_bytes(manifest)),
             _write(repo_p, exam_path, _json_bytes(exam)), _write(repo_p, task_set_path, _json_bytes(task_set)),
             _write(repo_p, config_path, base_bytes)]
    main_commit = _commit(repo_p, f"{label}: exam first: held-out commitment, manifest {entry} and baseline config\n\n"
                          f"Synthetic need {need_id}. Held-out sha256 {sha}.\n", paths)
    _git(repo_p, "push", "-q", "origin", f"refs/heads/{BASE_BRANCH}:refs/heads/{BASE_BRANCH}")
    try:
        need_gate.start_build(need_id, repo=repo_p, heldout=heldout_p, base=BASE_BRANCH)
    except need_gate.Refused as e:
        raise RehearsalError(f"exam: F03's build gate refused the build: {e.reason}") from e
    _stage(turn_id, "exam")
    say(f"exam committed on main at {main_commit[:12]} and pushed; build gate open")

    # --- 3. build: one commit per candidate on the rehearsal branch
    _git(repo_p, "checkout", "-q", "-b", branch, main_commit)
    committed: list[Candidate] = []
    for i, c in enumerate(cands, 1):
        what = f"seeded control {c.name}" if c.control else f"built candidate {c.name}"
        _write(repo_p, config_path, c.data)
        sha_c = _commit(repo_p, f"{label}: attempt {i}, {what}\n\nChanges only {config_path}.\n", [config_path])
        committed.append(Candidate(c.name, c.data, c.config, c.control, sha_c))
    _stage(turn_id, "build")
    say(f"built {len(committed)} candidate commit(s) on {branch}")

    # --- 4. judge every candidate against the baseline
    judged: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="tanishi-rehearsal-") as tmp:
        work = Path(tmp)
        base_file = work / "baseline.json"
        base_file.write_bytes(_git_blob(repo_p, main_commit, config_path))
        for i, c in enumerate(committed, 1):
            cand_file = work / f"candidate-{i}.json"
            cand_file.write_bytes(_git_blob(repo_p, c.commit, config_path))
            try:
                need_gate.begin_query(need_id, repo=repo_p, heldout=heldout_p, base=BASE_BRANCH,
                                      purpose=f"rehearsal:{turn_id}:attempt-{i}")
            except need_gate.Refused as e:
                raise RehearsalError(f"judge: no held-out query for attempt {i}: {e.reason}") from e
            say(f"judging attempt {i} ({c.name})")
            result = _run_judge(need_id, base_file, cand_file, heldout_p, seed_list, work / f"judge-{i}.json", work)
            decision = result.get("decision") or {}
            if decision.get("decision") not in ("accepted", "rejected"):
                raise RehearsalError(f"judge: attempt {i} was not judged ({decision.get('decision')!r}: "
                                     f"{decision.get('reason')!r}); a rehearsal refuses or drops nothing")
            _require_graded(i, result)
            judged.append(result)
            say(f"attempt {i}: {decision['decision']}")
    _stage(turn_id, "judge")

    # --- 5. receipts, from the judge's own scores
    store = ObjectStore(repo_p)
    fmt.prefetch(store, [main_commit, *(c.commit for c in committed)])
    hashes = {"baseline": fmt.tree_hash(store, main_commit),
              "exam": fmt.file_set_hash(store, main_commit, [exam_path]),
              "task_set": fmt.file_set_hash(store, main_commit, [task_set_path]),
              "gate": fmt.file_set_hash(store, main_commit, list(fmt.GATE_PATHS))}
    prompts = {t.id: t.prompt for t in tasks}
    receipts: list[str] = []
    attempts: list[dict[str, Any]] = []
    transcript: list[bytes] = []
    previous: str | None = None
    for i, (c, result) in enumerate(zip(committed, judged, strict=True), 1):
        decision = result["decision"]
        scores = decision.get("scores") or {}
        try:
            base_scores = [scores["baseline"][str(s)] for s in seed_list]
            cand_scores = [scores["candidate"][str(s)] for s in seed_list]
        except (KeyError, TypeError):
            raise RehearsalError(f"receipt: the judge recorded no score for some seed of attempt {i}") from None
        verdict = fmt.judge(store, main_commit, base_scores, cand_scores)
        if not _verdict_matches(decision, verdict):
            raise RehearsalError(f"receipt: attempt {i}: the base gate's verdict {verdict} is not the judge's")
        if decision["decision"] != ("accepted" if verdict["real"] else "rejected"):
            raise RehearsalError(f"receipt: attempt {i}: the judge's decision does not follow the gate's verdict")
        rows = _transcript_rows(i, c, main_commit, base_cfg, result, seed_list, prompts, base_scores, cand_scores)
        transcript.extend(json.dumps(r, ensure_ascii=False, sort_keys=False).encode("utf-8") + b"\n" for r in rows)
        rec = {
            "schema": fmt.SCHEMA, "entry": entry, "attempt": i, "previous": previous,
            "candidate": {"commit": c.commit, "sha256": fmt.tree_hash(store, c.commit)},
            "baseline": {"commit": main_commit, "sha256": hashes["baseline"]},
            "exam": {"paths": [exam_path], "sha256": hashes["exam"]},
            "task_set": {"paths": [task_set_path], "sha256": hashes["task_set"]},
            "gate": {"paths": list(fmt.GATE_PATHS), "sha256": hashes["gate"]},
            "model": dict(model_rec), "seeds": list(seed_list),
            "per_seed": [{"seed": s, "baseline": b, "candidate": x}
                         for s, b, x in zip(seed_list, base_scores, cand_scores, strict=True)],
            "verdict": verdict, "decision": decision["decision"],
            "created": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "kind": KIND,
            "rehearsal": {"turn_id": turn_id, "need_id": need_id, "control": c.control, "config_path": config_path},
        }
        data = fmt.dumps(rec)
        rel = f"{turn_dir}/receipts/attempt-{i:02d}-{c.commit[:12]}.json"
        _write(repo_p, rel, data)
        receipts.append(rel)
        previous = fmt.sha256_bytes(data)
        attempts.append({"attempt": i, "receipt": rel, "control": c.control, "decision": decision["decision"],
                         "name": c.name, "candidate_commit": c.commit, "attempt_id": decision.get("attempt_id"),
                         "reason": verdict["reason"]})
    _commit(repo_p, f"{label}: {len(receipts)} receipt(s), one per attempt "
            f"({sum(a['decision'] == 'accepted' for a in attempts)} accepted, "
            f"{sum(a['decision'] == 'rejected' for a in attempts)} rejected)\n", receipts)
    _stage(turn_id, "receipt")

    # --- 6. publish: the held-out folder, the transcript, the turn record and the README, then push
    heldout_rel = f"{turn_dir}/heldout"
    _copy_tree(heldout_p, repo_p / heldout_rel)
    if need_heldout.folder_hash(repo_p / heldout_rel) != sha:
        raise RehearsalError("publish: the published copy of the held-out folder does not hash to its commitment")
    transcript_rel = _write(repo_p, f"{turn_dir}/transcript.jsonl", b"".join(transcript))
    turn_rel = f"{turn_dir}/turn.json"
    turn = {
        "kind": KIND, "turn_id": turn_id,
        "need": {k: need_rec[k] for k in ("need_id", "title", "criteria", "created")},
        "entry": entry, "heldout_sha256": sha, "config_path": config_path, "model": dict(model_rec),
        "seeds": list(seed_list), "stages": [{"stage": s, "status": "done"} for s in STAGES],
        "attempts": attempts, "transcript": transcript_rel, "cost_usd": 0,
        "branch": branch, "main_commit": main_commit, "manifest": manifest_path, "heldout": heldout_rel,
        "endpoint": ENDPOINT,
        "counts": {"built": sum(not a["control"] for a in attempts), "controls": sum(a["control"] for a in attempts),
                   "accepted": sum(a["decision"] == "accepted" for a in attempts),
                   "rejected": sum(a["decision"] == "rejected" for a in attempts),
                   "built_rejected": sum(a["decision"] == "rejected" and not a["control"] for a in attempts)},
    }
    _write(repo_p, turn_rel, _json_bytes(turn))
    _write(repo_p, README_PATH, README.encode("utf-8"))
    _commit(repo_p, f"{label}: publish the held-out set, transcript, turn record and README\n",
            [heldout_rel, transcript_rel, turn_rel, README_PATH])
    _git(repo_p, "push", "-q", "origin", f"refs/heads/{branch}:refs/heads/{branch}")
    _stage(turn_id, "publish")
    say(f"published {turn_rel} on {branch}")
    return TurnResult(turn_id, need_id, entry, branch, turn_rel, receipts)


def _git_blob(repo: Path, commit: str, path: str) -> bytes:
    proc = subprocess.run(["git", "-C", os.fspath(repo), "cat-file", "blob", f"{commit}:{path}"], capture_output=True,
                          env=_git_env(), check=False, timeout=60)
    if proc.returncode != 0:
        raise RehearsalError(f"git cannot read {path} at {commit[:12]}")
    return proc.stdout


def _copy_tree(src: Path, dst: Path) -> None:
    """A byte-for-byte copy of every file (no links, no metadata that git would not keep)."""
    if dst.exists():
        raise RehearsalError(f"publish: {dst.name} already exists")
    for root, dirs, files in os.walk(src):
        dirs.sort()
        rel = Path(root).relative_to(src)
        (dst / rel).mkdir(parents=True, exist_ok=True)
        for name in sorted(files):
            target = dst / rel / name
            shutil.copyfile(Path(root) / name, target, follow_symlinks=False)
            os.chmod(target, 0o644)


def _transcript_rows(attempt: int, cand: Candidate, main_commit: str, base_cfg: CandidateConfig,
                     result: dict[str, Any], seeds: list[int], prompts: dict[str, str],
                     base_scores: list[float], cand_scores: list[float]) -> list[dict[str, Any]]:
    """One row per judge request of this attempt, from the Arena runs the judge recorded."""
    runs = {(r["role"], r["seed"]): r for r in result.get("runs", [])}
    rows: list[dict[str, Any]] = []
    for role, cfg, commit, per_seed in (("baseline", base_cfg, main_commit, base_scores),
                                        ("candidate", cand.config, cand.commit, cand_scores)):
        for seed, score in zip(seeds, per_seed, strict=True):
            run = runs.get((role, seed))
            if run is None:
                raise RehearsalError(f"receipt: attempt {attempt} has no Arena run for the {role} at seed {seed}")
            results = run["results"]
            if not results or sum(r["score"] for r in results) / len(results) != score:
                raise RehearsalError(f"receipt: attempt {attempt}: the {role}'s rows at seed {seed} do not average to "
                                     "the judge's score")
            for r in results:
                if r["task_id"] not in prompts or r["seed"] != seed:
                    raise RehearsalError(f"receipt: attempt {attempt}: an Arena row names an unknown task or seed")
                rows.append({"attempt": attempt, "arm": role, "commit": commit, "task_id": r["task_id"], "seed": seed,
                             "endpoint": ENDPOINT, "model": cfg.model, "system": cfg.system,
                             "prompt": prompts[r["task_id"]], "options": {**cfg.options, "seed": seed},
                             "reply": r["output"] if isinstance(r.get("output"), str) else "",
                             "score": r["score"]})
    return rows

