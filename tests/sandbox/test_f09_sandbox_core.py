"""F09: tanishi.sandbox.core, the parts the end-to-end sandbox tests do not pin: how popen builds each backend's
command, the watchdog's limits at their boundaries, process discovery (macOS `ps`, Linux /proc) against recorded
inputs, and the clean-up helpers on the inputs that make them take their fallback paths. Everything here runs on any
OS: platform branches are reached by standing in for `sys.platform` and the files they read."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
import threading
import time
import types
import typing
import warnings
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from tanishi.sandbox import backends, core
from tanishi.sandbox.core import Sandbox, SandboxResult, _Proc

REPO = str(Path(core.__file__).resolve().parents[2])
PROCESS_CAP = core._process_cap  # the real one, before a test stands in for it


class _SysAs:
    """`sys` with another platform name; everything else is the real module."""

    def __init__(self, platform: str):
        self.platform = platform

    def __getattr__(self, name):
        return getattr(sys, name)


class _Stop(Exception):
    pass


class _SubprocessRecorder:
    """`subprocess` for core only: Popen records its call and stops popen() before anything starts."""

    def __init__(self):
        self.calls = []

    def Popen(self, cmd, **kw):
        self.calls.append((cmd, kw))
        raise _Stop

    def __getattr__(self, name):
        return getattr(subprocess, name)


@pytest.fixture
def no_backend_probe(monkeypatch):
    chosen = {"backend": "sandbox-exec"}
    monkeypatch.setattr(backends, "pick_backend", lambda prefer_docker, network, trusted=None: chosen["backend"])
    return chosen


# --- construction ----------------------------------------------------------------------------------------------------


def test_defaults_are_the_documented_limits(no_backend_probe):
    sb = Sandbox()
    assert (sb.cpu_seconds, sb.memory_mb, sb.wall_seconds) == (10, 512, 30)
    assert (sb.max_processes, sb.max_disk_mb, sb.network, sb.trusted) == (64, 128, False, None)


def test_a_limit_below_one_is_still_a_limit(no_backend_probe):
    sb = Sandbox(cpu_seconds=0.5, memory_mb=0.5, wall_seconds=0.25, max_disk_mb=0.5)
    assert (sb.cpu_seconds, sb.memory_mb, sb.wall_seconds, sb.max_disk_mb) == (0.5, 0.5, 0.25, 0.5)
    for bad in (0, -1, float("nan"), float("inf"), True, None, "5"):
        with pytest.raises(ValueError):
            Sandbox(cpu_seconds=bad)


@pytest.mark.parametrize("name", [7, "1BAD", "BAD-NAME", "", "HOME", "TANISHI_HOME", "TANISHI_CORE_STATE_DB", "TMPDIR"])
def test_env_passthrough_refuses_what_is_not_a_plain_free_name(no_backend_probe, name):
    with pytest.raises(ValueError):
        Sandbox(env_passthrough=[name])


def test_env_passthrough_takes_plain_names(no_backend_probe):
    assert Sandbox(env_passthrough=["MY_VAR", "_X1"]).env_passthrough == ("MY_VAR", "_X1")


def test_results_and_process_records_are_frozen():
    res = SandboxResult(0, "", "", False, 0.1)
    with pytest.raises(FrozenInstanceError):
        res.returncode = 1
    with pytest.raises(FrozenInstanceError):
        _Proc(1, 0, 0, False).marked = True


def test_annotations_resolve_to_the_documented_types():
    hints = typing.get_type_hints(Sandbox.__init__)
    assert hints["worktree"] == str | os.PathLike | None
    assert typing.get_type_hints(Sandbox._kill_run)["container"] == str | None


# --- read paths and what a candidate may list ------------------------------------------------------------------------


def test_home_a_folder_holding_it_and_a_missing_path_are_never_readable(tmp_path):
    home = Path.home().resolve()
    for p in (home, home.parent, Path(home.anchor)):
        with pytest.raises(ValueError):
            core.checked_read_path(p)
    with pytest.raises(OSError):
        core.checked_read_path(tmp_path / "does-not-exist")


def test_homes_fall_back_to_home_when_the_password_database_cannot_say(monkeypatch):
    import pwd

    def missing(_uid):
        raise KeyError("no such user")

    monkeypatch.setattr(pwd, "getpwuid", missing)
    assert core._homes() == {Path.home().resolve()}
    monkeypatch.setitem(sys.modules, "pwd", None)  # `import pwd` raises ImportError
    assert core._homes() == {Path.home().resolve()}


def test_listable_parents_are_listed_once_and_never_a_home_or_a_read_path(tmp_path):
    a, b = tmp_path / "p" / "a", tmp_path / "p" / "b"
    a.mkdir(parents=True)
    b.mkdir()
    parent = str(tmp_path / "p")
    assert core._listable_parents((str(a), str(b))) == (parent,)
    assert core._listable_parents((parent, str(a))) == (str(tmp_path),)  # `parent` is itself read, not just listed
    in_home = Path.home().resolve() / "f09-listable"
    assert core._listable_parents((str(in_home),)) == ()


# --- popen: the command each backend gets -----------------------------------------------------------------------------


def _popen_cmd(monkeypatch, sb: Sandbox, argv, **kw):
    rec = _SubprocessRecorder()
    monkeypatch.setattr(core, "subprocess", rec)
    with pytest.raises(_Stop):
        sb.popen(argv, **kw)
    monkeypatch.setattr(core, "subprocess", subprocess)
    (cmd, popen_kw), = rec.calls
    return cmd, popen_kw


def test_popen_under_sandbox_exec_runs_the_launcher_with_the_limits_and_profile(monkeypatch, no_backend_probe,
                                                                             tmp_path):
    monkeypatch.setattr(core, "_process_cap", lambda n: 1234)
    read = tmp_path / "pkg"
    read.mkdir()
    with Sandbox(cpu_seconds=0.5, max_disk_mb=3, read_paths=[read]) as sb:
        cmd, kw = _popen_cmd(monkeypatch, sb, ["prog", "arg"])
        assert cmd[:4] == [sys.executable, "-I", "-S", core._LAUNCH]
        assert json.loads(cmd[4]) == {"cpu": 1, "fsize": 3 * 1024 * 1024, "nproc": 1234, "landlock": None}
        profile = backends.darwin_profile(str(sb.scratch), [str(read)], False, sb._tag, list(sb.list_paths))
        assert cmd[5:] == [backends.SANDBOX_EXEC, "-p", profile, "prog", "arg"]
        assert kw["start_new_session"] is True
        assert kw["cwd"] == sb.workdir and kw["env"] == sb.env()
    assert typing.get_type_hints(PROCESS_CAP)["return"] == int | None  # what popen relies on
    assert typing.get_type_hints(core._Watch.__init__)["container"] == str | None


@pytest.mark.parametrize("network", [False, True])
def test_popen_under_landlock_hands_the_rules_and_network_choice_to_the_launcher(monkeypatch, no_backend_probe,
                                                                                tmp_path, network):
    no_backend_probe["backend"] = "landlock"
    monkeypatch.setattr(core, "_process_cap", lambda n: None)
    with Sandbox(cpu_seconds=2.2, max_disk_mb=0.5, network=network) as sb:
        cmd, kw = _popen_cmd(monkeypatch, sb, ["prog"])
        cfg = json.loads(cmd[4])
        assert cfg["cpu"] == 3 and cfg["fsize"] == 512 * 1024 and cfg["nproc"] is None
        assert cfg["landlock"] == {"rules": backends.landlock_rules(str(sb.scratch), [], []), "deny_net": not network}
        assert cmd[5:] == ["prog"]
        assert kw["start_new_session"] is True


def test_popen_under_docker_builds_docker_run_with_the_rounded_limits(monkeypatch, no_backend_probe):
    no_backend_probe["backend"] = "docker"
    monkeypatch.setattr(core, "_docker_quiet", lambda *a: None)
    seen = {}

    def argv_of(**kw):
        seen.update(kw)
        return ["docker", "run", "..."]

    monkeypatch.setattr(backends, "docker_argv", argv_of)
    with Sandbox(cpu_seconds=0.4, memory_mb=1.5, wall_seconds=7.2, max_disk_mb=2.5, max_processes=3) as sb:
        cmd, kw = _popen_cmd(monkeypatch, sb, ["prog"], stdout=subprocess.DEVNULL, pass_fds=(5,))
    assert cmd == ["docker", "run", "..."]
    assert seen["cpu_seconds"] == 1 and seen["memory_mb"] == 6 and seen["wall_seconds"] == 13
    assert seen["max_processes"] == 3 and seen["max_disk_mb"] == 3 and seen["fds"] == (5,)
    assert kw["stdout"] == 5 and kw["pass_fds"] == () and kw["start_new_session"] is True
    assert kw["env"]["DOCKER_CONFIG"] == backends.docker_config_dir()
    with Sandbox(memory_mb=100) as sb:
        _popen_cmd(monkeypatch, sb, ["prog"])
    assert seen["memory_mb"] == 100


# --- the worktree copy -------------------------------------------------------------------------------------------------


def test_the_private_folders_are_private_and_links_are_copied_as_links(no_backend_probe, tmp_path):
    secret = tmp_path / "outside.txt"
    secret.write_text("outside")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "link").symlink_to(secret)
    (repo / "plain.txt").write_text("plain")
    with Sandbox(worktree=repo) as sb:
        for d in (sb.home, sb.home / ".tanishi", sb.home / "tmp"):
            assert stat.S_IMODE(d.stat().st_mode) == 0o700, d
        copied = sb.workdir / "link"
        assert copied.is_symlink() and os.readlink(copied) == str(secret)
        assert (sb.workdir / "plain.txt").read_text() == "plain"


def test_not_copied_drops_what_cannot_be_inspected_and_keeps_looking(tmp_path, monkeypatch):
    os.mkfifo(tmp_path / "fifo")
    (tmp_path / "ok.txt").write_text("x")
    names = ["missing", "fifo", "ok.txt", ".env.local", ".git"]
    assert core._not_copied(str(tmp_path), names) == ["missing", "fifo", ".env.local", ".git"]


# --- killing -----------------------------------------------------------------------------------------------------------


def test_kill_all_removes_containers_and_kills_live_processes(monkeypatch, no_backend_probe):
    removed = []
    monkeypatch.setattr(core, "_docker_quiet", lambda *a: removed.append(a))
    sb = Sandbox()
    sb.backend = "docker"  # so only the per-process kill below can stop it
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    sb._procs, sb._containers = [proc], ["c-1", "c-2"]
    start = time.monotonic()
    sb._kill_all()
    assert proc.poll() is not None and time.monotonic() - start < 4
    assert removed == [("rm", "-f", "c-1"), ("rm", "-f", "c-2")]
    assert sb._procs == [] and sb._watches == {}


def test_kill_all_does_not_wait_forever_for_a_process_that_will_not_die(no_backend_probe):
    class Stuck:
        pid = 999_999

        def poll(self):
            return None

        def kill(self):
            pass

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("stuck", timeout)

    sb = Sandbox()
    sb.backend = "docker"
    sb._procs = [Stuck(), Stuck()]
    sb._kill_all()
    assert sb._procs == []


def test_docker_quiet_runs_docker_with_its_config_and_swallows_failures(monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        raise calls_raise.pop(0)

    calls_raise = [OSError("no docker"), subprocess.TimeoutExpired("docker", 30)]
    monkeypatch.setattr(core.shutil, "which", lambda name: "/opt/f09/docker" if name == "docker" else None)
    monkeypatch.setattr(core, "subprocess", types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired))
    core._docker_quiet("kill", "c-1")
    core._docker_quiet("rm", "-f", "c-1")
    assert [c[0] for c in calls] == [["/opt/f09/docker", "kill", "c-1"], ["/opt/f09/docker", "rm", "-f", "c-1"]]
    assert calls[0][1]["env"]["DOCKER_CONFIG"] == backends.docker_config_dir()


def _fake_procs(table):
    return {pid: _Proc(pid, ppid, 0, marked) for pid, (ppid, marked) in table.items()}


def test_members_are_the_roots_the_marked_and_all_their_descendants():
    procs = _fake_procs({1: (0, False), 10: (1, False), 11: (10, False), 12: (11, False), 50: (2, True),
                         51: (50, False), 70: (3, False), 71: (70, False)})
    assert core._members(procs, {1}) == {1, 10, 11, 12, 50, 51}
    assert core._members(procs, {999}) == {50, 51}  # a root that is gone adds nothing
    assert core._members(_fake_procs({5: (1, False), 6: (5, False), 7: (6, False)}), {5}) == {5, 6, 7}


def test_kill_members_kills_until_none_is_left_and_ignores_the_gone_and_the_forbidden(monkeypatch, no_backend_probe):
    sb = Sandbox()
    alive = {101: (1, True), 102: (101, False), 103: (101, False)}
    killed = []

    def fake_kill(pid, sig):
        killed.append(pid)
        if pid == 102:
            raise ProcessLookupError
        if pid == 103:
            raise PermissionError
        alive.pop(pid, None)

    def fake_processes(_sb):
        if len(killed) >= 3:  # after one pass: what could be killed is gone, the rest has exited too
            alive.clear()
        return _fake_procs(alive)

    monkeypatch.setattr(core, "_processes", fake_processes)
    monkeypatch.setattr(core.os, "kill", fake_kill)
    core._kill_members(sb, {101})
    assert sorted(killed) == [101, 102, 103] and not alive


# --- clean-up helpers --------------------------------------------------------------------------------------------------


def test_force_rmtree_removes_what_unlock_left_locked(tmp_path, monkeypatch):
    """The fallback when rmtree still hits a refusal: an unwritable folder, a folder that cannot be opened (rmtree
    reports that as os.open), a link to a folder (removed, its target untouched)."""
    root = tmp_path / "scratch"
    (root / "shut" / "deeper").mkdir(parents=True)
    (root / "shut" / "deeper" / "f").write_text("x")
    (root / "plain.txt").write_text("x")
    target = tmp_path / "target"
    target.mkdir(mode=0o755)
    os.chmod(target, 0o755)
    (root / "locked").mkdir()
    (root / "locked" / "to-target").symlink_to(target)
    os.chmod(root / "locked", 0o500)
    os.chmod(root / "shut" / "deeper", 0)
    os.chmod(root / "shut", 0)
    os.chmod(root, 0o500)
    calls = []
    real_unlock = core._unlock

    def unlock_but_not_the_top(p):
        calls.append(p)
        if len(calls) > 1:
            real_unlock(p)

    monkeypatch.setattr(core, "_unlock", unlock_but_not_the_top)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")  # the rmtree call matches this Python (onexc from 3.12, onerror before)
            core._force_rmtree(root)
        target_mode = stat.S_IMODE(target.stat().st_mode)
    finally:
        for dirpath, dirnames, _ in os.walk(tmp_path):
            for d in dirnames:
                os.chmod(os.path.join(dirpath, d), 0o700)
    assert not root.exists()
    assert target_mode == 0o755


def test_force_rmtree_opens_the_parent_only_for_its_owner(tmp_path, monkeypatch):
    parent = tmp_path / "parent"
    (parent / "scratch").mkdir(parents=True)
    os.chmod(parent, 0o500)  # the scratch folder itself cannot be removed until the parent is writable
    monkeypatch.setattr(core, "_unlock", lambda p: None)
    try:
        core._force_rmtree(parent / "scratch")
        mode = stat.S_IMODE(parent.stat().st_mode)
    finally:
        os.chmod(parent, 0o700)
    assert not (parent / "scratch").exists()
    assert mode == 0o700


def test_force_rmtree_never_raises_when_the_fallback_is_refused_too(tmp_path, monkeypatch):
    parent = tmp_path / "parent"
    (parent / "scratch").mkdir(parents=True)
    os.chmod(parent, 0o500)
    real_chmod = os.chmod

    def refuse_parent(p, mode, *a, **k):
        if str(p) == str(parent):
            raise PermissionError(1, "refused")
        return real_chmod(p, mode, *a, **k)

    monkeypatch.setattr(core, "_unlock", lambda p: None)
    monkeypatch.setattr(os, "chmod", refuse_parent)
    try:
        core._force_rmtree(parent / "scratch")  # close() reports what is left; this never raises
    finally:
        monkeypatch.undo()
        os.chmod(parent, 0o700)
    assert (parent / "scratch").exists()


def test_removing_a_link_the_candidate_left_never_touches_its_target(tmp_path):
    """rollback() removes each child of scratch with _force_rmtree. A candidate can leave a link there to any folder of
    the user's; removing it must not unlock, re-permission or clear flags of anything it points to."""
    outside = tmp_path / "users-folder"
    (outside / "closed").mkdir(parents=True)
    os.chmod(outside / "closed", 0o500)
    (outside / "file").write_text("x")
    flagged = hasattr(os, "chflags") and hasattr(stat, "UF_NODUMP")
    if flagged:
        os.chflags(outside / "file", stat.UF_NODUMP)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "work").symlink_to(outside)
    try:
        core._force_rmtree(scratch / "work")
        closed_mode = stat.S_IMODE((outside / "closed").stat().st_mode)
        flags = os.stat(outside / "file").st_flags if flagged else None
    finally:
        os.chmod(outside / "closed", 0o700)
        if flagged:
            os.chflags(outside / "file", 0)
    assert not (scratch / "work").is_symlink()
    assert closed_mode == 0o500
    if flagged:
        assert flags == stat.UF_NODUMP


