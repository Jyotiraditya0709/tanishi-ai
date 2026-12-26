"""F09: the sandbox launcher (tanishi/sandbox/_launch.py), pinned line by line.

Two halves. The documented interface (`python -I -S _launch.py CONFIG ARGV...`: limits lowered, never raised, the exit
code passed through, 126 without running ARGV when it cannot confine, 127 for a missing command) runs the launcher as
a script. The Linux confinement (Landlock rules, the seccomp filter, the subreaper) is checked against a recorded
stand-in for libc and against the Linux ABI's own numbers, written out here rather than read from the module, so it
runs, and fails on a wrong number, on any OS.
"""
from __future__ import annotations

import ctypes
import json
import os
import platform
import resource
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from tanishi.sandbox import _launch

LAUNCH = _launch.__file__
REPO = str(Path(_launch.__file__).resolve().parents[2])
INF = resource.RLIM_INFINITY


def _env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = REPO + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def _launch_run(cfg, argv, preexec=None, timeout=30) -> subprocess.CompletedProcess:
    cfg = cfg if isinstance(cfg, str) else json.dumps(cfg)
    return subprocess.run([sys.executable, "-I", "-S", LAUNCH, cfg, *argv], capture_output=True, text=True,
                          timeout=timeout, preexec_fn=preexec, check=False)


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


# --- Landlock and seccomp against a recorded libc ------------------------------------------------------------------

# Linux UAPI numbers (include/uapi/linux/landlock.h, prctl.h, seccomp.h, audit.h, asm/unistd_64.h), written out.
ACCESS_FS = {"EXECUTE": 1, "WRITE_FILE": 2, "READ_FILE": 4, "READ_DIR": 8, "REFER": 1 << 13, "TRUNCATE": 1 << 14,
             "IOCTL_DEV": 1 << 15}
ABI1_ALL = (1 << 13) - 1  # EXECUTE .. MAKE_SYM
HANDLED = {1: ABI1_ALL, 2: ABI1_ALL | 1 << 13, 3: ABI1_ALL | 3 << 13, 4: ABI1_ALL | 3 << 13, 5: (1 << 16) - 1,
           6: (1 << 16) - 1}
FILE_ONLY = 1 | 2 | 4 | 1 << 14 | 1 << 15  # the rights that apply to a file (not a directory)
NR_CREATE, NR_ADD, NR_RESTRICT = 444, 445, 446
PR_SET_NO_NEW_PRIVS, PR_SET_SECCOMP, SECCOMP_MODE_FILTER = 38, 22, 2
RULE_PATH_BENEATH = 1


class _Fn:
    def __init__(self, fn):
        self.fn, self.restype = fn, None

    def __call__(self, *args):
        return self.fn(*args)


def _v(x):
    return x.value if isinstance(x, ctypes.c_long) else x


class FakeLibc:
    """Answers the Landlock syscalls and prctl like a kernel with Landlock ABI `abi`, and records every call."""

    def __init__(self, abi: int, fail: str | None = None, opened: dict | None = None):
        self.abi, self.fail, self.opened = abi, fail, opened if opened is not None else {}
        self.calls: list[tuple] = []
        self.ruleset = None
        self.syscall = _Fn(self._syscall)
        self.prctl = _Fn(self._prctl)

    def _syscall(self, *args):
        nr = _v(args[0])
        if nr == NR_CREATE and args[1] is None:
            self.calls.append(("abi", _v(args[2]), _v(args[3])))
            return -1 if self.fail == "abi" else self.abi
        if nr == NR_CREATE:
            attr = args[1]._obj
            self.calls.append(("create", attr.fs, attr.net, _v(args[2]), _v(args[3])))
            if self.fail == "create":
                return -1
            self.ruleset = os.open(os.devnull, os.O_RDONLY)
            return self.ruleset
        if nr == NR_ADD:
            rule = args[3]._obj
            self.calls.append(("add", _v(args[1]) == self.ruleset, _v(args[2]), self.opened.get(rule.fd),
                               rule.allowed, ctypes.sizeof(type(rule)), type(rule).fd.offset, _v(args[4])))
            return -1 if self.fail == "add" else 0
        if nr == NR_RESTRICT:
            self.calls.append(("restrict", _v(args[1]) == self.ruleset, _v(args[2])))
            return -1 if self.fail == "restrict" else 0
        raise AssertionError(f"unexpected syscall {args}")

    def _prctl(self, *args):
        if args[0] == PR_SET_SECCOMP:
            prog = args[2]._obj
            insns = [(prog.filter[i].code, prog.filter[i].jt, prog.filter[i].jf, prog.filter[i].k)
                     for i in range(prog.len)]
            self.calls.append(("seccomp", args[1], insns, args[3:]))
            return -1 if self.fail == "seccomp" else 0
        self.calls.append(("prctl", *args))
        return -1 if self.fail == "nnp" else 0


