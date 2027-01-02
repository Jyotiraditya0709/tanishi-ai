"""F07 strengthener (rule 3): the screenshot tool, the /screenshot endpoint and the CLI commands F07 changed.

Covers tanishi.tools.screenshot, tanishi.api.server and tanishi.cli. Nothing is captured, served or sent: the screen,
the price table, the spend check and the registry are stand-ins, and the CLI is built without its constructor."""
from __future__ import annotations

import asyncio
import importlib
import io
import math
import re
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from rich.console import Console

ss = importlib.import_module("tanishi.tools.screenshot")
server = importlib.import_module("tanishi.api.server")
cli_mod = importlib.import_module("tanishi.cli")
registry_mod = importlib.import_module("tanishi.tools.registry")


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- tanishi.tools.screenshot: the spend question


def test_vision_constants():
    assert ss.VISION_REQUEST_TOKENS_BOUND == 32000
    assert ss.VISION_MAX_TOKENS == 300


@pytest.fixture
def router(monkeypatch):
    rt = importlib.import_module("tanishi.substrate.router")
    seen = {}

    def estimate_cost(model, text, input_tokens=None, output_tokens=None):
        seen["cost_args"] = (model, text, input_tokens, output_tokens)
        return 0.25

    def spend_allowed(estimate):
        seen["estimate"] = estimate
        return seen.get("verdict", (True, "fine"))

    monkeypatch.setattr(rt, "estimate_tokens", lambda text: len(text))
    monkeypatch.setattr(rt, "estimate_cost", estimate_cost)
    monkeypatch.setattr(rt, "spend_allowed", spend_allowed)
    seen["module"] = rt
    return seen


def test_spend_refusal_sizes_the_request_from_the_bound_plus_the_question(router):
    assert run(ss._description_spend_refusal("abcd")) == ""
    model, text, tokens_in, tokens_out = router["cost_args"]
    assert model == ss._vision_model() and text == ""
    assert tokens_in == 32000 + 4
    assert tokens_out == 300
    assert router["estimate"] == 0.25
    run(ss._description_spend_refusal(None))
    assert router["cost_args"][2] == 32000


def test_spend_refusal_passes_the_reason_of_a_deny_through(router):
    router["verdict"] = (False, "over the cap")
    assert run(ss._description_spend_refusal("abcd")) == "over the cap"


@pytest.mark.parametrize("error", [TypeError("no price"), ValueError("no price")])
def test_a_broken_price_table_is_an_unknown_price_and_is_refused(router, monkeypatch, error):
    def broken(*args, **kwargs):
        raise error

    monkeypatch.setattr(router["module"], "estimate_cost", broken)
    router["verdict"] = (False, "unknown price")
    assert run(ss._description_spend_refusal("q")) == "unknown price"
    assert math.isnan(router["estimate"])


def test_a_spend_check_that_fails_is_treated_as_a_deny(router, monkeypatch):
    def boom(estimate):
        raise RuntimeError("warden unreachable")

    monkeypatch.setattr(router["module"], "spend_allowed", boom)
    assert run(ss._description_spend_refusal("q")) == "spend check failed (RuntimeError); treated as deny"


# ---------------------------------------------------------------- tanishi.tools.screenshot: the capture


class _Shot:
    def __init__(self, mode="RGB", width=1280, height=800, log=None):
        self.mode, self.width, self.height = mode, width, height
        self.log = log if log is not None else []

    def resize(self, size, resample=None):
        self.log.append(("resize", size))
        return _Shot(self.mode, size[0], size[1], self.log)

    def convert(self, mode):
        self.log.append(("convert", mode))
        return _Shot(mode, self.width, self.height, self.log)

    def save(self, target, format=None, quality=None, optimize=None):
        self.log.append(("save", format, quality, optimize, self.mode))
        data = b"JPEGDATA"
        if hasattr(target, "write"):
            target.write(data)
        else:
            Path(target).write_bytes(data)