def test_force_rmtree_of_a_link_that_cannot_be_removed_does_not_raise(tmp_path):
    d = tmp_path / "ro"
    d.mkdir()
    (d / "link").symlink_to(tmp_path)
    os.chmod(d, 0o500)
    try:
        core._force_rmtree(d / "link")
        assert (d / "link").is_symlink()  # left in place, quietly: its folder is not writable
    finally:
        os.chmod(d, 0o700)


needs_chflags = pytest.mark.skipif(not hasattr(os, "chflags") or not hasattr(stat, "UF_NODUMP"),
                                   reason="file flags are a BSD/macOS feature")


@needs_chflags
def test_unlock_clears_the_links_own_flags_not_its_targets(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("x")
    os.chflags(target, stat.UF_NODUMP)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "file").write_text("x")
    os.chflags(tree / "file", stat.UF_NODUMP)
    link = tree / "link"
    link.symlink_to(target)
    try:
        os.chflags(link, stat.UF_NODUMP, follow_symlinks=False)
    except (OSError, NotImplementedError):
        pytest.skip("this file system has no flags on links")
    try:
        core._unlock(tree)
        assert os.lstat(tree / "file").st_flags == 0
        assert os.lstat(link).st_flags == 0
        assert os.stat(target).st_flags == stat.UF_NODUMP
    finally:
        os.chflags(target, 0)


