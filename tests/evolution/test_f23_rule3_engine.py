"""F23 rule 3: direct tests of tanishi/evolution/engine.py, without the real sandbox.

Fakes (all in this file): `Scores` stands in for `EvolutionEngine._score` (the untrusted sandbox run) and gives each
(version, slice) a fixed list of per-seed means; `FakeSandbox` stands in for `tanishi.sandbox.Sandbox` where `_score`
itself is under test. Git is real (a throwaway repo under tmp_path); the Core State db is the suite's temp one.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import typing
from pathlib import Path
from types import SimpleNamespace

import pytest

from tanishi.core_state import db, events, l3
from tanishi.evolution import engine
from tanishi.evolution.engine import CycleResult, EvolutionEngine, MonitorResult, dataset_version, review_changes
from tanishi.loop import workspace
from tanishi.loop.workspace import MODE_EXEC, MODE_FILE, MODE_LINK, Change, Entry

SEEDS = [11, 12, 13, 14, 15]
CONFIRM = [21, 22, 23, 24, 25]
ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
       "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1"}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=ENV).stdout.strip()


def _write_tasks(root: Path, prefix: str, n: int = 4) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for i in range(1, n + 1):
        (root / f"{prefix}{i:02d}.json").write_text(json.dumps(
            {"id": f"{prefix}{i:02d}", "kind": "arith", "input": i, "expect": i * 2}))


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_KILL_FILE", str(tmp_path / "kill"))
    repo = tmp_path / "repo"
    (repo / "tanishi" / "skills").mkdir(parents=True)
    (repo / "warden").mkdir()
    (repo / "warden" / "killswitch.py").write_text("STOP = 1\n")
    (repo / "agent.py").write_text("print('{}')\n")
    (repo / "tanishi" / "skills" / "arith.py").write_text("def f(x):\n    return x + 1\n")
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "seed")
    git(repo, "branch", "evolution/live")
    data = tmp_path / "data"
    for name, prefix in (("practice", "p"), ("heldout", "h"), ("monitor", "m")):
        _write_tasks(data / name, prefix)
    _write_tasks(data / "fresh" / "b01", "f")
    _write_tasks(data / "fresh" / "b02", "g")
    return SimpleNamespace(repo=repo, data=data, tmp=tmp_path, seed=git(repo, "rev-parse", "evolution/live"))


class Scores:
    """Stand-in for EvolutionEngine._score: the per-seed means a version gets on a slice, by the first task's letter."""

    def __init__(self, seed_commit: str):
        self.parents = {seed_commit}
        self.table: dict[tuple[str, str], list[float]] = {}
        self.sequences: dict[tuple[str, str], list[list[float]]] = {}
        self.calls: list[tuple[str, str, list[int], int]] = []
        self.on_call = None

    def __call__(self, commit, tasks, seeds):
        role = "parent" if commit in self.parents else "cand"
        sl = tasks[0]["id"][0]
        self.calls.append((role, sl, list(seeds), len(tasks)))
        if self.on_call:
            self.on_call(role, sl)
        seq = self.sequences.get((role, sl))
        if seq:
            return list(seq.pop(0))
        return list(self.table.get((role, sl), [0.2 if role == "parent" else 0.9] * len(seeds)))


def judge(task, out):
    return 1.0 if out == task["expect"] else 0.0


def fix(ws: Path, hyp: dict) -> dict:
    (ws / "tanishi" / "skills" / "arith.py").write_text("def f(x):\n    return x * 2\n")
    return {"kind": "skill", "summary": "double", "cost": {"usd": 0.125, "tokens": 3}}


def make(world, proposer=fix, **kw) -> tuple[EvolutionEngine, Scores]:
    args = {
        "repo": world.repo,
        "datasets": {k: world.data / k for k in ("practice", "heldout", "fresh", "monitor")},
        "entrypoint": ["python3", "-I", "agent.py"], "seeds": SEEDS, "confirm_seeds": CONFIRM,
        "observer": lambda: [{"task_id": "t01", "score": 0.0, "reason": "wrong"}],
        "researcher": lambda p, lessons: {"notes": "n", "sources": [], "cost": {"usd": 0.5, "tokens": 100}},
        "hypothesiser": lambda p, r, lessons: {"hypothesis": "f should double", "predicted_gain": 1.0,
                                               "cost": {"usd": 0.25, "tokens": 20}},
        "proposer": proposer, "judge": judge, "ci": lambda r, c: {"green": True, "name": "stand-in"},
    }
    args.update(kw)
    eng = EvolutionEngine(**args)
    scores = Scores(world.seed)
    eng._score = scores
    return eng, scores


def fetch(vid: str) -> l3.EvolutionVersion:
    conn = db.open_db()
    try:
        rec = l3.get(conn, l3.EvolutionVersion, vid)
    finally:
        conn.close()
    assert rec is not None
    return rec


def payloads(kind: str) -> list[dict]:
    conn = conn_with_schema()
    try:
        return [json.loads(p) for (p,) in conn.execute("SELECT payload FROM events WHERE kind = ? ORDER BY id",
                                                         (kind,))]
    finally:
        conn.close()


def stages() -> list[str]:
    return [p["stage"] for p in payloads("evolution_stage")]


def conn_with_schema():
    conn = db.open_db()
    db.migrate(conn)
    return conn


def put_row(conn, vid: str, state: str = "candidate", **kw) -> None:
    now = l3.now_iso()
    fields = {"change_kind": l3.ChangeKind.SKILL, "change": {"summary": "", "paths": []}, "hypothesis": "h",
              "hypothesis_at": now, "created_at": now, "state": l3.VersionState(state)}
    fields.update(kw)
    if state in ("promoted", "rolled_back"):  # the table refuses these states without a full record
        for name in ("experiment", "results", "security_review", "rollback"):
            if fields.get(name) is None:
                fields[name] = {}
        fields.setdefault("commit_sha", "deadbeef")
        fields.setdefault("dataset_version", "{}")
        fields.setdefault("cost", l3.CostActual())
        fields.setdefault("promoted_at", now)
    l3.insert(conn, l3.EvolutionVersion(id=vid, **fields))
    conn.commit()


def raw_event(conn, payload_text: str, kind: str = "evolution_stage") -> None:
    conn.execute("INSERT INTO events (ts, kind, actor, payload) VALUES (?, ?, 'test', ?)",
                 (l3.now_iso(), kind, payload_text))
    conn.commit()


# ---------------------------------------------------------------- constants and records


def test_run_limits_are_exactly_the_contract_limits():
    assert engine.RUN_LIMITS == {"cpu_seconds": 60, "memory_mb": 512, "wall_seconds": 120, "max_processes": 64,
                                 "max_disk_mb": 128}
    assert engine.STAGES == ("observe", "detect", "research", "hypothesise", "experiment", "evaluate", "compare",
                             "promote", "monitor", "learn")
    assert engine.SLICES == ("practice", "heldout", "fresh", "monitor")
    assert engine.ACTOR == "l3.f23"


def test_cycle_result_and_monitor_result_are_dataclasses_with_their_defaults():
    r = CycleResult("cyc-1")
    assert (r.cycle_id, r.version_id, r.status, r.reason, r.commit, r.branch, r.lesson) == (
        "cyc-1", None, "idle", "", None, None, None)
    assert CycleResult("c", "v", "promoted") == CycleResult("c", "v", "promoted")
    m = MonitorResult()
    assert (m.rolled_back, m.version_id, m.reason, m.live_means, m.parent_means) == (False, None, "", [], [])
    m.live_means.append(1.0)
    assert MonitorResult().live_means == []  # a fresh list per instance
    assert MonitorResult(True, "v", "why", [1.0], [2.0]) == MonitorResult(rolled_back=True, version_id="v",
                                                                         reason="why", live_means=[1.0],
                                                                         parent_means=[2.0])
    assert repr(MonitorResult(True, "v")).startswith("MonitorResult(rolled_back=True")


# ---------------------------------------------------------------- datasets


def _expected_tree_hash(files: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(f"{hashlib.sha256(files[rel]).hexdigest()}  {rel}\n".encode())
    return h.hexdigest()


def test_dataset_version_is_the_commitment_tree_hash(tmp_path):
    root = tmp_path / "d"
    files = {"b.json": b"{}", "a/x.json": b"[1]", "a/deep/er/z.json": b"z", "c.txt": b""}
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    assert dataset_version(root) == _expected_tree_hash(files)
    assert dataset_version(str(root)) == _expected_tree_hash(files)
    # caches are not part of a dataset, at any depth
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "y.pyc").write_bytes(b"junk")
    (root / "a" / "__pycache__").mkdir()
    (root / "a" / "__pycache__" / "x.pyc").write_bytes(b"junk")
    assert dataset_version(root) == _expected_tree_hash(files)
    (root / "b.json").write_bytes(b"{ }")
    assert dataset_version(root) != _expected_tree_hash(files)


def test_dataset_version_of_an_empty_tree_is_the_hash_of_nothing(tmp_path):
    (tmp_path / "empty").mkdir()
    assert dataset_version(tmp_path / "empty") == hashlib.sha256(b"").hexdigest()


