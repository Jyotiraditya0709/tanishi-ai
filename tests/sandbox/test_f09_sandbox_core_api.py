"""F09: tanishi.sandbox.core's public surface and helpers, each pinned by a fast test of its own: keyword-only
signatures, the files and folders a sandbox makes, run_python's plumbing, killing, clipping and the watchdog's disk cap.
The end-to-end sandbox tests cover the same code, but too slowly to count for every mutant."""
from __future__ import annotations

import inspect
import io
import os
import stat
import subprocess
import sys
import textwrap
import threading
import time
import types
import typing
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from tanishi.sandbox import backends, core
from tanishi.sandbox.core import PythonResult, Sandbox, SandboxResult

REPO = str(Path(core.__file__).resolve().parents[2])
PICK_BACKEND = backends.pick_backend  # the real ones, before a test stands in for them
PROCESS_CAP, KILL_RUN, POPEN, RUN = core._process_cap, Sandbox._kill_run, Sandbox.popen, Sandbox.run


def _child_env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = REPO + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def _assert_interfaces():
    """The keyword-only options and annotations of the functions a caller uses (checked from the callers' tests)."""
    K = inspect.Parameter.KEYWORD_ONLY
    assert all(inspect.signature(POPEN).parameters[n].kind is K for n in ("cwd", "stdin", "pass_fds"))
    assert inspect.signature(RUN).parameters["input"].kind is K
    assert typing.get_type_hints(POPEN)["cwd"] == str | os.PathLike | None
    assert typing.get_type_hints(RUN)["input"] == str | bytes | None
    assert typing.get_type_hints(KILL_RUN)["container"] == str | None
    assert typing.get_type_hints(PROCESS_CAP)["return"] == int | None
    assert typing.get_type_hints(core._Watch.__init__)["container"] == str | None
    assert typing.get_type_hints(PICK_BACKEND)["trusted"] == bool | None


@pytest.fixture
def asked(monkeypatch):
    """pick_backend stand-in: records what the sandbox asked for and answers sandbox-exec."""
    calls = []

    def pick(prefer_docker, network, trusted=None):
        calls.append({"prefer_docker": prefer_docker, "network": network, "trusted": trusted})
        return "sandbox-exec"

    monkeypatch.setattr(backends, "pick_backend", pick)
    return calls


# --- signatures ------------------------------------------------------------------------------------------------------


def test_options_are_keyword_only_and_annotated():
    for fn, names in [(Sandbox.__init__, ["worktree", "network", "prefer_docker", "trusted"]),
                      (Sandbox.popen, ["cwd", "stdin", "pass_fds"]), (Sandbox.run, ["input"]),
                      (core.run_python, ["stdin", "timeout_s"])]:
        params = inspect.signature(fn).parameters
        for n in names:
            assert params[n].kind is inspect.Parameter.KEYWORD_ONLY, (fn, n)
    assert typing.get_type_hints(Sandbox.popen)["cwd"] == str | os.PathLike | None
    assert typing.get_type_hints(Sandbox.run)["input"] == str | bytes | None
    hints = typing.get_type_hints(core.run_python)
    assert hints["script"] == str | bytes and hints["stdin"] == str | bytes | None
    assert typing.get_type_hints(core._process_cap)["return"] == int | None
    assert typing.get_type_hints(core._Watch.__init__)["container"] == str | None


def test_docker_is_preferred_unless_asked_otherwise(asked):
    Sandbox()
    Sandbox(prefer_docker=False, network=True, trusted=True)
    assert asked == [{"prefer_docker": True, "network": False, "trusted": None},
                     {"prefer_docker": False, "network": True, "trusted": True}]
    _assert_interfaces()


def test_a_worktree_must_exist(asked, tmp_path):
    with pytest.raises(FileNotFoundError):
        Sandbox(worktree=tmp_path / "missing")
    f = tmp_path / "file"
    f.write_text("x")
    with pytest.raises(ValueError):
        Sandbox(worktree=f)


