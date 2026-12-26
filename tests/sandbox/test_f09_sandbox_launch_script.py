"""F09: the sandbox launcher (tanishi.sandbox._launch) run as a script, the way the sandbox starts it:
`python -I -S _launch.py CONFIG ARGV...` lowers the limits (never raises them), passes the exit code through, exits
126 without running ARGV when it cannot confine and 127 for a missing command. The Linux subreaper (_supervise) runs
in a child process with a stand-in libc and children list, so it runs on any OS.

This file never imports the launcher into the test process (it finds the file with importlib), so a launcher whose
`if __name__ == "__main__":` guard is wrong fails these tests instead of ending the test run."""
from __future__ import annotations

import importlib.util
import json
import os
import resource
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

LAUNCH = importlib.util.find_spec("tanishi.sandbox._launch").origin
REPO = str(Path(LAUNCH).resolve().parents[2])


def _launcher() -> str:
    """The launcher exactly as the sandbox starts it (core._LAUNCH), read when a test runs."""
    from tanishi.sandbox import core

    assert Path(core._LAUNCH).resolve() == Path(LAUNCH).resolve()
    return core._LAUNCH
INF = resource.RLIM_INFINITY


def _env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = REPO + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def _launch_run(cfg, argv, preexec=None, timeout=30) -> subprocess.CompletedProcess:
    cfg = cfg if isinstance(cfg, str) else json.dumps(cfg)
    return subprocess.run([sys.executable, "-I", "-S", _launcher(), cfg, *argv], capture_output=True, text=True,
                          timeout=timeout, preexec_fn=preexec, check=False, env=dict(os.environ))


def _in_child(code: str, preexec=None) -> subprocess.CompletedProcess:
    """Run `code` in a plain child Python that imports the launcher (the same functions as the script)."""
    return subprocess.run([sys.executable, "-c", textwrap.dedent(code)], capture_output=True, text=True, timeout=30,
                          env=_env(), preexec_fn=preexec, check=False)


_SHOW_LIMITS = ("import json, resource, sys; "
                "print(json.dumps({n: resource.getrlimit(getattr(resource, 'RLIMIT_' + n)) "
                "for n in ('CPU', 'CORE', 'FSIZE', 'NPROC')})); sys.exit(5)")


def _lowered(want: int, current_hard: int) -> int:
    return want if current_hard == INF else min(want, current_hard)


# --- the documented interface ------------------------------------------------------------------------------------


def test_launcher_lowers_the_limits_and_passes_the_exit_code_through():
    cfg = {"cpu": 7, "fsize": 12345, "nproc": None, "landlock": None}
    done = _launch_run(cfg, [sys.executable, "-I", "-S", "-c", _SHOW_LIMITS])
    assert done.returncode == 5, done
    got = json.loads(done.stdout)
    cpu_hard = resource.getrlimit(resource.RLIMIT_CPU)[1]
    fsize_hard = resource.getrlimit(resource.RLIMIT_FSIZE)[1]
    assert got["CPU"] == [_lowered(7, cpu_hard), _lowered(8, cpu_hard)]  # SIGKILL one second after SIGXCPU
    assert got["CORE"] == [0, 0]
    assert got["FSIZE"] == [_lowered(12345, fsize_hard)] * 2
    assert got["NPROC"] == list(resource.getrlimit(resource.RLIMIT_NPROC))  # no nproc asked: left as it was


def test_launcher_sets_the_process_cap_when_one_is_given():
    cfg = {"cpu": 30, "fsize": 1 << 20, "nproc": 1000, "landlock": None}
    done = _launch_run(cfg, [sys.executable, "-I", "-S", "-c", _SHOW_LIMITS])
    assert done.returncode == 5, done
    hard = resource.getrlimit(resource.RLIMIT_NPROC)[1]
    assert json.loads(done.stdout)["NPROC"] == [_lowered(1000, hard)] * 2


def _lower_hard_limits():
    resource.setrlimit(resource.RLIMIT_CPU, (50, 50))
    resource.setrlimit(resource.RLIMIT_FSIZE, (4000, 4000))


