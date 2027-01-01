"""tanishi.tools.windows_auto: the details of kill_process, set_clipboard and _run_program that F02 relies on.

These pin documented behaviour the broader F02 tests do not reach:
- kill_process sends SIGTERM, waits KILL_GRACE_S (3 s) for the processes to go, then sends SIGKILL and waits
  KILL_CONFIRM_S (2 s) more, so a call is over within the F02 contract's 5 seconds. It polls every _POLL_S (0.1 s)
  and reports success only once nothing matches.
- On Windows it runs `taskkill /IM <name> /F` and succeeds only on exit code 0.
- A failure message carries the program's exit code and, when there is one, its stderr, cut to _ERR_CHARS (300).
- An exception with no message is reported by its type name.
- _run_program tolerates a program that exits before reading its stdin, and kills a program that outlives its
  timeout (CLIPBOARD_TIMEOUT_S, 10 s, for the clipboard).

Time is simulated with a fake clock wherever the real one would make a test slow, so every test here is fast.
"""
import asyncio
import os
import sys
import uuid

import pytest

from tanishi.tools import windows_auto
from tanishi.tools.registry import ToolFailure


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / ".tanishi"))


# ---------------------------------------------------------------- a fake clock and fake programs

class Clock:
    """Stands in for the running loop's clock and for asyncio.sleep, so waiting costs no real time."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def time(self):
        return self.now

    async def sleep(self, delay):
        self.sleeps.append(delay)
        if len(self.sleeps) > 2000:
            raise RuntimeError("polled forever")
        self.now += max(delay, 0.0)  # like asyncio.sleep, a negative delay does not wait


class AsyncioShim:
    """windows_auto's view of asyncio: the fake clock for time and sleep, the real module for the rest."""

    def __init__(self, clock=None, **overrides):
        self._clock = clock
        self._overrides = overrides

    def get_running_loop(self):
        return self._clock if self._clock is not None else asyncio.get_running_loop()

    def sleep(self, delay):
        return self._clock.sleep(delay) if self._clock is not None else asyncio.sleep(delay)

    def __getattr__(self, name):
        if name in self._overrides:
            return self._overrides[name]
        return getattr(asyncio, name)


class Processes:
    """Fake pkill/pgrep/taskkill, answering from a fake clock.

    The matching processes leave `exits_after_term` seconds after SIGTERM (None: they ignore it) and
    `exits_after_kill` seconds after SIGKILL (None: they never go).
    """

    def __init__(self, clock, exits_after_term=None, exits_after_kill=0.0, term_answer=(0, "")):
        self.clock = clock
        self.exits_after_term = exits_after_term
        self.exits_after_kill = exits_after_kill
        self.term_answer = term_answer
        self.gone_at = None
        self.calls = []

    async def run(self, argv, stdin_text=None, timeout=windows_auto.CLIPBOARD_TIMEOUT_S):
        self.calls.append((self.clock.now, list(argv)))
        if argv[0] == "pkill" and "-KILL" in argv:
            if self.exits_after_kill is not None:
                self._leave(self.exits_after_kill)
            return 0, ""
        if argv[0] == "pkill":
            if self.exits_after_term is not None:
                self._leave(self.exits_after_term)
            return self.term_answer
        if argv[0] == "pgrep":
            alive = self.gone_at is None or self.clock.now < self.gone_at
            return (0, "") if alive else (1, "")
        raise AssertionError(f"unexpected program {argv!r}")

    def _leave(self, after):
        at = self.clock.now + after
        self.gone_at = at if self.gone_at is None else min(self.gone_at, at)

    def times_of(self, *words):
        return [t for t, argv in self.calls if all(w in argv for w in words)]


def kill(monkeypatch, processes, name):
    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Linux")
    monkeypatch.setattr(windows_auto, "asyncio", AsyncioShim(processes.clock))
    monkeypatch.setattr(windows_auto, "_run_program", processes.run)
    return asyncio.run(windows_auto.kill_process(name))


# ---------------------------------------------------------------- _all_gone