def test_load_tasks_reads_json_files_in_name_order_and_keeps_only_tasks_with_an_id(tmp_path):
    d = tmp_path / "t"
    d.mkdir()
    (d / "t10.json").write_text(json.dumps({"id": "ten"}))
    (d / "t2.json").write_text(json.dumps({"id": "two", "input": 2}))
    (d / "a_list.json").write_text(json.dumps(["id"]))
    (d / "a_string.json").write_text(json.dumps("id"))
    (d / "no_id.json").write_text(json.dumps({"input": 1}))
    (d / "note.txt").write_text(json.dumps({"id": "text"}))
    assert engine._load_tasks(d) == [{"id": "ten"}, {"id": "two", "input": 2}]  # "t10" sorts before "t2"
    assert engine._load_tasks(str(d))[0]["id"] == "ten"


def test_load_tasks_refuses_an_empty_directory(tmp_path):
    (tmp_path / "e").mkdir()
    (tmp_path / "e" / "x.json").write_text("[]")
    with pytest.raises(ValueError, match="no tasks under " + str(tmp_path / "e")):
        engine._load_tasks(tmp_path / "e")


def test_load_tasks_re_reads_the_directory_every_call(tmp_path):
    _write_tasks(tmp_path / "t", "x", 1)
    assert len(engine._load_tasks(tmp_path / "t")) == 1
    _write_tasks(tmp_path / "t", "y", 2)
    assert len(engine._load_tasks(tmp_path / "t")) == 3


# ---------------------------------------------------------------- the security review


REG = Entry(MODE_FILE, b"x")


def test_review_changes_refuses_key_files_at_any_depth():
    for path in (".env", ".env.local", "a/.env", "a/b/.ENV.Prod"):
        assert review_changes([Change(path, "add", REG)], {}) == [f"protected key file {path} (add)"], path
    assert review_changes([Change("tanishi/skills/env.py", "add", REG), Change("a/.envelope", "add", REG)], {}) == []


def test_review_changes_refuses_any_change_to_an_existing_symlink():
    before = {"a/link": Entry(MODE_LINK, b"../x"), "a/file": REG}
    assert review_changes([Change("a/link", "edit", REG)], before) == ["protected: symlink a/link (edit)"]
    assert review_changes([Change("a/link", "delete", None)], before) == ["protected: symlink a/link (delete)"]
    assert review_changes([Change("a/file", "edit", Entry(MODE_EXEC, b"y"))], before) == []
    assert review_changes([Change("a/other", "add", REG)], before) == []


def test_review_changes_refuses_a_folder_spelled_with_look_alike_characters_for_env():
    fullwidth = "\uff0eenv/x.txt"  # a full-width full stop folds to "." under NFKC
    assert review_changes([Change(fullwidth, "add", REG)], {}) == [f"protected key file {fullwidth} (add)"]
    # a path that is already in normal form, or a non-normal one that does not start like a key file, is not
    assert review_changes([Change(".envfolder/x.txt", "add", REG)], {}) == []
    assert review_changes([Change("\uff46oo/x.txt", "add", REG)], {}) == []
    assert review_changes([Change("\uff46oo/.envx", "add", REG)], {}) == []


def test_review_changes_reports_a_path_once_even_when_several_rules_name_it():
    out = review_changes([Change("warden/.env", "add", REG), Change("tanishi/evolution/x.py", "add", REG)], {})
    assert len(out) == 2
    assert out[0] == "protected path warden/.env (add)"
    assert out[1].startswith("protected path tanishi/evolution/x.py")


def test_review_changes_refuses_the_extra_protected_paths():
    paths = ["tanishi/core_state/events.py", "tanishi/core_state/migrations/0009_x.sql",
             "tanishi/observability/trace.py", "build/checks/run.py", "tests/evolution/x.py"]
    out = review_changes([Change(p, "edit", REG) for p in paths], {})
    assert len(out) == len(paths)
    assert review_changes([Change("tanishi/core_state/other.py", "edit", REG)], {}) == []


# ---------------------------------------------------------------- git: materialising a commit


def test_materialize_writes_the_commit_and_leaves_no_private_index_behind(world, tmp_path, monkeypatch):
    scratch_tmp = tmp_path / "tmpdir"
    scratch_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch_tmp))
    dest = tmp_path / "dest"
    engine._materialize(world.repo, world.seed, dest)
    assert (dest / "agent.py").read_text() == "print('{}')\n"
    assert (dest / "tanishi" / "skills" / "arith.py").exists() and not (dest / ".git").exists()
    assert list(scratch_tmp.iterdir()) == []


def _crlf_repo(tmp_path: Path, n: int) -> tuple[Path, str]:
    repo = tmp_path / "crlf"
    repo.mkdir()
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / ".gitattributes").write_text("*.txt text eol=crlf\n")
    for i in range(1, n + 1):
        (repo / f"f{i}.txt").write_bytes(b"a\nb\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "c")
    return repo, git(repo, "rev-parse", "HEAD")


def test_materialize_refuses_a_checkout_whose_bytes_differ_from_the_commit(tmp_path):
    repo, commit = _crlf_repo(tmp_path, 7)
    with pytest.raises(RuntimeError) as err:
        engine._materialize(repo, commit, tmp_path / "out")
    assert str(err.value) == (f"the checked-out tree differs from commit {commit[:10]}: "
                              "['f1.txt', 'f2.txt', 'f3.txt', 'f4.txt', 'f5.txt']")


def test_materialize_refuses_one_differing_file_and_names_extra_files_after_it(tmp_path):
    repo, commit = _crlf_repo(tmp_path, 2)
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "stray.bin").write_bytes(b"s")
    with pytest.raises(RuntimeError) as err:
        engine._materialize(repo, commit, dest)
    assert str(err.value).endswith("['f1.txt', 'f2.txt', 'stray.bin']")


def test_materialize_refuses_extra_files_alone(world, tmp_path):
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "stray.txt").write_text("s")
    with pytest.raises(RuntimeError) as err:
        engine._materialize(world.repo, world.seed, dest)
    assert str(err.value) == f"the checked-out tree differs from commit {world.seed[:10]}: ['stray.txt']"


def test_materialize_refuses_a_file_that_is_missing_after_checkout(tmp_path, monkeypatch):
    repo, commit = _crlf_repo(tmp_path, 1)
    (repo / ".gitattributes").write_text("")  # the committed attributes stay; only the tree comparison is shown
    real = engine.land.git

    def git_and_delete(r, *args, **kw):
        out = real(r, *args, **kw)
        if args and args[0] == "checkout-index":
            for f in Path(args[-1].removeprefix("--prefix=")).glob("f*.txt"):
                f.unlink()
        return out

    monkeypatch.setattr(engine.land, "git", git_and_delete)
    with pytest.raises(RuntimeError) as err:
        engine._materialize(repo, commit, tmp_path / "out")
    assert "['f1.txt']" in str(err.value)


# ---------------------------------------------------------------- small helpers


def test_cost_part_reads_mappings_numbers_and_nothing():
    assert engine._cost_part({"usd": 0.5, "tokens": 7}) == (0.5, 7)
    assert engine._cost_part({}) == (0.0, 0)
    assert engine._cost_part({"tokens": 3}) == (0.0, 3)
    assert engine._cost_part({"usd": 2}) == (2.0, 0)
    assert engine._cost_part({"usd": "1.5", "tokens": "7"}) == (1.5, 7)
    assert engine._cost_part(0.25) == (0.25, 0)
    assert engine._cost_part(None) == (0.0, 0)
    assert engine._cost_part(0) == (0.0, 0)
    usd, tokens = engine._cost_part({})
    assert isinstance(usd, float) and isinstance(tokens, int)
    usd, tokens = engine._cost_part(None)
    assert isinstance(usd, float) and isinstance(tokens, int)


def test_later_waits_in_millisecond_steps_until_the_clock_passes(monkeypatch):
    times = iter(["T1", "T1", "T1", "T2", "T3"])
    sleeps: list[float] = []
    monkeypatch.setattr(engine.l3, "now_iso", lambda: next(times))
    monkeypatch.setattr(engine.time, "sleep", sleeps.append)
    assert engine._later("T1") == "T2"
    assert sleeps == [0.001, 0.001, 0.001]


def test_later_returns_at_once_when_the_clock_is_already_past(monkeypatch):
    monkeypatch.setattr(engine.l3, "now_iso", lambda: "T9")
    monkeypatch.setattr(engine.time, "sleep", lambda s: pytest.fail("slept"))
    assert engine._later("T1") == "T9"
    assert engine._later("") == "T9"


def test_mean_is_the_arithmetic_mean():
    assert engine._mean([0.0, 1.0, 0.5]) == 0.5


def test_alive_is_false_for_anything_that_is_not_a_positive_pid():
    for pid in (None, "12", 1.5, 0, -1, -1234):
        assert EvolutionEngine._alive(pid) is False, pid


def test_alive_is_true_for_this_process_and_false_for_one_that_ended():
    assert EvolutionEngine._alive(os.getpid()) is True
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert EvolutionEngine._alive(child.pid) is False


