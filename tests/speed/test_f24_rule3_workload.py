"""F24 rule 3: direct tests for tanishi.speed.workload (reading workload.json, the HTTP call, the adapter, the two verify
steps and the capability contracts). The HTTP call is faked at urlopen; nothing opens a socket."""
from __future__ import annotations

import dataclasses
import io
import json
import time
import typing
import urllib.error
from pathlib import Path

import pytest

from tanishi import capabilities
from tanishi.core_state import l3
from tanishi.speed import workload  # tanishi.speed.workload
from tanishi.speed.workload import (
    RAW_TEXT,
    SCHEMA,
    Mission,
    Tool,
    Workload,
    WorkloadError,
    load,
    register_tools,
)
from tanishi.tools.registry import ToolRegistry, ToolResult

# ------------------------------------------------------------------ load


def _write(tmp_path, data, name="workload.json"):
    (tmp_path / name).write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return tmp_path


def _good():
    return {"schema": SCHEMA, "workload": "wl-name",
            "tools": [{"name": "look", "description": "Look up.", "read_only": True,
                       "input_schema": {"type": "object", "properties": {"key": {"type": "string"}}},
                       "url": "http://127.0.0.1:1/look"},
                      {"name": "sub", "url": "http://127.0.0.1:1/sub"}],
            "missions": [{"id": "M-1", "objective": "obj one", "tools": ["look"]},
                         {"id": "M-2", "objective": "obj two"}]}


def test_load_reads_tools_and_missions(tmp_path):
    wl = load(_write(tmp_path, _good()))
    assert isinstance(wl, Workload) and wl.name == "wl-name"
    assert wl.tools["look"] == Tool("look", "Look up.", {"type": "object", "properties": {"key": {"type": "string"}}},
                                    True, "http://127.0.0.1:1/look")
    assert list(wl.tools) == ["look", "sub"]
    assert wl.missions == [Mission("M-1", "obj one", ("look",)), Mission("M-2", "obj two", ("look", "sub"))]


def test_load_fills_in_defaults_for_a_bare_tool(tmp_path):
    wl = load(str(_write(tmp_path, _good())))  # a str path works as well as a Path
    sub = wl.tools["sub"]
    assert sub.description == "" and sub.input_schema == {"type": "object"} and sub.read_only is False
    assert isinstance(sub.read_only, bool)
    # an empty "tools" list means every tool, like a missing one
    d = _good()
    d["missions"][0]["tools"] = []
    assert load(_write(tmp_path, d)).missions[0].tools == ("look", "sub")
    # an empty input schema also reads as a plain object
    d = _good()
    d["tools"][0]["input_schema"] = {}
    assert load(_write(tmp_path, d)).tools["look"].input_schema == {"type": "object"}
    # a description that is not text is made text; read_only is truthiness
    d = _good()
    d["tools"][0]["description"] = 12
    d["tools"][1]["read_only"] = 1
    got = load(_write(tmp_path, d)).tools
    assert got["look"].description == "12" and got["sub"].read_only is True


def test_load_workload_name_defaults_to_workload(tmp_path):
    d = _good()
    del d["workload"]
    assert load(_write(tmp_path, d)).name == "workload"
    d["workload"] = 7
    assert load(_write(tmp_path, d)).name == "7"


def test_load_a_missing_file_is_a_workload_error(tmp_path):
    with pytest.raises(WorkloadError) as ei:
        load(tmp_path)
    assert str(ei.value).startswith(f"cannot read {tmp_path / 'workload.json'}:")


def test_load_invalid_json_is_a_workload_error(tmp_path):
    with pytest.raises(WorkloadError, match="cannot read"):
        load(_write(tmp_path, "{not json"))


@pytest.mark.parametrize("data", [[1, 2], "text", 5, {"tools": [], "missions": []},
                                  {"schema": "other/v9", "tools": [], "missions": []}])
def test_load_the_wrong_kind_of_file_is_refused(tmp_path, data):
    with pytest.raises(WorkloadError) as ei:
        load(_write(tmp_path, json.dumps(data)))
    assert str(ei.value) == f"{tmp_path / 'workload.json'} is not a {SCHEMA} file"


def test_load_a_missing_key_is_malformed(tmp_path):
    d = _good()
    del d["tools"][0]["url"]
    with pytest.raises(WorkloadError, match="is malformed: KeyError"):
        load(_write(tmp_path, d))
    d = _good()
    del d["missions"]
    with pytest.raises(WorkloadError, match="is malformed: KeyError"):
        load(_write(tmp_path, d))
    d = _good()
    del d["missions"][1]["objective"]
    with pytest.raises(WorkloadError, match="is malformed"):
        load(_write(tmp_path, d))