@needs_chflags
@pytest.mark.parametrize("error", [OSError(1, "refused"), NotImplementedError("no flags here")])
def test_unlock_carries_on_when_flags_cannot_be_cleared(tmp_path, monkeypatch, error):
    (tmp_path / "f").write_text("x")
    os.chflags(tmp_path / "f", stat.UF_NODUMP)

    def refuse(*a, **k):
        raise error

    monkeypatch.setattr(os, "chflags", refuse)
    sub = tmp_path / "sub"
    sub.mkdir(mode=0o500)
    os.chmod(sub, 0o500)
    core._unlock(tmp_path)
    monkeypatch.undo()
    os.chflags(tmp_path / "f", 0)
    assert stat.S_IMODE(sub.stat().st_mode) == 0o700  # the walk went on past the refusal


def test_unlock_carries_on_when_a_folder_cannot_be_reopened(tmp_path, monkeypatch):
    shut = tmp_path / "shut"
    shut.mkdir()
    os.chmod(shut, 0)
    real_chmod = os.chmod

    def refuse(p, mode, *a, **k):
        if str(p) == str(shut):
            raise PermissionError(1, "refused")
        return real_chmod(p, mode, *a, **k)

    monkeypatch.setattr(os, "chmod", refuse)
    try:
        core._unlock(tmp_path)
    finally:
        monkeypatch.undo()
        os.chmod(shut, 0o700)


