"""F09: tanishi.sandbox.backends where the end-to-end tests cannot reach: the Linux and Docker paths on any OS (the
platform and the C library are stood in for), the Docker probe's answers, the exact `docker run` command, and the
macOS sandbox_check call."""
from __future__ import annotations

import ctypes
import json
import os
import platform
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from tanishi.sandbox import backends
from tanishi.sandbox.backends import SandboxUnavailable


class _SysAs:
    def __init__(self, platform: str):
        self.platform = platform

    def __getattr__(self, name):
        return getattr(sys, name)


# --- interpreter paths ---------------------------------------------------------------------------------------------


def test_interpreter_paths_leave_out_paths_that_do_not_exist(monkeypatch, tmp_path):
    missing = str(tmp_path / "no-such-site-packages")
    real = backends.sysconfig.get_path
    monkeypatch.setattr(backends.sysconfig, "get_path", lambda k: missing if k == "purelib" else real(k))
    paths = backends.interpreter_paths()
    assert missing not in paths
    assert os.path.dirname(os.path.realpath(sys.executable)) in paths


# --- macOS: which processes are this sandbox's -------------------------------------------------------------------


@pytest.mark.parametrize("answers, mine", [((1, 0, 1), True), ((0, 0, 1), False), ((1, 1, 1), False),
                                           ((1, 0, 0), False), ((2, 0, 1), False), ((1, 0, 2), False)])
def test_in_darwin_sandbox_asks_the_kernel_three_questions(monkeypatch, answers, mine):
    calls = []

    def sandbox_check(*args):
        calls.append(args)
        return answers[len(calls) - 1]

    monkeypatch.setattr(backends, "_SANDBOX_CHECK", sandbox_check)
    assert backends.in_darwin_sandbox(4321, ("/t/yes", "/t/no")) is mine
    want = [(4321, None, 0), (4321, b"file-read-data", 1, b"/t/yes"), (4321, b"file-read-data", 1, b"/t/no")]
    assert calls == want[:len(calls)]  # stops at the first answer that rules it out
    if mine:
        assert len(calls) == 3


def test_ci_spells_each_letter_in_both_cases_and_keeps_the_rest():
    assert backends._ci("Env.1") == "[eE][nN][vV].1"
    assert backends._ci(".db") == ".[dD][bB]"


def test_the_profile_grants_the_first_tag_and_never_the_second(tmp_path):
    yes, no = str(tmp_path / "yes"), str(tmp_path / "no")
    profile = backends.darwin_profile(str(tmp_path / "scratch"), [], False, (yes, no))
    assert f'(allow file-read* (literal "{yes}"))' in profile
    assert no not in profile


# --- Linux: the Landlock ABI ---------------------------------------------------------------------------------------


@pytest.fixture
def linux_libc(monkeypatch):
    state = {"answer": 3, "error": None, "calls": [], "made": []}

    class Syscall:
        restype = None

        def __call__(self, *args):
            state["calls"].append(tuple(a.value if isinstance(a, ctypes.c_long) else a for a in args))
            return state["answer"]

    class Lib:
        def __init__(self):
            self.syscall = Syscall()

    def cdll(name, *a, **k):
        state["made"].append(name)
        if state["error"]:
            raise state["error"]
        lib = Lib()
        if state.get("no_syscall"):
            del lib.syscall
        return lib

    monkeypatch.setattr(backends, "sys", _SysAs("linux"))
    monkeypatch.setattr(ctypes, "CDLL", cdll)
    return state


@pytest.mark.parametrize("answer, abi", [(1, 1), (4, 4), (6, 6), (0, 0), (-1, 0), (-38, 0)])
def test_landlock_abi_is_what_the_kernel_answers_and_never_negative(linux_libc, answer, abi):
    linux_libc["answer"] = answer
    assert backends.landlock_abi() == abi
    assert linux_libc["calls"] == [(444, None, 0, 1)]  # landlock_create_ruleset(NULL, 0, ..._VERSION)


