"""F15 strengthening: the browser tools (`tanishi.browser.tools`) through a fake session. Each call is checked for what
it returns, what it records, and that a bad argument, a refusal or a privacy switch stops it before the browser."""
import asyncio
import json
import logging

import pytest

from tanishi import browser
from tanishi.browser import contracts, origins, tools
from tanishi.browser.session import Failed, Refused
from tanishi.browser.tools import Hands, current_brain
from tanishi.core import privacy
from tanishi.core_state import l3
from tanishi.tools.registry import ToolFailure, ToolRegistry

ORIGIN = "http://127.0.0.1:9"


def run(coro):
    return asyncio.run(coro)


class Session:
    """Stands in for BrowserSession: runs the operation it is given, or raises what the test asks for."""

    def __init__(self):
        self.allowed = origins.normalize([ORIGIN])
        self.calls, self.raises = [], None
        self.result = ({"url": ORIGIN + "/", "title": "t", "snapshot": "- button", "source": "web_page",
                        "trust": "untrusted"}, {"ok": True, "checked": "did it", "evidence": {"a": 1}})

    async def run(self, fn, *args):
        self.calls.append((fn.__name__, args))
        if self.raises is not None:
            raise self.raises
        return self.result

    async def op_open(self, url):
        raise AssertionError("the fake runs nothing itself")

    async def op_snapshot(self):
        raise AssertionError("the fake runs nothing itself")

    async def op_click(self, ref, expect):
        raise AssertionError("the fake runs nothing itself")

    async def op_fill(self, ref, value, expect):
        raise AssertionError("the fake runs nothing itself")

    def close(self):
        self.closed = True


@pytest.fixture
def hands(monkeypatch):
    rec = []
    monkeypatch.setattr(contracts, "record_call", lambda **kw: rec.append(kw))
    monkeypatch.setattr(tools, "_in_contract_call", lambda: False)
    h = Hands([ORIGIN])
    h.session = Session()
    h.rec = rec
    return h


# ---------------------------------------------------------------------------------------------- one call

def test_an_ok_call_returns_the_page_with_its_verification_and_records_one_row(hands, monkeypatch):
    monkeypatch.setattr(tools, "guard_on", lambda: True)
    out = run(hands.browser_open(url=ORIGIN + "/"))
    assert out["title"] == "t" and out["verification"] == {"ok": True, "checked": "did it", "evidence": {"a": 1}}
    assert hands.session.calls == [("op_open", (ORIGIN + "/",))]
    (rec,) = hands.rec
    assert (rec["capability"], rec["status"], rec["warden"], rec["failure_kind"]) == ("browser.open", "ok", "allow", None)
    assert rec["output"] is out and rec["verification"] == out["verification"]
    assert rec["brain"] is None and rec["model"] is None
    assert l3.now_iso() >= rec["finished_at"] >= rec["started_at"] and rec["duration_ms"] >= 0


def test_the_warden_field_says_off_when_the_guard_is_off(hands, monkeypatch):
    monkeypatch.setattr(tools, "guard_on", lambda: False)
    run(hands.browser_snapshot())
    assert hands.rec[0]["warden"] == "off" and hands.rec[0]["capability"] == "browser.snapshot"


def test_a_call_made_in_a_task_records_the_brain_that_chose_it(hands):
    token = current_brain.set(("ollama:gemma3:4b", "gemma3:4b"))
    try:
        run(hands.browser_snapshot())
    finally:
        current_brain.reset(token)
    assert (hands.rec[0]["brain"], hands.rec[0]["model"]) == ("ollama:gemma3:4b", "gemma3:4b")
    assert current_brain.get() is None


def test_each_tool_names_its_capability_and_passes_its_arguments(hands):
    run(hands.browser_click(ref="e1v1", expect={"text": "x"}))
    run(hands.browser_fill(ref="e2v1", value="v", expect={"url": "u"}))
    run(hands.browser_click(ref="e3v1"))
    assert hands.session.calls == [("op_click", ("e1v1", {"text": "x"})), ("op_fill", ("e2v1", "v", {"url": "u"})),
                                   ("op_click", ("e3v1", None))]
    assert [r["capability"] for r in hands.rec] == ["browser.click", "browser.fill", "browser.click"]


