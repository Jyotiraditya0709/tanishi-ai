"""F22 rule 3: fast direct unit tests of tanishi.arena.notes_trial: the hosted learner, the F21 driver, _Env.
No process is started: `subprocess.Popen` and the sandbox profile are faked."""
# ruff: noqa: RUF059
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import ClassVar

import pytest

import tanishi.arena.notes_trial  # noqa: F401 - the module under test, by its full name
from tanishi.arena import notes_trial as nt
from tanishi.sandbox import backends
from tanishi.sandbox import core as sandbox_core

# ------------------------------------------------------------------ the paths a learner may see

def test_sys_path_drops_forbidden_folders_and_resolves_the_rest(tmp_path, monkeypatch):
    forb = tmp_path / "forb"
    (forb / "inner").mkdir(parents=True)
    ok = tmp_path / "ok"
    ok.mkdir()
    (tmp_path / "link").symlink_to(ok)
    (tmp_path / "cwd").mkdir()
    monkeypatch.chdir(tmp_path / "cwd")
    monkeypatch.setattr(sys, "path", [str(ok), "", str(forb / "inner"), str(forb), str(tmp_path / "link"),
                                      str(tmp_path) + "/forbidden-not"])
    hl = nt.HostedLearner("m", [forb])
    got = hl._sys_path()
    real = os.path.realpath
    assert got == [real(ok), real(tmp_path / "cwd"), real(ok), real(tmp_path / "forbidden-not")]
    assert nt.HostedLearner("m", [tmp_path])._sys_path() == []  # every entry is inside it


def test_sys_path_empty_entry_is_the_current_folder(tmp_path, monkeypatch):
    forb = tmp_path / "forb"
    forb.mkdir()
    monkeypatch.chdir(forb)
    monkeypatch.setattr(sys, "path", ["", str(tmp_path / "keep")])
    assert nt.HostedLearner("m", [forb])._sys_path() == [os.path.realpath(tmp_path / "keep")]
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    assert nt.HostedLearner("m", [forb])._sys_path() == [os.path.realpath(tmp_path / "elsewhere"),
                                                         os.path.realpath(tmp_path / "keep")]
    monkeypatch.chdir(tmp_path)  # a folder that holds the forbidden one is forbidden too
    assert nt.HostedLearner("m", [forb])._sys_path() == [os.path.realpath(tmp_path / "keep")]


def test_reads_drop_forbidden_import_paths(tmp_path, monkeypatch):
    forb = tmp_path / "forb"
    (forb / "sub").mkdir(parents=True)
    monkeypatch.setattr(nt.runner, "_import_paths", lambda: ["/a", str(forb / "sub"), str(forb), "/b", str(tmp_path)])
    assert nt.HostedLearner("m", [forb])._reads() == ["/a", "/b"]
    assert nt.HostedLearner("m", [])._reads() == ["/a", str(forb / "sub"), str(forb), "/b", str(tmp_path)]


def test_forbidden_are_kept_as_text():
    hl = nt.HostedLearner("mod.x", [Path("/p"), "/q"])
    assert hl.module == "mod.x" and hl.forbidden == ["/p", "/q"]


# ------------------------------------------------------------------ running the process

class FakeProc:
    instances: ClassVar[list] = []

    def __init__(self, argv, **kw):
        self.argv, self.kw = argv, kw
        self.pid = 4242
        self.sent = None
        FakeProc.instances.append(self)

    behaviour: ClassVar[dict] = {"out": b"", "err": b"", "rc": 0, "timeout": False}

    def communicate(self, data, timeout=None):
        self.sent, self.timeout = data, timeout
        b = FakeProc.behaviour
        if b["timeout"]:
            raise subprocess.TimeoutExpired("x", timeout)
        self.returncode = b["rc"]
        return b["out"], b["err"]


