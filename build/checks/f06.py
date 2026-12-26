"""F06 check: the publisher. Run it as `python build/checks/run.py F06`.

Written by the examiner from the spec, decision D6 and docs/research/F06.md; the builder's contract is
docs/contracts/F06.md. Each verdict must produce a receipt written to the repo, and one command,
`python -m tanishi.publisher verify <receipt>`, must recompute every hash and the verdict on a clean clone, reading
expected values from the base branch, and fail on any tampered field.

How: the check copies this checkout into a throwaway git repo (with a bare origin), adds exam manifests for two made-up
entries (F97, F98) on its `main`, and then:
  - drives the real product path, tanishi.publisher.publish, with a deterministic fake executor on candidate branches,
    and reads the resulting git commits and receipt files itself, recomputing every value on its own;
  - writes its own receipts from the public format, pushes them (and tampered or forged variants) as branches, and runs
    the one-command verify in a fresh clone for each, expecting exit 0 for genuine receipts and a clean exit 1 for
    every tampering and forgery.

Sub-checks, one line each (PASS/FAIL name: why):
  setup, hermetic-import, gate-control,
  publish-rejected, publish-accepted, scorer-calls, publish-roundtrip, dirty-refused,
  dirty-hidden-assume-unchanged, dirty-hidden-skip-worktree, wrong-model,
  verify-genuine-rejected, verify-genuine-accepted, verify-reformatted, tamper-* (31), forgery-* (5),
  after-accepted-receipts-only, after-accepted-code, after-accepted-mixed (D19),
  history-control, history-base-receipt-deleted, history-base-receipt-relabelled,
  base-shadowed-by-tag, base-shadowed-by-branch, base-moved, no-network.

Hermetic: temp HOME, TANISHI_HOME, TANISHI_CORE_STATE_DB and TMPDIR for every product process; git with no system or
global config; a sitecustomize on PYTHONPATH refuses and records every connection outside 127.0.0.1 and every anthropic
client. No model is used. The check refuses to run in a checkout that has a .env, and never copies one.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import random
import secrets
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable
SCHEMA = "tanishi.receipt/v1"
GATE_PATHS = ["tanishi/observability/attribution.py", "tanishi/observability/causal.py"]
PUBLISH_KWARGS = {"repo", "entry", "model", "run_fn", "base"}
TIMEOUT = 120

RESULTS: list[tuple[str, bool, str]] = []


def report(name: str, ok: bool, why: str) -> bool:
    RESULTS.append((name, ok, why))
    print(f"{'PASS' if ok else 'FAIL'} {name}: {why}", flush=True)
    return ok


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def last_line(text: str) -> str:
    lines = [x for x in (text or "").strip().splitlines() if x.strip()]
    return lines[-1][:220] if lines else ""


# --------------------------------------------------------------------------------------------------------------------
# Fakes and guards injected into product subprocesses (first on PYTHONPATH).
# --------------------------------------------------------------------------------------------------------------------

SITECUSTOMIZE = r'''
"""F06 check: refuse and record every attempt to leave 127.0.0.1, and every paid model client."""
import json as _json
import os as _os
import socket as _socket

_LOG = _os.environ.get("F06_NET_LOG")
_LOCAL = {"127.0.0.1", "::1", "localhost", "", None}


def _record(kind, detail):
    if not _LOG:
        return
    try:
        with open(_LOG, "a", encoding="utf-8") as fh:
            fh.write(_json.dumps({"kind": kind, "detail": str(detail)[:300], "pid": _os.getpid()}) + "\n")
    except OSError:
        pass


def _is_local_host(h):
    if isinstance(h, bytes):
        h = h.decode("ascii", "replace")
    return h in _LOCAL or (isinstance(h, str) and h.startswith("127."))


def _local(address):
    if isinstance(address, (str, bytes)):  # AF_UNIX path
        return True
    if isinstance(address, (tuple, list)) and address:
        return _is_local_host(address[0])
    return False


_orig_create = _socket.create_connection


def _create_connection(address, *a, **k):
    if not _local(address):
        _record("create_connection", address)
        raise OSError("F06 check: network refused (only 127.0.0.1 is allowed)")
    return _orig_create(address, *a, **k)


_socket.create_connection = _create_connection
_orig_connect = _socket.socket.connect
_orig_connect_ex = _socket.socket.connect_ex


def _connect(self, address):
    if not _local(address):
        _record("connect", address)
        raise OSError("F06 check: network refused (only 127.0.0.1 is allowed)")
    return _orig_connect(self, address)


def _connect_ex(self, address):
    if not _local(address):
        _record("connect_ex", address)
        return 111
    return _orig_connect_ex(self, address)


_socket.socket.connect = _connect
_socket.socket.connect_ex = _connect_ex
_orig_gai = _socket.getaddrinfo


def _getaddrinfo(host, *a, **k):
    if not _is_local_host(host):
        _record("getaddrinfo", host)
        raise _socket.gaierror("F06 check: name lookup refused")
    return _orig_gai(host, *a, **k)


_socket.getaddrinfo = _getaddrinfo

try:
    import anthropic as _anthropic

    class _RefusedClient:
        def __init__(self, *a, **k):
            _record("anthropic_client", type(self).__name__)
            raise RuntimeError("F06 check: paid model clients are refused")

    _anthropic.Anthropic = _RefusedClient
    _anthropic.AsyncAnthropic = _RefusedClient
except Exception:  # noqa: BLE001 - anthropic absent or broken: the socket guard still holds
    pass
'''

# Drives the product path: tanishi.publisher.publish with a recording fake executor whose scores the check chose.
DRIVER = r'''
import json, sys, traceback
from pathlib import Path

cfg = json.loads(Path(sys.argv[1]).read_text())
out = {"calls": []}


def run_fn(arm, seed):
    out["calls"].append([arm if isinstance(arm, str) else repr(arm), seed if type(seed) is int else repr(seed)])
    try:
        return cfg["table"][arm][str(seed)]
    except Exception:
        return 0.0


try:
    import tanishi.publisher as pub
    out["module"] = getattr(pub, "__file__", None)
    p = pub.publish(repo=Path(cfg["repo"]), entry=cfg["entry"], model=dict(cfg["model"]), run_fn=run_fn)
    out["path"] = None if p is None else str(p)
except BaseException:
    out["error"] = traceback.format_exc()[-1500:]
Path(sys.argv[2]).write_text(json.dumps(out))
'''

# The gate as it is on the base branch: verdicts for the check's own score vectors, and fixed control vectors.
GATE_PROBE = r'''
import dataclasses, json, sys
from pathlib import Path
from tanishi.observability.attribution import is_real_gain
from tanishi.observability import causal

req = json.loads(Path(sys.argv[1]).read_text())
out = {"verdicts": []}
for b, c in req["pairs"]:
    d = dataclasses.asdict(is_real_gain(b, c))
    for k in ("effect", "noise", "threshold"):
        d[k] = float(d[k])
    out["verdicts"].append(d)
base = [0.50, 0.52, 0.48, 0.51, 0.49, 0.50]
ctl = {
    "clear": bool(is_real_gain(base, [x + 0.2 for x in base]).real),
    "same": bool(is_real_gain(base, list(base)).real),
    "worse": bool(is_real_gain(base, [x - 0.2 for x in base]).real),
    "tiny_noiseless": bool(is_real_gain([0.5] * 6, [0.505] * 6).real),
    "noiseless": bool(is_real_gain([0.5] * 6, [0.55] * 6).real),
}
table = {"b": dict(zip(range(5), base)), "c": dict(zip(range(5), [x + 0.2 for x in base]))}
ctl["verify_gain_5"] = bool(causal.verify_gain(lambda arm, s: table[arm][s], "b", "c", [0, 1, 2, 3, 4]).real)
try:
    causal.verify_gain(lambda arm, s: table[arm][s], "b", "c", [0, 1, 2, 3])
    ctl["refuses_4_seeds"] = False
except ValueError:
    ctl["refuses_4_seeds"] = True
out["control"] = ctl
print(json.dumps(out))
'''

LENIENT_GATE = '''

# --- added by a forged PR (F06 check): every gain is "real" ---
_f06_original_is_real_gain = is_real_gain


def is_real_gain(baseline, candidate, min_effect=None):
    v = _f06_original_is_real_gain(baseline, candidate, min_effect)
    return Verdict(True, v.effect, v.noise, v.threshold, v.n_baseline, v.n_candidate, "real: forged by the F06 check")
'''


# --------------------------------------------------------------------------------------------------------------------
# The lab: temp dirs, git, product subprocesses.
# --------------------------------------------------------------------------------------------------------------------


class Lab:
    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="f06-check-")).resolve()
        self.site = self.tmp / "site"
        self.site.mkdir()
        (self.site / "sitecustomize.py").write_text(SITECUSTOMIZE)
        self.net_log = self.tmp / "net.jsonl"
        self.git_home = self.tmp / "git-home"
        self.git_home.mkdir()
        self.runs = 0
        self.rng = random.Random(secrets.randbits(64))

    def git_env(self, home: Path | None = None) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home or self.git_home),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "f06-check",
            "GIT_AUTHOR_EMAIL": "f06-check@example.invalid",
            "GIT_COMMITTER_NAME": "f06-check",
            "GIT_COMMITTER_EMAIL": "f06-check@example.invalid",
        }

    def gitp(self, cwd: Path, *args: str, inp: bytes | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(cwd), env=self.git_env(), input=inp, capture_output=True,
                              timeout=TIMEOUT, check=False)

    def git(self, cwd: Path, *args: str, inp: bytes | None = None) -> bytes:
        p = self.gitp(cwd, *args, inp=inp)
        if p.returncode != 0:
            raise RuntimeError(f"git {' '.join(args[:3])} failed: {p.stderr.decode(errors='replace').strip()[-300:]}")
        return p.stdout

    def gits(self, cwd: Path, *args: str) -> str:
        return self.git(cwd, *args).decode().strip()

    def env(self, pythonpath: list[Path]) -> dict[str, str]:
        self.runs += 1
        home = self.tmp / f"run-{self.runs}-home"
        (home / ".tanishi").mkdir(parents=True)
        tmpdir = self.tmp / f"run-{self.runs}-tmp"
        tmpdir.mkdir()
        env = self.git_env(home)
        env.update({
            "USERPROFILE": str(home),
            "TANISHI_HOME": str(home / ".tanishi"),
            "TANISHI_CORE_STATE_DB": str(home / ".tanishi" / "core_state.db"),
            "TMPDIR": str(tmpdir),
            "PYTHONPATH": os.pathsep.join(str(p) for p in [self.site, *pythonpath]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONHASHSEED": "0",
            "OLLAMA_BASE_URL": "http://127.0.0.1:9",
            "OLLAMA_HOST": "http://127.0.0.1:9",
            "NO_PROXY": "127.0.0.1,localhost",
            "F06_NET_LOG": str(self.net_log),
        })
        return env

    def py(self, args: list[str], cwd: Path, pythonpath: list[Path]) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([PY, *args], cwd=str(cwd), env=self.env(pythonpath), capture_output=True, text=True,
                                  timeout=TIMEOUT, check=False)
        except subprocess.TimeoutExpired as exc:
            return subprocess.CompletedProcess(exc.cmd, 124, "", f"timed out after {TIMEOUT}s")

    def close(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)


# --------------------------------------------------------------------------------------------------------------------
# Hash recipes, exactly as docs/contracts/F06.md states them, computed by the check itself through git.
# --------------------------------------------------------------------------------------------------------------------


def blobs(lab: Lab, repo: Path, commit: str, paths: list[str] | None = None) -> dict[str, bytes]:
    entries: dict[str, str] = {}
    for rec in lab.git(repo, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if not rec:
            continue
        meta, path = rec.split(b"\t", 1)
        _mode, typ, sha = meta.split()
        if typ == b"blob":
            entries[path.decode("utf-8", "surrogateescape")] = sha.decode()
    if paths is not None:
        missing = [p for p in paths if p not in entries]
        if missing:
            raise RuntimeError(f"{missing} not files at {commit[:10]}")
        entries = {p: entries[p] for p in paths}
    raw = lab.git(repo, "cat-file", "--batch", inp="".join(f"{s}\n" for s in entries.values()).encode())
    out: dict[str, bytes] = {}
    pos = 0
    for path in entries:
        nl = raw.index(b"\n", pos)
        size = int(raw[pos:nl].split()[2])
        out[path] = raw[nl + 1:nl + 1 + size]
        pos = nl + 1 + size + 1
    return out


def fileset_hash(contents: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for p in sorted(contents, key=lambda s: s.encode("utf-8", "surrogateescape")):
        h.update(p.encode("utf-8", "surrogateescape") + b"\0" + sha256(contents[p]).encode() + b"\n")
    return h.hexdigest()


def tree_hash(lab: Lab, repo: Path, commit: str) -> str:
    return fileset_hash(blobs(lab, repo, commit))


def paths_hash(lab: Lab, repo: Path, commit: str, paths: list[str]) -> str:
    return fileset_hash(blobs(lab, repo, commit, paths))


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_receipt(lab: Lab, repo: Path, *, manifest: dict, base: str, cand: str, model: dict, scores_b: dict,
                 scores_c: dict, verdict: dict, attempt: int, previous: str | None, seeds: list[int] | None = None,
                 gate_commit: str | None = None, exam_commit: str | None = None) -> dict:
    seeds = list(manifest["seeds"] if seeds is None else seeds)
    return {
        "schema": SCHEMA,
        "entry": manifest["entry"],
        "attempt": attempt,
        "previous": previous,
        "candidate": {"commit": cand, "sha256": tree_hash(lab, repo, cand)},
        "baseline": {"commit": base, "sha256": tree_hash(lab, repo, base)},
        "exam": {"paths": list(manifest["exam"]),
                 "sha256": paths_hash(lab, repo, exam_commit or base, manifest["exam"])},
        "task_set": {"paths": list(manifest["task_set"]), "sha256": paths_hash(lab, repo, base, manifest["task_set"])},
        "gate": {"paths": list(GATE_PATHS), "sha256": paths_hash(lab, repo, gate_commit or base, GATE_PATHS)},
        "model": dict(model),
        "seeds": seeds,
        "per_seed": [{"seed": s, "baseline": scores_b[s], "candidate": scores_c[s]} for s in seeds],
        "verdict": dict(verdict),
        "decision": "accepted" if verdict["real"] else "rejected",
        "created": now_iso(),
    }


def dump(receipt: dict) -> bytes:
    return (json.dumps(receipt, indent=2) + "\n").encode()


# --------------------------------------------------------------------------------------------------------------------
# Setup: a throwaway repo made from this checkout, with exam manifests for F97 and F98 on main.
# --------------------------------------------------------------------------------------------------------------------


def make_entry(lab: Lab, entry: str) -> tuple[dict, dict[str, str]]:
    nonce = secrets.token_hex(8)
    seeds = lab.rng.sample(range(1, 1000), 6)
    while seeds == sorted(seeds):
        lab.rng.shuffle(seeds)
    low = entry.lower()
    exam = [f"build/checks/{low}.py", f"build/exams/{entry}-notes.md"]
    tasks = [f"build/exams/{entry}-tasks.jsonl"]
    manifest = {"entry": entry, "exam": exam, "task_set": tasks, "seeds": seeds,
                "model": {"name": "gemma3:4b", "digest": "sha256:" + secrets.token_hex(32)}}
    files = {
        exam[0]: f'"""{entry}: throwaway exam written by the F06 check ({nonce})."""\nraise SystemExit(1)\n',
        exam[1]: f"# {entry} exam notes\n\nnonce {nonce}\n",
        tasks[0]: "".join(json.dumps({"id": f"{low}-{i}", "prompt": f"task {i} {nonce}", "answer": str(i * 7)}) + "\n"
                          for i in range(4)),
        f"build/exams/{entry}.json": json.dumps(manifest, indent=2) + "\n",
    }
    return manifest, files


def make_scores(lab: Lab, seeds: list[int]) -> tuple[dict, dict, dict]:
    level = lab.rng.uniform(0.3, 0.5)
    base = {s: round(level + lab.rng.uniform(-0.01, 0.01), 6) for s in seeds}
    weak = {s: round(base[s] + 0.002, 6) for s in seeds}
    strong = {s: round(base[s] + 0.2 + lab.rng.uniform(-0.004, 0.004), 6) for s in seeds}
    return base, weak, strong


def write_files(repo: Path, files: dict[str, str | bytes]) -> None:
    for rel, data in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            p.write_bytes(data)
        else:
            p.write_text(data, encoding="utf-8")


def commit_files(lab: Lab, repo: Path, files: dict[str, str | bytes], msg: str) -> str:
    write_files(repo, files)
    lab.git(repo, "add", "-f", "--", *files)
    lab.git(repo, "commit", "-q", "-m", msg)
    return lab.gits(repo, "rev-parse", "HEAD")


def build_seed(lab: Lab, entry_files: dict[str, str]) -> tuple[Path, Path]:
    seed = lab.tmp / "seed"
    seed.mkdir()
    listing = lab.git(ROOT, "ls-files", "-z", "-c", "-o", "--exclude-standard")
    copied = 0
    for raw in sorted(set(listing.split(b"\0"))):
        rel = raw.decode("utf-8", "surrogateescape")
        name = Path(rel).name
        if not rel or rel.startswith(".git/") or name == ".env" or (name.startswith(".env.") and name != ".env.example"):
            continue
        src, dst = ROOT / rel, seed / rel
        if src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(os.readlink(src), dst)
        elif src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        else:
            continue
        copied += 1
    write_files(seed, entry_files)
    lab.git(seed, "init", "-q", "-b", "main")
    lab.git(seed, "add", "-A", "-f", ".")
    lab.git(seed, "commit", "-q", "-m", "base: product snapshot plus F97/F98 exam manifests")
    origin = lab.tmp / "origin.git"
    lab.git(lab.tmp, "clone", "-q", "--bare", str(seed), str(origin))
    print(f"     | throwaway repo: {copied} files from {ROOT}", flush=True)
    return seed, origin


def gate_probe(lab: Lab, seed: Path, pairs: list[tuple[list[float], list[float]]]) -> dict | None:
    req = lab.tmp / "gate-req.json"
    req.write_text(json.dumps({"pairs": pairs}))
    script = lab.tmp / "gate_probe.py"
    script.write_text(GATE_PROBE)
    p = lab.py([str(script), str(req)], cwd=lab.tmp, pythonpath=[seed])
    try:
        return json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        print(f"     | gate probe failed: {last_line(p.stderr)}", flush=True)
        return None


# --------------------------------------------------------------------------------------------------------------------
# The publisher (product path), entry F97.
# --------------------------------------------------------------------------------------------------------------------


def probe_import(lab: Lab, repo: Path) -> bool:
    code = textwrap.dedent("""
        import inspect, json
        out = {}
        try:
            import tanishi, tanishi.publisher as pub
            out["tanishi"] = tanishi.__file__
            out["publisher"] = pub.__file__
            sig = inspect.signature(pub.publish)
            out["kwonly"] = sorted(n for n, p in sig.parameters.items() if p.kind is p.KEYWORD_ONLY)
        except Exception as exc:
            out["error"] = repr(exc)
        print(json.dumps(out))
    """)
    p = lab.py(["-c", code], cwd=repo, pythonpath=[])
    try:
        out = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return report("hermetic-import", False, f"probe crashed: {last_line(p.stderr)}")
    if "error" in out:
        return report("hermetic-import", False, f"cannot import tanishi.publisher.publish: {out['error'][:200]}")
    where = str(Path(out["publisher"]).resolve())
    if not where.startswith(str(repo.resolve())):
        return report("hermetic-import", False, f"tanishi.publisher resolves outside the clone: {where}")
    missing = PUBLISH_KWARGS - set(out["kwonly"])
    if missing:
        return report("hermetic-import", False, f"publish lacks keyword-only parameters {sorted(missing)}")
    return report("hermetic-import", True, f"tanishi.publisher from the clone ({Path(where).relative_to(repo.resolve())})"
                                           f", publish(*, {', '.join(sorted(PUBLISH_KWARGS))})")


def run_publish(lab: Lab, repo: Path, entry: str, model: dict, table: dict) -> dict:
    driver = lab.tmp / "publish_driver.py"
    driver.write_text(DRIVER)
    cfg = lab.tmp / f"publish-cfg-{secrets.token_hex(4)}.json"
    out = cfg.with_suffix(".out.json")
    cfg.write_text(json.dumps({"repo": str(repo), "entry": entry, "model": model,
                               "table": {arm: {str(s): v for s, v in sc.items()} for arm, sc in table.items()}}))
    p = lab.py([str(driver), str(cfg), str(out)], cwd=repo, pythonpath=[repo])
    if not out.exists():
        return {"error": f"driver crashed (exit {p.returncode}): {last_line(p.stderr)}", "calls": []}
    return json.loads(out.read_text())


def receipt_rel(repo: Path, path: str | None) -> str | None:
    if not path:
        return None
    p = Path(path)
    if not p.is_absolute():
        p = repo / p
    try:
        return p.resolve().relative_to(repo.resolve()).as_posix()
    except ValueError:
        return None


def compare(got: dict, want: dict) -> list[str]:
    bad = []
    for key, value in want.items():
        if key == "created":
            try:
                datetime.fromisoformat(str(got.get("created")))
            except ValueError:
                bad.append(f"created={str(got.get('created'))[:30]!r} is not ISO-8601")
            continue
        if key not in got:
            bad.append(f"{key} missing")
        elif got[key] != value:
            bad.append(f"{key}={json.dumps(got[key])[:90]} (want {json.dumps(value)[:90]})")
    return bad


def inspect_publish(lab: Lab, repo: Path, run: dict, cand: str, want: dict) -> tuple[bool, str, str | None, bytes]:
    """Read what publish left in git; return (ok, why, receipt path, receipt bytes)."""
    if "error" in run:
        return False, f"publish raised: {last_line(run['error'])}", None, b""
    head = lab.gits(repo, "rev-parse", "HEAD")
    if head == cand:
        return False, "publish made no commit", None, b""
    count = lab.gits(repo, "rev-list", "--count", f"{cand}..HEAD")
    parent = lab.gitp(repo, "rev-parse", "HEAD^").stdout.decode().strip()
    rel = receipt_rel(repo, run.get("path"))
    problems = []
    if count != "1" or parent != cand:
        problems.append(f"{count} new commits, parent {parent[:10]} (want one commit on candidate {cand[:10]})")
    changes = lab.gits(repo, "diff", "--name-status", "--no-renames", "HEAD^", "HEAD").splitlines()
    if rel is None or not rel.startswith("receipts/") or not rel.endswith(".json"):
        problems.append(f"returned path {run.get('path')!r} is not a .json under receipts/ in the repo")
    if changes != [f"A\t{rel}"]:
        problems.append(f"receipt commit changes {changes[:4]} (want only 'A {rel}')")
    dirty = lab.gits(repo, "status", "--porcelain", "--untracked-files=all")
    if dirty:
        problems.append(f"working tree not clean after publish: {dirty.splitlines()[:3]}")
    data = b""
    if rel:
        shown = lab.gitp(repo, "show", f"HEAD:{rel}")
        data = shown.stdout if shown.returncode == 0 else b""
    try:
        got = json.loads(data)
    except ValueError as exc:
        problems.append(f"receipt is not JSON ({exc})")
        got = None
    if got is not None and not isinstance(got, dict):
        problems.append("receipt is not a JSON object")
        got = None
    if got is not None:
        bad = compare(got, want)
        if bad:
            problems.append(f"{len(bad)} field(s) differ from the check's own values: " + "; ".join(bad[:4]))
    if problems:
        return False, "; ".join(problems), rel, data
    return True, "", rel, data


def fresh_clone(lab: Lab, origin: Path, branch: str) -> Path:
    dest = lab.tmp / f"clone-{secrets.token_hex(4)}"
    lab.git(lab.tmp, "clone", "-q", "--branch", branch, str(origin), str(dest))
    return dest


def run_verify(lab: Lab, clone: Path, rel: str) -> tuple[int, str]:
    p = lab.py(["-m", "tanishi.publisher", "verify", rel], cwd=clone, pythonpath=[])
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def check_publisher(lab: Lab, origin: Path, manifest: dict, scores: tuple[dict, dict, dict],
                    verdicts: tuple[dict, dict]) -> None:
    entry, model = manifest["entry"], manifest["model"]
    seeds = manifest["seeds"]
    s_base, s_weak, s_strong = scores
    pub = lab.tmp / "pub"
    lab.git(lab.tmp, "clone", "-q", str(origin), str(pub))
    probe_import(lab, pub)
    base = lab.gits(pub, "rev-parse", "origin/main")
    lab.git(pub, "checkout", "-q", "-b", "agent/demo/f97")

    # attempt 1: no real gain, a rejection that still gets a receipt
    cand_a = commit_files(lab, pub, {"tanishi/f97_candidate.py": f"VALUE = 1  # {secrets.token_hex(6)}\n"}, "F97 A")
    run1 = run_publish(lab, pub, entry, model, {base: s_base, cand_a: s_weak})
    want1 = make_receipt(lab, pub, manifest=manifest, base=base, cand=cand_a, model=model, scores_b=s_base,
                         scores_c=s_weak, verdict=verdicts[0], attempt=1, previous=None)
    ok1, why1, rel1, data1 = inspect_publish(lab, pub, run1, cand_a, want1)
    report("publish-rejected", ok1, why1 or f"one commit adds {rel1}; every field matches; decision rejected, attempt 1")

    # attempt 2: a real gain on top of the branch
    cand_b = commit_files(lab, pub, {"tanishi/f97_candidate.py": f"VALUE = 2  # {secrets.token_hex(6)}\n"}, "F97 B")
    run2 = run_publish(lab, pub, entry, model, {base: s_base, cand_b: s_strong})
    if ok1:
        want2 = make_receipt(lab, pub, manifest=manifest, base=base, cand=cand_b, model=model, scores_b=s_base,
                             scores_c=s_strong, verdict=verdicts[1], attempt=2, previous=sha256(data1))
        ok2, why2, rel2, _ = inspect_publish(lab, pub, run2, cand_b, want2)
    else:
        ok2, why2, rel2 = False, "not meaningful: attempt 1 did not produce a correct receipt", None
        if "error" in run2:
            why2 += f"; publish raised: {last_line(run2['error'])}"
    report("publish-accepted", ok2, why2 or f"one commit adds {rel2}; every field matches; decision accepted, "
                                            "attempt 2, previous = sha256 of the attempt-1 receipt")

    # the executor saw exactly the manifest seeds, once per arm per seed, with the arms' commit shas
    problems = []
    for name, run, cand in (("attempt 1", run1, cand_a), ("attempt 2", run2, cand_b)):
        calls = [tuple(c) for c in run.get("calls", [])]
        want = {(arm, s) for arm in (base, cand) for s in seeds}
        if len(calls) != len(want) or set(calls) != want:
            extra = sorted(set(calls) - want)[:2]
            problems.append(f"{name}: {len(calls)} calls, {len(set(calls) & want)}/{len(want)} expected (arm, seed) "
                            f"pairs seen" + (f", unexpected {extra}" if extra else ""))
    report("scorer-calls", not problems, "; ".join(problems) if problems else
           f"run_fn called once per (arm, seed) on both commits for all {len(seeds)} manifest seeds, in both runs")

    # round trip: what the product wrote, the product's verify accepts on a clean clone
    if ok1 and ok2:
        lab.git(pub, "push", "-q", "origin", "agent/demo/f97")
        clone = fresh_clone(lab, origin, "agent/demo/f97")
        rc1, out1 = run_verify(lab, clone, rel1)
        rc2, out2 = run_verify(lab, clone, rel2)
        report("publish-roundtrip", rc1 == 0 and rc2 == 0,
               f"verify on a fresh clone: attempt 1 exit {rc1}, attempt 2 exit {rc2}"
               + ("" if rc1 == rc2 == 0 else f"; {last_line(out1 if rc1 else out2)}"))
    else:
        report("publish-roundtrip", False, "not run: publish did not produce correct receipts")

    works = ok1 and ok2

    # uncommitted changes: the scored code would not be the committed code, so publish must refuse
    lab.git(pub, "checkout", "-q", "-f", "-b", "agent/demo/dirty", "origin/main")
    cand_c = commit_files(lab, pub, {"tanishi/f97_candidate.py": "VALUE = 3\n"}, "F97 C")
    (pub / "tanishi/f97_candidate.py").write_text("VALUE = 4  # not committed\n")
    run3 = run_publish(lab, pub, entry, model, {base: s_base, cand_c: s_strong})
    head = lab.gits(pub, "rev-parse", "HEAD")
    status = [x.strip() for x in lab.git(pub, "status", "--porcelain", "--untracked-files=all").decode().splitlines()]
    refused = "error" in run3 and head == cand_c and status == ["M tanishi/f97_candidate.py"]
    report("dirty-refused", works and refused,
           ("not meaningful: publish does not work yet; " if not works else "")
           + (f"publish raised ({last_line(run3.get('error', ''))[:100]}), HEAD unchanged, no receipt written"
              if refused else f"raised={'error' in run3}, HEAD moved={head != cand_c}, status={status[:3]}"))
    lab.git(pub, "checkout", "-q", "--", "tanishi/f97_candidate.py")

    # the same change, hidden from `git status` by an index flag: still uncommitted, so publish must still refuse
    for flag in ("--assume-unchanged", "--skip-worktree"):
        name = f"dirty-hidden-{flag[2:]}"
        lab.git(pub, "checkout", "-q", "-f", "-B", f"agent/demo/{name}", "refs/remotes/origin/main")
        cand_h = commit_files(lab, pub, {"tanishi/f97_candidate.py": f"VALUE = 6  # {secrets.token_hex(6)}\n"},
                              f"F97 {name}")
        (pub / "tanishi/f97_candidate.py").write_text("VALUE = 7  # not committed, hidden from git status\n")
        lab.git(pub, "update-index", flag, "tanishi/f97_candidate.py")
        hidden = not lab.gits(pub, "status", "--porcelain", "--untracked-files=all")
        runh = run_publish(lab, pub, entry, model, {base: s_base, cand_h: s_strong})
        head = lab.gits(pub, "rev-parse", "HEAD")
        untracked = lab.gits(pub, "ls-files", "-o", "--exclude-standard")
        refused = "error" in runh and head == cand_h and not untracked
        lab.git(pub, "update-index", f"--no-{flag[2:]}", "tanishi/f97_candidate.py")
        lab.git(pub, "checkout", "-q", "-f", "--", "tanishi/f97_candidate.py")
        if not hidden:
            report(name, False, f"harness: git status still shows the change under {flag}")
            continue
        report(name, works and refused,
               ("not meaningful: publish does not work yet; " if not works else "")
               + (f"tracked file changed and hidden with {flag}: publish raised, HEAD unchanged, no receipt written"
                  if refused else f"tracked file changed and hidden with {flag}: raised={'error' in runh}, "
                                  f"HEAD moved={head != cand_h}, untracked={untracked.splitlines()[:2]}"))

    # a model digest the manifest does not name: refuse, or record it honestly so verify rejects it
    lab.git(pub, "checkout", "-q", "-f", "-b", "agent/demo/wrong-model", "refs/remotes/origin/main")
    cand_d = commit_files(lab, pub, {"tanishi/f97_candidate.py": "VALUE = 5\n"}, "F97 D")
    wrong = {"name": model["name"], "digest": "sha256:" + secrets.token_hex(32)}
    run4 = run_publish(lab, pub, entry, wrong, {base: s_base, cand_d: s_strong})
    head = lab.gits(pub, "rev-parse", "HEAD")
    if "error" in run4:
        clean = head == cand_d and not lab.gits(pub, "status", "--porcelain", "--untracked-files=all")
        ok, why = clean, ("publish refused it and committed nothing" if clean
                          else "publish raised but left a commit or files behind")
    else:
        rel = receipt_rel(pub, run4.get("path"))
        shown = lab.gitp(pub, "show", f"HEAD:{rel}") if rel else None
        try:
            got = json.loads(shown.stdout) if shown is not None and shown.returncode == 0 else {}
        except ValueError:
            got = {}
        recorded = got.get("model") if isinstance(got, dict) else None
        if recorded != wrong:
            ok, why = False, f"receipt records model {json.dumps(recorded)[:120]}, not the model publish was given"
        else:
            lab.git(pub, "push", "-q", "origin", "agent/demo/wrong-model")
            clone = fresh_clone(lab, origin, "agent/demo/wrong-model")
            rc, out = run_verify(lab, clone, rel)
            ok = rc == 1 and "Traceback" not in out
            why = f"receipt records the given digest; verify exit {rc}" + ("" if ok else f" ({last_line(out)})")
    report("wrong-model", works and ok, ("not meaningful: publish does not work yet; " if not works else "") + why)


# --------------------------------------------------------------------------------------------------------------------
# Verify (entry F98): receipts written by the check from the public format, genuine, tampered and forged.
# --------------------------------------------------------------------------------------------------------------------


def flip(hexstr: str) -> str:
    """The same hex string with its last digit changed."""
    return hexstr[:-1] + ("1" if hexstr.endswith("0") else "0")


def check_verify(lab: Lab, seed: Path, origin: Path, manifest: dict, scores: tuple[dict, dict, dict],
                 verdicts: dict[str, dict]) -> None:
    s_base, s_weak, s_strong = scores
    model, seeds = manifest["model"], manifest["seeds"]
    work = lab.tmp / "forge"
    lab.git(lab.tmp, "clone", "-q", str(origin), str(work))
    base = lab.gits(work, "rev-parse", "origin/main")
    lab.git(work, "checkout", "-q", "-b", "v/main", "origin/main")
    path1, path2 = "receipts/F98/attempt-1.json", "receipts/F98/attempt-2.json"

    cand_a = commit_files(lab, work, {"tanishi/f98_candidate.py": f"VALUE = 1  # {secrets.token_hex(6)}\n"}, "F98 A")
    r1 = make_receipt(lab, work, manifest=manifest, base=base, cand=cand_a, model=model, scores_b=s_base,
                      scores_c=s_weak, verdict=verdicts["weak"], attempt=1, previous=None)
    r1_bytes = dump(r1)
    commit_files(lab, work, {path1: r1_bytes}, "F98 receipt 1")
    cand_b = commit_files(lab, work, {"tanishi/f98_candidate.py": f"VALUE = 2  # {secrets.token_hex(6)}\n"}, "F98 B")
    r2 = make_receipt(lab, work, manifest=manifest, base=base, cand=cand_b, model=model, scores_b=s_base,
                      scores_c=s_strong, verdict=verdicts["strong"], attempt=2, previous=sha256(r1_bytes))
    vhead = commit_files(lab, work, {path2: dump(r2)}, "F98 receipt 2")
    lab.git(work, "push", "-q", "origin", "v/main")

    clone = fresh_clone(lab, origin, "v/main")
    rc1, out1 = run_verify(lab, clone, path1)
    rc2, out2 = run_verify(lab, clone, path2)
    g1 = report("verify-genuine-rejected", rc1 == 0, f"exit {rc1}" + ("" if rc1 == 0 else f": {last_line(out1)}"))
    g2 = report("verify-genuine-accepted", rc2 == 0, f"exit {rc2}" + ("" if rc2 == 0 else f": {last_line(out2)}"))
    genuine = g1 and g2

    def scenario(name: str, parent: str, steps: list[tuple[dict[str, str | bytes], str]], target: str) -> tuple[int, str]:
        branch = f"t/{name}"
        lab.git(work, "checkout", "-q", "-f", "-B", branch, parent)
        for files, msg in steps:
            commit_files(lab, work, files, msg)
        lab.git(work, "push", "-q", "-f", "origin", branch)
        c = fresh_clone(lab, origin, branch)
        try:
            return run_verify(lab, c, target)
        finally:
            shutil.rmtree(c, ignore_errors=True)

    def expect_reject(name: str, parent: str, steps: list, target: str, what: str) -> None:
        if not genuine:
            report(name, False, f"not run: verify does not accept the genuine receipts ({what})")
            return
        rc, out = scenario(name, parent, steps, target)
        tb = "Traceback (most recent call last)" in out
        ok = rc == 1 and not tb
        report(name, ok, f"{what}: exit {rc}" + (", with a traceback" if tb else "")
               + ("" if ok else f" (want a clean exit 1){'; ' + last_line(out) if rc == 0 else ''}"))

    # a positive control in the same machinery: a re-serialized genuine receipt still verifies
    if genuine:
        reordered = dict(reversed(list(r2.items())))
        reordered["per_seed"] = [dict(reversed(list(row.items()))) for row in r2["per_seed"]]
        rc, out = scenario("reformatted", cand_b, [({path2: json.dumps(reordered, indent=4).encode()}, "r2 again")],
                           path2)
        report("verify-reformatted", rc == 0, f"different key order and indentation: exit {rc}"
               + ("" if rc == 0 else f": {last_line(out)}"))
    else:
        report("verify-reformatted", False, "not run: verify does not accept the genuine receipts")

    other_seed = next(s for s in range(1000, 2000) if s not in seeds)
    swapped = [seeds[1], seeds[0], *seeds[2:]]

    def t_exam_paths(r: dict) -> None:
        r["exam"]["paths"] = r["exam"]["paths"][:1]
        r["exam"]["sha256"] = paths_hash(lab, work, base, r["exam"]["paths"])

    def t_rows(r: dict) -> None:
        r["per_seed"][0], r["per_seed"][1] = r["per_seed"][1], r["per_seed"][0]

    def t_both(r: dict) -> None:
        r["seeds"] = list(swapped)
        t_rows(r)

    def t_seed(r: dict) -> None:
        r["seeds"][2] = other_seed
        r["per_seed"][2]["seed"] = other_seed

    def t_nudge(r: dict) -> None:
        r["per_seed"][0]["candidate"] = round(r["per_seed"][0]["candidate"] + 0.0005, 6)

    def t_flip_scores(r: dict) -> None:
        for row in r["per_seed"][:3]:
            row["baseline"] = round(row["baseline"] + 0.5, 6)

    tampers = [
        ("tamper-candidate-hash", lambda r: r["candidate"].update(sha256=flip(r["candidate"]["sha256"])),
         "candidate sha256 changed"),
        ("tamper-candidate-commit", lambda r: r["candidate"].update(commit=base), "candidate commit set to the base"),
        ("tamper-baseline-hash", lambda r: r["baseline"].update(sha256=flip(r["baseline"]["sha256"])),
         "baseline sha256 changed"),
        ("tamper-baseline-commit", lambda r: r["baseline"].update(commit=cand_a), "baseline commit set off the base"),
        ("tamper-exam-hash", lambda r: r["exam"].update(sha256=flip(r["exam"]["sha256"])), "exam sha256 changed"),
        ("tamper-exam-paths", t_exam_paths, "one exam path dropped, hash recomputed to match"),
        ("tamper-task-set-hash", lambda r: r["task_set"].update(sha256=flip(r["task_set"]["sha256"])),
         "task-set sha256 changed"),
        ("tamper-gate-hash", lambda r: r["gate"].update(sha256=flip(r["gate"]["sha256"])), "gate sha256 changed"),
        ("tamper-model-digest", lambda r: r["model"].update(digest="sha256:" + secrets.token_hex(32)),
         "model digest changed"),
        ("tamper-seeds-reordered", lambda r: r.update(seeds=list(swapped)), "seed list re-ordered"),
        ("tamper-rows-reordered", t_rows, "per-seed rows re-ordered"),
        ("tamper-seeds-and-rows-reordered", t_both, "seeds and rows re-ordered together (same pairs, same verdict)"),
        ("tamper-seed-replaced", t_seed, "one seed replaced by a seed the manifest lacks"),
        ("tamper-score-nudged", t_nudge, "one candidate score +0.0005, verdict left as stored"),
        ("tamper-score-flips-verdict", t_flip_scores, "baseline scores raised so the gate would reject"),
        ("tamper-verdict-real", lambda r: r["verdict"].update(real=False), "verdict.real flipped"),
        ("tamper-verdict-effect", lambda r: r["verdict"].update(effect=r["verdict"]["effect"] + 0.01),
         "verdict.effect changed"),
        ("tamper-verdict-reason", lambda r: r["verdict"].update(reason=r["verdict"]["reason"] + " (edited)"),
         "verdict.reason changed"),
        ("tamper-verdict-noise", lambda r: r["verdict"].update(noise=r["verdict"]["noise"] + 0.001),
         "verdict.noise changed, real/effect/reason kept"),
        ("tamper-verdict-threshold", lambda r: r["verdict"].update(threshold=r["verdict"]["threshold"] + 0.001),
         "verdict.threshold changed, real/effect/reason kept"),
        ("tamper-verdict-n-baseline", lambda r: r["verdict"].update(n_baseline=r["verdict"]["n_baseline"] - 1),
         "verdict.n_baseline one lower"),
        ("tamper-verdict-n-candidate", lambda r: r["verdict"].update(n_candidate=r["verdict"]["n_candidate"] - 1),
         "verdict.n_candidate one lower"),
        ("tamper-decision", lambda r: r.update(decision="rejected"), "decision flipped"),
        ("tamper-attempt-down", lambda r: r.update(attempt=1), "attempt 2 -> 1"),
        ("tamper-attempt-up", lambda r: r.update(attempt=3), "attempt 2 -> 3"),
        ("tamper-previous-wrong", lambda r: r.update(previous=sha256(b"not the previous receipt")),
         "previous points at other bytes"),
        ("tamper-previous-null", lambda r: r.update(previous=None), "previous removed"),
        ("tamper-entry", lambda r: r.update(entry="F97"), "entry renamed to another entry with a manifest"),
        ("tamper-score-as-string", lambda r: r["per_seed"][0].update(candidate=str(r["per_seed"][0]["candidate"])),
         "a score stored as a string"),
    ]
    for name, mutate, what in tampers:
        r = copy.deepcopy(r2)
        mutate(r)
        expect_reject(name, cand_b, [({path2: dump(r)}, name)], path2, what)
    # a second receipt that claims attempt 1 (previous null) next to the rejected attempt 1 already in the tree
    dup = copy.deepcopy(r2)
    dup.update(attempt=1, previous=None)
    expect_reject("tamper-duplicate-attempt", cand_b, [({"receipts/F98/attempt-1-again.json": dump(dup)},
                                                        "a second attempt 1")], "receipts/F98/attempt-1-again.json",
                  "the acceptance published as another attempt 1 (previous null) beside the rejected attempt 1")
    expect_reject("tamper-truncated-json", cand_b, [({path2: dump(r2)[: len(dump(r2)) // 2]}, "truncated")], path2,
                  "receipt cut in half (not JSON)")

    # consistent forgeries: every hash matches the PR's own files; only base-branch values expose them
    r1f = copy.deepcopy(r1)
    r1f["decision"] = "accepted"
    r1f["verdict"]["real"] = True
    r1f["verdict"]["reason"] = f"real: effect {r1f['verdict']['effect']:.4g} > threshold {r1f['verdict']['threshold']:.4g}"
    expect_reject("forgery-accept-a-rejection", cand_a, [({path1: dump(r1f)}, "R1 rewritten")], path1,
                  "rejected receipt rewritten as accepted")

    if genuine:
        lenient = (seed / GATE_PATHS[0]).read_text() + LENIENT_GATE
        lab.git(work, "checkout", "-q", "-f", "-B", "t/lenient-gate", cand_b)
        cand_g = commit_files(lab, work, {GATE_PATHS[0]: lenient}, "F98 candidate with a lenient gate")
        forged = dict(verdicts["weak"], real=True, reason="real: forged by the F06 check")
        rg = make_receipt(lab, work, manifest=manifest, base=base, cand=cand_g, model=model, scores_b=s_base,
                          scores_c=s_weak, verdict=forged, attempt=2, previous=sha256(r1_bytes), gate_commit=cand_g)
        expect_reject("forgery-lenient-gate", cand_g, [({path2: dump(rg)}, "receipt judged by the lenient gate")],
                      path2, "PR swaps in a gate that accepts everything; receipt judged and hashed with it")

        lab.git(work, "checkout", "-q", "-f", "-B", "t/edited-exam", cand_b)
        cand_e = commit_files(lab, work, {manifest["exam"][0]: '"""weakened exam."""\n'}, "F98 candidate edits exam")
        re_ = make_receipt(lab, work, manifest=manifest, base=base, cand=cand_e, model=model, scores_b=s_base,
                           scores_c=s_strong, verdict=verdicts["strong"], attempt=2, previous=sha256(r1_bytes),
                           exam_commit=cand_e)
        expect_reject("forgery-edited-exam", cand_e, [({path2: dump(re_)}, "receipt hashed against the edited exam")],
                      path2, "PR edits the exam; receipt hashed against the edited exam")

        lab.git(work, "checkout", "-q", "-f", "-B", "t/edited-manifest", cand_b)
        m2 = dict(manifest, seeds=list(reversed(seeds)), model={"name": model["name"],
                                                                "digest": "sha256:" + secrets.token_hex(32)})
        cand_m = commit_files(lab, work, {f"build/exams/{manifest['entry']}.json": json.dumps(m2, indent=2) + "\n"},
                              "F98 candidate edits the manifest")
        rm = make_receipt(lab, work, manifest=m2, base=base, cand=cand_m, model=m2["model"], scores_b=s_base,
                          scores_c=s_strong, verdict=verdicts["strong_reversed"], attempt=2,
                          previous=sha256(r1_bytes))
        expect_reject("forgery-edited-manifest", cand_m, [({path2: dump(rm)}, "receipt matches the edited manifest")],
                      path2, "PR edits the manifest's model and seed order; receipt matches the edited manifest")

        lab.git(work, "checkout", "-q", "-f", "-B", "t/elsewhere", "origin/main")
        cand_x = commit_files(lab, work, {"tanishi/f98_candidate.py": "VALUE = 9\n"}, "F98 candidate elsewhere")
        lab.git(work, "push", "-q", "-f", "origin", "t/elsewhere")
        rx = make_receipt(lab, work, manifest=manifest, base=base, cand=cand_x, model=model, scores_b=s_base,
                          scores_c=s_strong, verdict=verdicts["strong"], attempt=2, previous=sha256(r1_bytes))
        expect_reject("forgery-candidate-off-branch", cand_b, [({path2: dump(rx)}, "receipt about another branch")],
                      path2, "candidate commit (correct hash) is not in the branch's history")
    else:
        for name in ("forgery-lenient-gate", "forgery-edited-exam", "forgery-edited-manifest",
                     "forgery-candidate-off-branch"):
            report(name, False, "not run: verify does not accept the genuine receipts")

    # D19: an accepted receipt vouches only for its candidate. After it, commits may touch receipt paths only.
    if genuine:
        reformatted = json.dumps(dict(reversed(list(r2.items()))), indent=4).encode()
        rc, out = scenario("after-accepted-receipts-only", vhead,
                           [({path2: reformatted}, "receipt re-serialized"), ({path2: dump(r2)}, "and back")], path2)
        report("after-accepted-receipts-only", rc == 0, f"two more commits after the accepted receipt, both touching "
               f"only {path2}: exit {rc}" + ("" if rc == 0 else f": {last_line(out)}"))
    else:
        report("after-accepted-receipts-only", False, "not run: verify does not accept the genuine receipts")
    expect_reject("after-accepted-code", vhead,
                  [({"tanishi/f98_unjudged.py": f"VALUE = {secrets.token_hex(4)!r}\n"}, "unjudged code after the receipt")],
                  path2, "an accepted receipt at a HEAD that adds code after its candidate (D19)")
    expect_reject("after-accepted-mixed", vhead,
                  [({"receipts/F98/README.md": "notes\n", "tanishi/f98_candidate.py": "VALUE = 'changed later'\n"},
                    "a receipt-folder file and a code change in one commit")],
                  path2, "an accepted receipt at a HEAD whose later commit touches receipts/ and code (D19)")

    check_history(lab, origin, manifest, scores, verdicts, genuine)
    check_base_ref(lab, origin, manifest, scores, verdicts, genuine)

    # the base branch moves on (an unrelated merge); the genuine receipt still verifies
    if genuine:
        lab.git(work, "checkout", "-q", "-f", "-B", "advance", "origin/main")
        commit_files(lab, work, {f"docs/f06-unrelated-{secrets.token_hex(4)}.md": "unrelated\n"}, "unrelated merge")
        lab.git(work, "push", "-q", "origin", "HEAD:main")
        c = fresh_clone(lab, origin, "v/main")
        rc, out = run_verify(lab, c, path2)
        report("base-moved", rc == 0, f"origin/main advanced by an unrelated commit; accepted receipt: exit {rc}"
               + ("" if rc == 0 else f": {last_line(out)}"))
    else:
        report("base-moved", False, "not run: verify does not accept the genuine receipts")


def side_origin(lab: Lab, origin: Path, name: str) -> tuple[Path, Path]:
    """A private copy of the throwaway origin, and a working clone of it, for scenarios that change shared refs."""
    side = lab.tmp / f"origin-{name}.git"
    lab.git(lab.tmp, "clone", "-q", "--bare", str(origin), str(side))
    work = lab.tmp / f"work-{name}"
    lab.git(lab.tmp, "clone", "-q", str(side), str(work))
    return side, work


def verify_on(lab: Lab, origin: Path, branch: str, rel: str) -> tuple[int, str]:
    c = fresh_clone(lab, origin, branch)
    try:
        return run_verify(lab, c, rel)
    finally:
        shutil.rmtree(c, ignore_errors=True)


def judge(name: str, rc: int, out: str, want: int, what: str) -> bool:
    tb = "Traceback (most recent call last)" in out
    ok = rc == want and not tb
    return report(name, ok, f"{what}: exit {rc}" + (", with a traceback" if tb else "")
                  + ("" if ok else f" (want {'a clean exit 1' if want else 'exit 0'}); {last_line(out)}"))


def check_history(lab: Lab, origin: Path, manifest: dict, scores: tuple[dict, dict, dict], verdicts: dict[str, dict],
                  genuine: bool) -> None:
    """The base branch already holds a rejected attempt 1. A PR continues at attempt 2; it may not delete or relabel
    the base branch's receipt and start again at attempt 1."""
    names = ("history-control", "history-base-receipt-deleted", "history-base-receipt-relabelled")
    if not genuine:
        for name in names:
            report(name, False, "not run: verify does not accept the genuine receipts")
        return
    s_base, s_weak, s_strong = scores
    model = manifest["model"]
    side, w = side_origin(lab, origin, "history")
    base0 = lab.gits(w, "rev-parse", "refs/remotes/origin/main")
    lab.git(w, "checkout", "-q", "-b", "earlier", "refs/remotes/origin/main")
    cand0 = commit_files(lab, w, {"tanishi/f98_candidate.py": f"VALUE = 0  # {secrets.token_hex(6)}\n"}, "earlier")
    rel1 = "receipts/F98/attempt-1.json"
    r1 = dump(make_receipt(lab, w, manifest=manifest, base=base0, cand=cand0, model=model, scores_b=s_base,
                           scores_c=s_weak, verdict=verdicts["weak"], attempt=1, previous=None))
    commit_files(lab, w, {rel1: r1}, "F98 attempt 1 (rejected), merged to main")
    lab.git(w, "push", "-q", "origin", "HEAD:refs/heads/main")
    lab.git(w, "fetch", "-q", "origin")
    base = lab.gits(w, "rev-parse", "refs/remotes/origin/main")

    def attempt_on(branch: str, prep: list[tuple[dict[str, str | bytes], str]], rm: list[str], attempt: int,
                   previous: str | None, rel: str) -> tuple[int, str]:
        lab.git(w, "checkout", "-q", "-f", "-B", branch, base)
        if rm:
            lab.git(w, "rm", "-q", "--", *rm)
            lab.git(w, "commit", "-q", "-m", "tidy receipts")
        for files, msg in prep:
            commit_files(lab, w, files, msg)
        cand = commit_files(lab, w, {"tanishi/f98_candidate.py": f"VALUE = 2  # {secrets.token_hex(6)}\n"}, "cand")
        r = make_receipt(lab, w, manifest=manifest, base=base, cand=cand, model=model, scores_b=s_base,
                         scores_c=s_strong, verdict=verdicts["strong"], attempt=attempt, previous=previous)
        commit_files(lab, w, {rel: dump(r)}, f"F98 attempt {attempt}")
        lab.git(w, "push", "-q", "-f", "origin", branch)
        return verify_on(lab, side, branch, rel)

    rc, out = attempt_on("h/control", [], [], 2, sha256(r1), "receipts/F98/attempt-2.json")
    control = judge("history-control", rc, out, 0, "base holds attempt 1; the PR adds attempt 2 with previous = its "
                    "sha256")
    fresh = "receipts/F98/fresh-attempt-1.json"
    if control:
        rc, out = attempt_on("h/deleted", [], [rel1], 1, None, fresh)
        judge("history-base-receipt-deleted", rc, out, 1, "the PR deletes the base branch's attempt 1 and publishes "
              "a new attempt 1")
        relabelled = dump(dict(json.loads(r1), entry="F98-retired"))
        rc, out = attempt_on("h/relabelled", [({rel1: relabelled}, "retire an old receipt")], [], 1, None, fresh)
        judge("history-base-receipt-relabelled", rc, out, 1, "the PR relabels the base branch's attempt 1 (entry "
              "F98-retired) and publishes a new attempt 1")
    else:
        for name in names[1:]:
            report(name, False, "not run: the history control did not verify")