@pytest.fixture
def libc_for(monkeypatch):
    """Install a FakeLibc as ctypes.CDLL(None) and record the paths and flags _landlock opens."""
    made: list[tuple] = []
    opened: dict[int, str] = {}
    flags_seen: list[int] = []
    fake_o_path = getattr(os, "O_PATH", 0x4000_0000)
    monkeypatch.setattr(os, "O_PATH", fake_o_path, raising=False)
    real_open = os.open
    own = f"/proc/{os.getpid()}"

    def recording_open(path, flags, *a, **k):
        if flags & fake_o_path:
            flags_seen.append(flags)
            target = path
            if path == own and not os.path.exists(own):
                target = os.path.dirname(LAUNCH)  # no /proc here: stand in an existing folder for its fd
            fd = real_open(target, os.O_RDONLY | (flags & os.O_CLOEXEC))
            opened[fd] = path
            return fd
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", recording_open)
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")

    def make(abi, fail=None):
        lib = FakeLibc(abi, fail, opened)

        def cdll(name, *a, **k):
            made.append((name, k.get("use_errno", a[1] if len(a) > 1 else False)))
            return lib

        monkeypatch.setattr(ctypes, "CDLL", cdll)
        lib.made, lib.flags_seen, lib.own = made, flags_seen, own
        return lib

    return make


def _tree(tmp_path):
    d = tmp_path / "dir"
    d.mkdir()
    f = tmp_path / "file.txt"
    f.write_text("x")
    return str(d), str(f)


def _expected_rights(kind: str, is_dir: bool, abi: int) -> int:
    base = {"ro": 1 | 4 | 8, "list": 8, "dev": 2 | 4 | 1 << 14 | 1 << 15, "rw": HANDLED[abi]}[kind]
    rights = base & HANDLED[abi]
    return rights if is_dir else rights & FILE_ONLY