def test_disk_use_skips_a_file_that_vanished_and_counts_the_rest(tmp_path, monkeypatch):
    (tmp_path / "kept").write_bytes(b"x" * 10000)
    real_lstat = os.lstat

    def lstat(p, *a, **k):
        if os.path.basename(p) == "gone":
            raise FileNotFoundError(p)
        return real_lstat(p, *a, **k)

    monkeypatch.setattr(os, "walk", lambda p: iter([(str(tmp_path), [], ["gone", "kept"])]))
    monkeypatch.setattr(os, "lstat", lstat)
    want = real_lstat(tmp_path / "kept").st_blocks * 512
    assert want > 0 and core._disk_use(tmp_path) == want


class _Pipe:
    def __init__(self, error):
        self.error = error

    def write(self, data):
        raise self.error

    def close(self):
        pass


@pytest.mark.parametrize("error", [BrokenPipeError(), OSError(5, "io"), ValueError("closed")])
def test_feed_stops_quietly_when_the_candidate_stops_reading(error):
    core._feed(_Pipe(error), b"data")


# --- the output capture -----------------------------------------------------------------------------------------------


def test_capture_never_keeps_the_interpreter_alive():
    code = textwrap.dedent("""
        import os
        from tanishi.sandbox import core
        r, w = os.pipe()  # the writer stays open: the reader thread blocks for ever
        cap = core._Capture(os.fdopen(r, "rb"))
        print("done")
        """)
    env = dict(os.environ, PYTHONPATH=REPO + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""))
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=15, env=env,
                          check=False)
    assert done.returncode == 0 and done.stdout.strip() == "done", done