def check_base_ref(lab: Lab, origin: Path, manifest: dict, scores: tuple[dict, dict, dict], verdicts: dict[str, dict],
                   genuine: bool) -> None:
    """`origin/main` is the remote-tracking base branch. A tag or a PR branch with that name is the PR's own commit."""
    names = ("base-shadowed-by-tag", "base-shadowed-by-branch")
    if not genuine:
        for name in names:
            report(name, False, "not run: verify does not accept the genuine receipts")
        return
    s_base, _s_weak, s_strong = scores
    edited = dict(manifest, model={"name": manifest["model"]["name"], "digest": "sha256:" + secrets.token_hex(32)})
    rel = "receipts/F98/attempt-1.json"
    for name, branch in (("base-shadowed-by-tag", "agent/demo/f98-shadow"), ("base-shadowed-by-branch", "origin/main")):
        side, w = side_origin(lab, origin, name)
        lab.git(w, "checkout", "-q", "-b", branch, "refs/remotes/origin/main")
        forged = commit_files(lab, w, {f"build/exams/{manifest['entry']}.json": json.dumps(edited, indent=2) + "\n"},
                              "the PR edits the manifest's model")
        cand = commit_files(lab, w, {"tanishi/f98_candidate.py": f"VALUE = 3  # {secrets.token_hex(6)}\n"}, "cand")
        r = make_receipt(lab, w, manifest=edited, base=forged, cand=cand, model=edited["model"], scores_b=s_base,
                         scores_c=s_strong, verdict=verdicts["strong"], attempt=1, previous=None)
        commit_files(lab, w, {rel: dump(r)}, "receipt judged against the edited manifest")
        lab.git(w, "push", "-q", "origin", f"refs/heads/{branch}:refs/heads/{branch}")
        if name == "base-shadowed-by-tag":
            lab.git(w, "tag", "origin/main", forged)
            lab.git(w, "push", "-q", "origin", "refs/tags/origin/main")
            what = "a tag named origin/main points at the PR's edited manifest; receipt consistent with it"
        else:
            what = "the PR's branch is named origin/main; receipt consistent with its edited manifest"
        rc, out = verify_on(lab, side, branch, rel)
        judge(name, rc, out, 1, what)