def test_load_the_wrong_type_is_malformed_too(tmp_path):
    d = _good()
    d["tools"] = [5]
    with pytest.raises(WorkloadError, match="is malformed: TypeError"):
        load(_write(tmp_path, d))
    d = _good()
    d["missions"] = 3
    with pytest.raises(WorkloadError, match="is malformed: TypeError"):
        load(_write(tmp_path, d))


def test_load_a_mission_that_names_an_unknown_tool_is_refused(tmp_path):
    d = _good()
    d["missions"][1]["tools"] = ["look", "ghost"]
    with pytest.raises(WorkloadError) as ei:
        load(_write(tmp_path, d))
    assert str(ei.value) == "mission M-2 names an unknown tool 'ghost'"
    d = _good()
    d["missions"][0]["tools"] = ["nope"]
    with pytest.raises(WorkloadError, match="mission M-1 names an unknown tool 'nope'"):
        load(_write(tmp_path, d))


def test_load_an_empty_workload_is_fine(tmp_path):
    wl = load(_write(tmp_path, {"schema": SCHEMA, "tools": [], "missions": []}))
    assert wl.missions == [] and wl.tools == {}


def test_plain_values():
    assert SCHEMA == "tanishi.f24.workload/v1" and workload.HTTP_TIMEOUT_S == 30.0
    assert issubclass(WorkloadError, Exception)
    t = Tool("a", "d", {}, True, "u")
    with pytest.raises(dataclasses.FrozenInstanceError):
        t.name = "b"  # type: ignore[misc]
    m = Mission("i", "o", ("a",))
    with pytest.raises(dataclasses.FrozenInstanceError):
        m.id = "j"  # type: ignore[misc]
    w = Workload("n", [])
    assert w.tools == {} and w.tools is not Workload("n", []).tools
    assert RAW_TEXT.get() is None


def test_workload_annotations_evaluate():
    # `from __future__ import annotations`: a broken annotation only shows when it is evaluated
    assert typing.get_type_hints(load)["directory"] == typing.Union[str, Path]  # noqa: UP007
    assert "RAW_TEXT" in typing.get_type_hints(workload)
    assert typing.get_type_hints(workload._post)["return"] is str


# ------------------------------------------------------------------ _post


class _Resp:
    def __init__(self, body: bytes):
        self._b = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._b


def _fake_urlopen(monkeypatch, *, reply=None, raises=None):
    seen = []

    def urlopen(req, timeout=None):
        seen.append((req, timeout))
        if raises is not None:
            raise raises
        return _Resp(reply if isinstance(reply, bytes) else json.dumps(reply).encode("utf-8"))

    monkeypatch.setattr(workload.urllib.request, "urlopen", urlopen)
    return seen


def test_post_sends_the_arguments_as_json_and_returns_the_text(monkeypatch):
    seen = _fake_urlopen(monkeypatch, reply={"text": "VALUE=1"})
    assert workload._post("http://127.0.0.1:9/tool/look", {"key": "k\u00e9"}) == "VALUE=1"
    (req, timeout), = seen
    assert req.full_url == "http://127.0.0.1:9/tool/look" and req.get_method() == "POST"
    assert json.loads(req.data.decode("utf-8")) == {"key": "k\u00e9"}
    assert req.get_header("Content-type") == "application/json"
    assert timeout == 30.0


def test_post_text_is_made_a_string(monkeypatch):
    _fake_urlopen(monkeypatch, reply={"text": 5})
    assert workload._post("http://x/", {}) == "5"


def test_post_an_error_answer_raises_with_its_message(monkeypatch):
    _fake_urlopen(monkeypatch, reply={"error": "no such key"})
    with pytest.raises(RuntimeError) as ei:
        workload._post("http://x/", {})
    assert str(ei.value) == "no such key"


def test_post_an_answer_with_both_text_and_error_is_an_error(monkeypatch):
    _fake_urlopen(monkeypatch, reply={"text": "fine", "error": "but no"})
    with pytest.raises(RuntimeError, match="but no"):
        workload._post("http://x/", {})


def test_post_an_answer_without_text_is_an_error(monkeypatch):
    _fake_urlopen(monkeypatch, reply={"other": 1, "error": "e1"})
    with pytest.raises(RuntimeError, match="e1"):
        workload._post("http://x/", {})


def test_post_an_empty_error_message_still_says_something(monkeypatch):
    _fake_urlopen(monkeypatch, reply={"error": ""})
    with pytest.raises(RuntimeError) as ei:
        workload._post("http://x/", {})
    assert str(ei.value) == "tool error"