class _BrokenReader:
    def __init__(self, error):
        self.error = error

    def read(self, n):
        raise self.error


@pytest.mark.parametrize("error", [OSError(5, "io"), ValueError("I/O operation on closed file")])
def test_capture_ends_quietly_when_the_pipe_fails(monkeypatch, error):
    seen = []
    monkeypatch.setattr(threading, "excepthook", lambda args: seen.append(args.exc_type))
    cap = core._Capture(_BrokenReader(error))
    cap.join(5)
    assert cap.text() == "" and seen == []


# --- the watchdog ------------------------------------------------------------------------------------------------------


class _FakeProc:
    pid = 4242

    def __init__(self, polls_alive: int | None = None, seconds_alive: float | None = None):
        self.polls_alive, self.until = polls_alive, (time.monotonic() + seconds_alive if seconds_alive else None)
        self.n = 0

    def poll(self):
        self.n += 1
        if self.until is not None:
            return None if time.monotonic() < self.until else 0
        return None if self.n <= self.polls_alive else 0


def _watch_sb(tmp_path, **kw):
    kills = []
    sb = types.SimpleNamespace(wall_seconds=30, memory_mb=1, max_disk_mb=1, max_processes=2, scratch=tmp_path,
                               _disk_base=0, _kill_run=lambda proc, container: kills.append((proc, container)))
    for k, v in kw.items():
        setattr(sb, k, v)
    return sb, kills