@pytest.mark.parametrize("argv", [{"a"}, iter(["a"]), "a b", b"a", ["a", 1]])
def test_argv_must_be_a_list_of_strings(argv):
    with pytest.raises(TypeError):
        core._checked_argv(argv)
    with pytest.raises(ValueError):
        core._checked_argv([])
    assert core._checked_argv(("a", "b")) == ["a", "b"]


# --- what open() makes -----------------------------------------------------------------------------------------------


def test_open_makes_private_tags_and_folders_and_refuses_use_when_closed(asked):
    sb = Sandbox()
    with pytest.raises(RuntimeError, match="not open"):
        sb.popen(["true"])
    with sb:
        for p in sb._tag:
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        assert stat.S_IMODE(sb.workdir.stat().st_mode) == 0o700
        scratch = sb.scratch
    assert not scratch.exists()
    with pytest.raises(RuntimeError, match="not open"):
        sb.popen(["true"])  # closed: scratch is gone


def test_env_carries_lang_only_when_set(asked, monkeypatch):
    with Sandbox() as sb:
        monkeypatch.setenv("LANG", "C.UTF-8")
        assert sb.env()["LANG"] == "C.UTF-8"
        monkeypatch.delenv("LANG")
        assert "LANG" not in sb.env()


# --- popen under Docker --------------------------------------------------------------------------------------------


class _Stop(Exception):
    pass


def _docker_sb(monkeypatch, asked):
    seen = {}
    monkeypatch.setattr(core, "_docker_quiet", lambda *a: None)

    def argv_of(**kw):
        seen.update(kw)
        return ["docker", "run"]

    monkeypatch.setattr(backends, "docker_argv", argv_of)
    rec = types.SimpleNamespace(calls=[])

    class Sub:
        DEVNULL, PIPE = subprocess.DEVNULL, subprocess.PIPE

        @staticmethod
        def Popen(cmd, **kw):
            rec.calls.append(kw)
            raise _Stop

    monkeypatch.setattr(core, "subprocess", Sub)
    sb = Sandbox()
    sb.backend = "docker"
    return sb, seen, rec


def test_docker_passes_one_descriptor_only_with_stdout_left_to_it(monkeypatch, asked):
    sb, seen, rec = _docker_sb(monkeypatch, asked)
    with sb:
        for fds, out in [((5, 6), None), ((5,), subprocess.PIPE), ((5, 6), subprocess.DEVNULL)]:
            with pytest.raises(ValueError, match="at most one descriptor"):
                sb.popen(["prog"], pass_fds=fds, stdout=out)
        with pytest.raises(_Stop):
            sb.popen(["prog"], pass_fds=(7,))
        assert rec.calls[-1]["stdout"] == 7 and rec.calls[-1]["pass_fds"] == ()
        assert seen["name"] == f"tanishi-sb-{sb._token[:12]}-0"
        assert seen["env_names"] == [k for k in sb.env() if k != "PATH"] and "PATH" not in seen["env_names"]
        with pytest.raises(_Stop):
            sb.popen(["prog"])
        assert seen["name"] == f"tanishi-sb-{sb._token[:12]}-1" and rec.calls[-1]["stdout"] is None


# --- killing -------------------------------------------------------------------------------------------------------


class _FakeProc:
    def __init__(self, pid, alive=True):
        self.pid, self.alive, self.killed = pid, alive, 0

    def poll(self):
        return None if self.alive else 0

    def kill(self):
        self.killed += 1
        self.alive = False

    def wait(self, timeout=None):
        return 0


def test_kill_uses_the_runs_container_and_kills_only_a_live_process(monkeypatch, asked):
    sb = Sandbox()
    runs = []
    monkeypatch.setattr(sb, "_kill_run", lambda proc, container: runs.append((proc, container)))
    p = _FakeProc(11)
    sb._watches[11] = types.SimpleNamespace(container="c-1")
    sb.kill(p)
    q = _FakeProc(12)
    sb.kill(q)  # no watch: not a container
    assert runs == [(p, "c-1"), (q, None)]
    _assert_interfaces()