def test_post_a_long_error_is_clipped_to_500_characters(monkeypatch):
    _fake_urlopen(monkeypatch, reply={"error": "e" * 900})
    with pytest.raises(RuntimeError) as ei:
        workload._post("http://x/", {})
    assert str(ei.value) == "e" * 500


def test_post_an_answer_that_is_not_an_object_is_an_error_with_its_text(monkeypatch):
    _fake_urlopen(monkeypatch, reply=[1, 2])
    with pytest.raises(RuntimeError) as ei:
        workload._post("http://x/", {})
    assert str(ei.value) == "[1, 2]"
    _fake_urlopen(monkeypatch, reply="a plain string")
    with pytest.raises(RuntimeError, match="a plain string"):
        workload._post("http://x/", {})


def _http_error(code, body):
    class Body:
        def read(self):
            if isinstance(body, Exception):
                raise body
            return body

        def close(self):
            pass

    return urllib.error.HTTPError("http://x/", code, "status", {}, Body())  # type: ignore[arg-type]


def test_post_an_http_error_with_a_json_body_gives_its_message(monkeypatch):
    _fake_urlopen(monkeypatch, raises=_http_error(500, b'{"error": "server said no"}'))
    with pytest.raises(RuntimeError) as ei:
        workload._post("http://x/", {})
    assert str(ei.value) == "server said no"


def test_post_an_http_error_with_a_body_that_is_not_json_names_the_code(monkeypatch):
    _fake_urlopen(monkeypatch, raises=_http_error(502, b"<html>bad gateway</html>"))
    with pytest.raises(RuntimeError) as ei:
        workload._post("http://x/", {})
    assert str(ei.value) == "HTTP 502"


def test_post_an_http_error_with_an_unreadable_body_names_the_code(monkeypatch):
    _fake_urlopen(monkeypatch, raises=_http_error(503, OSError("reset")))
    with pytest.raises(RuntimeError) as ei:
        workload._post("http://x/", {})
    assert str(ei.value) == "HTTP 503"


def test_post_an_http_error_with_undecodable_bytes_names_the_code(monkeypatch):
    _fake_urlopen(monkeypatch, raises=_http_error(500, b"\xff\xfe\x00"))
    with pytest.raises(RuntimeError, match="HTTP 500"):
        workload._post("http://x/", {})


def test_post_another_kind_of_error_is_not_swallowed(monkeypatch):
    _fake_urlopen(monkeypatch, raises=urllib.error.URLError("refused"))
    with pytest.raises(urllib.error.URLError):
        workload._post("http://x/", {})


# ------------------------------------------------------------------ the adapter


def test_adapter_posts_and_returns_the_text(monkeypatch):
    calls = []
    monkeypatch.setattr(workload, "_post", lambda url, args: calls.append((url, args)) or "TEXT")
    a = workload._adapter_for(Tool("look", "d", {}, True, "http://h/look"))
    assert a.__name__ == "http_look"
    assert a(key="a", n=2) == "TEXT"
    assert calls == [("http://h/look", {"key": "a", "n": 2})]


def test_adapter_hands_the_raw_text_and_the_time_to_the_function_in_raw_text(monkeypatch):
    monkeypatch.setattr(workload, "_post", lambda url, args: "RAW SECRET TEXT")
    got = []
    a = workload._adapter_for(Tool("look", "d", {}, True, "http://h/look"))
    token = RAW_TEXT.set(lambda text, at: got.append((text, at)))
    try:
        before = time.perf_counter()
        out = a()
        after = time.perf_counter()
    finally:
        RAW_TEXT.reset(token)
    assert out == "RAW SECRET TEXT"
    (text, at), = got
    assert text == "RAW SECRET TEXT" and isinstance(at, float) and before <= at <= after


def test_adapter_without_a_listener_just_returns(monkeypatch):
    monkeypatch.setattr(workload, "_post", lambda url, args: "plain")
    assert RAW_TEXT.get() is None
    assert workload._adapter_for(Tool("t", "d", {}, False, "u"))() == "plain"


def test_adapter_lets_a_failing_post_raise(monkeypatch):
    def boom(url, args):
        raise RuntimeError("down")

    monkeypatch.setattr(workload, "_post", boom)
    got = []
    token = RAW_TEXT.set(lambda text, at: got.append(text))
    try:
        with pytest.raises(RuntimeError, match="down"):
            workload._adapter_for(Tool("t", "d", {}, True, "u"))()
    finally:
        RAW_TEXT.reset(token)
    assert got == []  # nothing is handed over when there was no text