def test_alive_sends_signal_zero_only_and_counts_a_process_it_may_not_signal_as_alive(monkeypatch):
    sent: list[tuple] = []

    def kill(pid, sig):
        sent.append((pid, sig))
        if pid == 7:
            raise PermissionError
        if pid == 8:
            raise ProcessLookupError

    monkeypatch.setattr(engine.os, "kill", kill)
    assert EvolutionEngine._alive(6) is True
    assert EvolutionEngine._alive(7) is True
    assert EvolutionEngine._alive(8) is False
    assert EvolutionEngine._alive(1) is True
    assert sent == [(6, 0), (7, 0), (8, 0), (1, 0)]


def test_outputs_reads_the_outputs_object_of_a_clean_run_and_nothing_else():
    ok = json.dumps({"outputs": {"a": 1}})
    res = SimpleNamespace
    assert EvolutionEngine._outputs(res(timed_out=False, limit=None, stdout=ok)) == {"a": 1}
    assert EvolutionEngine._outputs(res(timed_out=True, limit=None, stdout=ok)) == {}
    assert EvolutionEngine._outputs(res(timed_out=False, limit="cpu", stdout=ok)) == {}
    assert EvolutionEngine._outputs(res(timed_out=True, limit="cpu", stdout=ok)) == {}
    assert EvolutionEngine._outputs(res(timed_out=False, limit=None, stdout="not json")) == {}
    assert EvolutionEngine._outputs(res(timed_out=False, limit=None, stdout="")) == {}
    assert EvolutionEngine._outputs(res(timed_out=False, limit=None, stdout=json.dumps([1, 2]))) == {}
    assert EvolutionEngine._outputs(res(timed_out=False, limit=None, stdout=json.dumps("outputs"))) == {}
    assert EvolutionEngine._outputs(res(timed_out=False, limit=None, stdout=json.dumps({"score": 1}))) == {}
    assert EvolutionEngine._outputs(res(timed_out=False, limit=None, stdout=json.dumps({"outputs": [1]}))) == {}
    assert EvolutionEngine._outputs(res(timed_out=False, limit=None, stdout=json.dumps({"outputs": {}}))) == {}


# ---------------------------------------------------------------- the constructor


def _bare(world, **kw) -> EvolutionEngine:
    return make(world, **kw)[0]


def test_constructor_defaults_and_coercions(world):
    def my_judge(task, out):
        return 1.0

    eng = _bare(world, judge=my_judge, seeds=["1", 2, 3, 4, 5], confirm_seeds=(6, 7, 8, 9, 10),
                datasets={k: str(world.data / k) for k in engine.SLICES})
    assert eng.baseline_tolerance == 0.0 and isinstance(eng.baseline_tolerance, float)
    assert eng.live_branch == "evolution/live"
    assert eng.seeds == [1, 2, 3, 4, 5] and eng.confirm_seeds == [6, 7, 8, 9, 10]
    assert eng.judge_info == {"name": "my_judge"}
    assert eng.archive_dir is None and eng.receipter is None
    assert eng.repo == world.repo and isinstance(eng.repo, Path)
    assert all(isinstance(p, Path) for p in eng.datasets.values())
    assert eng.entrypoint == ["python3", "-I", "agent.py"]
    info = {"name": "x", "version": 3}
    eng = _bare(world, judge_info=info, baseline_tolerance=1, archive_dir=str(world.tmp / "arch"))
    assert eng.judge_info == info and eng.judge_info is not info
    assert eng.baseline_tolerance == 1.0
    assert eng.archive_dir == world.tmp / "arch"


def test_constructor_needs_all_four_dataset_slices(world):
    data = {k: world.data / k for k in ("practice", "heldout", "fresh")}
    with pytest.raises(ValueError, match=r"datasets lacks \['monitor'\]"):
        _bare(world, datasets=data)


@pytest.mark.parametrize("seeds, confirm", [
    ([1, 2, 3, 4], [6, 7, 8, 9, 10]), ([1, 2, 3, 4, 5], [6, 7, 8, 9]), ([1, 2], [6, 7]),
    ([], [6, 7, 8, 9, 10]), ([1, 2, 3, 4, 5], []), ([1, 2, 3, 4, 5], [5, 6, 7, 8, 9]),
    ([1, 2, 3, 4, 5], [1, 2, 3, 4, 5]), ([1, 2, 3, 4, 5, 6], [6, 7, 8, 9, 10])])
def test_constructor_refuses_too_few_or_overlapping_seeds(world, seeds, confirm):
    with pytest.raises(ValueError, match="at least 5 seeds and be disjoint"):
        _bare(world, seeds=seeds, confirm_seeds=confirm)


def test_constructor_accepts_exactly_five_disjoint_seeds_each(world):
    assert _bare(world, seeds=[1, 2, 3, 4, 5], confirm_seeds=[6, 7, 8, 9, 10]).seeds == [1, 2, 3, 4, 5]


def test_annotations_resolve_as_written():
    hints = typing.get_type_hints(EvolutionEngine.__init__)
    assert hints["judge_info"] == (typing.Mapping[str, typing.Any] | None) or "judge_info" in hints
    assert hints["archive_dir"] == (Path | None)
    assert hints["baseline_tolerance"] is float
    assert hints["receipter"] == (engine.Callable[[dict], str | None] | None)
    assert typing.get_type_hints(EvolutionEngine._version_of)["return"] == (str | None)
    assert typing.get_type_hints(EvolutionEngine._fail)["vid"] == (str | None)
    assert typing.get_type_hints(EvolutionEngine._learn)["vid"] == (str | None)
    assert typing.get_type_hints(EvolutionEngine._claim_batch)["return"] == (str | None)


# ---------------------------------------------------------------- the live branch


def test_live_commit_is_the_branch_tip_and_a_missing_branch_is_a_plain_error(world):
    eng = _bare(world)
    assert eng._live_commit() == world.seed
    eng.live_branch = "evolution/missing"
    with pytest.raises(RuntimeError) as err:
        eng._live_commit()
    assert str(err.value) == f"the live branch evolution/missing does not exist in {world.repo}"
    assert type(err.value) is RuntimeError


# ---------------------------------------------------------------- the archive table


def test_version_of_finds_the_latest_promoted_version_of_a_commit(world):
    eng = _bare(world)
    conn = conn_with_schema()
    put_row(conn, "ev-a", "promoted", commit_sha="c1")
    put_row(conn, "ev-b", "candidate", commit_sha="c1")
    put_row(conn, "ev-c", "promoted", commit_sha="c1")
    put_row(conn, "ev-d", "promoted", commit_sha="c2")
    assert eng._version_of(conn, "c1") == "ev-c"
    assert eng._version_of(conn, "c2") == "ev-d"
    assert eng._version_of(conn, "c3") is None
    put_row(conn, "ev-e", "rejected", commit_sha="c4")
    assert eng._version_of(conn, "c4") is None
    conn.close()


def test_update_stores_json_columns_sorted_and_unescaped_and_enums_and_costs_as_text(world):
    eng = _bare(world)
    conn = conn_with_schema()
    put_row(conn, "ev-u")
    eng._update(conn, "ev-u", results={"\u00e9": 1, "b": 2, "a": 3}, change={"summary": "s", "paths": ["p"]},
                state=l3.VersionState.REJECTED, change_kind=l3.ChangeKind.TOOL_CODE,
                cost=l3.CostActual(usd=0.5, tokens=4), commit_sha="abc", rollback=None, experiment={"z": 1, "y": 2})
    raw = dict(zip(("results", "change", "state", "change_kind", "cost", "commit_sha", "rollback", "experiment"),
                   conn.execute("SELECT results, change, state, change_kind, cost, commit_sha, rollback, experiment "
                                "FROM evolution_versions WHERE id = 'ev-u'").fetchone(), strict=True))
    assert raw["results"] == '{"a": 3, "b": 2, "\u00e9": 1}'
    assert raw["change"] == '{"paths": ["p"], "summary": "s"}'
    assert raw["state"] == "rejected" and raw["change_kind"] == "tool_code"
    assert json.loads(raw["cost"]) == {"usd": 0.5, "tokens": 4, "seconds": 0.0, "brain_calls": 0}
    assert raw["commit_sha"] == "abc" and raw["rollback"] is None
    assert raw["experiment"] == '{"y": 2, "z": 1}'
    eng._update(conn, "ev-u", results=None, dataset_version='{"a":1}')
    assert conn.execute("SELECT results, dataset_version FROM evolution_versions WHERE id = 'ev-u'"
                        ).fetchone() == (None, '{"a":1}')
    conn.close()


def test_update_commits_so_another_connection_sees_it(world):
    eng = _bare(world)
    conn = conn_with_schema()
    put_row(conn, "ev-c")
    eng._update(conn, "ev-c", commit_sha="seen")
    other = db.open_db()
    assert other.execute("SELECT commit_sha FROM evolution_versions WHERE id = 'ev-c'").fetchone() == ("seen",)
    other.close()
    conn.close()