@pytest.mark.parametrize("error", [OSError("no libc"), AttributeError("no syscall")])
def test_landlock_abi_is_0_when_libc_cannot_be_asked(linux_libc, error):
    linux_libc["error"] = error
    assert backends.landlock_abi() == 0


def test_landlock_abi_is_0_when_libc_has_no_syscall(linux_libc):
    linux_libc["no_syscall"] = True
    assert backends.landlock_abi() == 0


def test_landlock_abi_is_0_off_linux_without_asking(monkeypatch):
    monkeypatch.setattr(backends, "sys", _SysAs("darwin"))
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: pytest.fail("no libc call off Linux"))
    assert backends.landlock_abi() == 0


# --- Linux: carving refused names out of a read path ---------------------------------------------------------------


def test_carved_rules_grant_everything_but_the_refused_names(tmp_path):
    root = tmp_path / "root"
    (root / "a" / "deep").mkdir(parents=True)
    (root / "a" / "deep" / "x.db").write_text("x")
    (root / "a" / "deep" / "ok.py").write_text("x")
    (root / "a" / "fine").mkdir()
    (root / "b.txt").write_text("x")
    (root / "vault").mkdir()
    (root / "link").symlink_to(root / "a")
    r = str(root)
    assert backends.landlock_rules("/scratch", [r]) == [
        *[[p, "ro"] for p in (*backends._LINUX_READ, *backends.interpreter_paths())],
        *[[d, "dev"] for d in backends._LINUX_DEVICES],
        [r, "list"], [f"{r}/a", "list"], [f"{r}/a/deep", "list"], [f"{r}/a/deep/ok.py", "ro"], [f"{r}/a/fine", "ro"],
        [f"{r}/b.txt", "ro"], [f"{r}/link", "ro"], ["/scratch", "rw"]]


def test_carved_rules_for_a_folder_that_cannot_be_listed_grant_only_its_names(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    real = os.listdir

    def refuse(p="."):
        if str(p) == str(root):
            raise PermissionError(13, "denied")
        return real(p)

    monkeypatch.setattr(os, "listdir", refuse)
    assert backends._carved(str(root), [str(root / "x.db")]) == [[str(root), "list"]]


# --- Docker --------------------------------------------------------------------------------------------------------


def test_docker_config_dir_follows_docker_config_then_the_real_users_home(monkeypatch, tmp_path):
    import pwd

    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "cfg"))
    assert backends.docker_config_dir() == str(tmp_path / "cfg")
    monkeypatch.delenv("DOCKER_CONFIG")
    assert backends.docker_config_dir() == str(Path(pwd.getpwuid(os.getuid()).pw_dir) / ".docker")

    def missing(_uid):
        raise KeyError("no such user")

    monkeypatch.setattr(pwd, "getpwuid", missing)
    assert backends.docker_config_dir() == str(Path.home() / ".docker")
    monkeypatch.setitem(sys.modules, "pwd", None)  # `import pwd` raises ImportError
    assert backends.docker_config_dir() == str(Path.home() / ".docker")


@pytest.fixture
def fake_docker(monkeypatch):
    state = {"result": None, "calls": []}

    def run(cmd, **kw):
        state["calls"].append((cmd, kw))
        if isinstance(state["result"], BaseException):
            raise state["result"]
        rc, out = state["result"]
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr=b"")

    monkeypatch.setattr(backends, "_DOCKER_OK", {})
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: "/opt/f09/docker" if name == "docker" else None)
    monkeypatch.setattr(backends, "subprocess", types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired))
    return state


@pytest.mark.parametrize("result, ok", [((0, b"27.3.1\n"), True), ((0, b""), False), ((0, b"  \n"), False),
                                        ((1, b"27.3.1\n"), False), (OSError("cannot run"), False),
                                        (subprocess.TimeoutExpired("docker", 15), False)])