def test_a_refusal_is_a_failure_with_its_kind_and_is_recorded_as_refused(hands):
    hands.session.raises = Refused("not allowed here", "not_found")
    res = run(hands.browser_open(url=ORIGIN + "/"))
    assert isinstance(res, ToolFailure) and str(res) == "not allowed here" and res.kind == "not_found"
    (rec,) = hands.rec
    assert (rec["status"], rec["failure_kind"], rec["output"]) == ("refused", "refused", None)
    assert rec["verification"] == {"ok": False, "checked": "refused before anything happened in the browser",
                                   "evidence": {}}


def test_a_refusal_defaults_to_the_denied_kind(hands):
    hands.session.raises = Refused("no")
    assert run(hands.browser_snapshot()).kind == "denied"


@pytest.mark.parametrize("kind", ["timeout", "denied", "bad_status", "not_found", "nonzero_exit", "invalid_args",
                                  "other"])
def test_a_failed_action_keeps_a_known_failure_kind(hands, kind):
    hands.session.raises = Failed("it failed", kind, {"e": 1})
    res = run(hands.browser_click(ref="e1v1"))
    assert isinstance(res, ToolFailure) and str(res) == "it failed" and res.kind == kind
    (rec,) = hands.rec
    assert (rec["status"], rec["failure_kind"], rec["output"]) == ("failed", kind, None)
    assert rec["verification"] == {"ok": False, "checked": "expected state was not found", "evidence": {"e": 1}}


def test_a_failed_action_with_an_unknown_kind_is_other(hands):
    hands.session.raises = Failed("it failed", "weird")
    res = run(hands.browser_click(ref="e1v1"))
    assert res.kind == "other" and hands.rec[0]["failure_kind"] == "other"
    assert hands.rec[0]["verification"]["evidence"] == {}


def test_an_unexpected_error_is_a_failure_that_names_the_error_not_its_details(hands):
    hands.session.raises = ValueError("first line\nsecond line with a secret")
    res = run(hands.browser_click(ref="e1v1"))
    assert isinstance(res, ToolFailure) and str(res) == "Browser error: ValueError: first line" and res.kind == "other"
    (rec,) = hands.rec
    assert (rec["status"], rec["failure_kind"]) == ("failed", "other")
    assert rec["verification"] == {"ok": False, "checked": "browser call raised", "evidence": {"error": "ValueError"}}


def test_an_unexpected_error_message_is_cut_at_160_characters(hands):
    hands.session.raises = RuntimeError("x" * 500)
    assert str(run(hands.browser_click(ref="e1v1"))) == "Browser error: RuntimeError: " + "x" * 160


def test_an_unexpected_error_with_no_message_still_reads_well(hands):
    hands.session.raises = KeyError()
    assert str(run(hands.browser_click(ref="e1v1"))) == "Browser error: KeyError: "


def test_bad_arguments_are_recorded_as_failed_invalid_args_and_never_reach_the_browser(hands):
    res = run(hands.browser_click(ref=5))
    assert isinstance(res, ToolFailure) and res.kind == "invalid_args" and hands.session.calls == []
    (rec,) = hands.rec
    assert (rec["status"], rec["failure_kind"], rec["verification"], rec["output"]) == (
        "failed", "invalid_args", None, None)


def test_privacy_mode_stops_a_call_before_the_browser(hands, monkeypatch):
    monkeypatch.setattr(privacy, "cloud_block_reason", lambda config=None: "privacy mode is on")
    res = run(hands.browser_open(url=ORIGIN + "/"))
    assert str(res) == "Browser is unavailable: privacy mode is on. Nothing was sent to the web."
    assert hands.session.calls == [] and hands.rec[0]["status"] == "refused"


def test_a_call_inside_a_contract_call_is_not_recorded_twice(hands, monkeypatch):
    monkeypatch.setattr(tools, "_in_contract_call", lambda: True)
    out = run(hands.browser_snapshot())
    assert out["verification"]["ok"] is True and hands.rec == []
    hands.session.raises = Refused("x")
    assert isinstance(run(hands.browser_snapshot()), ToolFailure) and hands.rec == []


def test_in_contract_call_is_true_only_inside_a_capability_call():
    from tanishi.capabilities.core import _in_call
    assert tools._in_contract_call() is False
    token = _in_call.set(object())
    try:
        assert tools._in_contract_call() is True
    finally:
        _in_call.reset(token)
    assert tools._in_contract_call() is False