def test_all_gone_with_no_time_left_looks_exactly_once(monkeypatch):
    clock = Clock()
    processes = Processes(clock)  # something always matches
    monkeypatch.setattr(windows_auto, "asyncio", AsyncioShim(clock))
    monkeypatch.setattr(windows_auto, "_run_program", processes.run)
    assert asyncio.run(windows_auto._all_gone("pattern", 0.0)) is False
    assert len(processes.calls) == 1 and clock.sleeps == []


def test_all_gone_answers_true_as_soon_as_nothing_matches(monkeypatch):
    clock = Clock()
    processes = Processes(clock)
    processes.gone_at = 0.25
    monkeypatch.setattr(windows_auto, "asyncio", AsyncioShim(clock))
    monkeypatch.setattr(windows_auto, "_run_program", processes.run)
    assert asyncio.run(windows_auto._all_gone("pattern", 3.0)) is True
    assert processes.calls[0][1] == ["pgrep", "-f", "--", "pattern"]
    assert 0.25 <= clock.now <= 0.35  # noticed within one 0.1 s poll


def test_all_gone_polls_every_tenth_of_a_second(monkeypatch):
    clock = Clock()
    processes = Processes(clock)
    monkeypatch.setattr(windows_auto, "asyncio", AsyncioShim(clock))
    monkeypatch.setattr(windows_auto, "_run_program", processes.run)
    assert asyncio.run(windows_auto._all_gone("pattern", 1.0)) is False
    assert clock.sleeps and all(s == pytest.approx(0.1) for s in clock.sleeps)
    assert 1.0 <= clock.now <= 1.15


# ---------------------------------------------------------------- kill_process, off Windows

def test_a_process_that_exits_on_sigterm_is_killed_without_sigkill(monkeypatch):
    clock = Clock()
    processes = Processes(clock, exits_after_term=0.0)
    result = kill(monkeypatch, processes, "-marker")
    assert result == "Killed -marker" and not isinstance(result, ToolFailure)
    assert processes.calls[0][1] == ["pkill", "-f", "--", "-marker"]
    assert processes.times_of("-KILL") == []


def test_sigkill_comes_three_seconds_after_sigterm(monkeypatch):
    clock = Clock()
    processes = Processes(clock, exits_after_term=None, exits_after_kill=0.0)
    result = kill(monkeypatch, processes, "stubborn")
    assert result == "Killed stubborn (it ignored SIGTERM, so it was sent SIGKILL)"
    assert not isinstance(result, ToolFailure)
    (sigkill_at,) = processes.times_of("-KILL")
    assert 3.0 <= sigkill_at <= 3.2
    assert processes.calls[-1][1][0] == "pgrep"  # it looked again after SIGKILL before saying so


def test_a_process_that_exits_within_the_grace_is_not_sent_sigkill(monkeypatch):
    clock = Clock()
    processes = Processes(clock, exits_after_term=2.7)
    assert kill(monkeypatch, processes, "slow") == "Killed slow"
    assert processes.times_of("-KILL") == []


def test_a_process_that_survives_sigkill_is_given_up_on_after_five_seconds(monkeypatch):
    clock = Clock()
    processes = Processes(clock, exits_after_term=None, exits_after_kill=None)
    result = kill(monkeypatch, processes, "undead")
    assert isinstance(result, ToolFailure) and result.kind == "other"
    assert result == "Kill error: 'undead' is still running after SIGTERM and SIGKILL"
    assert 5.0 <= clock.now <= 5.3  # 3 s grace, then 2 s to confirm: within the contract's 5 seconds plus a poll


def test_a_process_that_goes_late_after_sigkill_is_still_a_success(monkeypatch):
    clock = Clock()
    processes = Processes(clock, exits_after_term=None, exits_after_kill=1.7)
    assert kill(monkeypatch, processes, "late") == "Killed late (it ignored SIGTERM, so it was sent SIGKILL)"


@pytest.mark.parametrize("err, message", [
    ("pkill: bad option", "Kill error: could not kill 'x' (exit code 2): pkill: bad option"),
    ("", "Kill error: could not kill 'x' (exit code 2)"),
])
def test_a_failing_pkill_reports_its_exit_code_and_stderr(monkeypatch, err, message):
    clock = Clock()
    processes = Processes(clock, term_answer=(2, err))
    result = kill(monkeypatch, processes, "x")
    assert isinstance(result, ToolFailure) and result.kind == "nonzero_exit"
    assert result == message


