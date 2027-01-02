"""F24 rule 3: direct tests for tanishi.speed.brain and tanishi.speed.pricing. No real `claude`: the subprocess and F14's
checks are faked; nothing sleeps and nothing touches a network."""
from __future__ import annotations

import asyncio
import inspect
import json
import subprocess
import typing
from pathlib import Path

import pytest

from tanishi.brains import claude_plan as cp
from tanishi.speed import brain as speed_brain  # tanishi.speed.brain
from tanishi.speed import pricing  # tanishi.speed.pricing
from tanishi.speed.brain import (
    BrainCall,
    FailedCall,
    PlanBrain,
    Usage,
    _estimate,
    _usage,
    ask_sync,
)

# ------------------------------------------------------------------ tanishi.speed.pricing


def test_pricing_table_is_exactly_the_reference_table():
    assert pricing.PRICES == {
        "opus": (4.0, 5.0, 0.20, 20.0),
        "sonnet": (2.0, 2.50, 0.10, 10.0),
        "haiku": (0.10, 0.125, 0.01, 0.50),
    }
    assert pricing._FULL == {"claude-opus-5-6": "opus", "claude-sonnet-5-6": "sonnet", "claude-haiku-5-5": "haiku"}


def test_pricing_alias_accepts_both_spellings_and_refuses_the_rest():
    for full, short in pricing._FULL.items():
        assert pricing.alias(full) == short
        assert pricing.alias(short) == short
    with pytest.raises(KeyError, match="no price for model 'gpt-9'"):
        pricing.alias("gpt-9")
    with pytest.raises(KeyError):
        pricing.alias("")


@pytest.mark.parametrize("model,per_million", [
    ("opus", (4.0, 5.0, 0.20, 20.0)),
    ("sonnet", (2.0, 2.50, 0.10, 10.0)),
    ("haiku", (0.10, 0.125, 0.01, 0.50)),
])
def test_pricing_call_cost_each_kind_of_token_has_its_own_price(model, per_million):
    million = 1_000_000
    for slot in range(4):
        counts = [0, 0, 0, 0]
        counts[slot] = million
        assert pricing.call_cost(model, *counts) == per_million[slot]
    # one of each, small: the four terms add up and the sum is divided by exactly one million
    assert pricing.call_cost(model, 1, 10, 100, 1000) == (
        per_million[0] + 10 * per_million[1] + 100 * per_million[2] + 1000 * per_million[3]) / 1_000_000
    assert pricing.call_cost(model, 0, 0, 0, 0) == 0.0


def test_pricing_full_model_name_costs_like_its_alias():
    assert pricing.call_cost("claude-opus-5-6", 3, 5, 7, 11) == pricing.call_cost("opus", 3, 5, 7, 11)
    with pytest.raises(KeyError):
        pricing.call_cost("nope", 1, 1, 1, 1)


# ------------------------------------------------------------------ tanishi.speed.brain: plain values


def test_brain_usage_defaults_and_prompt_tokens_is_the_sum_of_three_kinds():
    u = Usage()
    assert (u.input_tokens, u.cache_creation_input_tokens, u.cache_read_input_tokens, u.output_tokens) == (0, 0, 0, 0)
    assert u.prompt_tokens == 0
    u = Usage(1, 20, 300, 4000)
    assert u.prompt_tokens == 321  # output tokens are not prompt tokens
    assert Usage(input_tokens=7).prompt_tokens == 7
    assert Usage(cache_creation_input_tokens=7).prompt_tokens == 7
    assert Usage(cache_read_input_tokens=7).prompt_tokens == 7
    assert isinstance(inspect.getattr_static(Usage, "prompt_tokens"), property)