def _run_watch(sb, proc, container=None):
    w = core._Watch(sb, proc, container)
    w.join()
    return w


@pytest.fixture
def fast_poll(monkeypatch):
    monkeypatch.setattr(core, "POLL_S", 0.005)
    monkeypatch.setattr(core, "_disk_use", lambda p: 0)


def test_watch_lets_a_run_at_exactly_its_memory_and_process_caps_finish(tmp_path, monkeypatch, fast_poll):
    sb, kills = _watch_sb(tmp_path)
    monkeypatch.setattr(core, "_processes", lambda s: {4242: _Proc(4242, 1, 512, False), 4243: _Proc(4243, 4242, 512,
                                                                                                         False)})
    w = _run_watch(sb, _FakeProc(polls_alive=5))
    assert (w.limit, w.timed_out, kills) == (None, False, [])


@pytest.mark.parametrize("rss, n, limit", [(1025, 1, "memory"), (1, 3, "processes")])
def test_watch_stops_a_run_over_its_memory_or_process_cap(tmp_path, monkeypatch, fast_poll, rss, n, limit):
    sb, kills = _watch_sb(tmp_path)
    procs = {4242 + i: _Proc(4242 + i, 4242 + i - 1, rss if i == 0 else 0, False) for i in range(n)}
    monkeypatch.setattr(core, "_processes", lambda s: procs)
    proc = _FakeProc(polls_alive=1000)
    w = _run_watch(sb, proc)
    assert w.limit == limit and kills == [(proc, None)]