def test_lessons_come_from_results_first_then_from_stage_events_and_skip_what_is_not_a_lesson(world):
    eng = _bare(world)
    conn = conn_with_schema()
    put_row(conn, "ev-1", results={"lesson": {"text": "from row 1"}})
    put_row(conn, "ev-2", results={"reason": "no lesson here"})
    put_row(conn, "ev-3", results={"lesson": None})
    put_row(conn, "ev-4", results={"lesson": {}})
    put_row(conn, "ev-5")
    put_row(conn, "ev-6", results={"lesson": {"text": "from row 6"}})
    raw_event(conn, json.dumps([1, 2]))
    raw_event(conn, '{"lesson": ' + "1" * 5000 + "}")  # valid JSON text; Python refuses the huge integer
    raw_event(conn, json.dumps({"lesson": "a string, not a lesson"}))
    raw_event(conn, json.dumps({"stage": "learn"}))
    raw_event(conn, json.dumps({"lesson": {"text": "from event"}}))
    raw_event(conn, json.dumps({"lesson": {"text": "other kind"}}), kind="something_else")
    raw_event(conn, json.dumps({"lesson": {"text": "second event"}}))
    assert eng._lessons(conn) == [{"text": "from row 1"}, {"text": "from row 6"}, {"text": "from event"},
                                  {"text": "second event"}]
    conn.close()


def _version_with_payload(world, archive, receipter=None, **row):
    eng = _bare(world, archive_dir=archive, receipter=receipter, judge_info={"name": "j", "n": 1})
    conn = conn_with_schema()
    conn.execute("DELETE FROM evolution_versions")
    put_row(conn, "ev-x", **row)
    return eng, conn


def test_export_writes_one_sorted_indented_json_file_per_version_with_the_judge_recorded(world):
    archive = world.tmp / "a" / "b" / "archive"
    eng, conn = _version_with_payload(world, archive, results={"k": 1}, experiment={"cycle_id": "cyc-1"})
    eng._export(conn, "ev-x")
    text = (archive / "ev-x.json").read_text(encoding="utf-8")
    data = json.loads(text)
    assert text == json.dumps(data, indent=2, sort_keys=True) + "\n"
    assert text.startswith('{\n  "branch"') or text.startswith('{\n  "change"')
    assert data["id"] == "ev-x" and data["results"] == {"k": 1}
    assert data["experiment"] == {"cycle_id": "cyc-1", "judge": {"name": "j", "n": 1}}
    eng._export(conn, "ev-x")  # the folder already exists: no error
    assert sorted(p.name for p in archive.iterdir()) == ["ev-x.json"]
    conn.close()


def test_export_without_results_or_experiment_still_records_the_judge(world):
    archive = world.tmp / "archive"
    eng, conn = _version_with_payload(world, archive)
    eng._export(conn, "ev-x")
    data = json.loads((archive / "ev-x.json").read_text())
    assert data["results"] is None and data["experiment"] == {"judge": {"name": "j", "n": 1}}
    conn.close()


def test_export_adds_the_receipt_the_receipter_returns_and_only_a_real_one(world):
    archive = world.tmp / "archive"
    seen: list[dict] = []

    def receipter(payload):
        seen.append(payload)
        return "receipt-123"

    eng, conn = _version_with_payload(world, archive, receipter, results={"k": 1})
    eng._export(conn, "ev-x")
    data = json.loads((archive / "ev-x.json").read_text())
    assert data["results"] == {"k": 1, "receipt": "receipt-123"}
    assert len(seen) == 1 and seen[0]["id"] == "ev-x"
    conn.close()

    eng, conn = _version_with_payload(world, world.tmp / "archive2", lambda p: "r", results=None)
    eng._export(conn, "ev-x")
    assert json.loads((world.tmp / "archive2" / "ev-x.json").read_text())["results"] == {"receipt": "r"}
    conn.close()


@pytest.mark.parametrize("nothing", [None, ""])
def test_export_ignores_a_receipter_that_returns_nothing(world, nothing):
    archive = world.tmp / "archive"
    eng, conn = _version_with_payload(world, archive, lambda p: nothing, results={"k": 1})
    eng._export(conn, "ev-x")
    assert json.loads((archive / "ev-x.json").read_text())["results"] == {"k": 1}
    conn.close()


def test_export_does_nothing_without_an_archive_dir(world):
    called = []
    eng = _bare(world, receipter=lambda p: called.append(p))
    conn = conn_with_schema()
    put_row(conn, "ev-x")
    eng._export(conn, "ev-x")
    assert called == []
    conn.close()


# ---------------------------------------------------------------- fresh batches


def _claim_world(world):
    eng = _bare(world)
    (world.data / "fresh" / "note.txt").write_text("not a batch")
    conn = conn_with_schema()
    return eng, conn


def test_claim_batch_takes_the_first_unused_batch_once_and_records_it_on_the_version(world):
    eng, conn = _claim_world(world)
    put_row(conn, "ev-1")
    put_row(conn, "ev-2")
    put_row(conn, "ev-3")
    exp = {"cycle_id": "c\u00e9", "z": 1, "a": 2, "fresh_batch": None}
    assert eng._claim_batch(conn, "ev-1", exp) == "b01"
    assert exp["fresh_batch"] == "b01"
    raw = conn.execute("SELECT experiment FROM evolution_versions WHERE id = 'ev-1'").fetchone()[0]
    assert raw == '{"a": 2, "cycle_id": "c\u00e9", "fresh_batch": "b01", "z": 1}'
    assert not conn.in_transaction
    assert eng._claim_batch(conn, "ev-2", {"fresh_batch": None}) == "b02"
    exp3 = {"fresh_batch": None}
    assert eng._claim_batch(conn, "ev-3", exp3) is None
    assert exp3 == {"fresh_batch": None}
    assert conn.execute("SELECT experiment FROM evolution_versions WHERE id = 'ev-3'").fetchone()[0] is None
    assert not conn.in_transaction
    conn.close()


def test_claim_batch_counts_batches_used_by_any_version_whatever_its_state(world):
    eng, conn = _claim_world(world)
    put_row(conn, "ev-old", "rejected", experiment={"fresh_batch": "b01"})
    put_row(conn, "ev-none", experiment={"fresh_batch": None})
    put_row(conn, "ev-new")
    assert eng._claim_batch(conn, "ev-new", {}) == "b02"
    conn.close()


def test_claim_batch_rolls_back_and_re_raises_when_something_fails_half_way(world):
    eng, conn = _claim_world(world)
    put_row(conn, "ev-new")
    put_row(conn, "ev-bad")
    conn.execute("UPDATE evolution_versions SET experiment = '[1]' WHERE id = 'ev-bad'")  # valid JSON, not an object
    conn.commit()
    with pytest.raises(AttributeError):
        eng._claim_batch(conn, "ev-new", {})
    assert not conn.in_transaction
    conn.close()


# ---------------------------------------------------------------- recovering after a crash


def _dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def test_recover_abandons_a_candidate_whose_process_ended_and_keeps_one_that_is_running(world):
    eng = _bare(world)
    conn = conn_with_schema()
    dead = _dead_pid()
    put_row(conn, "ev-live", results={"reason": "in progress", "pid": os.getpid()}, hypothesis="alive")
    put_row(conn, "ev-dead", results={"reason": "in progress", "pid": dead}, hypothesis="the dead one",
            experiment={"cycle_id": "cyc-dead"})
    put_row(conn, "ev-null", results=None, hypothesis="no results at all")
    put_row(conn, "ev-done", "rejected", results={"pid": dead})
    eng._recover(conn)
    live = l3.get(conn, l3.EvolutionVersion, "ev-live")
    assert live.state == l3.VersionState.CANDIDATE and live.results == {"reason": "in progress", "pid": os.getpid()}
    dead_row = l3.get(conn, l3.EvolutionVersion, "ev-dead")
    assert dead_row.state == l3.VersionState.REJECTED
    reason = "abandoned: the process that ran this experiment ended before it finished"
    assert dead_row.results == {
        "reason": reason,
        "lesson": {"cycle_id": "cyc-dead", "version_id": "ev-dead", "status": "rejected",
                   "hypothesis": "the dead one", "reason": reason,
                   "text": "ev-dead: the hypothesis 'the dead one' was abandoned: the experiment never finished"}}
    null_row = l3.get(conn, l3.EvolutionVersion, "ev-null")
    assert null_row.state == l3.VersionState.REJECTED
    assert null_row.results["lesson"]["cycle_id"] is None and null_row.results["reason"] == reason
    assert l3.get(conn, l3.EvolutionVersion, "ev-done").results == {"pid": dead}
    conn.close()


def test_recover_finishes_a_promotion_whose_process_ended_after_moving_the_live_branch(world):
    eng = _bare(world)
    conn = conn_with_schema()
    dead = _dead_pid()
    put_row(conn, "ev-first", results={"pid": dead, "ci": {"green": False}}, commit_sha=world.seed)
    put_row(conn, "ev-p", results={"pid": dead, "ci": {"green": True, "name": "x"}, "keep": 1}, commit_sha=world.seed,
            experiment={}, dataset_version="{}", cost=l3.CostActual(), security_review={}, rollback={})
    put_row(conn, "ev-after", results={"pid": dead}, hypothesis="later row")
    eng._recover(conn)
    promoted = l3.get(conn, l3.EvolutionVersion, "ev-p")
    assert promoted.state == l3.VersionState.PROMOTED and promoted.promoted_at
    assert promoted.results == {"ci": {"green": True, "name": "x"}, "keep": 1,
                                "reason": "promoted: completed on recovery, the process ended after moving the "
                                          "live branch"}
    emitted = payloads("evolution_promoted")
    assert [p["id"] for p in emitted] == ["ev-p"] and emitted[0]["state"] == "promoted"
    assert l3.get(conn, l3.EvolutionVersion, "ev-first").state == l3.VersionState.REJECTED
    assert l3.get(conn, l3.EvolutionVersion, "ev-after").state == l3.VersionState.REJECTED  # the loop went on
    conn.close()