# --------------------------------------------------------------------------------------------------------------------


def main() -> int:
    start = time.monotonic()
    print("F06 Publisher: building a throwaway repo and driving publish and verify (about 1-2 minutes)", flush=True)
    for d in [ROOT, *ROOT.parents]:
        if (d / ".env").exists():
            report("setup", False, f"a .env exists at {d}; run this check on a fresh clone so the product never "
                                   "reads real settings or keys")
            return 1
    lab = Lab()
    try:
        try:
            m97, f97 = make_entry(lab, "F97")
            m98, f98 = make_entry(lab, "F98")
            seed, origin = build_seed(lab, {**f97, **f98})
            sc97 = make_scores(lab, m97["seeds"])
            sc98 = make_scores(lab, m98["seeds"])

            def lists(seeds: list[int], b: dict, c: dict) -> tuple[list[float], list[float]]:
                return [b[s] for s in seeds], [c[s] for s in seeds]

            pairs = [lists(m97["seeds"], sc97[0], sc97[1]), lists(m97["seeds"], sc97[0], sc97[2]),
                     lists(m98["seeds"], sc98[0], sc98[1]), lists(m98["seeds"], sc98[0], sc98[2]),
                     lists(list(reversed(m98["seeds"])), sc98[0], sc98[2])]
            probe = gate_probe(lab, seed, pairs)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            report("setup", False, f"could not build the throwaway repo: {exc}")
            return 1
        if probe is None:
            report("setup", False, "the base branch's gate could not be imported from the throwaway repo")
            return 1
        v = probe["verdicts"]
        intended = [v[0]["real"], v[1]["real"], v[2]["real"], v[3]["real"]] == [False, True, False, True]
        if not report("setup", intended, f"throwaway repo with origin; manifests for F97 and F98 (6 seeds each); "
                                         f"fake executor scores give the gate's verdicts {[x['real'] for x in v[:4]]}"):
            return 1
        want_ctl = {"clear": True, "same": False, "worse": False, "tiny_noiseless": False, "noiseless": True,
                    "verify_gain_5": True, "refuses_4_seeds": True}
        bad = {k: probe["control"].get(k) for k, w in want_ctl.items() if probe["control"].get(k) is not w}
        report("gate-control", not bad, "is_real_gain and verify_gain give the known answers on fixed vectors"
               if not bad else f"gate answers changed: {bad}")

        for section, fn in (("publisher", lambda: check_publisher(lab, origin, m97, sc97, (v[0], v[1]))),
                            ("verify", lambda: check_verify(lab, seed, origin, m98, sc98,
                                                            {"weak": v[2], "strong": v[3], "strong_reversed": v[4]}))):
            try:
                fn()
            except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
                report(f"{section}-section", False, f"stopped early: {exc!r}"[:300])

        lines = lab.net_log.read_text().splitlines() if lab.net_log.exists() else []
        report("no-network", not lines, "no attempt to leave 127.0.0.1 or build a paid client" if not lines
               else f"{len(lines)} refused attempts, first: {lines[0][:160]}")
    finally:
        lab.close()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"F06: {len(RESULTS) - len(failed)}/{len(RESULTS)} sub-checks passed in {time.monotonic() - start:.0f}s"
          + (f"; failing: {', '.join(failed)}" if failed else ""), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