def test_watch_leaves_memory_and_processes_to_docker(tmp_path, monkeypatch, fast_poll):
    sb, kills = _watch_sb(tmp_path)
    monkeypatch.setattr(core, "_processes", lambda s: pytest.fail("Docker enforces these itself"))
    w = _run_watch(sb, _FakeProc(polls_alive=3), container="c-1")
    assert w.limit is None and kills == []


def test_watch_stops_a_run_over_its_disk_cap_and_at_its_wall_time(tmp_path, monkeypatch, fast_poll):
    sb, kills = _watch_sb(tmp_path, _disk_base=100)
    monkeypatch.setattr(core, "_processes", lambda s: {})
    monkeypatch.setattr(core, "_disk_use", lambda p: 100 + 1024 * 1024 + 1)
    proc = _FakeProc(polls_alive=1000)
    assert _run_watch(sb, proc, "c-1").limit == "disk" and kills == [(proc, "c-1")]
    sb, kills = _watch_sb(tmp_path, wall_seconds=0.05)
    monkeypatch.setattr(core, "_disk_use", lambda p: 0)
    w = _run_watch(sb, proc)
    assert (w.limit, w.timed_out) == ("wall", True) and kills == [(proc, None)]


def test_watch_adds_up_scratch_only_every_disk_poll(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "POLL_S", 0.005)
    monkeypatch.setattr(core, "_processes", lambda s: {})
    scans = []
    monkeypatch.setattr(core, "_disk_use", lambda p: scans.append(p) or 0)
    sb, kills = _watch_sb(tmp_path)
    _run_watch(sb, _FakeProc(seconds_alive=1.2))
    assert 2 <= len(scans) <= 4 and kills == []  # at 0, 0.5 and 1.0 s: every DISK_POLL_S, not every 5 ms poll


# --- finding processes: macOS ps ---------------------------------------------------------------------------------------


def _ps_output(monkeypatch, out: bytes | Exception):
    def run(cmd, **kw):
        assert cmd == ["ps", "-U", str(os.getuid()), "-o", "pid=,ppid=,rss=,stat="]
        if isinstance(out, Exception):
            raise out
        return types.SimpleNamespace(stdout=out, returncode=0)

    monkeypatch.setattr(core, "sys", _SysAs("darwin"))
    monkeypatch.setattr(core, "subprocess", types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired))
    monkeypatch.setattr(backends, "in_darwin_sandbox", lambda pid, tag: pid == 30)


def test_processes_reads_ps_and_skips_what_it_cannot_parse(monkeypatch, no_backend_probe):
    _ps_output(monkeypatch, b"\n".join([
        b"  10     1   2048 Ss",
        b"  11    10      - R",  # no resident size: counted as 0
        b"  12    10   100",  # too few columns
        b"  1x    10   100 S",  # not a pid
        b"  13    1y   100 S",  # not a parent pid
        b"  14    10   100 Z+",  # a zombie holds nothing
        b"  30    11      7 S",
        b"",
    ]))
    sb = Sandbox()
    sb._tag = ("yes", "no")
    assert core._processes(sb) == {10: _Proc(10, 1, 2048, False), 11: _Proc(11, 10, 0, False),
                                   30: _Proc(30, 11, 7, True)}


@pytest.mark.parametrize("error", [OSError("no ps"), subprocess.TimeoutExpired("ps", 10)])
def test_processes_is_empty_when_ps_cannot_run(monkeypatch, no_backend_probe, error):
    _ps_output(monkeypatch, error)
    sb = Sandbox()
    sb._tag = ("yes", "no")
    assert core._processes(sb) == {}


# --- finding processes: Linux /proc ----------------------------------------------------------------------------------


def _stat_line(pid, comm, state, ppid, rss_pages):
    fields = [state, str(ppid)] + ["0"] * 19 + [str(rss_pages)] + ["0"] * 10
    return f"{pid} ({comm}) {' '.join(fields)}".encode()


def _fake_proc_fs(monkeypatch, files: dict[str, bytes | Exception], names: list[str], page=4096):
    real_listdir, real_sysconf = os.listdir, os.sysconf

    def listdir(p="."):
        return list(names) if p == "/proc" else real_listdir(p)

    def fake_open(p, mode="r", *a, **k):
        if p not in files:
            raise FileNotFoundError(p)
        data = files[p]
        if isinstance(data, Exception):
            raise data
        import io

        return io.BytesIO(data) if "b" in mode else io.StringIO(data.decode())

    monkeypatch.setattr(os, "listdir", listdir)
    monkeypatch.setattr(os, "sysconf", lambda n: page if n == "SC_PAGE_SIZE" else real_sysconf(n))
    monkeypatch.setattr(core, "open", fake_open, raising=False)