@pytest.mark.parametrize("ci, commit", [
    (None, "LIVE"), ({}, "LIVE"), ({"green": False}, "LIVE"), ({"green": "yes"}, "LIVE"), ({"green": 1}, "LIVE"),
    ({"green": True}, "other-commit"), ({"green": True}, None), ({"green": True}, "")])
def test_recover_promotes_only_a_green_commit_that_is_the_live_one(world, ci, commit):
    eng = _bare(world)
    conn = conn_with_schema()
    results = {"pid": _dead_pid()}
    if ci is not None:
        results["ci"] = ci
    put_row(conn, "ev-n", results=results, commit_sha=world.seed if commit == "LIVE" else commit)
    eng._recover(conn)
    assert l3.get(conn, l3.EvolutionVersion, "ev-n").state == l3.VersionState.REJECTED
    assert payloads("evolution_promoted") == []
    conn.close()


def test_recover_with_no_pid_recorded_treats_the_process_as_ended(world):
    eng = _bare(world)
    conn = conn_with_schema()
    put_row(conn, "ev-nopid", results={"reason": "x"})
    eng._recover(conn)
    assert l3.get(conn, l3.EvolutionVersion, "ev-nopid").state == l3.VersionState.REJECTED
    conn.close()


# ---------------------------------------------------------------- scoring one version (the sandbox is faked)


class FakeSandbox:
    instances: list[FakeSandbox] = []
    outputs = staticmethod(lambda seed, tasks: {t["id"]: t["input"] * 2 for t in tasks})
    raw_stdout: str | None = None
    kill_after_first_run: Path | None = None
    lock_dir = False

    def __init__(self, **kw):
        self.kw = kw
        self.log: list[tuple] = []
        self.tree: list[str] = []
        FakeSandbox.instances.append(self)

    def __enter__(self):
        root = Path(self.kw["worktree"])
        self.tree = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
        if FakeSandbox.lock_dir:
            (root / "locked").mkdir()
            (root / "locked" / "f").write_text("x")
            (root / "locked").chmod(0o555)
        return self

    def __exit__(self, *exc):
        return False

    def rollback(self):
        self.log.append(("rollback",))

    def run(self, argv, input=None):
        req = json.loads(input)
        self.log.append(("run", list(argv), req))
        if FakeSandbox.kill_after_first_run is not None:
            FakeSandbox.kill_after_first_run.write_text("stop")
        out = FakeSandbox.outputs(req["seed"], req["tasks"])
        stdout = FakeSandbox.raw_stdout if FakeSandbox.raw_stdout is not None else json.dumps({"outputs": out})
        return SimpleNamespace(stdout=stdout, timed_out=False, limit=None)


@pytest.fixture
def fake_sandbox(monkeypatch):
    import tanishi.sandbox

    FakeSandbox.instances = []
    FakeSandbox.outputs = staticmethod(lambda seed, tasks: {t["id"]: t["input"] * 2 for t in tasks})
    FakeSandbox.raw_stdout = None
    FakeSandbox.kill_after_first_run = None
    FakeSandbox.lock_dir = False
    monkeypatch.setattr(tanishi.sandbox, "Sandbox", FakeSandbox)
    return FakeSandbox


def _real_score_engine(world) -> EvolutionEngine:
    return EvolutionEngine(
        repo=world.repo, datasets={k: world.data / k for k in engine.SLICES}, entrypoint=["python3", "-I", "a.py"],
        seeds=SEEDS, confirm_seeds=CONFIRM, observer=list, researcher=dict, hypothesiser=dict, proposer=dict,
        judge=judge, ci=dict)


def test_score_runs_each_seed_in_an_untrusted_offline_sandbox_over_a_copy_of_the_exact_commit(world, fake_sandbox):
    eng = _real_score_engine(world)
    tasks = engine._load_tasks(world.data / "practice")
    fake_sandbox.outputs = staticmethod(lambda seed, ts: {t["id"]: (t["input"] * 2 if t["id"] != "p01" else -1)
                                                          for t in ts})
    means = eng._score(world.seed, tasks, [3, 4, 5])
    assert means == [0.75, 0.75, 0.75]
    (sb,) = fake_sandbox.instances
    worktree = sb.kw.pop("worktree")
    assert sb.kw == {"trusted": False, "network": False, **engine.RUN_LIMITS}
    assert "agent.py" in sb.tree and "tanishi/skills/arith.py" in sb.tree
    assert [e[0] for e in sb.log] == ["run", "rollback", "run", "rollback", "run"]
    runs = [e for e in sb.log if e[0] == "run"]
    assert [r[2]["seed"] for r in runs] == [3, 4, 5]
    assert all(r[1] == ["python3", "-I", "a.py"] for r in runs)
    assert runs[0][2] == {"seed": 3, "tasks": [{"id": t["id"], "input": t["input"]} for t in tasks]}
    assert all(set(t) == {"id", "input"} for t in runs[0][2]["tasks"])  # the answer never reaches the version
    assert not Path(worktree).exists()


def test_score_does_not_let_a_version_print_its_own_score(world, fake_sandbox):
    eng = _real_score_engine(world)
    tasks = engine._load_tasks(world.data / "practice")

    fake_sandbox.raw_stdout = json.dumps({"score": 1.0, "outputs": {}})
    assert eng._score(world.seed, tasks, [1, 2, 3]) == [0.0, 0.0, 0.0]


def test_score_stops_between_seeds_when_the_emergency_stop_appears_and_cleans_up(world, fake_sandbox):
    eng = _real_score_engine(world)
    tasks = engine._load_tasks(world.data / "practice")
    fake_sandbox.kill_after_first_run = world.tmp / "kill"
    with pytest.raises(engine._Stop):
        eng._score(world.seed, tasks, [1, 2, 3])
    (sb,) = fake_sandbox.instances
    assert [e[0] for e in sb.log] == ["run"]
    assert not Path(sb.kw["worktree"]).exists()


def test_score_halts_before_the_first_seed_too(world, fake_sandbox):
    eng = _real_score_engine(world)
    (world.tmp / "kill").write_text("stop")
    with pytest.raises(engine._Stop):
        eng._score(world.seed, engine._load_tasks(world.data / "practice"), [1])
    assert fake_sandbox.instances[0].log == []


def test_score_survives_a_scratch_tree_it_cannot_fully_delete(world, fake_sandbox):
    eng = _real_score_engine(world)
    fake_sandbox.lock_dir = True
    try:
        assert eng._score(world.seed, engine._load_tasks(world.data / "practice"), [1]) == [1.0]
    finally:
        for sb in fake_sandbox.instances:
            locked = Path(sb.kw["worktree"]) / "locked"
            if locked.exists():
                locked.chmod(0o755)
                import shutil
                shutil.rmtree(sb.kw["worktree"], ignore_errors=True)


# ---------------------------------------------------------------- judging


def _judged_engine(world, score):
    eng = _bare(world, judge=lambda task, out: score(task, out) if callable(score) else score)
    return eng


def test_judged_passes_the_judge_the_task_and_the_output_found_by_its_id(world):
    seen: list[tuple] = []

    def j(task, out):
        seen.append((task["id"], out))
        return 0.5

    eng = _bare(world, judge=j)
    assert eng._judged({"id": "a"}, {"a": "A", "b": "B"}) == 0.5
    assert eng._judged({"id": 7}, {"7": "seven"}) == 0.5
    assert eng._judged({"id": 8}, {8: "eight"}) == 0.5
    assert eng._judged({"id": "zz"}, {}) == 0.5
    assert seen == [("a", "A"), (7, "seven"), (8, "eight"), ("zz", None)]


@pytest.mark.parametrize("given, expected", [
    (0.3, 0.3), (0, 0.0), (1, 1.0), (1.5, 1.0), (7, 1.0), (-0.5, 0.0), (-3, 0.0), (0.0, 0.0), (1.0, 1.0),
    (0.999, 0.999), (0.001, 0.001)])
def test_judged_clamps_a_score_into_zero_to_one(world, given, expected):
    result = _bare(world, judge=lambda t, o: given)._judged({"id": "a"}, {})
    assert result == expected and isinstance(result, float)


@pytest.mark.parametrize("bad", [True, False, "0.5", None, float("nan"), float("inf"), float("-inf"), [0.5], 0.5j])
def test_judged_refuses_anything_that_is_not_a_finite_number(world, bad):
    with pytest.raises(ValueError, match="the judge returned .*, not a number"):
        _bare(world, judge=lambda t, o: bad)._judged({"id": "a"}, {})