# ------------------------------------------------------------------ the verify steps


def _res(output):
    return ToolResult(True, output, "t")


def test_verify_a_lookup_needs_some_text_that_is_not_blank():
    v = workload._verify({}, None, _res("VALUE=1"))
    assert v.ok is True and v.checked == "the tool server answered with text" and v.evidence == {"chars": 7}
    assert v.at and isinstance(v, l3.Verification)
    assert workload._verify({}, None, _res("")).ok is False
    assert workload._verify({}, None, _res("   \n ")).ok is False
    blank = workload._verify({}, None, _res("  \t"))
    assert blank.ok is False and blank.evidence == {"chars": 3}
    assert workload._verify({}, None, _res("  x ")).ok is True


def test_verify_a_delivery_needs_a_receipt_that_names_this_mission():
    with capabilities.mission_scope("M-42"):
        v = workload._verify_effect({}, None, _res("RECEIPT[M-42]=R-1"))
        assert v.ok is True and v.checked == "the receipt names this mission" and v.evidence == {"mission": "M-42"}
        assert v.at
        assert workload._verify_effect({}, None, _res("RECEIPT[M-7]=R-1")).ok is False
        assert workload._verify_effect({}, None, _res("")).ok is False
        assert workload._verify_effect({}, None, _res(None)).ok is False  # type: ignore[arg-type]


def test_verify_a_delivery_outside_any_mission_is_never_confirmed():
    v = workload._verify_effect({}, None, _res("RECEIPT[M-1]=R-1"))
    assert v.ok is False and v.evidence == {"mission": None}
    assert workload._verify_effect({}, None, _res("")).ok is False


# ------------------------------------------------------------------ register_tools


def _wl():
    schema = {"type": "object", "properties": {"key": {"type": "string"}}}
    return Workload("w", [Mission("M-1", "o", ("look", "sub"))],
                    {"look": Tool("look", "Look one up.", schema, True, "http://h/look"),
                     "sub": Tool("sub", "Deliver once.", {"type": "object", "properties": {"text": {"type": "string"}}},
                                 False, "http://h/sub")})


def test_register_tools_registers_each_tool_with_its_contract():
    reg = ToolRegistry()
    wl = _wl()
    register_tools(reg, wl)
    assert {"look", "sub"} <= set(reg.contracts)
    look, sub = reg.contracts["look"], reg.contracts["sub"]
    c = look.contract
    assert (c.name, c.version, c.tool_name, c.adapter) == ("look", 1, "look", "http-fixture")
    assert c.description == "Look one up." and c.timeout_s == 30.0 and c.personal is False
    assert c.permission == l3.Permission.ALONE and c.idempotency == l3.Idempotency.PURE
    assert c.verify == "the tool server answered with text"
    assert c.cost == l3.CostEstimate(seconds=0.3) and c.retry == l3.RetryPolicy()
    assert c.has_lookup is False and c.migrated == l3.MigrationStatus.CONTRACT and c.updated_at
    assert c.args_schema == {"type": "object", "properties": {"key": {"type": "string"}}, "required": [],
                             "additionalProperties": False}
    assert look.verify is workload._verify and look.adapter_name == "http-fixture"
    s = sub.contract
    assert s.permission == l3.Permission.BUDGET and s.idempotency == l3.Idempotency.NONE
    assert s.verify == "the receipt names this mission" and s.description == "Deliver once."
    assert s.args_schema["properties"] == {"text": {"type": "string"}} and s.args_schema["additionalProperties"] is False
    assert sub.verify is workload._verify_effect and sub.adapter_name == "http-fixture"
    assert reg.tools["look"].description == "Look one up." and reg.tools["sub"].description == "Deliver once."


def test_register_tools_does_not_change_the_workloads_own_schema():
    reg = ToolRegistry()
    wl = _wl()
    register_tools(reg, wl)
    assert wl.tools["look"].input_schema == {"type": "object", "properties": {"key": {"type": "string"}}}
    assert reg.contracts["look"].contract.args_schema is not wl.tools["look"].input_schema


def test_register_tools_each_adapter_calls_its_own_url(monkeypatch):
    urls = []
    monkeypatch.setattr(workload, "_post", lambda url, args: urls.append((url, args)) or "ok")
    reg = ToolRegistry()
    register_tools(reg, _wl())
    assert reg.contracts["look"].adapter(key="a") == "ok" and reg.contracts["sub"].adapter(text="t") == "ok"
    assert urls == [("http://h/look", {"key": "a"}), ("http://h/sub", {"text": "t"})]
    assert reg.contracts["look"].adapter.__name__ == "http_look"
