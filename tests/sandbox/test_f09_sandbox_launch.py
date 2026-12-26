"""F09: the Linux confinement in tanishi.sandbox._launch (Landlock rules, the seccomp program, the children list),
checked against a recorded stand-in for libc and against the Linux ABI's own numbers, written out here rather than
read from the module, so it runs, and fails on a wrong number, on any OS. The launcher's script interface is in
test_f09_sandbox_launch_script.py."""
from __future__ import annotations

import ctypes
import os
import platform
import subprocess

import pytest

from tanishi.sandbox import _launch

LAUNCH = _launch.__file__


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
        assert _run_bpf(prog, x32 - 1, arch) == RET_ALLOW  # the highest number below the x32 bit is not x32


def test_seccomp_program_refuses_a_machine_it_has_no_filter_for():
    with pytest.raises(OSError, match="no seccomp filter"):
        _launch._seccomp_program("riscv64")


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