def test_kill_run_kills_the_process_only_if_it_still_runs(monkeypatch, asked):
    sb = Sandbox()
    quiet = []
    monkeypatch.setattr(core, "_docker_quiet", lambda *a: quiet.append(a))
    live, dead = _FakeProc(21), _FakeProc(22, alive=False)
    sb._kill_run(live, "c-9")
    sb._kill_run(dead, "c-9")
    assert live.killed == 1 and dead.killed == 0 and quiet == [("kill", "c-9")] * 2


def test_kill_all_hands_only_live_processes_to_the_process_sweep(monkeypatch, asked):
    sb = Sandbox()
    swept = []
    monkeypatch.setattr(core, "_kill_members", lambda s, roots: swept.append(set(roots)))
    live, dead = _FakeProc(31), _FakeProc(32, alive=False)
    sb._procs = [live, dead]
    sb._kill_all()
    assert swept == [{31}] and live.killed == 1 and dead.killed == 0


def test_kill_members_sweeps_again_without_waiting_long(monkeypatch, asked):
    sb = Sandbox()
    passes = []

    def procs(_sb):
        passes.append(1)
        return {} if len(passes) > 2 else {41: core._Proc(41, 1, 0, True)}

    monkeypatch.setattr(core, "_processes", procs)
    monkeypatch.setattr(core.os, "kill", lambda pid, sig: None)
    start = time.monotonic()
    core._kill_members(sb, set())
    assert len(passes) == 3 and time.monotonic() - start < 0.5  # 20 ms between passes, not seconds


# --- run() and run_python ------------------------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "darwin", reason="runs a real candidate under sandbox-exec")
def test_run_feeds_input_from_a_daemon_thread(monkeypatch, asked):
    made = []

    class Thread(threading.Thread):
        def __init__(self, *a, **k):
            made.append(k.get("daemon"))
            super().__init__(*a, **k)

    monkeypatch.setattr(core, "threading", types.SimpleNamespace(Thread=Thread))
    with Sandbox() as sb:
        res = sb.run([sys.executable, "-I", "-c", "import sys; print(sys.stdin.read())"], input="hello")
    assert res.stdout.strip() == "hello"
    assert made and all(d is True for d in made)  # the feeder and both readers never keep Python alive


def _run_python_recorded(monkeypatch, asked, script, stdin):
    seen = {}

    def run(self, argv, *, input=None):
        seen["argv"], seen["input"] = argv, input
        seen["script"] = (self.workdir / "script.py").read_bytes()
        seen["network"], seen["trusted"] = self.network, self.trusted
        return SandboxResult(3, "o" * 70_000, "é" * 40_000, True, 0.1)

    monkeypatch.setattr(Sandbox, "run", run)
    res = core.run_python(script, stdin=stdin, timeout_s=2.5)
    _assert_interfaces()
    return res, seen


@pytest.mark.parametrize("script, stdin, want_script, want_input", [
    ("print('é')\n", None, "print('é')\n".encode(), b""),
    (b"print(1)\n", "text in", b"print(1)\n", "text in"),
    ("x = 1\n", b"bytes in", b"x = 1\n", b"bytes in"),
])
def test_run_python_writes_the_script_to_scratch_and_runs_it_untrusted_offline(monkeypatch, asked, script, stdin,
                                                                             want_script, want_input):
    res, seen = _run_python_recorded(monkeypatch, asked, script, stdin)
    assert seen["argv"] == [sys.executable, "-I", "script.py"]
    assert seen["script"] == want_script and seen["input"] == want_input
    assert (seen["network"], seen["trusted"]) == (False, False)
    assert asked[-1] == {"prefer_docker": True, "network": False, "trusted": False}
    assert (res.returncode, res.timed_out) == (3, True)
    assert res.stdout == "o" * 64 * 1024 and len(res.stderr.encode()) == 64 * 1024