def test_pkill_finding_nothing_is_not_found(monkeypatch):
    processes = Processes(Clock(), term_answer=(1, ""))
    result = kill(monkeypatch, processes, "nothing")
    assert isinstance(result, ToolFailure) and result.kind == "not_found"
    assert result == "Kill error: no process matched 'nothing'"
    assert len(processes.calls) == 1


# ---------------------------------------------------------------- kill_process on Windows

def windows_kill(monkeypatch, answer, name="notepad.exe"):
    calls = []

    async def run(argv, stdin_text=None, timeout=windows_auto.CLIPBOARD_TIMEOUT_S):
        calls.append(list(argv))
        return answer

    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Windows")
    monkeypatch.setattr(windows_auto, "_run_program", run)
    return asyncio.run(windows_auto.kill_process(name)), calls


def test_windows_kill_succeeds_on_exit_code_zero(monkeypatch):
    result, calls = windows_kill(monkeypatch, (0, ""))
    assert result == "Killed notepad.exe" and not isinstance(result, ToolFailure)
    assert calls == [["taskkill", "/IM", "notepad.exe", "/F"]]


@pytest.mark.parametrize("code, err, message", [
    (1, "", "Kill error: could not kill 'notepad.exe' (exit code 1)"),
    (128, "ERROR: not found", "Kill error: could not kill 'notepad.exe' (exit code 128): ERROR: not found"),
])
def test_windows_kill_fails_on_any_other_exit_code(monkeypatch, code, err, message):
    result, _ = windows_kill(monkeypatch, (code, err))
    assert isinstance(result, ToolFailure) and result.kind == "nonzero_exit"
    assert result == message


# ---------------------------------------------------------------- an exception becomes a failure with a name

@pytest.mark.parametrize("exc, text", [(RuntimeError(), "RuntimeError"), (RuntimeError("boom"), "boom")])
def test_kill_process_names_an_exception_without_a_message(monkeypatch, exc, text):
    async def run(argv, stdin_text=None, timeout=windows_auto.CLIPBOARD_TIMEOUT_S):
        raise exc

    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Linux")
    monkeypatch.setattr(windows_auto, "_run_program", run)
    result = asyncio.run(windows_auto.kill_process("x"))
    assert isinstance(result, ToolFailure) and result == f"Kill error: {text}"


@pytest.mark.parametrize("exc, text", [(RuntimeError(), "RuntimeError"), (RuntimeError("boom"), "boom")])
def test_set_clipboard_names_an_exception_without_a_message(monkeypatch, exc, text):
    async def run(argv, stdin_text=None, timeout=windows_auto.CLIPBOARD_TIMEOUT_S):
        raise exc

    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Windows")  # needs no program on PATH
    monkeypatch.setattr(windows_auto, "_run_program", run)
    result = asyncio.run(windows_auto.set_clipboard("hi"))
    assert isinstance(result, ToolFailure) and result == f"Clipboard error: {text}"


# ---------------------------------------------------------------- _run_program

class FakeStdin:
    def __init__(self, exc):
        self.exc = exc
        self.written = b""

    def write(self, data):
        self.written += data

    async def drain(self):
        raise self.exc

    def close(self):
        pass


class FakeProc:
    """A program that exited with `code` before reading its stdin: writing to it fails with `exc`."""

    def __init__(self, code, exc):
        self.returncode = None
        self.code = code
        self.stdin = FakeStdin(exc)
        self.killed = False

    async def wait(self):
        self.returncode = self.code
        return self.code

    def kill(self):
        self.killed = True


@pytest.mark.parametrize("exc", [BrokenPipeError(), ConnectionResetError()])
def test_a_program_that_exits_before_reading_stdin_reports_its_exit_code(monkeypatch, exc):
    proc = FakeProc(3, exc)

    async def create(*args, **kwargs):
        return proc

    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Linux")
    monkeypatch.setattr(windows_auto, "asyncio", AsyncioShim(create_subprocess_shell=create))
    assert asyncio.run(windows_auto._run_program(["prog"], "some text")) == (3, "")
    assert proc.stdin.written == b"some text" and not proc.killed