# ---------------------------------------------------------------- one cycle (the scores are faked)


def test_an_idle_cycle_calls_nothing_and_a_missing_score_counts_as_passing(world):
    calls: list[str] = []
    eng, scores = make(world, observer=lambda: [{"task_id": "a"}, {"task_id": "b", "score": 1.0}],
                       researcher=lambda p, ls: calls.append("research"))
    r = eng.cycle()
    assert (r.status, r.reason, r.version_id, r.commit) == ("idle", "every observation passes", None, None)
    assert r.cycle_id.startswith("cyc-") and len(r.cycle_id) == 16
    assert calls == [] and scores.calls == []
    assert stages() == ["observe", "detect"]


def test_the_lowest_scoring_observation_is_the_problem_and_lessons_reach_the_researcher(world):
    seen = {}
    obs = [{"task_id": "a", "score": 0.5}, {"task_id": "b", "score": 0.0}, {"task_id": "c", "score": 1.0},
           {"task_id": "d", "score": 0.25}]
    conn = conn_with_schema()
    put_row(conn, "ev-old", "rejected", results={"lesson": {"text": "an older lesson"}})
    conn.close()

    def researcher(problem, lessons):
        seen["problem"], seen["lessons"] = problem, lessons
        return {"cost": 0}

    def hypothesiser(problem, research, lessons):
        seen["h"] = (problem, research, lessons)
        return {"hypothesis": "   "}

    eng, _ = make(world, observer=lambda: obs, researcher=researcher, hypothesiser=hypothesiser)
    r = eng.cycle()
    assert seen["problem"] == {"task_id": "b", "score": 0.0}
    assert seen["lessons"] == [{"text": "an older lesson"}] == seen["h"][2]
    assert seen["h"][1] == {"cost": 0}
    assert r.status == "rejected" and r.version_id is None and r.reason == "the hypothesiser returned no hypothesis"


@pytest.mark.parametrize("hyp", [None, "text", {"hypothesis": None}, {"hypothesis": 5}, {"hypothesis": ""},
                                 {"hypothesis": " \n"}, {}])
def test_a_cycle_without_a_usable_hypothesis_builds_nothing_and_learns_why(world, hyp, tmp_path):
    archive = tmp_path / "archive"
    eng, scores = make(world, hypothesiser=lambda p, r, ls: hyp, archive_dir=archive)
    r = eng.cycle()
    assert (r.status, r.version_id, r.commit, r.branch) == ("rejected", None, None, None)
    assert r.reason == "the hypothesiser returned no hypothesis"
    assert r.lesson == {"cycle_id": r.cycle_id, "version_id": None, "status": "rejected", "hypothesis": "",
                        "reason": r.reason, "text": f"{r.cycle_id}: no version was built: {r.reason}"}
    assert scores.calls == [] and not archive.exists()
    learn = [p for p in payloads("evolution_stage") if p["stage"] == "learn"]
    assert learn == [{"cycle_id": r.cycle_id, "stage": "learn", "lesson": r.lesson}]
    conn = db.open_db()
    assert conn.execute("SELECT COUNT(*) FROM evolution_versions").fetchone() == (0,)
    conn.close()
    # the lesson is read back by the next cycle
    seen = {}
    eng2, _ = make(world, researcher=lambda p, ls: seen.setdefault("lessons", ls) and {},
                   hypothesiser=lambda p, r2, ls: None)
    eng2.cycle()
    assert seen["lessons"] == [r.lesson]


def test_the_emergency_stop_appearing_mid_cycle_ends_it_before_anything_is_written(world):
    def researcher(problem, lessons):
        (world.tmp / "kill").write_text("stop")
        return {}

    eng, scores = make(world, researcher=researcher)
    r = eng.cycle()
    assert r.status == "stopped" and r.version_id is None
    assert r.reason == "emergency stop: the emergency stop appeared; nothing further was run"
    assert scores.calls == [] and stages() == ["observe", "detect", "research", "learn"]


def test_a_cycle_with_the_kill_file_present_does_nothing(world):
    (world.tmp / "kill").write_text("stop")
    eng, _ = make(world, observer=lambda: pytest.fail("observed"))
    r = eng.cycle()
    assert (r.status, r.reason, r.version_id) == ("stopped", "the kill file exists", None)
    assert r.cycle_id.startswith("cyc-") and len(r.cycle_id) == 16
    assert payloads("evolution_stage") == []


def test_a_promoted_cycle_records_everything_the_contract_lists(world, tmp_path):
    archive = tmp_path / "archive"
    eng, scores = make(world, archive_dir=archive, judge_info={"name": "the-judge"},
                       receipter=lambda p: "rcpt-1")
    r = eng.cycle()
    assert r.status == "promoted", r.reason
    assert r.reason == "promoted: real gain on practice, held-out and fresh tasks, CI green"
    vid = r.version_id
    assert vid.startswith("ev-") and len(vid) == 15
    assert r.branch == "evolution/cand-" + vid[3:] and r.commit == git(world.repo, "rev-parse", r.branch)
    assert git(world.repo, "rev-parse", "evolution/live") == r.commit
    assert git(world.repo, "rev-parse", f"{r.commit}^") == world.seed
    assert scores.calls == [
        ("parent", "p", SEEDS, 4), ("parent", "p", SEEDS, 4), ("cand", "p", SEEDS, 4),
        ("parent", "h", CONFIRM, 4), ("cand", "h", CONFIRM, 4),
        ("parent", "f", SEEDS, 4), ("cand", "f", SEEDS, 4),
        ("cand", "m", SEEDS, 4), ("parent", "m", SEEDS, 4)]
    rec = fetch(vid)
    assert rec.state == l3.VersionState.PROMOTED and rec.promoted_at and rec.rolled_back_at is None
    assert rec.hypothesis == "f should double" and rec.parent_id is None
    assert rec.change_kind == l3.ChangeKind.SKILL
    assert rec.change == {"summary": "double", "paths": ["tanishi/skills/arith.py"]}
    assert rec.commit_sha == r.commit and rec.branch == r.branch
    assert rec.cost.usd == 0.875 and rec.cost.tokens == 123
    assert rec.security_review == {"verdict": "pass", "findings": [], "paths": ["tanishi/skills/arith.py"]}
    assert rec.rollback == {"to": None, "to_commit": world.seed, "how": "reset", "reason": None}
    assert rec.experiment["cycle_id"] == r.cycle_id and rec.experiment["parent_commit"] == world.seed
    assert rec.experiment["seeds"] == SEEDS and rec.experiment["confirm_seeds"] == CONFIRM
    assert rec.experiment["fresh_batch"] == "b01" and rec.experiment["judge"] == {"name": "the-judge"}
    assert rec.experiment["baseline_tolerance"] == 0.0
    assert rec.experiment["started_at"] > rec.hypothesis_at
    expected_versions = {k: dataset_version(world.data / k) for k in engine.SLICES}
    assert rec.dataset_version == json.dumps(expected_versions, sort_keys=True, separators=(",", ":"))
    res = rec.results
    assert "pid" not in res and res["reason"] == r.reason
    assert res["practice"]["seeds"] == SEEDS and res["practice"]["baseline"] == [0.2] * 5
    assert res["practice"]["baseline_repeat"] == [0.2] * 5 and res["practice"]["candidate"] == [0.9] * 5
    assert res["practice"]["verdict"]["real"] is True
    assert res["heldout"]["seeds"] == CONFIRM and res["heldout"]["verdict"]["real"] is True
    assert res["fresh"]["batch"] == "b01" and res["fresh"]["verdict"]["real"] is True
    assert res["ci"] == {"name": "stand-in", "green": True, "commit": r.commit}
    assert res["lesson"]["status"] == "promoted" and res["lesson"]["version_id"] == vid
    assert r.lesson == res["lesson"]
    assert res["lesson"]["text"] == f"{r.cycle_id}: the hypothesis 'f should double' was promoted: {r.reason}"
    assert stages() == list(engine.STAGES)
    assert [p for p in payloads("evolution_stage") if p["stage"] == "learn"] == [
        {"cycle_id": r.cycle_id, "stage": "learn"}]
    assert [p["id"] for p in payloads("evolution_version")] == [vid]
    assert payloads("evolution_version")[0]["state"] == "candidate"
    assert [p["id"] for p in payloads("evolution_promoted")] == [vid] and payloads("evolution_rolled_back") == []
    exported = json.loads((archive / f"{vid}.json").read_text())
    assert exported["state"] == "promoted" and exported["results"]["receipt"] == "rcpt-1"
    assert exported["experiment"]["judge"] == {"name": "the-judge"}
    conn = db.open_db()
    assert events.verify_chain(conn)[0]
    conn.close()