def test_docker_is_available_only_when_its_daemon_names_a_version(fake_docker, result, ok):
    """`docker info` exits 0 even when no daemon answers (Docker Desktop that cannot start): only a server version
    on stdout counts."""
    fake_docker["result"] = result
    assert backends.docker_available() is ok
    assert backends.docker_available() is ok  # cached: asked once per executable
    (cmd, kw), = fake_docker["calls"]
    assert cmd == ["/opt/f09/docker", "info", "--format", "{{.ServerVersion}}"]
    assert kw["env"]["DOCKER_CONFIG"] == backends.docker_config_dir()


@pytest.mark.parametrize("out, rc, ok", [("27.3.1", 0, True), ("", 0, False), ("27.3.1", 1, False)])
def test_docker_probe_against_a_real_docker_program(monkeypatch, tmp_path, out, rc, ok):
    """A `docker` on PATH that prints `out` and exits `rc`, run for real (stand-in for the CLI)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "docker"
    exe.write_text(f"#!/bin/sh\nprintf '%s' '{out}'\necho 'Error response from daemon' >&2\nexit {rc}\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(backends, "_DOCKER_OK", {})
    assert backends.docker_available() is ok


def test_pick_backend_annotations_resolve():
    import typing

    assert typing.get_type_hints(backends.pick_backend)["trusted"] == bool | None


def test_docker_is_unavailable_without_a_docker_on_path(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None)
    assert backends.docker_available() is False


def _argv(**kw):
    base = {"name": "c-1", "image": "img:1", "scratch": "/s", "cwd": "/s/work", "env_names": ["HOME", "LANG"],
            "read_paths": [], "network": False, "cpu_seconds": 5, "memory_mb": 64,
            "argv": ["/usr/bin/python3.12", "-I", "x.py"]}
    base.update(kw)
    return backends.docker_argv(**base)


def test_docker_argv_is_the_documented_command(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: "/opt/f09/docker")
    cmd = _argv()
    head = ["/opt/f09/docker", "run", "--rm", "-i", "--init", "--name", "c-1", "--network", "none",
            "--memory", "64m", "--memory-swap", "64m", "--ulimit", "cpu=5:6", "--ulimit", "core=0",
            "--ulimit", f"fsize={64 * 1024 * 1024}", "--pids-limit", "256", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--read-only", "--tmpfs", "/tmp:rw,size=64m",
            "-v", "/s:/s:rw", "-w", "/s/work"]
    assert cmd[:len(head)] == head
    rest = cmd[len(head):]
    if hasattr(os, "getuid"):
        assert rest[:2] == ["--user", f"{os.getuid()}:{os.getgid()}"]
        rest = rest[2:]
    assert rest[:4] == ["-e", "HOME", "-e", "LANG"]
    assert rest[4:10] == ["img:1", "python3", "-I", "-S", "-c", backends._DOCKER_SHIM]
    assert json.loads(rest[10]) == {"fds": [], "env": ["HOME", "LANG"], "wall": 3600}
    assert rest[11:] == ["python3", "-I", "x.py"]  # the host's interpreter is the image's python3 inside


def test_docker_argv_network_user_and_docker_on_path(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None)
    cmd = _argv(network=True, wall_seconds=0.2, max_processes=9, max_disk_mb=2, argv=["./run.sh", "a"], fds=(7,))
    assert cmd[0] == "docker"
    assert cmd[cmd.index("--network") + 1] == "bridge"
    assert cmd[cmd.index("--pids-limit") + 1] == "9"
    assert json.loads(cmd[-3])["wall"] == 1 and json.loads(cmd[-3])["fds"] == [7]
    assert cmd[-2:] == ["./run.sh", "a"]
    monkeypatch.delattr(os, "getuid")
    assert "--user" not in _argv()
    with pytest.raises(ValueError):
        _argv(fds=(3, 4))


def test_docker_argv_covers_refused_names_inside_read_paths(tmp_path):
    root = tmp_path / "pkg"
    (root / "vault").mkdir(parents=True)
    (root / "deep").mkdir()
    (root / "deep" / "x.sqlite").write_text("x")
    (root / "ok.py").write_text("x")
    single = tmp_path / "one.py"
    single.write_text("x")
    cmd = _argv(read_paths=[str(root), str(single)])
    mounts = [(cmd[i], cmd[i + 1]) for i in range(len(cmd) - 1) if cmd[i] in ("-v", "--tmpfs")]
    assert ("-v", f"{root}:{root}:ro") in mounts and ("-v", f"{single}:{single}:ro") in mounts
    assert ("--tmpfs", f"{root}/vault:ro,size=1k") in mounts
    assert ("-v", f"/dev/null:{root}/deep/x.sqlite:ro") in mounts
    assert not any("ok.py" in m[1] for m in mounts)


# --- choosing a backend ----------------------------------------------------------------------------------------------


@pytest.fixture
def machine(monkeypatch, tmp_path):
    state = {"abi": 0, "docker": False}
    monkeypatch.setattr(backends, "landlock_abi", lambda: state["abi"])
    monkeypatch.setattr(backends, "docker_available", lambda: state["docker"])
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")

    def on(name: str, sandbox_exec: bool = True):
        monkeypatch.setattr(backends, "sys", _SysAs(name))
        exe = tmp_path / "sandbox-exec"
        if sandbox_exec:
            exe.write_text("")
        monkeypatch.setattr(backends, "SANDBOX_EXEC", str(exe))

    state["on"] = on
    return state


@pytest.mark.parametrize("abi, network, want", [(6, False, "landlock"), (4, False, "landlock"), (3, False, None),
                                                (3, True, "landlock"), (2, True, "landlock"), (2, False, None),
                                                (1, True, None), (0, True, None)])
def test_linux_uses_landlock_when_the_kernel_can_hold_the_network_choice(machine, abi, network, want):
    machine["on"]("linux")
    machine["abi"] = abi
    for trusted in (None, True, False):
        if want:
            assert backends.pick_backend(False, network, trusted) == want
        else:
            with pytest.raises(SandboxUnavailable, match="no sandbox is available here"):
                backends.pick_backend(False, network, trusted)


def test_linux_without_landlock_falls_back_to_docker_only_when_asked_or_untrusted(machine):
    machine["on"]("linux")
    machine["docker"] = True
    assert backends.pick_backend(True, False) == "docker"
    assert backends.pick_backend(False, False, trusted=False) == "docker"
    with pytest.raises(SandboxUnavailable, match="no sandbox is available here"):
        backends.pick_backend(False, False, trusted=True)


def test_linux_on_another_machine_has_no_landlock_filter(machine, monkeypatch):
    machine["on"]("linux")
    machine["abi"] = 6
    monkeypatch.setattr(platform, "machine", lambda: "riscv64")
    with pytest.raises(SandboxUnavailable):
        backends.pick_backend(False, False)


def test_macos_untrusted_code_needs_docker_and_says_so(machine):
    machine["on"]("darwin")
    assert backends.pick_backend(False, False, trusted=True) == "sandbox-exec"
    assert backends.pick_backend(False, False) == "sandbox-exec"
    with pytest.raises(SandboxUnavailable, match="needs Docker on macOS"):
        backends.pick_backend(False, False, trusted=False)
    machine["docker"] = True
    assert backends.pick_backend(False, False, trusted=False) == "docker"


def test_without_sandbox_exec_trusted_code_on_macos_is_refused_plainly(machine):
    machine["on"]("darwin", sandbox_exec=False)
    with pytest.raises(SandboxUnavailable, match="no sandbox is available here"):
        backends.pick_backend(False, False, trusted=True)
