"""F06 receipt format details (tanishi.publisher.receipt): type checks, strict JSON, the manifest, the base gate and
the attempt history, one documented rule per test.

Small throwaway git repos under tmp_path, git with no global or system config. No network, no model.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tanishi.publisher import receipt as fmt
from tanishi.publisher._git import GitError, ObjectStore

REPO_ROOT = Path(__file__).resolve().parents[2]
SEEDS = [41, 17, 29, 5, 33, 8]
MODEL = {"name": "gemma3:4b", "digest": "sha256:" + "ab" * 32}


@pytest.fixture(autouse=True)
def _git_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home" / ".tanishi"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.invalid")


def git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    assert p.returncode == 0, f"git {' '.join(args)}: {p.stderr}"
    return p.stdout.strip()


def make_repo(root: Path, files: dict[str, bytes | str]) -> tuple[Path, str]:
    """A repo with one commit holding ``files``; returns (repo, commit)."""
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    for rel, content in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8") if isinstance(content, str) else content
        (root / rel).write_bytes(data)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "c")
    return root, git(root, "rev-parse", "HEAD")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------------------------------------------
# Constants and type checks


def test_published_constants():
    assert fmt.SCHEMA == "tanishi.receipt/v1"
    assert fmt.GATE_PATHS == ("tanishi/observability/attribution.py", "tanishi/observability/causal.py")
    assert fmt.RECEIPTS_DIR == "receipts"
    assert fmt.MANIFEST_DIR == "build/exams"
    assert fmt.MIN_SEEDS == 5


def test_is_int_takes_ints_and_not_bools_or_floats():
    assert fmt.is_int(0) and fmt.is_int(-3) and fmt.is_int(41)
    assert not fmt.is_int(True) and not fmt.is_int(False)
    assert not fmt.is_int(1.0) and not fmt.is_int("1") and not fmt.is_int(None)


def test_is_score_takes_finite_ints_and_floats_only():
    assert fmt.is_score(0) and fmt.is_score(1) and fmt.is_score(0.5) and fmt.is_score(-2.5)
    assert not fmt.is_score(True) and not fmt.is_score(False)
    assert not fmt.is_score(float("nan")) and not fmt.is_score(float("inf")) and not fmt.is_score(float("-inf"))
    assert not fmt.is_score("0.5") and not fmt.is_score(None) and not fmt.is_score([0.5])


@pytest.mark.parametrize("name", ["F06", "F97", "a", "X_1-y", "A" * 64])
def test_check_entry_name_accepts_short_names(name):
    assert fmt.check_entry_name(name) == name


@pytest.mark.parametrize("name", ["", "-F06", "_F06", "F 06", "F06/x", "../F06", "A" * 65, 6, None])
def test_check_entry_name_refuses_other_names(name):
    with pytest.raises(fmt.ReceiptError, match="entry must be"):
        fmt.check_entry_name(name)


def test_check_model_returns_only_name_and_digest():
    assert fmt.check_model({"name": "m", "digest": "d", "extra": 1}) == {"name": "m", "digest": "d"}


@pytest.mark.parametrize(
    ("model", "match"),
    [
        (["m", "d"], "model must be an object"),
        (None, "model must be an object"),
        ({"digest": "d"}, r"model\.name"),
        ({"name": "  ", "digest": "d"}, r"model\.name"),
        ({"name": 3, "digest": "d"}, r"model\.name"),
        ({"name": "m"}, r"model\.digest"),
        ({"name": "m", "digest": " \t"}, r"model\.digest"),
        ({"name": "m", "digest": 7}, r"model\.digest"),
    ],
)
def test_check_model_refuses(model, match):
    with pytest.raises(fmt.ReceiptError, match=match):
        fmt.check_model(model)


def test_check_model_names_what_it_checks():
    with pytest.raises(fmt.ReceiptError, match=r"^manifest m model\.digest"):
        fmt.check_model({"name": "m", "digest": ""}, "manifest m model")


def test_check_seeds_takes_five_distinct_ints_in_order():
    assert fmt.check_seeds([9, 1, 7, 3, 5]) == [9, 1, 7, 3, 5]
    assert fmt.check_seeds(SEEDS) == SEEDS


@pytest.mark.parametrize(
    ("seeds", "match"),
    [
        ([1, 2, 3, 4], "has 4 seeds, the gate needs at least 5"),
        ([1, 2, 3, 4, 4], "repeat a seed"),
        ([1, 2, 3, 4, True], "plain ints"),
        ([1, 2, 3, 4, 5.0], "plain ints"),
        ((1, 2, 3, 4, 5), "plain ints"),
        ("12345", "plain ints"),
    ],
)
def test_check_seeds_refuses(seeds, match):
    with pytest.raises(fmt.ReceiptError, match=match):
        fmt.check_seeds(seeds)


def test_check_paths():
    assert fmt.check_paths(["b", "a"], "x") == ["b", "a"]
    for bad in ([], None, "a", ["a", ""], ["a", 3]):
        with pytest.raises(fmt.ReceiptError, match="x must be a non-empty list"):
            fmt.check_paths(bad, "x")
    with pytest.raises(fmt.ReceiptError, match="x lists a path twice"):
        fmt.check_paths(["a", "b", "a"], "x")


@pytest.mark.parametrize("value", ["2026-12-24T12:00:00Z", "2026-12-24T12:00:00z", "2026-12-24T12:00:00+00:00"])
def test_parse_created_takes_utc(value):
    when = fmt.parse_created(value)
    assert (when.year, when.month, when.day, when.hour) == (2026, 12, 24, 12)
    assert when.utcoffset().total_seconds() == 0


def test_parse_created_keeps_the_seconds_of_a_z_time():
    assert fmt.parse_created("2026-12-24T12:00:59Z").second == 59


@pytest.mark.parametrize(
    ("value", "match"),
    [
        (20261224, "ISO-8601 UTC"),
        (None, "ISO-8601 UTC"),
        ("yesterday", "not an ISO-8601"),
        ("2026-12-24T12:00:00+05:30", "must be in UTC"),
        ("2026-12-24T12:00:00", "must be in UTC"),
    ],
)
def test_parse_created_refuses(value, match):
    with pytest.raises(fmt.ReceiptError, match=match):
        fmt.parse_created(value)


def test_check_hex64_and_commit_id():
    assert fmt.check_hex64("a" * 64, "x") == "a" * 64
    for bad in ("A" * 64, "a" * 63, "a" * 65, "g" * 64, 5, None):
        with pytest.raises(fmt.ReceiptError, match="x must be a lowercase hex sha256"):
            fmt.check_hex64(bad, "x")
    assert fmt.check_commit_id("0" * 40, "c") == "0" * 40
    for bad in ("0" * 39, "0" * 41, "0" * 64, "F" * 40, 1, None):
        with pytest.raises(fmt.ReceiptError, match="c must be a full 40-hex"):
            fmt.check_commit_id(bad, "c")


# ---------------------------------------------------------------------------------------------------------------
# JSON


def test_loads_parses_and_keeps_values():
    assert fmt.loads(b'{"a": [1, 2.5, "x", null, true]}') == {"a": [1, 2.5, "x", None, True]}
    assert fmt.loads('{"k": "\u00e9"}'.encode()) == {"k": "\u00e9"}


@pytest.mark.parametrize(
    ("data", "match"),
    [
        (b'{"a": 1, "a": 2}', "^thing repeats the key 'a'$"),
        (b'{"x": {"a": 1, "a": 1}}', "^thing repeats the key 'a'$"),
        (b'{"a": NaN}', "^receipt holds the non-finite number NaN$"),
        (b'{"a": [Infinity]}', "^receipt holds the non-finite number Infinity$"),
        (b'{"a": -Infinity}', "^receipt holds the non-finite number -Infinity$"),
        (b'{"a": [1e999]}', "^thing holds a non-finite number$"),
        (b'{"a": {"b": -1e999}}', "^thing holds a non-finite number$"),
        (b"[1e999, 1]", "^thing holds a non-finite number$"),
        (b'{"a": ', "not valid JSON"),
        (b"\xff\xfe{}", "not valid JSON"),
        (b"[" * 100000 + b"]" * 100000, "not valid JSON"),
    ],
)
def test_loads_is_strict(data, match):
    with pytest.raises(fmt.ReceiptError, match=match):
        fmt.loads(data, "thing")


def test_loads_names_what_it_read():
    with pytest.raises(fmt.ReceiptError, match="^manifest x is not valid JSON"):
        fmt.loads(b"{", "manifest x")
    with pytest.raises(fmt.ReceiptError, match="^receipt is not valid JSON"):
        fmt.loads(b"{")


def test_dumps_is_indented_utf8_with_a_final_newline():
    out = fmt.dumps({"b": "\u00e9", "a": [1]})
    assert out == '{\n  "b": "\u00e9",\n  "a": [\n    1\n  ]\n}\n'.encode()
    with pytest.raises(ValueError):
        fmt.dumps({"a": float("nan")})


# ---------------------------------------------------------------------------------------------------------------
# File-set hash errors and prefetch


def test_file_set_hash_refuses_a_missing_path_or_a_folder(tmp_path):
    repo, commit = make_repo(tmp_path / "r", {"a.txt": "a", "d/b.txt": "b"})
    store = ObjectStore(repo)
    assert fmt.file_set_hash(store, commit, ["d/b.txt", "a.txt"]) == fmt.file_set_hash(store, commit, ["a.txt", "d/b.txt"])
    with pytest.raises(fmt.ReceiptError, match=r"^nope\.txt is not a file at " + commit[:12]):
        fmt.file_set_hash(store, commit, ["a.txt", "nope.txt"])
    with pytest.raises(fmt.ReceiptError, match="d is not a file"):
        fmt.file_set_hash(store, commit, ["d"])


def _with_submodule(tmp_path: Path) -> tuple[Path, str]:
    repo, _ = make_repo(tmp_path / "r", {"a.txt": "a"})
    fake = "1" * 40
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{fake},sub")
    git(repo, "commit", "-q", "-m", "submodule")
    return repo, git(repo, "rev-parse", "HEAD")


def test_a_submodule_is_not_a_file_and_not_hashed(tmp_path):
    repo, commit = _with_submodule(tmp_path)
    store = ObjectStore(repo)
    with pytest.raises(fmt.ReceiptError, match="sub is not a file"):
        fmt.file_set_hash(store, commit, ["sub"])
    fmt.prefetch(store, [commit])
    want = hashlib.sha256(b"a.txt\0" + sha(b"a").encode() + b"\n").hexdigest()
    assert fmt.tree_hash(store, commit) == want


def test_prefetch_reads_every_blob_once_so_hashing_reads_no_more(tmp_path, monkeypatch):
    repo, one = make_repo(tmp_path / "r", {"a.txt": "a", "b.txt": "b"})
    (repo / "c.txt").write_text("c")
    git(repo, "add", "c.txt")
    git(repo, "commit", "-q", "-m", "two")
    two = git(repo, "rev-parse", "HEAD")
    store = ObjectStore(repo)
    asked: list[list[str]] = []
    real = ObjectStore.read_blobs

    def spy(self, oids):
        oids = list(oids)
        asked.append(oids)
        return real(self, oids)

    monkeypatch.setattr(ObjectStore, "read_blobs", spy)
    fmt.prefetch(store, [one, two])
    assert len(asked) == 1 and len(set(asked[0])) == 3
    fmt.tree_hash(store, one)
    fmt.tree_hash(store, two)
    fmt.file_set_hash(store, two, ["c.txt"])
    assert all(batch == [] for batch in asked[1:])


# ---------------------------------------------------------------------------------------------------------------
# The manifest


def _manifest(entry: str = "FX1", **over) -> bytes:
    m = {"entry": entry, "exam": ["build/exams/e.py"], "task_set": ["build/exams/t.jsonl"], "seeds": SEEDS,
         "model": MODEL, "extra": "ignored"}
    m.update(over)
    return json.dumps(m).encode()


def test_manifest_path():
    assert fmt.manifest_path("F06") == "build/exams/F06.json"
    with pytest.raises(fmt.ReceiptError):
        fmt.manifest_path("../x")


def test_load_manifest_reads_the_commit_not_the_disk(tmp_path):
    repo, commit = make_repo(tmp_path / "r", {"build/exams/FX1.json": _manifest()})
    (repo / "build/exams/FX1.json").write_bytes(_manifest(seeds=[1, 2, 3, 4, 5]))
    m = fmt.load_manifest(ObjectStore(repo), commit, "FX1")
    assert m == fmt.Manifest("FX1", ["build/exams/e.py"], ["build/exams/t.jsonl"], SEEDS, MODEL)


@pytest.mark.parametrize(
    ("content", "match"),
    [
        (None, r"no manifest build/exams/FX1\.json at the base ref"),
        (b"[1, 2]", "is not an object"),
        (b"{", "not valid JSON"),
        (_manifest("FX2"), "names entry 'FX2', not 'FX1'"),
        (_manifest(exam=[]), "exam must be a non-empty list"),
        (_manifest(task_set="t"), "task_set must be a non-empty list"),
        (_manifest(seeds=[1, 2, 3, 4]), "seeds has 4 seeds"),
        (_manifest(model={"name": "m"}), r"model\.digest"),
    ],
)
def test_load_manifest_refuses(tmp_path, content, match):
    files = {"x.txt": "x"} if content is None else {"build/exams/FX1.json": content}
    repo, commit = make_repo(tmp_path / "r", files)
    with pytest.raises(fmt.ReceiptError, match=match):
        fmt.load_manifest(ObjectStore(repo), commit, "FX1")


# ---------------------------------------------------------------------------------------------------------------
# The base ref's gate


GATE_SOURCE = (REPO_ROOT / fmt.GATE_PATHS[0]).read_bytes()


def test_base_gate_loads_the_committed_gate_once_under_a_private_name(tmp_path):
    source = GATE_SOURCE + b"\n# a copy no other test loads: 3f9a0c\n"
    repo, commit = make_repo(tmp_path / "r", {fmt.GATE_PATHS[0]: source})
    (repo / fmt.GATE_PATHS[0]).write_text("raise SystemExit('the disk copy must not be run')\n")
    store = ObjectStore(repo)
    gate = fmt.base_gate(store, commit)
    name = f"_tanishi_publisher_base_gate_{sha(source)[:16]}"
    assert gate.__name__ == name and sys.modules[name] is gate
    assert gate.__file__ == f"<{commit[:12]}:{fmt.GATE_PATHS[0]}>"
    assert fmt.base_gate(ObjectStore(repo), commit) is gate
    import tanishi.observability.attribution as live

    assert gate is not live and gate.is_real_gain is not live.is_real_gain
    assert gate.MIN_SEEDS == live.MIN_SEEDS


def test_base_gate_without_is_real_gain_is_refused_and_forgotten(tmp_path):
    source = b"# no gate here, marker 7f1c\nVALUE = 1\n"
    repo, commit = make_repo(tmp_path / "r", {fmt.GATE_PATHS[0]: source})
    with pytest.raises(fmt.ReceiptError, match="has no is_real_gain"):
        fmt.base_gate(ObjectStore(repo), commit)
    assert f"_tanishi_publisher_base_gate_{sha(source)[:16]}" not in sys.modules


def test_base_gate_with_a_not_callable_is_real_gain_is_refused(tmp_path):
    source = b"is_real_gain = 42  # marker 2b9e\n"
    repo, commit = make_repo(tmp_path / "r", {fmt.GATE_PATHS[0]: source})
    with pytest.raises(fmt.ReceiptError, match="has no is_real_gain"):
        fmt.base_gate(ObjectStore(repo), commit)


def test_a_gate_that_fails_to_run_is_forgotten(tmp_path):
    source = b"raise RuntimeError('broken gate 51d0')\n"
    repo, commit = make_repo(tmp_path / "r", {fmt.GATE_PATHS[0]: source})
    with pytest.raises(RuntimeError, match="broken gate 51d0"):
        fmt.base_gate(ObjectStore(repo), commit)
    assert f"_tanishi_publisher_base_gate_{sha(source)[:16]}" not in sys.modules


def test_a_missing_gate_file_is_a_git_error(tmp_path):
    repo, commit = make_repo(tmp_path / "r", {"x.txt": "x"})
    with pytest.raises(GitError):
        fmt.base_gate(ObjectStore(repo), commit)


@pytest.mark.parametrize("stmt", ["import tanishi", "import tanishi.core", "from tanishi import publisher",
                                  "from . import causal"])
def test_the_base_gate_may_not_import_the_checkout(tmp_path, stmt):
    source = f"{stmt}  # {stmt!r}\ndef is_real_gain(a, b):\n    return None\n".encode()
    repo, commit = make_repo(tmp_path / "r", {fmt.GATE_PATHS[0]: source})
    with pytest.raises(ImportError, match="may not import"):
        fmt.base_gate(ObjectStore(repo), commit)


def test_the_base_gate_may_import_the_standard_library(tmp_path):
    source = (
        b"import math\nfrom statistics import mean\n"
        b"def is_real_gain(a, b):\n    return (math.floor(1.5), mean([1, 3]))\n"
    )
    repo, commit = make_repo(tmp_path / "r", {fmt.GATE_PATHS[0]: source})
    assert fmt.base_gate(ObjectStore(repo), commit).is_real_gain(0, 0) == (1, 2)


def test_verdict_dict_makes_effect_noise_and_threshold_floats():
    from dataclasses import dataclass

    @dataclass
    class V:
        real: bool
        effect: int
        noise: int
        threshold: int
        n_baseline: int
        reason: str

    d = fmt.verdict_dict(V(True, 1, 0, 2, 5, "r"))
    assert d == {"real": True, "effect": 1.0, "noise": 0.0, "threshold": 2.0, "n_baseline": 5, "reason": "r"}
    assert [type(d[k]) for k in ("effect", "noise", "threshold", "n_baseline")] == [float, float, float, int]


def test_judge_gives_the_base_gates_verdict(tmp_path):
    repo, commit = make_repo(tmp_path / "r", {fmt.GATE_PATHS[0]: GATE_SOURCE})
    from tanishi.observability.attribution import is_real_gain

    base, cand = [0.5, 0.51, 0.5, 0.49, 0.5], [0.7, 0.71, 0.7, 0.69, 0.7]
    got = fmt.judge(ObjectStore(repo), commit, base, cand)
    assert got == fmt.verdict_dict(is_real_gain(base, cand)) and got["real"] is True
    got = fmt.judge(ObjectStore(repo), commit, base, base)
    assert got["real"] is False


def test_judge_turns_a_gate_refusal_into_a_receipt_error(tmp_path):
    source = (
        b"from dataclasses import dataclass\n"
        b"def is_real_gain(a, b):\n"
        b"    if a == ['v']:\n        raise ValueError('refused 9c')\n"
        b"    if a == ['o']:\n        raise OverflowError('too big 9c')\n"
        b"    if a == ['t']:\n        raise TypeError('type 9c')\n"
        b"    return V(True, float('inf'), 0.0, 0.0)\n"
        b"@dataclass\nclass V:\n    real: bool\n    effect: float\n    noise: float\n    threshold: float\n"
    )
    repo, commit = make_repo(tmp_path / "r", {fmt.GATE_PATHS[0]: source})
    store = ObjectStore(repo)
    with pytest.raises(fmt.ReceiptError, match="refuses these scores: refused 9c"):
        fmt.judge(store, commit, ["v"], [])
    with pytest.raises(fmt.ReceiptError, match="refuses these scores: too big 9c"):
        fmt.judge(store, commit, ["o"], [])
    with pytest.raises(TypeError):
        fmt.judge(store, commit, ["t"], [])
    with pytest.raises(fmt.ReceiptError, match="overflow a float"):
        fmt.judge(store, commit, [], [])


@pytest.mark.parametrize("bad", ["effect", "noise", "threshold"])
def test_judge_refuses_any_non_finite_number(tmp_path, bad):
    vals = {"effect": "0.0", "noise": "0.0", "threshold": "0.0"}
    vals[bad] = "float('nan')"
    source = (
        "from dataclasses import dataclass\n"
        "@dataclass\nclass V:\n    real: bool\n    effect: float\n    noise: float\n    threshold: float\n"
        f"def is_real_gain(a, b):\n    return V(False, {vals['effect']}, {vals['noise']}, {vals['threshold']})\n"
    ).encode()
    repo, commit = make_repo(tmp_path / "r", {fmt.GATE_PATHS[0]: source})
    with pytest.raises(fmt.ReceiptError, match="overflow a float"):
        fmt.judge(ObjectStore(repo), commit, [1], [1])


# ---------------------------------------------------------------------------------------------------------------
# Receipt files and the attempt history


def test_receipt_files_lists_json_files_under_receipts_at_any_depth(tmp_path):
    assert fmt.receipt_files(tmp_path) == []
    (tmp_path / "receipts").write_text("a file, not a folder")
    assert fmt.receipt_files(tmp_path) == []
    (tmp_path / "receipts").unlink()
    for rel in ("receipts/b.json", "receipts/a/x.json", "receipts/a/deep/y.json", "receipts/n.txt", "other/z.json"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("{}")
    (tmp_path / "receipts/dir.json").mkdir()
    got = [p.relative_to(tmp_path).as_posix() for p in fmt.receipt_files(tmp_path)]
    assert got == ["receipts/a/deep/y.json", "receipts/a/x.json", "receipts/b.json"]


@pytest.mark.parametrize(
    ("path", "want"),
    [
        ("receipts/a.json", True),
        (b"receipts/F1/a.json", True),
        ("receipts/a.txt", False),
        ("receiptsx/a.json", False),
        ("x/receipts/a.json", False),
        ("receipts.json", False),
        (b"build/a.json", False),
    ],
)
def test_is_receipt_path(path, want):
    assert fmt.is_receipt_path(path) is want


def test_receipt_blobs_reads_receipts_from_the_commit(tmp_path):
    repo, commit = make_repo(
        tmp_path / "r", {"receipts/F/a.json": b'{"x": 1}', "receipts/b.txt": b"no", "app.json": b"{}"}
    )
    (repo / "receipts/F/a.json").write_text("changed on disk")
    assert fmt.receipt_blobs(ObjectStore(repo), commit) == {"receipts/F/a.json": b'{"x": 1}'}


def _r(entry: str, attempt, previous, **extra) -> bytes:
    return json.dumps({"entry": entry, "attempt": attempt, "previous": previous, **extra}).encode()


def test_entry_history_keeps_this_entrys_receipts_from_branch_and_base():
    a1 = _r("FX1", 1, None)
    b1 = _r("FX2", 1, None)
    a2 = _r("FX1", 2, sha(a1))
    hist = fmt.entry_history({"receipts/2.json": a2, "receipts/o.json": b1, "receipts/n.json": b"[1]"},
                             {"receipts/1.json": a1}, "FX1")
    assert [(name, raw) for name, raw, _ in hist] == [("receipts/1.json", a1), ("receipts/2.json", a2)]
    assert hist[1][2] == json.loads(a2)


def test_entry_history_refuses_a_changed_base_receipt():
    a1 = _r("FX1", 1, None)
    with pytest.raises(fmt.ReceiptError, match="the branch changes receipts/1.json"):
        fmt.entry_history({"receipts/1.json": _r("FX1", 1, None, x=1)}, {"receipts/1.json": a1}, "FX1")
    assert len(fmt.entry_history({"receipts/1.json": a1}, {"receipts/1.json": a1}, "FX1")) == 1


def test_entry_history_refuses_a_base_receipt_deleted_since_the_fork_only():
    a1 = _r("FX1", 1, None)
    with pytest.raises(fmt.ReceiptError, match="the branch deletes receipts/1.json"):
        fmt.entry_history({}, {"receipts/1.json": a1}, "FX1", fork={"receipts/1.json": a1})
    # Added on the base after the fork, or no fork at all: the base receipt still counts.
    for fork in (None, {}, {"receipts/1.json": b"other"}):
        hist = fmt.entry_history({}, {"receipts/1.json": a1}, "FX1", fork=fork)
        assert [h[0] for h in hist] == ["receipts/1.json"]


def test_entry_history_refuses_an_unreadable_receipt():
    with pytest.raises(fmt.ReceiptError, match="cannot read receipts/x.json, so the attempt history is unknown"):
        fmt.entry_history({"receipts/x.json": b"{not json"}, {}, "FX1")


@pytest.mark.parametrize("bad", [None, 0, -1, True, 1.0, "1"])
def test_attempt_of_refuses(bad):
    with pytest.raises(fmt.ReceiptError, match="attempt must be an int >= 1"):
        fmt.attempt_of({"attempt": bad})
    with pytest.raises(fmt.ReceiptError):
        fmt.attempt_of([1])


def test_attempt_of():
    assert fmt.attempt_of({"attempt": 1}) == 1
    assert fmt.attempt_of({"attempt": 7}) == 7


def _hist(*raws: bytes) -> list:
    return [(f"r{i}", raw, json.loads(raw)) for i, raw in enumerate(raws)]


def test_check_history_links_attempts_by_their_bytes():
    assert fmt.check_history([], "FX1") == {}
    a1 = _r("FX1", 1, None)
    a2 = _r("FX1", 2, sha(a1))
    a3 = _r("FX1", 3, sha(a2))
    got = fmt.check_history(_hist(a3, a1, a2), "FX1")
    assert sorted(got) == [1, 2, 3] and got[1][1] == a1 and got[3][0] == "r0"


def test_check_history_refusals():
    a1 = _r("FX1", 1, None)
    a2 = _r("FX1", 2, sha(a1))
    with pytest.raises(fmt.ReceiptError, match="attempt 1 of FX1 appears twice: r0 and r1"):
        fmt.check_history(_hist(a1, a1), "FX1")
    with pytest.raises(fmt.ReceiptError, match=r"the attempts of FX1 are \[2\], not 1\.\.1"):
        fmt.check_history(_hist(a2), "FX1")
    with pytest.raises(fmt.ReceiptError, match=r"are \[1, 3\], not 1\.\.2"):
        fmt.check_history(_hist(a1, _r("FX1", 3, sha(a1))), "FX1")
    no_prev = json.dumps({"entry": "FX1", "attempt": 1}).encode()
    with pytest.raises(fmt.ReceiptError, match="r0 has no previous field"):
        fmt.check_history(_hist(no_prev), "FX1")
    with pytest.raises(fmt.ReceiptError, match=r"attempt 1\) has previous 'ab', expected None \(null for attempt 1\)"):
        fmt.check_history(_hist(_r("FX1", 1, "ab")), "FX1")
    with pytest.raises(fmt.ReceiptError, match=r"attempt 2\) has previous None, expected '[0-9a-f]{64}' \(sha256 of r0\)"):
        fmt.check_history(_hist(a1, _r("FX1", 2, None)), "FX1")