@pytest.fixture
def proc(monkeypatch):
    FakeProc.instances = []
    FakeProc.behaviour = {"out": b"", "err": b"", "rc": 0, "timeout": False}
    monkeypatch.setattr(nt.subprocess, "Popen", FakeProc)
    kills = []
    monkeypatch.setattr(nt.os, "killpg", lambda pid, sig: kills.append((pid, sig)))
    monkeypatch.setattr(sys, "platform", "linux")
    return SimpleKills(kills)


class SimpleKills:
    def __init__(self, kills):
        self.kills = kills


def answer(obj):
    return ("noise\n" + nt.MARK + json.dumps(obj) + "\n").encode()


def test_run_starts_the_host_in_a_bare_process_and_returns_its_answer(proc, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/bin:/usr/bin")
    FakeProc.behaviour["out"] = answer({"notes": ["a"]})
    home = tmp_path / "deep" / "home"
    job = {"module": "m", "note": "caf\u00e9"}
    out = nt.HostedLearner("m", [])._run(job, home)
    assert out == {"notes": ["a"]}
    p = FakeProc.instances[0]
    home = home.resolve()
    assert p.argv == [sys.executable, "-I", str(nt.HOST)]
    assert p.kw == {
        "cwd": home / "learner",
        "env": {"PATH": "/bin:/usr/bin", "LANG": "C.UTF-8", "HOME": str(home), "TMPDIR": str(home / "tmp"),
                "TANISHI_HOME": str(home), "TANISHI_CORE_STATE_DB": str(home / "core_state.db"),
                "PYTHONDONTWRITEBYTECODE": "1"},
        "stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "start_new_session": True}
    assert p.sent == json.dumps(job, ensure_ascii=False).encode() and "caf\u00e9".encode() in p.sent
    assert p.timeout == 3600.0
    assert (home / "learner").is_dir() and (home / "tmp").is_dir()
    assert proc.kills == [(4242, 9)]


def test_run_without_a_path_gets_an_empty_one(proc, tmp_path, monkeypatch):
    monkeypatch.delenv("PATH", raising=False)
    FakeProc.behaviour["out"] = answer({})
    nt.HostedLearner("m", [])._run({}, tmp_path / "h")
    assert FakeProc.instances[0].kw["env"]["PATH"] == ""


def test_run_can_reuse_a_home(proc, tmp_path):
    FakeProc.behaviour["out"] = answer({"n": 1})
    hl = nt.HostedLearner("m", [])
    hl._run({}, tmp_path / "h")
    assert hl._run({}, tmp_path / "h") == {"n": 1}


def test_run_takes_the_last_marked_line_and_ignores_the_rest(proc, tmp_path):
    FakeProc.behaviour["out"] = (nt.MARK + '{"n": 1}\n' + "not marked " + nt.MARK + "\n" + nt.MARK + '{"n": 2}\nF22-LEARNER{"n": 3}\n'
                                 "tail\n").encode()
    assert nt.HostedLearner("m", [])._run({}, tmp_path / "h") == {"n": 2}


def test_run_without_an_answer_fails(proc, tmp_path):
    FakeProc.behaviour["out"] = b"just chatter\n"
    with pytest.raises(nt.LearnerFailed, match="^the learner process gave no answer$"):
        nt.HostedLearner("m", [])._run({}, tmp_path / "h")
    assert proc.kills == [(4242, 9)]


@pytest.mark.parametrize("rc", [1, 2, -9, 255])
def test_run_nonzero_exit_fails_with_the_end_of_stderr(proc, tmp_path, rc):
    FakeProc.behaviour.update(rc=rc, out=answer({"n": 1}), err=("x" * 100 + "".join(str(i % 10) for i in range(300))).encode())
    with pytest.raises(nt.LearnerFailed) as e:
        nt.HostedLearner("m", [])._run({}, tmp_path / "h")
    assert str(e.value) == f"the learner process exited with {rc}: " + "".join(str(i % 10) for i in range(300))


def test_run_exit_message_survives_undecodable_stderr(proc, tmp_path):
    FakeProc.behaviour.update(rc=1, err=b"bad \xff bytes")
    with pytest.raises(nt.LearnerFailed, match="exited with 1: bad \ufffd bytes"):
        nt.HostedLearner("m", [])._run({}, tmp_path / "h")


def test_run_timeout_fails_and_still_kills_the_group(proc, tmp_path):
    FakeProc.behaviour["timeout"] = True
    with pytest.raises(nt.LearnerFailed, match="^the learner timed out$"):
        nt.HostedLearner("m", [])._run({}, tmp_path / "h")
    assert proc.kills == [(4242, 9)] and signal.SIGKILL == 9


@pytest.mark.parametrize("exc", [ProcessLookupError, PermissionError, OSError])
def test_run_ignores_a_group_that_cannot_be_killed(proc, tmp_path, monkeypatch, exc):
    def boom(pid, sig):
        raise exc("gone")
    monkeypatch.setattr(nt.os, "killpg", boom)
    FakeProc.behaviour["out"] = answer({"ok": 1})
    assert nt.HostedLearner("m", [])._run({}, tmp_path / "h") == {"ok": 1}
    FakeProc.behaviour["timeout"] = True
    with pytest.raises(nt.LearnerFailed, match="timed out"):
        nt.HostedLearner("m", [])._run({}, tmp_path / "h")


def test_a_bad_answer_line_is_not_swallowed(proc, tmp_path):
    FakeProc.behaviour["out"] = (nt.MARK + "{not json\n").encode()
    with pytest.raises(ValueError):
        nt.HostedLearner("m", [])._run({}, tmp_path / "h")


# ------------------------------------------------------------------ under the macOS sandbox

@pytest.fixture
def sandboxed(proc, tmp_path, monkeypatch):
    fake_exec = tmp_path / "sandbox-exec"
    fake_exec.write_text("")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(backends, "SANDBOX_EXEC", str(fake_exec))
    calls = {}

    def profile(scratch, reads, network, tags, list_paths=None):
        calls["profile"] = (scratch, reads, network, tags, list_paths)
        return "PROFILE-TEXT"

    monkeypatch.setattr(backends, "darwin_profile", profile)
    monkeypatch.setattr(sandbox_core, "_listable_parents", lambda reads: calls.setdefault("listable", []) or
                        [str(tmp_path / "forb" / "inner"), str(tmp_path / "forb"), "/ok-list", str(tmp_path / "forb2")])
    monkeypatch.setattr(nt.runner, "_import_paths", lambda: ["/read/a", str(tmp_path / "forb" / "x"), "/read/b"])
    FakeProc.behaviour["out"] = answer({"n": 1})
    return fake_exec, calls


def test_run_under_sandbox_exec_wraps_the_host_in_a_profile(sandboxed, tmp_path):
    fake_exec, calls = sandboxed
    forb = tmp_path / "forb"
    (forb / "inner").mkdir(parents=True)
    (tmp_path / "forb2").mkdir()
    home = tmp_path / "home"
    assert nt.HostedLearner("m", [forb])._run({"j": 1}, home) == {"n": 1}
    p = FakeProc.instances[0]
    assert p.argv == [str(fake_exec), "-p", "PROFILE-TEXT", sys.executable, "-I", str(nt.HOST)]
    home = home.resolve()
    scratch, reads, network, tags, listed = calls["profile"]
    assert scratch == str(home) and reads == ["/read/a", "/read/b"] and network is False
    assert tags == (str(home / ".tag-yes"), str(home / ".tag-no"))
    assert (home / ".tag-yes").exists() and (home / ".tag-no").exists()
    # listings inside a forbidden folder stay closed; the folder itself, and a name that only starts alike, may be listed
    assert listed == [str(forb), "/ok-list", str(tmp_path / "forb2")]


def test_no_profile_on_another_platform_or_without_the_tool(sandboxed, tmp_path, monkeypatch):
    fake_exec, calls = sandboxed
    monkeypatch.setattr(sys, "platform", "linux")
    nt.HostedLearner("m", [])._run({}, tmp_path / "h1")
    assert FakeProc.instances[-1].argv == [sys.executable, "-I", str(nt.HOST)] and "profile" not in calls
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(backends, "SANDBOX_EXEC", str(tmp_path / "missing-tool"))
    nt.HostedLearner("m", [])._run({}, tmp_path / "h2")
    assert FakeProc.instances[-1].argv == [sys.executable, "-I", str(nt.HOST)] and "profile" not in calls
    assert not (tmp_path / "h2" / ".tag-yes").exists()


# ------------------------------------------------------------------ check and call

def test_check_asks_the_host_to_import_the_module_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "path", ["/entry-a"])
    seen = {}
    made = []
    real_mkdtemp = nt.tempfile.mkdtemp

    def mk(prefix=None, **kw):
        d = real_mkdtemp(prefix=prefix, dir=str(tmp_path))
        made.append((prefix, d))
        return d

    monkeypatch.setattr(nt.tempfile, "mkdtemp", mk)
    hl = nt.HostedLearner("some.module", [])

    def fake_run(job, home):
        seen["job"], seen["home"] = job, home
        assert home.is_dir()
        return {"ok": True}

    hl._run = fake_run
    assert hl.check() is None
    assert made[0][0] == "f22-learner-check-"
    home = seen["home"]
    assert str(home) == made[0][1]
    assert seen["job"] == {"sys_path": [os.path.realpath("/entry-a")], "module": "some.module", "check": True, "files": {},
                           "context": {"workdir": str(home / "learner")}, "record": {}, "notes": []}
    assert not home.exists()


def test_check_turns_a_failed_learner_into_a_refusal_and_cleans_up(tmp_path, monkeypatch):
    hl = nt.HostedLearner("m", [])
    homes = []

    def fake_run(job, home):
        homes.append(home)
        raise nt.LearnerFailed("no")

    hl._run = fake_run
    with pytest.raises(nt.Refusal, match="^the learner module does not import or has no learn_step$"):
        hl.check()
    assert not homes[0].exists()


def test_check_lets_other_errors_through_and_tolerates_a_vanished_home(monkeypatch):
    hl = nt.HostedLearner("m", [])

    def explode(job, home):
        raise RuntimeError("other")

    hl._run = explode
    with pytest.raises(RuntimeError, match="other"):
        hl.check()
    import shutil

    def remove_it(job, home):
        shutil.rmtree(home)
        return {}

    hl._run = remove_it
    hl.check()  # the home is already gone: cleaning up must not fail


def test_call_sends_context_record_and_notes_and_returns_the_new_notes(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "path", ["/entry-b"])
    hl = nt.HostedLearner("mod", [])
    seen = {}

    def fake_run(job, home):
        seen["job"], seen["home"] = job, home
        return {"notes": ["x", "y"]}

    hl._run = fake_run
    notes = ["old"]
    ctx = {"workdir": str(tmp_path / "hist" / "learner")}
    assert hl(ctx, {"r": 1}, notes) == ["x", "y"]
    assert seen["home"] == tmp_path / "hist"
    job = seen["job"]
    assert job == {"sys_path": [os.path.realpath("/entry-b")], "module": "mod", "files": {}, "context": ctx,
                   "record": {"r": 1}, "notes": ["old"]} and job["notes"] is not notes


@pytest.mark.parametrize("bad", [{}, {"notes": None}, {"notes": "abc"}, {"notes": ["a", 1]}, {"notes": [None]},
                                 {"notes": ("a",)}, {"notes": {"a": "b"}}, {"notes": 7}])
def test_call_refuses_anything_but_a_list_of_strings(tmp_path, bad):
    hl = nt.HostedLearner("mod", [])
    hl._run = lambda job, home: bad
    with pytest.raises(nt.LearnerFailed, match="^the learner returned something other than a list of strings$"):
        hl({"workdir": str(tmp_path / "h" / "l")}, {}, [])


def test_call_accepts_an_empty_list(tmp_path):
    hl = nt.HostedLearner("mod", [])
    hl._run = lambda job, home: {"notes": []}
    assert hl({"workdir": str(tmp_path / "h" / "l")}, {}, ["z"]) == []


# ------------------------------------------------------------------ the default learner and the loader

def test_f21_driver_wraps_the_compile_half_and_promotes_after(monkeypatch):
    from tanishi.arena import notes_f21_learner as f21
    d = nt.F21Driver(["/forb", Path("/forb2")])
    assert isinstance(d.hosted, nt.HostedLearner)
    assert d.hosted.module == "tanishi.arena.notes_f21_compile" and d.hosted.forbidden == ["/forb", "/forb2"]
    order = []
    d.hosted = type("H", (), {"check": lambda self: order.append("check"),
                              "__call__": lambda self, c, r, n: order.append(("hosted", c, r, n))})()
    monkeypatch.setattr(f21, "promote_reported", lambda c, r: order.append(("promote", c, r)) or ["kept"])
    assert d.check() is None
    assert d({"c": 1}, {"r": 2}, ["n"]) == ["kept"]
    assert order == ["check", ("hosted", {"c": 1}, {"r": 2}, ["n"]), ("promote", {"c": 1}, {"r": 2})]


def test_load_learner_checks_before_returning(monkeypatch):
    checked = []
    monkeypatch.setattr(nt.HostedLearner, "check", lambda self: checked.append(("hosted", self.module)))
    monkeypatch.setattr(nt.F21Driver, "check", lambda self: checked.append(("f21", self.hosted.module)))
    custom = nt._load_learner("my.learner", ["/forb"])
    assert isinstance(custom, nt.HostedLearner) and custom.module == "my.learner" and custom.forbidden == ["/forb"]
    default = nt._load_learner(None, ["/forb"])
    assert isinstance(default, nt.F21Driver) and default.hosted.forbidden == ["/forb"]
    assert checked == [("hosted", "my.learner"), ("f21", "tanishi.arena.notes_f21_compile")]
    empty_name = nt._load_learner("", [])  # a blank name is a name, not the default
    assert isinstance(empty_name, nt.HostedLearner)


def test_load_learner_passes_on_a_refusal(monkeypatch):
    def refuse(self):
        raise nt.Refusal("nope")
    monkeypatch.setattr(nt.HostedLearner, "check", refuse)
    with pytest.raises(nt.Refusal):
        nt._load_learner("x", [])


# ------------------------------------------------------------------ _Env

def test_env_points_both_variables_at_the_home_and_restores_them(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", "/before/home")
    monkeypatch.delenv("TANISHI_CORE_STATE_DB", raising=False)
    home = tmp_path / "a" / "b" / "home"
    with nt._Env(home):
        assert os.environ["TANISHI_HOME"] == str(home)
        assert os.environ["TANISHI_CORE_STATE_DB"] == str(home / "core_state.db")
        assert home.is_dir()
    assert os.environ["TANISHI_HOME"] == "/before/home" and "TANISHI_CORE_STATE_DB" not in os.environ


def test_env_restores_after_an_error_and_can_enter_an_existing_home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", "/before/db")
    monkeypatch.delenv("TANISHI_HOME", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    with pytest.raises(KeyError), nt._Env(home):
        raise KeyError("inside")  # an error is not swallowed
    assert os.environ["TANISHI_CORE_STATE_DB"] == "/before/db" and "TANISHI_HOME" not in os.environ
    env = nt._Env(home)
    assert env.home == home and env.saved == {}
    with env:
        assert set(env.saved) == {"TANISHI_HOME", "TANISHI_CORE_STATE_DB"}
        assert env.saved == {"TANISHI_HOME": None, "TANISHI_CORE_STATE_DB": "/before/db"}
    assert "TANISHI_HOME" not in os.environ and os.environ["TANISHI_CORE_STATE_DB"] == "/before/db"