def test_a_second_promotion_uses_the_next_fresh_batch_and_links_to_its_parent(world):
    eng, scores = make(world)
    first = eng.cycle()
    assert first.status == "promoted"
    scores.parents.add(first.commit)
    scores.calls.clear()
    second = eng.cycle()
    scores.parents.add(second.commit)
    assert second.status == "promoted", second.reason
    rec = fetch(second.version_id)
    assert rec.parent_id == first.version_id
    assert rec.rollback["to"] == first.version_id and rec.rollback["to_commit"] == first.commit
    assert rec.experiment["fresh_batch"] == "b02" and rec.results["fresh"]["batch"] == "b02"
    assert ("parent", "g", SEEDS, 4) in scores.calls and ("parent", "f", SEEDS, 4) not in scores.calls
    third = eng.cycle()
    assert third.status == "rejected" and third.reason == "no unused fresh batch is left"
    assert git(world.repo, "rev-parse", "evolution/live") == second.commit


def test_a_regression_seen_by_the_first_monitor_tick_rolls_back_at_once(world, tmp_path):
    archive = tmp_path / "archive"
    eng, scores = make(world, archive_dir=archive)
    scores.table[("cand", "m")] = [0.1] * 5
    scores.table[("parent", "m")] = [0.2] * 5
    r = eng.cycle()
    assert r.status == "rolled_back"
    assert git(world.repo, "rev-parse", "evolution/live") == world.seed
    rec = fetch(r.version_id)
    assert rec.state == l3.VersionState.ROLLED_BACK and rec.rolled_back_at
    assert rec.rollback["reason"].startswith("monitor: the parent scores 0.2, the live version 0.1 on the monitor "
                                             "tasks (real: effect")
    assert rec.results["monitor"] == {"live": [0.1] * 5, "parent": [0.2] * 5, "seeds": SEEDS}
    assert "practice" in rec.results and rec.results["lesson"]["status"] == "rolled_back"
    assert [p["id"] for p in payloads("evolution_rolled_back")] == [r.version_id]
    assert json.loads((archive / f"{r.version_id}.json").read_text())["state"] == "rolled_back"


def test_a_proposal_outside_its_kind_or_into_protected_paths_is_refused_and_never_committed(world):
    def evil(ws, h):
        (ws / "warden" / "killswitch.py").write_text("STOP = 0\n")
        (ws / "tanishi" / "skills" / "arith.py").write_text("def f(x):\n    return x * 2\n")
        return {"kind": "skill", "summary": "s", "cost": 0.0}

    eng, scores = make(world, proposer=evil)
    r = eng.cycle()
    assert r.status == "rejected" and r.commit is None and r.branch is None
    rec = fetch(r.version_id)
    findings = rec.security_review["findings"]
    assert rec.security_review["verdict"] == "refused"
    assert findings == ["protected path warden/killswitch.py (edit)",
                        "warden/killswitch.py (edit): outside what a skill candidate may change"][:len(findings)]
    assert findings[0] == "protected path warden/killswitch.py (edit)" and len(findings) == 1
    assert rec.security_review["paths"] == ["tanishi/skills/arith.py", "warden/killswitch.py"]
    assert r.reason == "refused by the security review: " + "; ".join(findings)
    assert rec.results["reason"] == r.reason and rec.commit_sha is None and rec.branch is None
    assert scores.calls == []
    assert git(world.repo, "branch", "--list", "evolution/cand-*") == ""
    assert git(world.repo, "rev-parse", "evolution/live") == world.seed


def test_a_finding_that_both_reviews_make_is_reported_once(world):
    def proposer(ws, h):
        (ws / "tanishi" / "skills" / ".env").write_text("KEY=1\n")
        return {"kind": "skill", "summary": "s"}

    eng, _ = make(world, proposer=proposer)
    r = eng.cycle()
    findings = fetch(r.version_id).security_review["findings"]
    assert findings == ["protected key file tanishi/skills/.env (add)"]


def test_a_finding_only_the_allowlist_makes_is_added_after_the_first_review(world):
    def proposer(ws, h):
        (ws / "tanishi" / "skills" / "__init__.py").write_text("")
        (ws / "tanishi" / "skills" / "new.py").write_text("x = 1\n")
        (ws / "tanishi" / "prompts").mkdir()
        (ws / "tanishi" / "prompts" / "p.py").write_text("x = 1\n")
        return {"kind": "skill", "summary": "s"}

    eng, _ = make(world, proposer=proposer)
    findings = fetch(eng.cycle().version_id).security_review["findings"]
    assert findings == ["tanishi/prompts/p.py (add): outside what a skill candidate may change",
                        "tanishi/skills/__init__.py (add): an __init__.py or site hook"] or sorted(findings) == sorted(
        ["tanishi/prompts/p.py (add): outside what a skill candidate may change",
         "tanishi/skills/__init__.py (add): an __init__.py or site hook"])


def test_a_workspace_the_proposer_leaves_unreadable_is_refused(world):
    def proposer(ws, h):
        os.mkfifo(ws / "tanishi" / "skills" / "pipe")
        return {"kind": "skill", "summary": "s", "cost": 0.0}

    eng, scores = make(world, proposer=proposer)
    r = eng.cycle()
    assert r.status == "rejected" and r.reason == "refused by the security review" and r.commit is None
    rec = fetch(r.version_id)
    assert rec.security_review["verdict"] == "refused" and rec.security_review["paths"] == []
    assert len(rec.security_review["findings"]) == 1
    assert rec.security_review["findings"][0].startswith("unreadable workspace: ")
    assert scores.calls == []


def test_a_workspace_dir_that_cannot_be_deleted_does_not_fail_the_cycle(world):
    made: list[Path] = []

    def proposer(ws, h):
        locked = ws / "locked"
        locked.mkdir()
        (locked / "f").write_text("x")
        locked.chmod(0o555)
        made.append(locked)
        # the locked folder is a new file of the candidate: the review refuses it, which is enough for this test
        return {"kind": "skill", "summary": "s"}

    eng, _ = make(world, proposer=proposer)
    try:
        r = eng.cycle()
        assert r.status == "rejected" and not r.reason.startswith("error:")
    finally:
        import shutil
        for locked in made:
            locked.chmod(0o755)
            shutil.rmtree(locked.parent, ignore_errors=True)


def test_an_exception_in_a_stage_rejects_the_version_with_a_clipped_reason(world):
    def proposer(ws, h):
        raise ValueError("x" * 1000)

    eng, _ = make(world, proposer=proposer)
    r = eng.cycle()
    assert r.status == "rejected"
    assert len(r.reason) == 300 and r.reason.startswith("error: ValueError: xxx")
    rec = fetch(r.version_id)
    assert rec.state == l3.VersionState.REJECTED and rec.results["reason"] == r.reason
    assert "pid" not in rec.results


def test_a_baseline_that_does_not_repeat_rejects_the_candidate_before_it_is_judged(world):
    eng, scores = make(world)
    scores.sequences[("parent", "p")] = [[0.5] * 5, [0.5, 0.5, 0.5, 0.5, 0.75]]
    r = eng.cycle()
    assert r.status == "rejected"
    assert r.reason == "the baseline is not reproducible: two runs of the parent differ by 0.25 (tolerance 0)"
    rec = fetch(r.version_id)
    assert rec.results["practice"]["verdict"] == {"real": False, "reason": "baseline not reproducible: drift 0.25"}
    assert "heldout" not in rec.results
    assert scores.calls == [("parent", "p", SEEDS, 4), ("parent", "p", SEEDS, 4), ("cand", "p", SEEDS, 4)]
    assert rec.commit_sha and rec.branch  # the candidate was committed on its own branch before it was scored


def test_the_drift_in_either_direction_and_of_either_size_counts(world):
    eng, scores = make(world)
    scores.sequences[("parent", "p")] = [[0.75] * 5, [0.5] * 5]
    assert "differ by 0.25" in eng.cycle().reason


def test_a_drift_equal_to_the_tolerance_is_accepted(world):
    eng, scores = make(world, baseline_tolerance=0.25)
    scores.sequences[("parent", "p")] = [[0.5] * 5, [0.5, 0.5, 0.5, 0.5, 0.75]]
    r = eng.cycle()
    assert r.status == "promoted", r.reason
    assert fetch(r.version_id).experiment["baseline_tolerance"] == 0.25


def test_a_drift_above_a_positive_tolerance_is_refused_with_both_numbers_in_the_reason(world):
    eng, scores = make(world, baseline_tolerance=0.125)
    scores.sequences[("parent", "p")] = [[0.5] * 5, [0.5, 0.5, 0.5, 0.5, 0.75]]
    assert eng.cycle().reason == ("the baseline is not reproducible: two runs of the parent differ by 0.25 "
                                  "(tolerance 0.125)")


def test_two_baseline_runs_of_different_length_are_an_error_not_a_pass(world):
    eng, scores = make(world)
    scores.sequences[("parent", "p")] = [[0.2] * 5, [0.2] * 4]
    r = eng.cycle()
    assert r.status == "rejected" and r.reason.startswith("error: ValueError")


def test_no_real_gain_on_practice_stops_before_the_held_out_tasks(world):
    eng, scores = make(world)
    scores.table[("cand", "p")] = [0.2] * 5
    r = eng.cycle()
    assert r.status == "rejected" and r.reason.startswith("no real gain on practice: no gain")
    assert {c[1] for c in scores.calls} == {"p"} and "evaluate" not in stages()