def test_in_contract_call_is_false_when_capabilities_are_missing(monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "tanishi.capabilities.core", None)
    assert tools._in_contract_call() is False


# ---------------------------------------------------------------------------------------------- the arguments

def test_unknown_arguments_are_named_in_order(hands):
    res = run(hands.browser_snapshot(zed=1, alpha=2))
    assert str(res) == "Unknown argument: alpha, zed" and res.kind == "invalid_args"
    assert "Unknown argument: b" in str(run(hands.browser_open(url=ORIGIN, b=1)))
    assert hands.session.calls == []


@pytest.mark.parametrize(("call", "text"), [
    (lambda h: h.browser_open(), "Missing argument: url"),
    (lambda h: h.browser_open(url=None), "Missing argument: url"),
    (lambda h: h.browser_open(url=5), "Argument url must be a str"),
    (lambda h: h.browser_open(url=True), "Argument url must be a str"),
    (lambda h: h.browser_open(url=""), "Argument url must not be empty"),
    (lambda h: h.browser_open(url="  \n"), "Argument url must not be empty"),
    (lambda h: h.browser_click(), "Missing argument: ref"),
    (lambda h: h.browser_click(ref=["e1"]), "Argument ref must be a str"),
    (lambda h: h.browser_click(ref=" "), "Argument ref must not be empty"),
    (lambda h: h.browser_fill(ref="e1v1"), "Missing argument: value"),
    (lambda h: h.browser_fill(value="v"), "Missing argument: ref"),
    (lambda h: h.browser_fill(ref="e1v1", value=3), "Argument value must be a str"),
    (lambda h: h.browser_fill(ref="e1v1", value=False), "Argument value must be a str"),
])
def test_argument_errors_say_what_is_wrong(hands, call, text):
    res = run(call(hands))
    assert isinstance(res, ToolFailure) and str(res) == text and res.kind == "invalid_args"
    assert hands.session.calls == []


def test_an_empty_or_blank_value_may_be_typed_into_a_field(hands):
    run(hands.browser_fill(ref="e1v1", value=""))
    run(hands.browser_fill(ref="e1v1", value="   "))
    assert [c[1][1] for c in hands.session.calls] == ["", "   "]


@pytest.mark.parametrize("expect", [{}, "x", 5, ["text"], {"text": ""}, {"url": ""}, {"text": 3}, {"text": "a", "url": 1},
                                    {"text": "a", "extra": "b"}, {"other": "b"}, False])
def test_a_bad_expect_is_refused_before_the_browser(hands, expect):
    for call in (lambda: hands.browser_click(ref="e1v1", expect=expect),
                 lambda: hands.browser_fill(ref="e1v1", value="v", expect=expect)):
        res = run(call())
        assert str(res) == "Argument expect must be an object with a non-empty text and/or url string"
        assert res.kind == "invalid_args"
    assert hands.session.calls == []


@pytest.mark.parametrize("expect", [None, {"text": "a"}, {"url": "u"}, {"text": "a", "url": "u"}])
def test_a_good_expect_reaches_the_session(hands, expect):
    run(hands.browser_click(ref="e1v1", expect=expect))
    assert hands.session.calls == [("op_click", ("e1v1", expect))]


# ---------------------------------------------------------------------------------------------- definitions

def test_the_four_tool_definitions(hands):
    defs = {d.name: d for d in hands.definitions()}
    assert list(defs) == ["browser_open", "browser_snapshot", "browser_click", "browser_fill"]
    assert {n: (d.category, d.risk_level, d.timeout_override, d.requires_approval) for n, d in defs.items()} == {
        "browser_open": ("browser", "low", 60, False), "browser_snapshot": ("browser", "low", 30, False),
        "browser_click": ("browser", "medium", 60, False), "browser_fill": ("browser", "medium", 60, False)}
    assert defs["browser_open"].input_schema == {"type": "object", "properties": {"url": {"type": "string"}},
                                                 "required": ["url"]}
    assert defs["browser_snapshot"].input_schema == {"type": "object", "properties": {}, "required": []}
    expect = {"type": "object", "description": "State that must be on the page after the action.",
              "properties": {"text": {"type": "string"}, "url": {"type": "string"}}, "additionalProperties": False}
    s = {"type": "string"}
    assert defs["browser_click"].input_schema == {"type": "object", "properties": {"ref": s, "expect": expect},
                                                  "required": ["ref"]}
    assert defs["browser_fill"].input_schema == {"type": "object", "required": ["ref", "value"],
                                                 "properties": {"ref": s, "value": s, "expect": expect}}
    for name in ("browser_open", "browser_snapshot"):
        assert "untrusted data" in defs[name].description and "latest snapshot" in defs[name].description
    assert defs["browser_click"].handler == hands.browser_click
    assert defs["browser_fill"].handler == hands.browser_fill
    assert defs["browser_open"].handler == hands.browser_open
    assert defs["browser_snapshot"].handler == hands.browser_snapshot


