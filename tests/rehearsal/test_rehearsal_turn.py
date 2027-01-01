"""F10 builder tests: one rehearsal turn runs every stage against a fake local model server, and its receipts verify.

The full turn starts the Arena (sandbox-exec on macOS, for the loopback grant), so it takes about a minute. The model
is a fake Ollama on 127.0.0.1 that answers from the system text alone: "RIGHT" always answers correctly, "WRONG"
never does, and any other system text gets it wrong too.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tanishi.core_state import events
from tanishi.core_state.db import migrate, open_db
from tanishi.needs.heldout import folder_hash
from tanishi.publisher import receipt as fmt
from tanishi.publisher.verify import verify

REPO = Path(__file__).resolve().parents[2]
DIGEST = "ab" * 32
QUESTION = "What is six plus seven?"
GRADER = "f10_builder_test_grader"


class FakeOllama:
    def __init__(self):
        self.chats: list[dict] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"models": [{"name": "gemma3:4b", "model": "gemma3:4b", "digest": DIGEST}]}).encode()
                self._send(200 if self.path == "/api/tags" else 404, body)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                body = json.loads(raw)
                owner.chats.append({"path": self.path, **body})
                system = body["messages"][0]["content"]
                seed = body["options"]["seed"]
                right = "RIGHT" in system and seed >= 0
                text = "The answer is 13." if right else "The answer is 12."
                self._send(200, json.dumps({"message": {"role": "assistant", "content": text}, "done": True}).encode())

            def _send(self, status, body):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp: Path) -> Path:
    """A throwaway clone with `main` (holding the gate files) and a bare origin."""
    seed = tmp / "seed"
    for rel in fmt.GATE_PATHS:
        (seed / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / rel, seed / rel)
    (seed / "build").mkdir()
    (seed / "build" / "HELDOUT_COMMITMENTS.json").write_text('{\n  "commitments": {\n    "F00": {"source": "git"}\n  }\n}\n')
    (seed / "app.py").write_text("x = 1\n")
    _git(tmp, "init", "-q", "-b", "main", str(seed))
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "seed")
    _git(tmp, "clone", "-q", "--bare", str(seed), str(tmp / "origin.git"))
    _git(tmp, "clone", "-q", str(tmp / "origin.git"), str(tmp / "repo"))
    return tmp / "repo"


def _heldout(tmp: Path) -> Path:
    d = tmp / "heldout"
    (d / "tasks").mkdir(parents=True)
    (d / GRADER).mkdir()
    (d / GRADER / "__init__.py").write_text("")
    (d / GRADER / "grade.py").write_text(
        "import re\n\ndef last_number(task, output):\n"
        "    nums = re.findall(r'-?\\d+', output or '')\n"
        "    return (1.0, 'right') if nums and nums[-1] == '13' else (0.0, 'wrong')\n")
    (d / "tasks" / "q1.yaml").write_text(
        f"id: q1\nfamily: arith\ntier: heldout\nprompt: {json.dumps(QUESTION)}\n"
        f"verifier: {GRADER}.grade.last_number\ntimeout_s: 30\ntags: [test]\n")
    (d / "salt.txt").write_text(os.urandom(16).hex())
    return d


def _config(tmp: Path, name: str, system: str) -> Path:
    p = tmp / f"{name}.json"
    p.write_text(json.dumps({"name": name, "model": "gemma3:4b", "system": system,
                             "options": {"temperature": 0.7, "num_predict": 16}}))
    return p


@pytest.fixture
def turn_env(tmp_path, monkeypatch):
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_NOSYSTEM": "1"}.items():
        monkeypatch.setenv(k, v)
    repo = _repo(tmp_path)
    heldout = _heldout(tmp_path)
    for p in heldout.rglob("*"):
        p.chmod(0o555 if p.is_dir() else 0o444)
    heldout.chmod(0o555)
    need = tmp_path / "need.json"
    need.write_text(json.dumps({"title": "Add two small numbers", "criteria": ["The last number is the sum"]}))
    monkeypatch.setenv("PYTHONPATH", str(REPO))
    yield {"repo": repo, "heldout": heldout, "need": need, "tmp": tmp_path,
           "baseline": _config(tmp_path, "baseline", "plain: answer the question"),
           "help": _config(tmp_path, "help", "RIGHT: answer the question"),
           "hurt": _config(tmp_path, "hurt", "WRONG: be off by one")}
    for p in [heldout, *heldout.rglob("*")]:
        p.chmod(0o755 if p.is_dir() else 0o644)


def _run(env, *extra, url):
    cmd = [sys.executable, "-m", "tanishi.rehearsal", "run", "--repo", str(env["repo"]), "--need", str(env["need"]),
           "--heldout", str(env["heldout"]), "--baseline", str(env["baseline"]), *extra]
    return subprocess.run(cmd, cwd=env["tmp"], env={**os.environ, "OLLAMA_BASE_URL": url}, capture_output=True,
                          text=True, timeout=900, check=False)


def test_run_help_names_every_option():
    out = subprocess.run([sys.executable, "-m", "tanishi.rehearsal", "run", "--help"], capture_output=True, text=True,
                         check=True).stdout
    for opt in ("--repo", "--need", "--heldout", "--baseline", "--control", "--seeds", "--max-candidates", "--model"):
        assert opt in out


def test_a_turn_with_no_model_server_is_refused_before_anything_is_recorded(turn_env):
    before = _git(turn_env["repo"], "rev-parse", "HEAD")
    proc = _run(turn_env, url="http://127.0.0.1:9")
    assert proc.returncode == 2, proc.stderr
    assert _git(turn_env["repo"], "rev-parse", "HEAD") == before
    assert not list(events.iter_events("need_recorded"))


def test_too_few_seeds_are_refused(turn_env):
    with FakeOllama() as fake:
        proc = _run(turn_env, "--seeds", "1,2,3,4", url=fake.url)
    assert proc.returncode == 2
    assert not fake.chats


@pytest.mark.skipif(sys.platform != "darwin" or shutil.which("sandbox-exec") is None,
                    reason="a rehearsal turn needs sandbox-exec to confine the loopback grant (D38)")
def test_one_full_turn_runs_every_stage_and_its_receipts_verify(turn_env):
    env = turn_env
    with FakeOllama() as fake:
        proc = _run(env, "--control", str(env["help"]), "--control", str(env["hurt"]), "--seeds", "21,22,23,24,25",
                    url=fake.url)
    assert proc.returncode == 0, proc.stderr[-3000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert set(out) == {"turn_id", "need_id", "entry", "branch", "turn", "receipts"}
    assert "rehearsal" in out["branch"] and out["turn"] == f"rehearsal/{out['turn_id']}/turn.json"

    # The events: the need (labelled), the gate before any judging, six stages in order, a chain that verifies.
    kinds = [(e.kind, e.payload) for e in events.iter_events()]
    needs = [p for k, p in kinds if k == "need_recorded"]
    assert len(needs) == 1 and needs[0]["kind"] == "rehearsal" and needs[0]["need_id"] == out["need_id"]
    order = [k for k, _ in kinds]
    assert order.index("need_build_started") < order.index("judge_attempt")
    stages = [p["stage"] for k, p in kinds if k == "rehearsal_stage"]
    assert stages == ["need", "exam", "build", "judge", "receipt", "publish"]
    assert order.index("rehearsal_stage") > order.index("need_recorded")
    last_decision = max(i for i, k in enumerate(order) if k == "judge_decision")
    assert next(i for i, (k, p) in enumerate(kinds) if k == "rehearsal_stage" and p["stage"] == "publish") > last_decision
    conn = open_db()
    try:
        migrate(conn)
        assert events.verify_chain(conn)[0]
    finally:
        conn.close()

    # A fresh clone of the pushed branch: the turn record, verdicts, transcript and verify.
    clone = env["tmp"] / "fresh"
    _git(env["tmp"], "clone", "-q", "-b", out["branch"], str(env["tmp"] / "origin.git"), str(clone))
    turn = json.loads((clone / out["turn"]).read_text())
    assert turn["kind"] == "rehearsal" and turn["cost_usd"] == 0 and turn["seeds"] == [21, 22, 23, 24, 25]
    assert [s["stage"] for s in turn["stages"]] == ["need", "exam", "build", "judge", "receipt", "publish"]
    decisions = [(a["control"], a["decision"]) for a in turn["attempts"]]
    assert decisions == [(False, "rejected"), (True, "accepted"), (True, "rejected")]
    assert turn["model"] == {"name": "gemma3:4b", "digest": f"sha256:{DIGEST}"}
    for rel in out["receipts"]:
        res = verify(rel, repo=clone, base="origin/main")
        assert res.ok, (rel, res.problems)
        r = json.loads((clone / rel).read_text())
        assert r["kind"] == "rehearsal" and r["rehearsal"]["turn_id"] == out["turn_id"]

    rows = [json.loads(line) for line in (clone / turn["transcript"]).read_text().splitlines()]
    assert len(rows) == 3 * 2 * 5 == len(fake.chats)  # every request once, nothing asked twice
    assert all(c["path"] == "/api/chat" for c in fake.chats)
    for r in rows:
        assert r["prompt"] == QUESTION and r["options"]["seed"] == r["seed"]
        assert r["score"] == (1.0 if re.findall(r"\d+", r["reply"])[-1] == "13" else 0.0)
    heldout_copy = clone / turn["heldout"]
    assert folder_hash(heldout_copy) == turn["heldout_sha256"] == folder_hash(env["heldout"])
    commitments = json.loads(_git(clone, "show", "origin/main:build/HELDOUT_COMMITMENTS.json"))["commitments"]
    assert list(commitments) == [out["need_id"], "F00"]
    assert commitments[out["need_id"]] == {"source": "heldout-dir", "sha256": turn["heldout_sha256"]}
    for a in turn["attempts"]:
        tree = _git(clone, "ls-tree", "-r", "--name-only", a["candidate_commit"])
        assert "rehearsal/" + out["turn_id"] + "/heldout/" not in tree
        assert hashlib.sha256(_git(clone, "show", f"{a['candidate_commit']}:{turn['config_path']}").encode()
                              ).hexdigest() != hashlib.sha256(env["baseline"].read_bytes()).hexdigest()
    for subject in _git(clone, "log", "--format=%s", f"origin/main~1..{out['branch']}").splitlines():
        assert "rehearsal" in subject.lower()

    # D19 for rehearsals: after the accepted control only the turn's own record may follow. A code change may not.
    accepted = out["receipts"][1]
    (clone / "app.py").write_text("x = 2\n")
    _git(clone, "commit", "-q", "-am", "a code change after the accepted rehearsal candidate")
    res = verify(accepted, repo=clone, base="origin/main")
    assert not res.ok and any("after the accepted candidate" in p for p in res.problems)
    assert verify(out["receipts"][0], repo=clone, base="origin/main").ok  # a rejection may be followed by anything


def test_a_rehearsal_receipt_folder_is_recognised_only_in_its_own_shape():
    assert fmt.rehearsal_receipts_dir("rehearsal/t1/receipts/a.json") == "rehearsal/t1/receipts"
    assert fmt.rehearsal_receipts_dir("rehearsal/t1/receipts/x/a.json") == "rehearsal/t1/receipts"
    for p in ("receipts/a.json", "rehearsal/receipts/a.json", "rehearsal/t1/other/a.json",
              "rehearsal/../receipts/a.json", "rehearsal/t1/receipts/a.txt", "x/rehearsal/t1/receipts/a.json"):
        assert fmt.rehearsal_receipts_dir(p) is None, p
    assert fmt.is_receipt_path("receipts/F06/a.json")
    assert not fmt.is_receipt_path("rehearsal/t1/receipts/a.json")
    assert fmt.is_receipt_path("rehearsal/t1/receipts/a.json", "rehearsal/t1/receipts")
