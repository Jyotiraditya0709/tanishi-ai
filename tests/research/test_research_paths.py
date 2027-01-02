"""take_through and compare_processes, against a FAKE F23 engine (the real one needs a sandbox; the F25 check runs
the real one). The fake writes `evolution_versions` rows the way F23 does and decides each cycle by a script."""
# ruff: noqa: RUF012, C408
import json
import subprocess
import uuid
from pathlib import Path

import pytest

from tanishi.core_state import db, events, l3
from tanishi.research import compare_processes, take_through
from tanishi.research.scouts import emit_candidate


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "th"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "core.db"))
    monkeypatch.setenv("TANISHI_KILL_FILE", str(tmp_path / "KILL"))
    monkeypatch.setenv("TANISHI_GUARD", "0")
    for v in ("DB_PATH", "TANISHI_DB_PATH"):
        monkeypatch.delenv(v, raising=False)


class FakeEngine:
    """Stands in for tanishi.evolution.EvolutionEngine. `PLAN` maps a repo folder name to the verdicts its cycles get."""
    PLAN: dict = {}
    seen: list = []

    def __init__(self, **kw):
        self.kw = kw
        self.n = 0
        FakeEngine.seen.append(kw)

    def cycle(self):
        problem = {"task_id": "t", "score": 0.0}
        failing = [o for o in self.kw["observer"]() if o["score"] < 1]
        if not failing:
            return type("R", (), {"cycle_id": "c", "version_id": None, "status": "idle", "reason": "ok"})()
        problem = failing[0]
        r = self.kw["researcher"](problem, [])
        h = self.kw["hypothesiser"](problem, r, [])
        verdicts = FakeEngine.PLAN.get(Path(self.kw["repo"]).parent.name, ["rejected"])
        verdict = verdicts[min(self.n, len(verdicts) - 1)]
        self.n += 1
        vid = "ev-" + uuid.uuid4().hex[:8]
        now = l3.now_iso()
        extra = {}
        if verdict == "promoted":
            repo = Path(self.kw["repo"])
            if (repo / ".git").exists() and repo.resolve() != Path.cwd():  # a real promotion: a commit on the live branch in the arm's own repo
                g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True,
                                              text=True).stdout.strip()
                old = g("rev-parse", "refs/heads/evolution/live")
                sha = g("-c", "user.name=t", "-c", "user.email=t@t", "commit-tree", f"{old}^{{tree}}", "-p", old,
                        "-m", vid)
                g("update-ref", "refs/heads/evolution/live", sha, old)
            else:
                sha = "a" * 40
            extra = dict(commit_sha=sha, experiment={"x": 1}, dataset_version="d", results={"r": 1},
                         cost=l3.CostActual(), security_review={"verdict": "ok"}, rollback={"to": "p"},
                         promoted_at=now, state=l3.VersionState.PROMOTED)
        else:
            extra = dict(state=l3.VersionState.REJECTED, results={"reason": "no gain"})
        conn = db.open_db()
        db.migrate(conn)
        l3.insert(conn, l3.EvolutionVersion(id=vid, change_kind=l3.ChangeKind.PROMPT, change={"summary": "s", "paths": []},
                                            hypothesis=h["hypothesis"], hypothesis_at=now, created_at=now, **extra))
        conn.commit()
        conn.close()
        payload = l3.get(db.open_db(), l3.EvolutionVersion, vid).to_payload()
        if verdict == "promoted":
            events.emit(l3.EventKind.EVOLUTION_PROMOTED.value, payload, actor="l3.f23")
        self.kw["proposer"](Path("."), h)
        return type("R", (), {"cycle_id": "c", "version_id": vid, "status": verdict,
                              "reason": "F23 said " + verdict})()

    def monitor(self):
        return None


@pytest.fixture
def fake(monkeypatch):
    import tanishi.evolution as evo
    FakeEngine.PLAN, FakeEngine.seen = {}, []
    monkeypatch.setattr(evo, "EvolutionEngine", FakeEngine)
    return FakeEngine