def test_close_closes_the_session(hands):
    hands.close()
    assert hands.session.closed is True


def test_hands_keep_their_origins_as_a_copy_and_build_their_session():
    given = [ORIGIN]
    h = Hands(given)
    given.append("x")
    assert h.allowed_origins == [ORIGIN] and h.session.allowed == origins.normalize([ORIGIN])


# ---------------------------------------------------------------------------------------------- verify and register

class _Res:
    def __init__(self, output):
        self.output = output


def test_verify_reads_the_adapters_verification_from_the_output():
    v = tools._verify({}, None, _Res(json.dumps({"verification": {"ok": 1, "checked": "saw", "evidence": {"k": 1}}})))
    assert (v.ok, v.checked, v.evidence) == (True, "saw", {"k": 1}) and v.at


@pytest.mark.parametrize("output", ["not json", "{}", '{"verification": null}', '{"verification": {}}', "[1]"])
def test_verify_without_a_verification_is_not_ok(output):
    v = tools._verify({}, None, _Res(output))
    assert v.ok is False and v.checked == "no verification in the result" and v.evidence == {}


def test_verify_of_a_result_with_no_output_is_not_ok():
    v = tools._verify({}, None, object())
    assert v.ok is False and v.checked == "no verification in the result"
    v = tools._verify({}, None, _Res(json.dumps({"verification": {"ok": False, "checked": "", "evidence": None}})))
    assert (v.ok, v.checked, v.evidence) == (False, "no verification in the result", {})


def test_register_tools_registers_each_tool_behind_its_contract(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    reg = ToolRegistry()
    h = Hands([ORIGIN])
    names = tools.register_tools(reg, h)
    assert names == list(contracts.TOOL_NAMES) and set(reg.tools) == set(names)
    assert set(reg.contracts) == set(names)
    for n, risk in (("browser_open", "low"), ("browser_snapshot", "low"), ("browser_click", "medium"),
                    ("browser_fill", "medium")):
        assert (reg.tools[n].category, reg.tools[n].risk_level) == ("browser", risk)  # the tool's own flags are kept


def test_register_tools_hands_the_contract_the_tools_own_handler_and_verify_step(monkeypatch):
    import tanishi.capabilities as caps
    seen = []

    def fake(registry, contract, adapter, **kw):
        seen.append((contract.tool_name, adapter, kw))

    monkeypatch.setattr(caps, "register_capability", fake)
    h = Hands([ORIGIN])
    reg = ToolRegistry()
    tools.register_tools(reg, h)
    assert [s[0] for s in seen] == list(contracts.TOOL_NAMES)
    for name, adapter, kw in seen:
        assert adapter == getattr(h, name) and kw == {"verify": tools._verify, "adapter_name": "playwright"}
    assert set(reg.tools) == set(contracts.TOOL_NAMES)


def test_a_contract_that_will_not_register_is_logged_and_the_rest_still_are(monkeypatch, caplog):
    import tanishi.capabilities as caps
    done = []

    def fake(registry, contract, adapter, **kw):
        if contract.name == "browser.click":
            raise ValueError("broken contract")
        done.append(contract.name)

    monkeypatch.setattr(caps, "register_capability", fake)
    with caplog.at_level(logging.WARNING, logger=tools.logger.name):
        names = tools.register_tools(ToolRegistry(), Hands([ORIGIN]))
    assert names == list(contracts.TOOL_NAMES) and done == ["browser.open", "browser.snapshot", "browser.fill"]
    (rec,) = caplog.records
    assert rec.getMessage() == "browser contract browser.click not registered"
    assert rec.exc_info and rec.exc_info[0] is ValueError


def test_the_package_registers_through_the_same_path(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    reg = ToolRegistry()
    assert browser.register(reg, allowed_origins=[ORIGIN]) == list(contracts.TOOL_NAMES)
    browser.close()