def test_python_results_are_frozen_and_unpack_as_returncode_and_stdout():
    res = PythonResult(1, "out", "err", False)
    code, out = res
    assert (code, out) == (1, "out")
    with pytest.raises(FrozenInstanceError):
        res.stdout = "x"


def test_clip_keeps_exactly_the_output_limit_in_bytes():
    assert core._clip("a" * 70_000) == "a" * 65_536
    assert core._clip("é" * 40_000) == "é" * 32_768  # 2 bytes each: 65,536 bytes
    assert core._clip("ab") == "ab"


# --- the output capture --------------------------------------------------------------------------------------------


class _Chunks:
    def __init__(self, n_bytes, chunk):
        self.left, self.chunk, self.reads = n_bytes, chunk, 0

    def read1(self, n):
        self.reads += 1
        k = min(self.chunk, self.left, n)
        self.left -= k
        return b"x" * k


def test_capture_keeps_exactly_the_first_8_mib_and_reads_the_rest():
    pipe = _Chunks(9 * 1024 * 1024 + 123, 65_531)  # reads that do not line up with the limit
    cap = core._Capture(pipe)
    cap.join(30)
    assert len(cap._buf) == 8 * 1024 * 1024 and pipe.left == 0  # the candidate never blocks on a full pipe


def test_watch_and_capture_threads_never_keep_python_alive():
    code = textwrap.dedent("""
        import types
        from tanishi.sandbox import core

        class Forever:
            pid = 1
            def poll(self):
                return None

        sb = types.SimpleNamespace(wall_seconds=1000, memory_mb=1, max_disk_mb=1, max_processes=1,
                                   scratch="/nonexistent-f09", _disk_base=0, _kill_run=lambda p, c: None)
        core._Watch(sb, Forever(), "c-1")
        print("done")
        """)
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=15, env=_child_env(),
                          check=False)
    assert done.returncode == 0 and done.stdout.strip() == "done", done


# --- the watchdog --------------------------------------------------------------------------------------------------


class _Lives:
    pid = 4242

    def __init__(self, seconds):
        self.until = time.monotonic() + seconds

    def poll(self):
        return None if time.monotonic() < self.until else 0


def _sb(**kw):
    kills = []
    sb = types.SimpleNamespace(wall_seconds=30, memory_mb=1, max_disk_mb=1, max_processes=5, scratch="/s",
                               _disk_base=100, _kill_run=lambda p, c: kills.append(c))
    sb.__dict__.update(kw)
    return sb, kills


def test_a_run_exactly_at_its_disk_cap_is_not_stopped(monkeypatch):
    monkeypatch.setattr(core, "POLL_S", 0.005)
    monkeypatch.setattr(core, "_processes", lambda s: {})
    monkeypatch.setattr(core, "_disk_use", lambda p: 100 + 1024 * 1024)  # base + exactly 1 MiB
    sb, kills = _sb()
    w = core._Watch(sb, _Lives(0.05), "c-1")
    w.join()
    assert w.limit is None and kills == []


def test_the_watchdog_notices_the_end_of_a_run_within_a_poll(monkeypatch):
    monkeypatch.setattr(core, "_processes", lambda s: {})
    monkeypatch.setattr(core, "_disk_use", lambda p: 0)
    sb, _kills = _sb()
    start = time.monotonic()
    w = core._Watch(sb, _Lives(0.05), "c-1")
    w.join()
    assert time.monotonic() - start < 0.6  # POLL_S is 0.1 s


# --- the cleanup helpers -------------------------------------------------------------------------------------------