def test_a_hard_limit_already_lower_than_asked_is_kept_not_raised():
    """A limit can only go down: asked for more than the caller's hard limit, the launcher keeps the lower one (and
    does not fail trying to raise it, which the kernel refuses)."""
    cfg = {"cpu": 100, "fsize": 1 << 20, "nproc": None, "landlock": None}
    done = _launch_run(cfg, [sys.executable, "-I", "-S", "-c", _SHOW_LIMITS], preexec=_lower_hard_limits)
    assert done.returncode == 5, done
    got = json.loads(done.stdout)
    assert got["CPU"] == [50, 50]
    assert got["FSIZE"] == [4000, 4000]


def test_a_missing_command_exits_127_and_names_the_command(tmp_path):
    missing = str(tmp_path / "no-such-program")
    done = _launch_run({"cpu": 5, "fsize": 1000, "nproc": None, "landlock": None}, [missing, "second-arg"])
    assert done.returncode == 127, done
    assert f"sandbox: cannot run {missing!r}" in done.stderr
    assert "second-arg" not in done.stderr


@pytest.mark.parametrize("cfg", ["not json", json.dumps({"fsize": 10}), json.dumps({"cpu": "x", "fsize": 10})])
def test_a_config_that_cannot_be_applied_exits_126_without_running_the_command(tmp_path, cfg):
    marker = tmp_path / "ran"
    done = _launch_run(cfg, [sys.executable, "-I", "-S", "-c", f"open({str(marker)!r}, 'w').write('x')"])
    assert done.returncode == 126, done
    assert "sandbox: could not confine the candidate" in done.stderr
    assert not marker.exists()


# --- the Linux subreaper, run here with a stand-in libc and children list -------------------------------------------

_SUPERVISOR = """
import ctypes, json, os, signal, subprocess, sys, time
from tanishi.sandbox import _launch

out = sys.argv[1]
argv = json.loads(sys.argv[2])
mode = sys.argv[3]


class Lib:
    def prctl(self, *args):
        with open(out + ".prctl", "w") as f:
            json.dump(list(args), f)
        return 0


ctypes.CDLL = lambda *a, **k: Lib()
# Leftovers of the run, children of this process as orphans are of a Linux subreaper: A, and B "adopted" later. Each
# called setsid, as a candidate's orphan may: in a session of its own, so not in this process's group.
leftovers = mode != "sigchld-ignored"  # with SIGCHLD ignored, wait() would wait for them too
a = subprocess.Popen(["sleep", "60"], start_new_session=True) if leftovers else None
b = subprocess.Popen(["sleep", "60"], start_new_session=True) if leftovers else None
gone = subprocess.Popen(["true"])
gone.wait()
with open(out + ".pids", "w") as f:
    json.dump([a.pid, b.pid] if leftovers else [], f)
calls = []


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def children():
    if not leftovers:
        return []
    calls.append(1)
    if len(calls) == 1:
        return [a.pid, gone.pid]  # one of them is already gone: killing it must not stop the sweep
    if len(calls) == 2:
        return [b.pid] if alive(b.pid) else []
    return [p for p in (a.pid, b.pid) if alive(p)]


_launch._children = children
if mode == "sigchld-ignored":
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
_launch._supervise(argv)
"""


def _supervise(tmp_path, code: str, mode: str = "normal"):
    out = str(tmp_path / "sup")
    argv = [sys.executable, "-I", "-S", "-c", code]
    try:
        done = subprocess.run([sys.executable, "-c", _SUPERVISOR, out, json.dumps(argv), mode], capture_output=True,
                              text=True, timeout=20, env=_env(), check=False)
    finally:
        pids = json.loads(Path(out + ".pids").read_text()) if Path(out + ".pids").exists() else []
        left = _settled(pids, within=1.0)
        for pid in left:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    prctl = json.loads(Path(out + ".prctl").read_text()) if Path(out + ".prctl").exists() else None
    return done, prctl, left


def _settled(pids, within=5.0):
    """The leftovers that are still running after `within` seconds (a killed one may take a moment to be reaped)."""
    end = time.monotonic() + within
    left = list(pids)
    while left and time.monotonic() < end:
        time.sleep(0.05)
        left = []
        for pid in pids:
            try:
                os.kill(pid, 0)
                left.append(pid)
            except ProcessLookupError:
                pass
    return left