def test_brain_braincall_defaults():
    c = BrainCall("m", "sonnet", 1.0, 2.0, Usage())
    assert (c.structured, c.cost_usd, c.kept, c.error, c.meta) == (None, 0.0, True, None, {})
    assert isinstance(c.cost_usd, float)
    assert BrainCall("m", "x", 0.0, 0.0, Usage()).meta is not c.meta  # a fresh dict each time
    assert c == BrainCall("m", "sonnet", 1.0, 2.0, Usage())  # a dataclass: equality by value
    assert BrainCall.__dataclass_fields__["kept"].default is True


def test_brain_usage_reads_only_clean_non_negative_ints():
    assert _usage({}) == Usage(0, 0, 0, 0)
    assert _usage({"usage": "lots"}) == Usage()
    assert _usage({"usage": None}) == Usage()
    assert _usage({"usage": [1, 2]}) == Usage()
    full = {"usage": {"input_tokens": 1, "cache_creation_input_tokens": 2, "cache_read_input_tokens": 3,
                      "output_tokens": 4}}
    assert _usage(full) == Usage(1, 2, 3, 4)
    # each count is read from its own key
    assert _usage({"usage": {"output_tokens": 9}}) == Usage(0, 0, 0, 9)
    assert _usage({"usage": {"cache_read_input_tokens": 9}}) == Usage(0, 0, 9, 0)
    # missing keys read 0, not 1
    assert _usage({"usage": {"input_tokens": 5}}).output_tokens == 0
    bad = {"usage": {"input_tokens": -1, "cache_creation_input_tokens": True, "cache_read_input_tokens": 2.5,
                     "output_tokens": "7"}}
    assert _usage(bad) == Usage(0, 0, 0, 0)  # negative, bool, float and str all read 0
    assert _usage({"usage": {"input_tokens": -1}}).input_tokens == 0
    assert _usage({"usage": {"input_tokens": 0}}).input_tokens == 0
    assert _usage({"usage": {"input_tokens": 1}}).input_tokens == 1
    assert _usage({"usage": {"input_tokens": False}}).input_tokens == 0