def test_unlock_changes_only_what_blocks_a_delete(tmp_path):
    tree = tmp_path / "tree"
    (tree / "open").mkdir(parents=True)
    os.chmod(tree / "open", 0o755)
    (tree / "file.txt").write_text("x")
    os.chmod(tree / "file.txt", 0o644)
    (tree / "a" / "b").mkdir(parents=True)
    os.chmod(tree / "a" / "b", 0)
    os.chmod(tree / "a", 0o500)
    try:
        core._unlock(tree)
        modes = {p: stat.S_IMODE((tree / p).stat().st_mode) for p in ("open", "file.txt", "a", "a/b")}
    finally:
        for p in ("a", "a/b"):
            os.chmod(tree / p, 0o700)
    assert modes == {"open": 0o755, "file.txt": 0o644, "a": 0o700, "a/b": 0o700}


def test_unlock_asks_for_flags_only_where_there_are_some(tmp_path, monkeypatch):
    (tmp_path / "f").write_text("x")
    cleared = []
    monkeypatch.setattr(os, "chflags", lambda p, flags, follow_symlinks=True: cleared.append(p), raising=False)
    real_lstat = os.lstat

    def lstat(p, *a, **k):
        st = real_lstat(p, *a, **k)
        return types.SimpleNamespace(st_mode=st.st_mode)  # a platform whose stat has no st_flags

    monkeypatch.setattr(os, "lstat", lstat)
    core._unlock(tmp_path)
    monkeypatch.undo()
    if hasattr(os, "chflags"):
        monkeypatch.setattr(os, "chflags", lambda p, flags, follow_symlinks=True: cleared.append(p))
        core._unlock(tmp_path)  # real stat: st_flags is 0 everywhere here
    assert cleared == []


@pytest.mark.skipif(not hasattr(os, "chflags") or not hasattr(stat, "UF_NODUMP"), reason="BSD/macOS file flags")
def test_unlock_clears_the_flags_of_a_dangling_link(tmp_path):
    link = tmp_path / "dangling"
    link.symlink_to(tmp_path / "nowhere")
    try:
        os.chflags(link, stat.UF_NODUMP, follow_symlinks=False)
    except (OSError, NotImplementedError):
        pytest.skip("no flags on links here")
    core._unlock(link)
    assert os.lstat(link).st_flags == 0


def test_force_rmtree_leaves_the_parent_alone_when_a_link_was_in_the_way(tmp_path, monkeypatch):
    parent = tmp_path / "parent"
    root = parent / "scratch"
    root.mkdir(parents=True)
    os.chmod(parent, 0o755)
    (root / "to-parent").symlink_to(parent)
    os.chmod(root, 0o500)  # the link cannot be removed until the fallback opens root
    real_unlock = core._unlock
    n = []

    def unlock_not_top(p):
        n.append(p)
        if len(n) > 1:
            real_unlock(p)

    monkeypatch.setattr(core, "_unlock", unlock_not_top)
    try:
        core._force_rmtree(root)
        mode = stat.S_IMODE(parent.stat().st_mode)
    finally:
        monkeypatch.undo()
        if root.exists():
            os.chmod(root, 0o700)
    assert not root.exists() and mode == 0o755


def _fake_bin(tmp_path, monkeypatch, name, body):
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    exe = d / name
    exe.write_text("#!/bin/sh\n" + body)
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{d}{os.pathsep}{os.environ.get('PATH', '')}")
    return str(exe)


def test_docker_quiet_keeps_dockers_output_and_failure_to_itself(tmp_path, monkeypatch, capfd):
    _fake_bin(tmp_path, monkeypatch, "docker", "echo LOUD; echo LOUD >&2; exit 3\n")
    core._docker_quiet("rm", "-f", "c-1")
    out, err = capfd.readouterr()
    assert "LOUD" not in out and "LOUD" not in err


def test_ps_exiting_non_zero_still_counts(tmp_path, monkeypatch, asked):
    """BSD ps exits 1 when nothing matched a filter; its output is read either way."""
    _fake_bin(tmp_path, monkeypatch, "ps", "printf '  101     1   2048 S\\n  102   101      8 R\\n'; exit 1\n")

    class SysAs:
        platform = "darwin"

        def __getattr__(self, n):
            return getattr(sys, n)

    monkeypatch.setattr(core, "sys", SysAs())
    monkeypatch.setattr(backends, "in_darwin_sandbox", lambda pid, tag: False)
    sb = Sandbox()
    sb._tag = ("y", "n")
    assert set(core._processes(sb)) == {101, 102}
    assert core._process_cap(10) == 2 + 10