def test_a_real_program_that_exits_before_reading_stdin_reports_its_exit_code():
    big = "x" * (1 << 20)  # far more than a pipe holds, so writing it fails once the program is gone
    assert asyncio.run(windows_auto._run_program(["sh", "-c", "exit 3"], big)) == (3, "")


def test_a_program_that_outlives_its_timeout_is_killed(monkeypatch):
    created = []
    real_create = asyncio.create_subprocess_shell

    async def create(*args, **kwargs):
        proc = await real_create(*args, **kwargs)
        created.append(proc)
        return proc

    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Linux")
    monkeypatch.setattr(windows_auto, "asyncio", AsyncioShim(create_subprocess_shell=create))

    async def go():
        with pytest.raises(TimeoutError):
            await windows_auto._run_program(["sleep", "30"], timeout=0.3)
        return created[0], created[0].returncode

    proc, code_after = asyncio.run(go())
    try:
        assert code_after is not None  # killed and reaped before the timeout was raised
    finally:
        if proc.returncode is None:
            try:
                os.kill(proc.pid, 9)
            except ProcessLookupError:
                pass


def test_stderr_in_a_failure_is_cut_to_300_characters():
    argv = [sys.executable, "-c", "import sys; sys.stderr.write('e' * 1000); sys.exit(1)"]
    code, err = asyncio.run(windows_auto._run_program(argv))
    assert code == 1 and err == "e" * 300


# ---------------------------------------------------------------- set_clipboard and its timeout

@pytest.fixture
def only_fake_xclip(tmp_path, monkeypatch):
    """A PATH holding nothing but a fake xclip that never exits, so no real clipboard can be reached."""
    bin_dir = tmp_path / f"bin-{uuid.uuid4().hex[:8]}"
    bin_dir.mkdir()
    script = bin_dir / "xclip"
    script.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Linux")
    return bin_dir


def test_a_hung_clipboard_program_gets_ten_seconds_then_is_a_failure(only_fake_xclip, monkeypatch):
    timeouts = []
    created = []
    real_create = asyncio.create_subprocess_shell

    async def create(*args, **kwargs):
        proc = await real_create(*args, **kwargs)
        created.append(proc)
        return proc

    def wait_for(awaitable, timeout):
        timeouts.append(timeout)
        return asyncio.wait_for(awaitable, 0.3)  # the same path, without waiting the real ten seconds

    monkeypatch.setattr(windows_auto, "asyncio",
                        AsyncioShim(create_subprocess_shell=create, wait_for=wait_for))
    result = asyncio.run(windows_auto.set_clipboard("hello"))
    try:
        assert timeouts == [10.0]
        assert isinstance(result, ToolFailure) and result == "Clipboard error: TimeoutError"
        assert created and created[0].returncode is not None
    finally:
        for proc in created:
            if proc.returncode is None:
                try:
                    os.kill(proc.pid, 9)
                except ProcessLookupError:
                    pass


@pytest.mark.parametrize("system, expected", [
    ("Windows", ("exec", ("prog", "a b", "$(x)"))),
    ("Linux", ("shell", ("exec prog 'a b' '$(x)'",))),
    ("Darwin", ("shell", ("exec prog 'a b' '$(x)'",))),
])
def test_run_program_execs_directly_on_windows_and_through_exec_elsewhere(monkeypatch, system, expected):
    seen = []

    def creator(how):
        async def create(*args, **kwargs):
            seen.append((how, args))
            proc = FakeProc(0, BrokenPipeError())
            if kwargs.get("stdin") is not asyncio.subprocess.PIPE:
                proc.stdin = None  # as asyncio does: a stdin pipe only when one was asked for
            return proc
        return create

    monkeypatch.setattr(windows_auto.platform, "system", lambda: system)
    monkeypatch.setattr(windows_auto, "asyncio", AsyncioShim(create_subprocess_shell=creator("shell"),
                                                             create_subprocess_exec=creator("exec")))
    assert asyncio.run(windows_auto._run_program(["prog", "a b", "$(x)"])) == (0, "")
    assert seen == [expected]