def test_supervisor_passes_the_exit_code_and_kills_what_the_run_left(tmp_path):
    done, prctl, left = _supervise(tmp_path, "import sys; sys.exit(3)")
    assert done.returncode == 3, done
    assert prctl == [36, 1, 0, 0, 0]  # PR_SET_CHILD_SUBREAPER, on
    assert not left, "a process the run left behind outlived the supervisor"


def test_supervisor_dies_of_the_signal_that_ended_the_candidate(tmp_path):
    done, _prctl, left = _supervise(tmp_path, "import os, signal; os.kill(os.getpid(), signal.SIGTERM)")
    assert done.returncode == -signal.SIGTERM, done
    assert not left


def test_supervisor_exits_1_when_the_candidates_status_is_lost(tmp_path):
    """With SIGCHLD ignored the kernel reaps the candidate itself, so its status is gone: the run fails (1)."""
    done, _prctl, _left = _supervise(tmp_path, "import sys; sys.exit(3)", mode="sigchld-ignored")
    assert done.returncode == 1, done
    assert "Traceback" not in done.stderr, done.stderr  # a decided exit, not a crash



def test_exec_runs_the_command_in_place(tmp_path):
    """_exec replaces the process: nothing after it runs, and the command's exit code is the process's."""
    code = textwrap.dedent(f"""
        import sys
        from tanishi.sandbox import _launch
        _launch._exec([sys.executable, "-I", "-S", "-c", "import sys; sys.exit(9)"])
        open({str(tmp_path / 'after')!r}, "w").write("x")
        """)
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20, env=_env(),
                          check=False)
    assert done.returncode == 9, done
    assert not (tmp_path / "after").exists()


# --- the same paths through the launcher's functions, in a plain child process ---------------------------------------


def test_limit_keeps_a_hard_limit_that_is_already_lower():
    done = _in_child("""
        import json, resource
        from tanishi.sandbox import _launch
        _launch._limit(resource.RLIMIT_CPU, 100, 101)
        _launch._limit(resource.RLIMIT_FSIZE, 9000, 9000)
        print(json.dumps([resource.getrlimit(resource.RLIMIT_CPU), resource.getrlimit(resource.RLIMIT_FSIZE)]))
        """, preexec=_lower_hard_limits)
    assert done.returncode == 0, done
    assert json.loads(done.stdout) == [[50, 50], [4000, 4000]]


def test_exec_of_a_missing_command_exits_127_naming_it(tmp_path):
    missing = str(tmp_path / "no-such-program")
    done = _in_child(f"""
        from tanishi.sandbox import _launch
        _launch._exec([{missing!r}, "second-arg"])
        """)
    assert done.returncode == 127, done
    assert f"sandbox: cannot run {missing!r}" in done.stderr and "second-arg" not in done.stderr
    assert "Traceback" not in done.stderr


@pytest.mark.parametrize("cfg", ["not json", json.dumps({"fsize": 10})])
def test_main_exits_126_without_running_argv_when_it_cannot_confine(tmp_path, cfg):
    marker = tmp_path / "ran"
    done = _in_child(f"""
        import sys
        from tanishi.sandbox import _launch
        sys.argv = ["_launch.py", {cfg!r}, sys.executable, "-c", "open({str(marker)!r}, 'w').write('x')"]
        _launch.main()
        """)
    assert done.returncode == 126, done
    assert "sandbox: could not confine the candidate" in done.stderr and not marker.exists()


def test_main_lowers_the_limits_then_runs_argv():
    done = _in_child(f"""
        import json, sys
        from tanishi.sandbox import _launch
        cfg = {{"cpu": 7, "fsize": 12345, "nproc": None, "landlock": None}}
        sys.argv = ["_launch.py", json.dumps(cfg), sys.executable, "-I", "-S", "-c", {_SHOW_LIMITS!r}]
        _launch.main()
        """)
    assert done.returncode == 5, done
    got = json.loads(done.stdout)
    assert got["CORE"] == [0, 0] and got["FSIZE"][1] == _lowered(12345, resource.getrlimit(resource.RLIMIT_FSIZE)[1])