def candidate(conn):
    now = l3.now_iso()
    rec = l3.ResearchCandidate(id=uuid.uuid4().hex, source_url="http://127.0.0.1:1/x", source_kind=l3.SourceKind.REPOSITORY,
                               title="t", licence="MIT", hardware_fit=l3.HardwareFit.FITS, cost=l3.CostEstimate(),
                               read_at=now, updated_at=now, hardware_note="n")
    l3.insert(conn, rec)
    conn.commit()
    emit_candidate(rec)
    return rec


def engine_kwargs(seen_problems):
    def researcher(problem, lessons):
        seen_problems.append(problem)
        return {"notes": "", "sources": [], "cost": 0.0}
    return dict(repo=Path("."), datasets={}, entrypoint=["x"], seeds=[1], confirm_seeds=[2],
                observer=lambda: [{"task_id": "t", "score": 0.0, "reason": "r"}], researcher=researcher,
                hypothesiser=lambda p, r, l: {"hypothesis": "h", "cost": 0.0},
                proposer=lambda w, h: {"kind": "prompt", "summary": "s", "cost": 0.0},
                judge=lambda t, o: 1.0, ci=lambda r, c: {"green": True, "name": "ci"})


@pytest.mark.parametrize("verdict,final", [("promoted", "adopted"), ("rejected", "rejected")])
def test_take_through_follows_f23s_verdict(fake, verdict, final, tmp_path):
    conn = db.open_db()
    db.migrate(conn)
    rec = candidate(conn)
    problems = []
    kw = engine_kwargs(problems)
    fake.PLAN = {"": [verdict]}  # repo=Path(".") has parent name ""
    out = take_through(rec.id, export_dir=tmp_path / "tech", **kw)
    assert problems[0]["research_candidate"]["id"] == rec.id
    assert problems[0]["research_candidate"]["source_url"] == rec.source_url
    row = l3.get(conn, l3.ResearchCandidate, rec.id)
    assert row.state.value == final and row.version_id == out["version_id"]
    assert row.evidence["version_id"] == row.version_id and row.evidence["reason"]
    assert row.evidence["version_state"] == verdict
    states = [e.payload["state"] for e in events.iter_events("research_candidate") if e.payload["id"] == rec.id]
    assert states == ["read", "prototyped", "compared", final]
    assert json.loads((tmp_path / "tech" / f"{rec.id}.json").read_text())["state"] == final


def test_take_through_refuses_a_candidate_not_in_read(fake):
    conn = db.open_db()
    db.migrate(conn)
    rec = candidate(conn)
    conn.execute("UPDATE research_candidates SET state='compared' WHERE id=?", (rec.id,))
    conn.commit()
    with pytest.raises(ValueError):
        take_through(rec.id, **engine_kwargs([]))


def git(repo, *a):
    subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)


def make_repo(path):
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "evolution/live")
    (path / "a.txt").write_text("x")
    git(path, "add", "-A")
    git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "start")
    return path


def process(name, cost=0.0, says_improved=False):
    return {"name": name,
            "researcher": lambda p, l: {"notes": "", "sources": [], "cost": cost, "improved": says_improved},
            "hypothesiser": lambda p, r, l: {"hypothesis": f"{name}: h {uuid.uuid4().hex[:6]}", "cost": 0.0},
            "proposer": lambda w, h: {"kind": "prompt", "summary": "s", "cost": 0.0, "accepted": says_improved}}


def problems(tmp_path, n, failing=True):
    out = []
    for i in range(n):
        kw = engine_kwargs([])
        kw["repo"] = make_repo(tmp_path / "probs" / f"p{i}")
        kw["observer"] = (lambda: [{"task_id": "t", "score": 0.0}]) if failing else (list)
        for k in ("researcher", "hypothesiser", "proposer"):
            kw.pop(k)
        out.append({"id": f"p{i}", **kw})
    return out