def test_brain_estimate_is_bytes_over_four_rounded_up():
    # "" + "\n" + "" + "\n" + "" is 2 bytes
    assert _estimate("", [], "") == Usage(input_tokens=1)
    assert _estimate("a", ["b"], "c").input_tokens == 2  # "a\nb\nc": 5 bytes
    assert _estimate("abc", [], "").input_tokens == 2  # "abc\n\n": 5 bytes
    assert _estimate("ab", ["c", "d"], "").input_tokens == 2  # "ab\nc d\n": 7 bytes
    assert _estimate("abcd", ["e", "f"], "gh").input_tokens == 3  # "abcd\ne f\ngh": 11 bytes
    assert _estimate("abcdef", ["g"], "hi").input_tokens == 3  # "abcdef\ng\nhi": 11 bytes... 6+1+1+1+2
    assert _estimate("abcdef", ["g"], "hij").input_tokens == 3  # 12 bytes
    assert _estimate("abcdef", ["g"], "hijk").input_tokens == 4  # 13 bytes
    # it counts bytes, not characters
    assert _estimate("é", [], "").input_tokens == 1  # 2 + 2 bytes
    assert _estimate("éé", [], "").input_tokens == 2  # 4 + 2 bytes
    u = _estimate("x" * 400, ["a", "b"], "y" * 400)
    assert u.input_tokens == -(-(400 + 1 + 3 + 1 + 400) // 4)
    assert (u.cache_creation_input_tokens, u.cache_read_input_tokens, u.output_tokens) == (0, 0, 0)
    assert isinstance(u.input_tokens, int)


def test_brain_failedcall_keeps_what_the_caller_needs():
    cause = cp.BrainError("boom")
    u = Usage(3, 0, 0, 0)
    f = FailedCall(cause, u, 1.5, 2.5)
    assert str(f) == "boom" and f.cause is cause and f.usage is u and (f.t_start, f.t_end) == (1.5, 2.5)
    assert isinstance(f, Exception)


def test_brain_keyword_only_model_and_defaults():
    sig = inspect.signature(ask_sync)
    assert sig.parameters["model"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["timeout"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["timeout"].default == 300
    assert [p for p in sig.parameters][:3] == ["system", "prompt", "schema"]
    assert inspect.signature(PlanBrain.ask).parameters["model"].kind is inspect.Parameter.KEYWORD_ONLY
    with pytest.raises(TypeError):
        ask_sync("s", "p", {}, "sonnet")  # type: ignore[misc]


def test_brain_annotations_evaluate():
    # the module says `from __future__ import annotations`: only get_type_hints shows a broken annotation
    assert typing.get_type_hints(ask_sync)["return"] == tuple[dict, Usage, float, float]
    assert typing.get_type_hints(PlanBrain.ask)["return"] == tuple[dict, Usage, float, float]
    assert "structured" in typing.get_type_hints(BrainCall)
    assert typing.get_type_hints(BrainCall)["structured"] == typing.Optional[dict]  # noqa: UP045
    assert typing.get_type_hints(BrainCall)["error"] == typing.Optional[str]  # noqa: UP045
    assert typing.get_type_hints(Usage.prompt_tokens.fget)["return"] is int
    assert typing.get_type_hints(_usage)["return"] is Usage
    assert typing.get_type_hints(_estimate)["return"] is Usage
    assert typing.get_type_hints(FailedCall.__init__)["cause"] is Exception
    assert speed_brain.__doc__


# ------------------------------------------------------------------ tanishi.speed.brain: ask_sync with a fake process


class _Fake:
    """Stands in for F14's checks and for subprocess.run."""

    def __init__(self, monkeypatch, *, stdout="", stderr="", returncode=0, raises=None):
        self.checks: list[str] = []
        self.runs: list[tuple[list[str], dict]] = []
        self.cwd_existed = None
        self.locked_during_run = None
        self.stdout, self.stderr, self.returncode, self.raises = stdout, stderr, returncode, raises
        monkeypatch.setattr(cp, "_refuse_unless_allowed", lambda personal: self.checks.append(f"allow:{personal}"))
        monkeypatch.setattr(cp, "_child_env", lambda: {"HOME": "/fake/home", "X": "1"})
        monkeypatch.setattr(cp, "_check_login", lambda env, cwd: self.checks.append(f"login:{env['X']}:{Path(cwd).is_dir()}"))
        monkeypatch.setattr(cp, "_check_settings", lambda home: self.checks.append(f"settings:{home}"))
        monkeypatch.setattr(speed_brain.subprocess, "run", self._run)

    def _run(self, argv, **kw):
        self.runs.append((argv, kw))
        self.cwd_existed = Path(kw["cwd"]).is_dir()
        self.locked_during_run = cp._lock.locked()
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


def _answer(structured=None, usage=None, **extra):
    out = {"structured_output": {"action": None, "done": True} if structured is None else structured, **extra}
    if usage is not None:
        out["usage"] = usage
    return json.dumps(out)


def test_ask_sync_runs_the_exact_command_and_returns_what_the_cli_reported(monkeypatch):
    usage = {"input_tokens": 11, "cache_creation_input_tokens": 22, "cache_read_input_tokens": 33,
             "output_tokens": 44}
    fake = _Fake(monkeypatch, stdout=_answer({"k": 1}, usage))
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    structured, got, t0, t1 = ask_sync("SYS", "PROMPT", schema, model="haiku", timeout=12.5)
    assert structured == {"k": 1} and got == Usage(11, 22, 33, 44)
    assert isinstance(t0, float) and isinstance(t1, float) and 0 < t0 <= t1
    (argv, kw), = fake.runs
    assert argv == ["claude", "-p", "--safe-mode", "--tools", "", "--disallowedTools", "mcp__*",
                    "--strict-mcp-config", "--permission-mode", "dontAsk", "--no-session-persistence",
                    "--model", "haiku", "--system-prompt", "SYS", "--output-format", "json",
                    "--json-schema", json.dumps(schema)]
    assert kw["input"] == "PROMPT" and kw["text"] is True and kw["capture_output"] is True
    assert kw["timeout"] == 12.5 and kw["check"] is False
    assert kw["env"] == {"HOME": "/fake/home", "X": "1"}
    assert fake.cwd_existed is True and fake.locked_during_run is True
    assert fake.checks == ["allow:False", "allow:False", "login:1:True", "settings:/fake/home"]
    assert not cp._lock.locked()
    assert not Path(kw["cwd"]).exists()  # the empty working directory is removed afterwards


def test_ask_sync_default_timeout_is_300(monkeypatch):
    fake = _Fake(monkeypatch, stdout=_answer(usage={}))
    ask_sync("s", "p", {}, model="sonnet")
    assert fake.runs[0][1]["timeout"] == 300


def test_ask_sync_estimates_when_the_cli_reports_no_usage(monkeypatch):
    fake = _Fake(monkeypatch, stdout=_answer({"k": 2}))  # no "usage" key at all
    structured, got, _, _ = ask_sync("SYSTEM TEXT", "a prompt that is not short", {"x": 1}, model="sonnet")
    argv = fake.runs[0][0]
    n = len(("SYSTEM TEXT" + "\n" + " ".join(argv) + "\n" + "a prompt that is not short").encode("utf-8"))
    assert structured == {"k": 2}
    assert got == Usage(input_tokens=-(-n // 4)) and got.input_tokens > 0
    assert got.output_tokens == 0


def test_ask_sync_a_usage_that_is_not_an_object_is_an_estimate_too(monkeypatch):
    fake = _Fake(monkeypatch, stdout=json.dumps({"structured_output": {"a": 1}, "usage": 5}))
    _, got, _, _ = ask_sync("s", "p", {}, model="sonnet")
    assert got == _estimate("s", fake.runs[0][0], "p")


def test_ask_sync_an_answer_that_is_not_an_object_fails_with_an_estimate(monkeypatch):
    fake = _Fake(monkeypatch, stdout="[1, 2, 3]")
    with pytest.raises(FailedCall) as ei:
        ask_sync("s", "p", {}, model="sonnet")
    assert isinstance(ei.value.cause, cp.BrainError)
    assert ei.value.usage == _estimate("s", fake.runs[0][0], "p")
    assert 0 < ei.value.t_start <= ei.value.t_end


def test_ask_sync_plain_text_is_never_an_answer(monkeypatch):
    fake = _Fake(monkeypatch, stdout="not json at all", returncode=0)
    with pytest.raises(FailedCall) as ei:
        ask_sync("s", "p", {}, model="sonnet")
    assert isinstance(ei.value.cause, cp.BrainError)
    assert ei.value.usage == _estimate("s", fake.runs[0][0], "p")  # json.loads failed: ValueError is handled
    assert not cp._lock.locked()


def test_ask_sync_a_plan_limit_keeps_the_reported_usage(monkeypatch):
    usage = {"input_tokens": 5, "output_tokens": 6}
    out = json.dumps({"is_error": True, "result": "Claude usage limit reached, resets at 5pm", "usage": usage})
    _Fake(monkeypatch, stdout=out, returncode=1)
    with pytest.raises(FailedCall) as ei:
        ask_sync("s", "p", {}, model="sonnet")
    assert isinstance(ei.value.cause, cp.PlanLimit)
    assert ei.value.usage == Usage(5, 0, 0, 6)


def test_ask_sync_an_error_answer_is_a_brain_error_with_usage(monkeypatch):
    out = json.dumps({"is_error": True, "result": "something broke", "usage": {"input_tokens": 9}})
    _Fake(monkeypatch, stdout=out, returncode=1)
    with pytest.raises(FailedCall) as ei:
        ask_sync("s", "p", {}, model="sonnet")
    assert type(ei.value.cause) is cp.BrainError and "something broke" in str(ei.value.cause)
    assert ei.value.usage == Usage(9, 0, 0, 0)
    assert ei.value.t_start < ei.value.t_end or ei.value.t_start == ei.value.t_end


def test_ask_sync_missing_structured_output_is_a_failed_call(monkeypatch):
    _Fake(monkeypatch, stdout=json.dumps({"result": "hello", "usage": {"input_tokens": 2}}))
    with pytest.raises(FailedCall) as ei:
        ask_sync("s", "p", {}, model="sonnet")
    assert isinstance(ei.value.cause, cp.BrainError) and "no structured output" in str(ei.value.cause)
    assert ei.value.usage == Usage(2, 0, 0, 0)


def test_ask_sync_timeout_is_a_failed_call_with_an_estimate(monkeypatch):
    fake = _Fake(monkeypatch, raises=subprocess.TimeoutExpired(["claude"], 7))
    with pytest.raises(FailedCall) as ei:
        ask_sync("s", "p", {}, model="sonnet", timeout=7)
    f = ei.value
    assert isinstance(f.cause, cp.BrainError) and str(f.cause) == "claude did not answer within 7s"
    assert f.usage == _estimate("s", fake.runs[0][0], "p") and f.usage.input_tokens > 0
    assert 0 < f.t_start <= f.t_end
    assert not cp._lock.locked()  # the lock is released on the way out


def test_ask_sync_a_missing_claude_is_a_refusal_not_a_failed_call(monkeypatch):
    _Fake(monkeypatch, raises=FileNotFoundError("claude"))
    with pytest.raises(cp.BrainRefused, match="the claude command is not installed"):
        ask_sync("s", "p", {}, model="sonnet")
    assert not cp._lock.locked()


def test_ask_sync_refuses_before_it_takes_the_lock(monkeypatch):
    seen = []

    def refuse(personal):
        seen.append((personal, cp._lock.locked()))
        raise cp.BrainRefused("switched off")

    monkeypatch.setattr(cp, "_refuse_unless_allowed", refuse)
    monkeypatch.setattr(speed_brain.subprocess, "run", lambda *a, **k: pytest.fail("must not run"))
    with pytest.raises(cp.BrainRefused, match="switched off"):
        ask_sync("s", "p", {}, model="sonnet")
    assert seen == [(False, False)]


# ------------------------------------------------------------------ tanishi.speed.brain: PlanBrain


def test_planbrain_passes_the_call_through_a_thread_and_gives_back_the_tuple(monkeypatch):
    seen = []

    def fake_ask_sync(system, prompt, schema, *, model, timeout=300):
        seen.append((system, prompt, schema, model))
        return {"ok": 1}, Usage(1, 2, 3, 4), 1.0, 2.0

    monkeypatch.setattr(speed_brain, "ask_sync", fake_ask_sync)
    b = PlanBrain()
    assert isinstance(b._turn, asyncio.Lock)
    got = asyncio.run(b.ask("S", "P", {"z": 1}, model="haiku"))
    assert got == ({"ok": 1}, Usage(1, 2, 3, 4), 1.0, 2.0)
    assert seen == [("S", "P", {"z": 1}, "haiku")]


def test_planbrain_serialises_concurrent_asks(monkeypatch):
    order = []

    def fake_ask_sync(system, prompt, schema, *, model, timeout=300):
        order.append(f"start {prompt}")
        order.append(f"end {prompt}")
        return {}, Usage(), 0.0, 0.0

    monkeypatch.setattr(speed_brain, "ask_sync", fake_ask_sync)

    async def go():
        b = PlanBrain()
        await b._turn.acquire()  # someone else has the turn
        t = asyncio.ensure_future(b.ask("s", "late", {}, model="sonnet"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not t.done() and order == []  # waits for the turn
        b._turn.release()
        await t

    asyncio.run(go())
    assert order == ["start late", "end late"]