@pytest.mark.parametrize("abi", [1, 2, 3, 4, 5, 6])
@pytest.mark.parametrize("deny_net", [False, True])
def test_landlock_asks_the_kernel_for_exactly_the_rights_of_each_rule(libc_for, tmp_path, abi, deny_net):
    lib = libc_for(abi)
    d, f = _tree(tmp_path)
    missing = str(tmp_path / "missing")
    rules = [[missing, "ro"], [d, "ro"], [f, "ro"], [d, "list"], [f, "list"], [d, "dev"], [f, "dev"], [d, "rw"],
             [f, "rw"]]
    if deny_net and abi < 4:
        with pytest.raises(OSError, match="ABI < 4"):
            _launch._landlock({"rules": rules, "deny_net": deny_net})
        assert lib.calls == [("abi", 0, 1)]  # refused before any ruleset exists
        return
    _launch._landlock({"rules": rules, "deny_net": deny_net})
    assert lib.made == [(None, True)]  # errno is kept, so a failure says why
    calls = lib.calls
    assert calls[0] == ("abi", 0, 1)  # landlock_create_ruleset(NULL, 0, LANDLOCK_CREATE_RULESET_VERSION)
    assert calls[1] == ("create", HANDLED[abi], 3 if deny_net else 0, 16 if abi >= 4 else 8, 0)
    adds = [c for c in calls if c[0] == "add"]
    want = []
    for path, kind in [*rules[1:], [lib.own, "ro"]]:
        r = _expected_rights(kind, os.path.isdir(path), abi)
        if r:
            want.append(("add", True, RULE_PATH_BENEATH, path, r, 12, 8, 0))
    assert adds == want
    assert calls[2:2 + len(adds)] == adds
    tail = calls[2 + len(adds):]
    assert tail[0] == ("prctl", PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
    assert tail[1][0] == "seccomp" and tail[1][1] == SECCOMP_MODE_FILTER and tail[1][3] == (0, 0)
    assert tail[1][2] == _launch._seccomp_program("x86_64")
    assert tail[2] == ("restrict", True, 0)
    assert len(tail) == 3
    assert lib.flags_seen and all(fl == os.O_PATH | os.O_CLOEXEC for fl in lib.flags_seen)
    with pytest.raises(OSError):
        os.fstat(lib.ruleset)  # the ruleset fd is closed once it is in force


@pytest.mark.parametrize("fail", ["abi", "create", "add", "nnp", "seccomp", "restrict"])
def test_landlock_raises_when_any_kernel_step_fails(libc_for, tmp_path, fail):
    lib = libc_for(4, fail=fail)
    d, _f = _tree(tmp_path)
    with pytest.raises(OSError):
        _launch._landlock({"rules": [[d, "ro"]], "deny_net": True})
    assert lib.calls[-1][0] == {"abi": "abi", "create": "create", "add": "add", "nnp": "prctl",
                                "seccomp": "seccomp", "restrict": "restrict"}[fail]


def test_seccomp_installs_the_program_and_raises_when_the_kernel_refuses(libc_for):
    lib = libc_for(4)
    _launch._seccomp(lib, "aarch64")
    assert lib.calls == [("seccomp", SECCOMP_MODE_FILTER, _launch._seccomp_program("aarch64"), (0, 0))]
    lib.fail = "seccomp"
    with pytest.raises(OSError, match="seccomp"):
        _launch._seccomp(lib, "aarch64")


# --- the seccomp program, run by a BPF interpreter with the kernel's own encoding -------------------------------------

BPF_LD_W_ABS, BPF_JEQ_K, BPF_JGE_K, BPF_RET_K = 0x20, 0x15, 0x35, 0x06
RET_ALLOW, RET_EPERM = 0x7FFF0000, 0x00050000 | 1  # SECCOMP_RET_ALLOW, SECCOMP_RET_ERRNO | EPERM
MACHINES = {
    # audit arch, path-based chmod/chown syscalls, socket, x32 bit
    "x86_64": (0xC000003E, {90, 268, 452, 92, 94, 260}, 41, 0x40000000),
    "aarch64": (0xC00000B7, {53, 452, 54}, 198, None),
}


def _run_bpf(prog, nr: int, arch: int, arg0: int = 0) -> int:
    """Classic BPF as the kernel runs a seccomp filter: jt/jf only on jumps, k as an unsigned 32-bit word."""
    data = {0: nr, 4: arch, 16: arg0 & 0xFFFFFFFF}
    assert prog[-1][0] == BPF_RET_K and len(prog) <= 4096
    acc, pc = None, 0
    for _ in range(len(prog) + 1):
        code, jt, jf, k = prog[pc]
        assert 0 <= k < 1 << 32
        if code == BPF_LD_W_ABS:
            acc = data[k]
            pc += 1
        elif code == BPF_RET_K:
            return k
        elif code in (BPF_JEQ_K, BPF_JGE_K):
            assert 0 <= jt < 256 and 0 <= jf < 256 and pc + 1 + max(jt, jf) < len(prog)
            hit = acc == k if code == BPF_JEQ_K else acc >= k
            pc += 1 + (jt if hit else jf)
        else:
            raise AssertionError(f"opcode {code:#x} is not one this filter should use")
    raise AssertionError("the program does not end")


@pytest.mark.parametrize("machine", sorted(MACHINES))
def test_seccomp_program_refuses_exactly_path_chmod_chown_and_unix_sockets(machine):
    arch, refused, sys_socket, x32 = MACHINES[machine]
    prog = _launch._seccomp_program(machine)
    for nr in range(500):
        if nr == sys_socket:
            continue
        assert _run_bpf(prog, nr, arch) == (RET_EPERM if nr in refused else RET_ALLOW), nr
    assert _run_bpf(prog, sys_socket, arch, arg0=1) == RET_EPERM  # socket(AF_UNIX, ...)
    for family in (2, 10, 16, 17):  # AF_INET, AF_INET6, AF_NETLINK, AF_PACKET: Landlock's business, not this filter's
        assert _run_bpf(prog, sys_socket, arch, arg0=family) == RET_ALLOW
    assert _run_bpf(prog, 0, 0x40000003) == RET_EPERM  # i386: a foreign ABI is refused whole
    assert _run_bpf(prog, 0, arch ^ 1) == RET_EPERM
    if x32:
        assert _run_bpf(prog, x32 | 0, arch) == RET_EPERM  # the x32 ABI on x86_64
        assert _run_bpf(prog, x32 | 2, arch) == RET_EPERM


def test_seccomp_program_refuses_a_machine_it_has_no_filter_for():
    with pytest.raises(OSError, match="no seccomp filter"):
        _launch._seccomp_program("riscv64")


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


def test_children_lists_this_processes_children_where_proc_has_them():
    p = subprocess.Popen(["sleep", "5"])
    try:
        kids = _launch._children()
    finally:
        p.kill()
        p.wait()
    if os.path.exists(f"/proc/{os.getpid()}/task/{os.getpid()}/children"):
        assert p.pid in kids
    else:
        assert kids == []  # no /proc (macOS): nothing to list, and no error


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