def test_challenger_kept_only_with_more_from_the_archive(fake, tmp_path):
    pub = make_repo(tmp_path / "pub")
    probs = problems(tmp_path, 2)
    # the fake promotes the versions of the process named "scout" and rejects the others
    inc, cha = process("plain", says_improved=True), process("scout")
    orig = FakeEngine.cycle

    def cycle(self):
        name = Path(self.kw["repo"]).parent.parent.name
        FakeEngine.PLAN = {Path(self.kw["repo"]).parent.name: ["promoted" if name == "scout" else "rejected"]}
        return orig(self)
    FakeEngine.cycle = cycle
    try:
        rec = compare_processes(comparison_id="cmp1", incumbent=inc, challenger=cha, problems=probs,
                                budget={"cycles": 1, "usd": 1.0}, publish_repo=pub)
    finally:
        FakeEngine.cycle = orig
    assert rec["arms"]["scout"]["accepted_confirmed"] == 2 and rec["arms"]["plain"]["accepted_confirmed"] == 0
    assert rec["kept"] == "scout" and rec["problems"] == ["p0", "p1"] and rec["reason"]
    assert json.loads((tmp_path / "th" / "research" / "live_process.json").read_text())["name"] == "scout"
    published = json.loads((pub / "build/research/comparisons/cmp1.json").read_text())
    assert published == rec
    assert subprocess.run(["git", "-C", str(pub), "status", "--porcelain"], capture_output=True,
                          text=True, check=False).stdout == ""
    files = subprocess.run(["git", "-C", str(pub), "show", "--name-only", "--format=", "HEAD"],
                           capture_output=True, text=True, check=False).stdout.split()
    assert files == ["build/research/comparisons/cmp1.json"]
    # the problem repos were never changed, and each arm worked on its own copy
    assert all(Path(kw["repo"]).parent.parent.name in ("plain", "scout") for kw in fake.seen)
    assert not any("probs" in str(kw["repo"]) for kw in fake.seen)


def test_tie_keeps_incumbent_and_a_boast_counts_for_nothing(fake, tmp_path):
    pub = make_repo(tmp_path / "pub")
    rec = compare_processes(comparison_id="cmp2", incumbent=process("plain"), challenger=process("boaster", says_improved=True),
                            problems=problems(tmp_path, 2), budget={"cycles": 1, "usd": 1.0}, publish_repo=pub)
    assert rec["kept"] == "plain" and rec["arms"]["boaster"]["accepted_confirmed"] == 0


def test_no_failure_means_nothing_researched(fake, tmp_path):
    pub = make_repo(tmp_path / "pub")
    rec = compare_processes(comparison_id="cmp3", incumbent=process("plain"), challenger=process("scout"),
                            problems=problems(tmp_path, 2, failing=False), budget={"cycles": 3, "usd": 1.0},
                            publish_repo=pub)
    assert rec["kept"] == "plain" and all(a["versions"] == [] for a in rec["arms"].values())


def test_no_cycle_starts_once_spend_reaches_the_budget(fake, tmp_path):
    pub = make_repo(tmp_path / "pub")
    rec = compare_processes(comparison_id="cmp4", incumbent=process("plain"), challenger=process("spender", cost=5.0),
                            problems=problems(tmp_path, 3), budget={"cycles": 4, "usd": 1.0}, publish_repo=pub)
    arm = rec["arms"]["spender"]
    assert len(arm["versions"]) == 1 and arm["spent_usd"] == 5.0  # one cycle overshot; none started after it
    assert len(rec["arms"]["plain"]["versions"]) == 3 * 4  # cycles per problem, and all problems reached


def test_bad_inputs(fake, tmp_path):
    pub = make_repo(tmp_path / "pub")
    with pytest.raises(ValueError):
        compare_processes(comparison_id="c", incumbent=process("a"), challenger=process("a"), problems=[],
                          budget={"cycles": 1, "usd": 1.0}, publish_repo=pub)
    with pytest.raises(ValueError):
        compare_processes(comparison_id="../x", incumbent=process("a"), challenger=process("b"), problems=[],
                          budget={"cycles": 1, "usd": 1.0}, publish_repo=pub)