def test_reading_a_pipe_in_chunks_is_not_bounded_by_the_chunk_size():
    data = io.BytesIO(b"y" * 200_000)
    cap = core._Capture(data)
    cap.join(10)
    assert cap.text() == "y" * 200_000


# --- the watchdog and the capture run in the test's own thread, on a clock the test drives ------------------------


class _Clock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s


class _InlineThread:
    def __init__(self, target, daemon=None):
        self.target, self.daemon = target, daemon

    def start(self):
        self.target()

    def join(self, timeout=None):
        pass


@pytest.fixture
def inline(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(core, "time", clock)
    monkeypatch.setattr(core, "threading", types.SimpleNamespace(Thread=_InlineThread))
    monkeypatch.setattr(core, "_processes", lambda s: {})
    return clock


class _Until:
    pid = 4242

    def __init__(self, clock, t):
        self.clock, self.t, self.polls = clock, t, 0

    def poll(self):
        self.polls += 1
        return None if self.clock.t < self.t else 0


def test_watch_adds_up_scratch_every_disk_poll_and_checks_every_poll(inline, monkeypatch):
    scans = []
    monkeypatch.setattr(core, "_disk_use", lambda p: scans.append(inline.t) or 0)
    sb, kills = _sb()
    proc = _Until(inline, 1.25)
    w = core._Watch(sb, proc, "c-1")
    assert w.limit is None and kills == []
    assert len(scans) == 3  # about 0, 0.5 and 1.0 s: DISK_POLL_S apart
    assert proc.polls == 14  # every POLL_S (0.1 s) until 1.25 s, then the exit is seen


def test_watch_checks_the_deadline_and_the_disk_poll_at_their_exact_time(inline, monkeypatch):
    monkeypatch.setattr(core, "POLL_S", 0.25)  # binary-exact steps: 0.25, 0.5, ...
    scans = []
    monkeypatch.setattr(core, "_disk_use", lambda p: scans.append(inline.t) or 0)
    sb, kills = _sb(wall_seconds=1.5)
    w = core._Watch(sb, _Until(inline, 99), "c-1")
    assert (w.limit, w.timed_out, kills) == ("wall", True, ["c-1"])
    assert inline.t == 1.5  # stopped at the deadline, not a poll later
    assert scans == [0.0, 0.5, 1.0]


def test_capture_reads_in_the_callers_thread_too(inline):
    pipe = _Chunks(9 * 1024 * 1024 + 123, 65_531)
    cap = core._Capture(pipe)
    assert len(cap._buf) == 8 * 1024 * 1024 and pipe.left == 0


def test_run_returns_what_the_run_did_through_popens_keyword_interface(monkeypatch, asked):
    calls = []

    class Proc:
        pid, returncode, stdin = 77, 4, None

        def __init__(self):
            self.stdout, self.stderr = io.BytesIO(b"out"), io.BytesIO(b"err")

        def wait(self):
            return 4

    def popen(self, argv, **kw):
        calls.append((argv, kw))
        p = Proc()
        self._watches[p.pid] = types.SimpleNamespace(join=lambda: None, container=None, timed_out=False, limit=None)
        return p

    monkeypatch.setattr(Sandbox, "popen", popen)
    monkeypatch.setattr(Sandbox, "_kill_run", lambda self, proc, container: None)
    with Sandbox() as sb:
        res = sb.run(["prog"])
    assert (res.returncode, res.stdout, res.stderr, res.timed_out, res.limit) == (4, "out", "err", False, None)
    assert calls == [(["prog"], {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE})]
    _assert_interfaces()