def test_linux_processes_parse_proc_stat(monkeypatch):
    files = {
        "/proc/7/stat": b"7 (bad) S",  # too few fields
        "/proc/8/stat": PermissionError(13, "denied"),
        "/proc/9/stat": _stat_line(9, "x", "S", "not-a-pid", 1),
        "/proc/10/stat": _stat_line(10, "py (worker) 2", "S", 1, 25),  # a name with ") " in it
        "/proc/11/stat": _stat_line(11, "z", "Z", 10, 0),
        "/proc/12/stat": _stat_line(12, "sh", "R", 10, 3),
    }
    _fake_proc_fs(monkeypatch, files, ["self", "7", "8", "9", "10", "net", "11", "12"], page=8192)
    got = core._linux_processes()
    assert got == {10: _Proc(10, 1, 200, False), 12: _Proc(12, 10, 24, False)}
    assert all(type(p.rss_kb) is int for p in got.values())
    monkeypatch.setattr(os, "sysconf", lambda n: 1 << 20)  # 1 MiB pages: 1024 kB each
    assert core._linux_processes()[12] == _Proc(12, 10, 3 * 1024, False)


def test_process_cap_on_linux_counts_this_users_threads(monkeypatch):
    uid = os.getuid()

    def status(u, threads):
        return f"Name:\tx\nUid:\t{u}\t{u}\t{u}\t{u}\nThreads:\t{threads}\n".encode()

    files = {
        "/proc/1/status": status(uid + 1, 50),  # someone else
        "/proc/2/status": OSError(2, "gone"),
        "/proc/3/status": b"Name:\tno uid line\n",
        "/proc/4/status": status(uid, "lots"),
        "/proc/5/status": status(uid, 3),
        "/proc/6/status": f"Name:\tx\nUid:\t0\t{uid}\t0\t0\nThreads:\t40\n".encode(),  # the real uid is root's
        "/proc/7/status": status(uid, 4),
        "/proc/8/status": f"Name:\tx\nUid:\t0\t0\t0\t{uid}\nThreads:\t40\n".encode(),
        "/proc/9/status": b"Name:\tsh -c a:b\n" + status(uid, 60)[8:],  # a ':' in the name: not a status file
    }
    _fake_proc_fs(monkeypatch, files, ["self", "1", "2", "3", "4", "acpi", "5", "6", "7", "8", "9"])
    monkeypatch.setattr(core, "sys", _SysAs("linux"))
    assert core._process_cap(10) == 3 + 4 + 60 + 10


def test_process_cap_on_macos_counts_ps_lines(monkeypatch):
    def run(cmd, **kw):
        assert cmd == ["ps", "-U", str(os.getuid()), "-o", "pid="]
        return types.SimpleNamespace(stdout=b"  1\n  2\n\n  3\n", returncode=0)

    monkeypatch.setattr(core, "sys", _SysAs("darwin"))
    monkeypatch.setattr(core, "subprocess", types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired))
    assert core._process_cap(10) == 13


@pytest.mark.parametrize("error", [OSError("no ps"), subprocess.TimeoutExpired("ps", 10)])
def test_process_cap_is_none_when_the_count_cannot_be_taken(monkeypatch, error):
    def run(cmd, **kw):
        raise error

    monkeypatch.setattr(core, "sys", _SysAs("darwin"))
    monkeypatch.setattr(core, "subprocess", types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired))
    assert core._process_cap(10) is None


def test_process_cap_is_none_for_root_and_when_nothing_was_counted(monkeypatch):
    monkeypatch.setattr(os, "getuid", lambda: 0)
    assert core._process_cap(10) is None
    monkeypatch.undo()
    _fake_proc_fs(monkeypatch, {}, [])
    monkeypatch.setattr(core, "sys", _SysAs("linux"))
    assert core._process_cap(10) is None