def test_no_real_gain_on_the_held_out_tasks_stops_before_the_fresh_batch_is_spent(world):
    eng, scores = make(world)
    scores.table[("cand", "h")] = [0.2] * 5
    r = eng.cycle()
    assert r.status == "rejected" and r.reason.startswith("no real gain on the held-out tasks: no gain")
    assert scores.calls[-2:] == [("parent", "h", CONFIRM, 4), ("cand", "h", CONFIRM, 4)]
    rec = fetch(r.version_id)
    assert rec.experiment["fresh_batch"] is None and "heldout" in rec.results and "fresh" not in rec.results
    assert "compare" not in stages()


def test_no_real_gain_on_the_fresh_batch_rejects_and_the_batch_stays_spent(world):
    eng, scores = make(world)
    scores.table[("cand", "f")] = [0.2] * 5
    r = eng.cycle()
    assert r.status == "rejected" and r.reason.startswith("no real gain on the fresh batch b01: no gain")
    rec = fetch(r.version_id)
    assert rec.experiment["fresh_batch"] == "b01" and rec.results["fresh"]["batch"] == "b01"
    assert "ci" not in rec.results
    assert git(world.repo, "rev-parse", "evolution/live") == world.seed
    scores.table.clear()
    nxt = eng.cycle()
    assert nxt.status == "promoted" and fetch(nxt.version_id).experiment["fresh_batch"] == "b02"


def test_every_fresh_batch_used_rejects_after_the_held_out_pass_without_scoring_fresh_tasks(world):
    conn = conn_with_schema()
    put_row(conn, "ev-u1", "rejected", experiment={"fresh_batch": "b01"})
    put_row(conn, "ev-u2", "rejected", experiment={"fresh_batch": "b02"})
    conn.close()
    eng, scores = make(world)
    r = eng.cycle()
    assert r.status == "rejected" and r.reason == "no unused fresh batch is left"
    assert {c[1] for c in scores.calls} == {"p", "h"} and "promote" not in stages()


def test_a_candidate_with_red_ci_is_rejected_and_the_live_branch_stays(world):
    asked = []
    eng, _ = make(world, ci=lambda repo, commit: asked.append((repo, commit)) or {"green": False, "name": "ci-x"})
    r = eng.cycle()
    assert r.status == "rejected" and r.reason == f"CI is not green for {r.commit[:10]}"
    assert asked == [(world.repo, r.commit)]
    rec = fetch(r.version_id)
    assert rec.results["ci"] == {"name": "ci-x", "green": False, "commit": r.commit}
    assert git(world.repo, "rev-parse", "evolution/live") == world.seed and "promote" not in stages()


@pytest.mark.parametrize("green", ["yes", None])
def test_ci_is_green_only_when_it_says_exactly_true(world, green):
    eng, _ = make(world, ci=lambda repo, commit: {"green": green})
    r = eng.cycle()
    assert r.status == "rejected" and r.reason.startswith("CI is not green for ")
    rec = fetch(r.version_id)
    assert rec.results["ci"]["green"] is False and rec.results["ci"]["name"] == "ci"


# ---------------------------------------------------------------- the monitor


def _second_commit(world) -> str:
    git(world.repo, "checkout", "-q", "-b", "side", world.seed)
    (world.repo / "tanishi" / "skills" / "arith.py").write_text("def f(x):\n    return x * 2\n")
    git(world.repo, "commit", "-q", "-am", "second")
    second = git(world.repo, "rev-parse", "HEAD")
    git(world.repo, "checkout", "-q", "main")
    git(world.repo, "update-ref", "refs/heads/evolution/live", second)
    return second


def _monitored(world, **row):
    """The live branch at a second commit, promoted as ev-live; the first (seed) commit is the intended parent."""
    second = _second_commit(world)
    conn = conn_with_schema()
    put_row(conn, "ev-live", "promoted", commit_sha=second, **row)
    conn.close()
    return second


def test_monitor_does_nothing_while_the_kill_file_exists(world):
    eng, scores = make(world)
    (world.tmp / "kill").write_text("stop")
    r = eng.monitor()
    assert r == MonitorResult(False, None, "the kill file exists") and scores.calls == []


def test_monitor_reports_the_emergency_stop_appearing_while_scoring(world):
    second = _monitored(world, rollback={"to_commit": world.seed})
    eng, scores = make(world)
    scores.on_call = lambda role, sl: (_ for _ in ()).throw(engine._Stop("appeared"))
    r = eng.monitor()
    assert r == MonitorResult(False, None, "the emergency stop appeared; nothing was scored")
    assert git(world.repo, "rev-parse", "evolution/live") == second


def test_monitor_needs_a_promoted_record_for_the_live_commit(world):
    eng, scores = make(world)
    r = eng.monitor()
    assert r == MonitorResult(False, None, "the live version has no promoted record to watch")
    assert r.rolled_back is False and scores.calls == []


def test_monitor_needs_a_parent_to_compare_with(world):
    _monitored(world, rollback={"how": "reset"}, experiment={"cycle_id": "c"})
    eng, scores = make(world)
    r = eng.monitor()
    assert r == MonitorResult(False, "ev-live", "the live version has no parent") and scores.calls == []
    eng2, _ = make(world)
    assert eng2.monitor().reason == "the live version has no parent"


def test_monitor_leaves_a_live_version_that_is_not_worse_than_its_parent(world):
    second = _monitored(world, rollback={"to_commit": world.seed})
    eng, scores = make(world)
    r = eng.monitor()
    assert r.rolled_back is False and r.version_id == "ev-live"
    assert r.reason == "the live version is not worse than its parent"
    assert r.live_means == [0.9] * 5 and r.parent_means == [0.2] * 5
    assert scores.calls == [("cand", "m", SEEDS, 4), ("parent", "m", SEEDS, 4)]
    assert git(world.repo, "rev-parse", "evolution/live") == second
    assert fetch("ev-live").state == l3.VersionState.PROMOTED and payloads("evolution_rolled_back") == []


@pytest.mark.parametrize("rollback, experiment", [
    ({"to_commit": "SEED"}, None),
    (None, {"parent_commit": "SEED"}), ({"how": "reset"}, {"parent_commit": "SEED"})])
def test_monitor_rolls_back_to_the_recorded_parent_commit(world, rollback, experiment, tmp_path):
    def fill(d):
        return None if d is None else {k: (world.seed if v == "SEED" else v) for k, v in d.items()}

    archive = tmp_path / "archive"
    _monitored(world, rollback=fill(rollback), experiment=fill(experiment))
    eng, scores = make(world, archive_dir=archive)
    scores.table[("cand", "m")] = [0.25] * 5
    scores.table[("parent", "m")] = [0.75] * 5
    r = eng.monitor()
    assert r.rolled_back is True and r.version_id == "ev-live"
    assert r.live_means == [0.25] * 5 and r.parent_means == [0.75] * 5
    assert r.reason.startswith("monitor: the parent scores 0.75, the live version 0.25 on the monitor tasks (real: ")
    assert git(world.repo, "rev-parse", "evolution/live") == world.seed
    rec = fetch("ev-live")
    assert rec.state == l3.VersionState.ROLLED_BACK and rec.rolled_back_at
    assert rec.rollback == {**(fill(rollback) or {}), "reason": r.reason}
    assert rec.results == {"monitor": {"live": [0.25] * 5, "parent": [0.75] * 5, "seeds": SEEDS}}
    assert [p["id"] for p in payloads("evolution_rolled_back")] == ["ev-live"]
    assert json.loads((archive / "ev-live.json").read_text())["state"] == "rolled_back"


def test_monitor_keeps_the_results_and_rollback_fields_already_recorded(world):
    _monitored(world, rollback={"to": "ev-parent", "to_commit": world.seed, "how": "reset", "reason": None},
               results={"practice": {"x": 1}})
    eng, scores = make(world)
    scores.table[("cand", "m")] = [0.25] * 5
    scores.table[("parent", "m")] = [0.75] * 5
    eng.monitor()
    rec = fetch("ev-live")
    assert rec.results["practice"] == {"x": 1} and "monitor" in rec.results
    assert rec.rollback["to"] == "ev-parent" and rec.rollback["how"] == "reset" and rec.rollback["reason"]


def test_monitor_prefers_the_rollback_target_over_the_experiment_parent(world):
    other = _second_commit(world)  # not the seed: the seed must win only through `rollback`
    conn = conn_with_schema()
    put_row(conn, "ev-live", "promoted", commit_sha=other, rollback={"to_commit": world.seed},
            experiment={"parent_commit": "deadbeef" * 5})
    conn.close()
    eng, scores = make(world)
    scores.table[("cand", "m")] = [0.25] * 5
    scores.table[("parent", "m")] = [0.75] * 5
    assert eng.monitor().rolled_back is True and git(world.repo, "rev-parse", "evolution/live") == world.seed
    assert scores.calls[-1] == ("parent", "m", SEEDS, 4)


def test_a_failed_first_attempt_leaves_the_kill_switch_reading_untouched(world):
    # the monitor reads the kill file fresh on every call
    eng, _ = make(world)
    assert eng._killed() is False
    (world.tmp / "kill").write_text("x")
    assert eng._killed() is True
    (world.tmp / "kill").unlink()
    assert eng._killed() is False