@pytest.fixture
def capture(monkeypatch, tmp_path):
    log = []
    state = {"grabbed": 0, "mode": "RGB"}

    def grab():
        state["grabbed"] += 1
        return _Shot(state["mode"], log=log)

    pil = types.ModuleType("PIL")
    pil.Image = SimpleNamespace(LANCZOS="lanczos")
    pil.ImageGrab = SimpleNamespace(grab=grab)
    monkeypatch.setitem(sys.modules, "PIL", pil)
    monkeypatch.setattr(ss, "get_config", lambda: SimpleNamespace(tanishi_home=tmp_path))
    monkeypatch.setattr(ss, "cloud_block_reason", lambda *a, **k: "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    asked = []

    async def refusal(question):
        asked.append(question)
        return state.get("refusal", "")

    async def analyze(img_b64, question):
        asked.append(("vision", question))
        return "a tidy desk"

    monkeypatch.setattr(ss, "_description_spend_refusal", refusal)
    monkeypatch.setattr(ss, "_analyze_with_vision", analyze)
    return SimpleNamespace(log=log, state=state, home=tmp_path, asked=asked)


def test_a_capture_is_saved_under_tanishi_home_and_described(capture):
    out = run(ss.take_screenshot("what is here"))
    saved = re.match(r"Screenshot saved to (\S+)\n\nAnalysis: a tidy desk$", out)
    assert saved
    path = saved.group(1)
    assert path.startswith(str(capture.home / "screenshots" / "screen_")) and path.endswith(".jpg")
    assert (capture.home / "screenshots").is_dir()
    assert Path(path).read_bytes() == b"JPEGDATA"
    assert ("resize", (640, 400)) in capture.log           # a 1280-wide capture is shrunk to 640 wide
    assert ("convert", "RGB") not in capture.log            # already RGB
    assert capture.log.count(("save", "JPEG", 40, True, "RGB")) == 2
    assert not isinstance(out, registry_mod.ToolFailure)


def test_an_rgba_capture_is_converted_before_it_is_saved(capture):
    capture.state["mode"] = "RGBA"
    out = run(ss.take_screenshot("q"))
    assert ("convert", "RGB") in capture.log
    assert all(entry[-1] == "RGB" for entry in capture.log if entry[0] == "save")
    assert out.startswith("Screenshot saved to")


def test_no_api_key_means_nothing_is_captured(capture, monkeypatch):
    for value in ("", "   "):
        monkeypatch.setenv("ANTHROPIC_API_KEY", value)
        out = run(ss.take_screenshot("q"))
        assert isinstance(out, registry_mod.ToolFailure)
        assert "ANTHROPIC_API_KEY" in out and "Nothing was captured" in out
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert isinstance(run(ss.take_screenshot("q")), registry_mod.ToolFailure)
    assert capture.state["grabbed"] == 0
    assert capture.asked == []                              # the spend question is not even asked


def test_a_refused_spend_means_nothing_is_captured(capture):
    capture.state["refusal"] = "over the cap"
    out = run(ss.take_screenshot("q"))
    assert isinstance(out, registry_mod.ToolFailure)
    assert out == ("Paid model call not allowed for the screen description (over the cap). "
                   "Nothing was captured.")
    assert capture.state["grabbed"] == 0


def test_a_failure_while_capturing_is_a_tool_failure(capture, monkeypatch):
    def broken(*a, **k):
        raise OSError("no display")

    monkeypatch.setattr(sys.modules["PIL"].ImageGrab, "grab", broken)
    out = run(ss.take_screenshot("q"))
    assert isinstance(out, registry_mod.ToolFailure) and out == "Screenshot failed: no display"


# ---------------------------------------------------------------- tanishi.api.server: POST /screenshot


class _Registry:
    def __init__(self, result, has_tool=True):
        self.tools = {"take_screenshot": object()} if has_tool else {}
        self.result = result
        self.calls = []

    async def execute(self, name, args):
        self.calls.append((name, args))
        return self.result


def _result(success=True, output="", error="", kind=""):
    return SimpleNamespace(success=success, output=output, error=error, failure_kind=kind)


def _shot(monkeypatch, result, has_tool=True):
    reg = _Registry(result, has_tool)
    monkeypatch.setattr(server, "brain", SimpleNamespace(tool_registry=reg))
    return reg


def _status(coro):
    with pytest.raises(HTTPException) as caught:
        run(coro)
    return caught.value.status_code, caught.value.detail


def test_screenshot_needs_a_brain(monkeypatch):
    monkeypatch.setattr(server, "brain", None)
    assert _status(server.screenshot({})) == (503, "Brain not initialized")


def test_screenshot_passes_the_question_through(monkeypatch):
    reg = _shot(monkeypatch, _result(output="a tidy desk"))
    assert run(server.screenshot({"question": "  what is open?  "})) == {"status": "captured", "result": "a tidy desk"}
    assert reg.calls == [("take_screenshot", {"question": "what is open?"})]


@pytest.mark.parametrize("body", [None, {}, [], "text", {"question": ""}, {"question": "   "}])
def test_screenshot_falls_back_to_the_default_question(monkeypatch, body):
    reg = _shot(monkeypatch, _result(output="x"))
    run(server.screenshot(body))
    assert reg.calls == [("take_screenshot", {"question": server.DEFAULT_SCREEN_QUESTION})]
    assert server.DEFAULT_SCREEN_QUESTION == "What's on my screen?"


def test_screenshot_rejects_a_question_that_is_not_text(monkeypatch):
    reg = _shot(monkeypatch, _result())
    assert _status(server.screenshot({"question": 5})) == (400, "'question' must be a string")
    assert reg.calls == []


def test_screenshot_without_the_tool_is_501(monkeypatch):
    _shot(monkeypatch, _result(), has_tool=False)
    assert _status(server.screenshot({})) == (501, "The screenshot tool is not available in this install")


def test_screenshot_refused_is_403_and_failed_is_502(monkeypatch):
    _shot(monkeypatch, _result(False, error="denied by policy", kind=registry_mod.REFUSED))
    assert _status(server.screenshot({})) == (403, "Screenshot not allowed: denied by policy")
    _shot(monkeypatch, _result(False, error="no display", kind="other"))
    assert _status(server.screenshot({})) == (502, "Screenshot failed: no display")
    _shot(monkeypatch, _result(False, error="no display", kind=""))
    assert _status(server.screenshot({})) == (502, "Screenshot failed: no display")


# ---------------------------------------------------------------- tanishi.cli


@pytest.fixture
def cli(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(cli_mod, "console", Console(file=buf, width=220, force_terminal=False, color_system=None))
    obj = cli_mod.TanishiCLI.__new__(cli_mod.TanishiCLI)
    obj.out = buf
    return obj


class _Mem:
    def __init__(self, recalled=(), relevant=()):
        self._recalled, self._relevant, self.calls = list(recalled), list(relevant), []

    def recall(self, query):
        self.calls.append(("recall", query))
        return self._recalled

    def relevant(self, query, limit=8):
        self.calls.append(("relevant", query, limit))
        return self._relevant


def _m(text):
    return SimpleNamespace(category="fact", content=text)


def test_recall_falls_back_to_relevant_facts_with_a_limit_of_five(cli):
    cli.memory = _Mem(recalled=[], relevant=[_m("The shed is blue")])
    assert run(cli.handle_command("/recall what colour is the shed")) is True
    assert cli.memory.calls == [("recall", "what colour is the shed"), ("relevant", "what colour is the shed", 5)]
    assert "Found 1 memories matching" in cli.out.getvalue() and "The shed is blue" in cli.out.getvalue()


def test_recall_does_not_ask_relevant_when_recall_has_answers(cli):
    cli.memory = _Mem(recalled=[_m("Exact hit")], relevant=[])
    run(cli.handle_command("/recall exact"))
    assert cli.memory.calls == [("recall", "exact")]
    assert "Found 1 memories matching 'exact'" in cli.out.getvalue() and "Exact hit" in cli.out.getvalue()


def test_recall_with_no_answer_from_either_prints_nothing_found(cli):
    cli.memory = _Mem()
    assert run(cli.handle_command("/recall nothing")) is True
    assert "Found" not in cli.out.getvalue()


ROLES = {"dev": {"emoji": "D", "name": "Developer",
                 "system": "\n   " + "a" * 100 + "\nsecond line\nthird line"}}


def _with_roles(monkeypatch, roles=ROLES):
    mod = types.ModuleType("tanishi.tools.multi_agent")
    mod.AGENT_ROLES = roles
    monkeypatch.setitem(sys.modules, "tanishi.tools.multi_agent", mod)


def test_agents_table_shows_the_first_seventy_characters_of_the_first_line(cli, monkeypatch):
    _with_roles(monkeypatch)
    assert run(cli.handle_command("/agents")) is True
    out = cli.out.getvalue()
    assert max(len(run_) for run_ in re.findall(r"a+", out)) == 70
    assert "second" not in out and "third" not in out
    assert "Developer" in out and "dev" in out


def test_crews_lists_the_roles(cli, monkeypatch):
    _with_roles(monkeypatch)
    assert run(cli.handle_command("/crews")) is True
    assert "D Developer (dev)" in cli.out.getvalue()


@pytest.mark.parametrize("command", ["/crews", "/agents"])
def test_crews_and_agents_say_so_when_the_crew_module_is_missing(cli, monkeypatch, command):
    monkeypatch.setitem(sys.modules, "tanishi.tools.multi_agent", None)
    assert cli_mod.TanishiCLI._crew_roles() is None
    assert run(cli.handle_command(command)) is True
    assert "not available in this install" in cli.out.getvalue()


def test_crew_result_panel_shows_seconds_and_padding(cli, monkeypatch):
    # exactly as wide as the text plus two columns of padding each side and the two borders, so any other padding wraps
    monkeypatch.setattr(cli_mod, "console", Console(file=cli.out, width=26, force_terminal=False, color_system=None))
    result = SimpleNamespace(success=True, output="the crew result text", execution_time_ms=60000, error="")

    async def execute(name, args):
        assert (name, args) == ("multi_agent_task", {"task": "plan it"})
        return result

    cli.tool_registry = SimpleNamespace(execute=execute)
    run(cli._run_crew("plan it"))
    lines = cli.out.getvalue().splitlines()
    assert any("60.0s" in line for line in lines)           # 60000 ms is 60.0 s
    top = next(i for i, line in enumerate(lines) if line.startswith("╭"))
    assert lines[top + 1].strip("│ ") == ""                 # one blank row of padding above the text
    assert lines[top + 2] == "│  the crew result text  │"  # two columns of padding either side
    assert lines[top + 3].strip("│ ") == ""                 # one blank row below
    assert lines[top + 4].startswith("╰")


def test_a_crew_that_did_not_run_is_said(cli):
    async def execute(name, args):
        return SimpleNamespace(success=False, output="", execution_time_ms=1, error="no key")

    cli.tool_registry = SimpleNamespace(execute=execute)
    run(cli._run_crew("plan it"))
    assert "The crew did not run: no key" in cli.out.getvalue()


def _voice_failure(monkeypatch, error):
    mod = types.ModuleType("tanishi.voice.pipeline")

    def missing(name):
        raise error

    mod.__getattr__ = missing
    monkeypatch.setitem(sys.modules, "tanishi.voice.pipeline", mod)


def test_voice_mode_names_the_missing_module(cli, monkeypatch):
    cli.memory = SimpleNamespace(get_core=lambda key: None)
    _voice_failure(monkeypatch, ImportError("boom text", name="numpy"))
    run(cli._start_voice_mode())
    assert "Missing module: numpy" in cli.out.getvalue()
    assert "boom text" not in cli.out.getvalue()


def test_voice_mode_falls_back_to_the_error_text_when_no_module_is_named(cli, monkeypatch):
    cli.memory = SimpleNamespace(get_core=lambda key: None)
    _voice_failure(monkeypatch, ImportError("No module named 'sounddevice'"))
    run(cli._start_voice_mode())
    assert "Missing module: No module named 'sounddevice'" in cli.out.getvalue()
