"""F14 rule 3: fast, exact tests of tanishi.capabilities.builtin (verify and observe steps, the nine contracts, the
inventory). No subprocess, no network; the Core State is a temporary file."""
import hashlib
import logging
import platform
import sqlite3
import time
import types

import pytest

from tanishi.capabilities import builtin, core
from tanishi.core_state import db, l3
from tanishi.tools.registry import ToolDefinition, ToolRegistry, ToolResult

P, I = l3.Permission, l3.Idempotency


def _res(output="", ok=True):
    return ToolResult(success=ok, output=output, tool_name="t")


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ---------------------------------------------------------------- _ok and _bad, path resolving


def test_ok_and_bad_verifications():
    a = builtin._ok("looked", n=1)
    b = builtin._bad("looked too", why="x")
    assert a.ok is True and a.checked == "looked" and a.evidence == {"n": 1} and a.at
    assert b.ok is False and b.checked == "looked too" and b.evidence == {"why": "x"} and b.at


def test_resolve_expands_home_and_resolves(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert builtin._resolve("~/a/../b.txt") == (tmp_path / "b.txt").resolve()


# ---------------------------------------------------------------- read_file


def test_verify_read_file_missing(tmp_path):
    v = builtin.verify_read_file({"path": str(tmp_path / "no.txt")}, None, _res("x"))
    assert v.ok is False and v.evidence == {"exists": False} and v.checked == f"file {(tmp_path / 'no.txt').resolve()} exists"
    d = builtin.verify_read_file({"path": str(tmp_path)}, None, _res("x"))  # a directory is not a file
    assert d.ok is False and d.evidence == {"exists": False}


def test_verify_read_file_compares_the_reply_with_the_disk(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("héllo\n", encoding="utf-8")
    text = "héllo\n"
    good = f"Contents of {f} ({len(text)} chars):\n\n{text}"
    v = builtin.verify_read_file({"path": str(f)}, None, _res(good))
    assert v.ok is True and v.evidence == {"chars": 6, "sha256": _sha(text.encode())} and v.at
    assert v.checked == f"returned text equals the current text of {f.resolve()}"
    assert builtin.verify_read_file({"path": str(f)}, None, _res(good + "x")).ok is False
    assert builtin.verify_read_file({"path": str(f)}, None, _res(good.replace("héllo", "hello"))).ok is False
    assert builtin.verify_read_file({"path": str(f)}, None, _res("")).ok is False


def test_verify_read_file_replaces_bad_bytes(tmp_path):
    f = tmp_path / "b.bin"
    f.write_bytes(b"a\xffb")
    text = "a\ufffdb"
    v = builtin.verify_read_file({"path": str(f)}, None, _res(f"Contents of {f} (3 chars):\n\n{text}"))
    assert v.ok is True and v.evidence["chars"] == 3 and v.evidence["sha256"] == _sha(text.encode())


# ---------------------------------------------------------------- write_file


def test_observe_write_file(tmp_path):
    f = tmp_path / "w.txt"
    assert builtin.observe_write_file({"path": str(f), "content": "x"}) == {"mode": "write"}
    assert builtin.observe_write_file({"path": str(f), "content": "x", "mode": "write"}) == {"mode": "write"}
    assert builtin.observe_write_file({"path": str(f), "content": "x", "mode": "append"}) == {
        "mode": "append", "existed": False, "size": 0, "sha256": _sha(b"")}
    f.write_bytes(b"abc")
    assert builtin.observe_write_file({"path": str(f), "content": "x", "mode": "append"}) == {
        "mode": "append", "existed": True, "size": 3, "sha256": _sha(b"abc")}
    assert builtin.observe_write_file({"path": str(f), "content": "x"}) == {"mode": "write"}


def test_verify_write_file_missing(tmp_path):
    v = builtin.verify_write_file({"path": str(tmp_path / "n"), "content": "x"}, None, _res())
    assert v.ok is False and v.evidence == {"exists": False}
    assert v.checked == f"file {(tmp_path / 'n').resolve()} exists"


def test_verify_write_file_write_mode(tmp_path):
    f = tmp_path / "w.txt"
    f.write_bytes("héllo".encode())
    v = builtin.verify_write_file({"path": str(f), "content": "héllo"}, {"mode": "write"}, _res())
    assert v.ok is True and v.evidence == {"bytes": 6, "sha256": _sha("héllo".encode())}
    assert v.checked == f"file {f.resolve()} holds exactly the text to write"
    assert builtin.verify_write_file({"path": str(f), "content": "hello"}, None, _res()).ok is False
    assert builtin.verify_write_file({"path": str(f), "content": "héllo!"}, None, _res()).ok is False
    assert builtin.verify_write_file({"path": str(f), "content": "héllo", "mode": "write"}, None, _res()).ok is True


def test_verify_write_file_append_mode(tmp_path):
    f = tmp_path / "a.txt"
    f.write_bytes(b"old")
    before = builtin.observe_write_file({"path": str(f), "content": "+new", "mode": "append"})
    f.write_bytes(b"old+new")
    args = {"path": str(f), "content": "+new", "mode": "append"}
    v = builtin.verify_write_file(args, before, _res())
    assert v.ok is True and v.evidence == {"bytes": 7, "sha256": _sha(b"old+new")}
    assert v.checked == f"file {f.resolve()} holds its earlier content followed by the appended text"
    f.write_bytes(b"OLD+new")  # same length, the old part changed
    assert builtin.verify_write_file(args, before, _res()).ok is False
    f.write_bytes(b"old+NEW")  # same length, the old part kept, the new part wrong
    assert builtin.verify_write_file(args, before, _res()).ok is False
    f.write_bytes(b"old+new+")  # longer
    assert builtin.verify_write_file(args, before, _res()).ok is False
    f.write_bytes(b"old")  # nothing appended
    assert builtin.verify_write_file(args, before, _res()).ok is False


def test_verify_write_file_append_without_a_before(tmp_path):
    f = tmp_path / "x"
    f.write_bytes(b"new")
    args = {"path": str(f), "content": "new", "mode": "append"}
    # no `before`: an append cannot be judged, so it is never ok (and never an exception)
    assert builtin.verify_write_file(args, None, _res()).ok is False
    assert builtin.verify_write_file(args, {}, _res()).ok is False
    # a before with only the hash of nothing means the file held nothing: size defaults to 0
    assert builtin.verify_write_file(args, {"sha256": _sha(b"")}, _res()).ok is True


# ---------------------------------------------------------------- the small verifies


def test_verify_list_directory_and_search_files(tmp_path, monkeypatch):
    v = builtin.verify_list_directory({"path": str(tmp_path)}, None, _res())
    assert v.ok is True and v.evidence == {} and v.checked == f"{tmp_path.resolve()} is a directory that exists now"
    (tmp_path / "f").write_text("x")
    assert builtin.verify_list_directory({"path": str(tmp_path / "f")}, None, _res()).ok is False
    assert builtin.verify_list_directory({"path": str(tmp_path / "missing")}, None, _res()).ok is False
    monkeypatch.chdir(tmp_path)
    here = builtin.verify_list_directory({}, None, _res())
    assert here.ok is True and here.checked == f"{tmp_path.resolve()} is a directory that exists now"
    s = builtin.verify_search_files({"directory": str(tmp_path)}, None, _res())
    assert s.ok is True and s.evidence == {} and s.checked == f"{tmp_path.resolve()} is a directory that exists now"
    assert builtin.verify_search_files({"directory": str(tmp_path / "f")}, None, _res()).ok is False
    assert builtin.verify_search_files({"directory": str(tmp_path / "missing")}, None, _res()).ok is False
    sh = builtin.verify_search_files({}, None, _res())
    assert sh.ok is True and sh.checked == f"{tmp_path.resolve()} is a directory that exists now"


def test_run_command_is_never_verified_by_its_reply():
    v = builtin.verify_run_command({"command": "true"}, None, _res("all fine, exit 0"))
    assert v.ok is False and v.evidence == {"chars": 16} and v.at
    assert v.checked.startswith("not verified: no state to inspect was declared")
    assert builtin.verify_run_command({}, None, _res("")).evidence == {"chars": 0}


def test_verify_system_info_needs_both_the_header_and_the_os():
    me = platform.system()
    assert builtin.verify_system_info({}, None, _res(f"System Information:\nOS: {me}")).ok is True
    assert builtin.verify_system_info({}, None, _res("System Information:\nOS: Plan9")).ok is False
    assert builtin.verify_system_info({}, None, _res(f"OS: {me}")).ok is False
    assert builtin.verify_system_info({}, None, _res("")).ok is False
    v = builtin.verify_system_info({}, None, _res(f"System Information: {me}"))
    assert v.evidence == {} and v.checked == "reply names this machine's operating system"


def _clock(monkeypatch, t):
    real = time
    monkeypatch.setattr(builtin, "time", types.SimpleNamespace(
        time=lambda: t, localtime=lambda s=None: real.localtime(t if s is None else s)))


def test_verify_datetime_accepts_the_year_an_hour_ahead_and_no_other(monkeypatch):
    midnight = time.mktime((2027, 1, 1, 0, 0, 0, 0, 0, -1))
    _clock(monkeypatch, midnight - 3600)  # one hour before the new year, exactly
    assert builtin.verify_datetime({}, None, _res("It is 2027")).ok is True
    assert builtin.verify_datetime({}, None, _res("It is 2026")).ok is True
    assert builtin.verify_datetime({}, None, _res("It is 2025")).ok is False
    assert builtin.verify_datetime({}, None, _res("It is 2028")).ok is False
    _clock(monkeypatch, midnight - 3600.5)  # an hour and half a second before: not yet the new year an hour ahead
    assert builtin.verify_datetime({}, None, _res("It is 2027")).ok is False
    assert builtin.verify_datetime({}, None, _res("It is 2026")).ok is True
    _clock(monkeypatch, midnight + 1800)  # half an hour into 2027: an hour ago was 2026, which is not accepted
    assert builtin.verify_datetime({}, None, _res("2026")).ok is False
    v = builtin.verify_datetime({}, None, _res("2027"))
    assert v.ok is True and v.evidence == {} and v.checked == "reply holds the current year of the system clock"


def test_verify_web_search_and_fetch():
    assert builtin.verify_web_search({"query": "q"}, None, _res("")).ok is False
    assert builtin.verify_web_search({"query": "q"}, None, _res(" \n\t ")).ok is False
    v = builtin.verify_web_search({"query": "q"}, None, _res(" r "))
    assert v.ok is True and v.evidence == {"chars": 3} and v.checked == "the search returned text for the query"
    args = {"url": "http://e/x"}
    assert builtin.verify_fetch_webpage(args, None, _res("Content from http://e/x:\nhi")).ok is True
    assert builtin.verify_fetch_webpage(args, None, _res("Content from http://e/y:\nhi")).ok is False
    assert builtin.verify_fetch_webpage(args, None, _res("xContent from http://e/x:")).ok is False
    f = builtin.verify_fetch_webpage(args, None, _res("no"))
    assert f.evidence == {} and f.checked == "the reply is the content of the requested url"


# ---------------------------------------------------------------- the nine contracts


_PLAIN = {"type": "object", "properties": {}, "required": []}
_EXPECT = {
    # tool: (timeout_s, permission, idempotency, personal, retry, cost seconds, observe?)
    "read_file": (10, P.ALONE, I.PURE, True, l3.RetryPolicy(), 0.1, False),
    "write_file": (10, P.GATED, I.NONE, True, l3.RetryPolicy(), 0.1, True),
    "list_directory": (10, P.ALONE, I.PURE, True, l3.RetryPolicy(), 0.1, False),
    "search_files": (30, P.ALONE, I.PURE, True, l3.RetryPolicy(), 0.1, False),
    "run_command": (600, P.GATED, I.NONE, True, l3.RetryPolicy(), 30, False),
    "get_system_info": (10, P.ALONE, I.PURE, True, l3.RetryPolicy(), 0.1, False),
    "get_datetime": (10, P.ALONE, I.PURE, False, l3.RetryPolicy(), 0.1, False),
    "web_search": (30, P.ALONE, I.PURE, False,
                   l3.RetryPolicy(max_attempts=3, backoff_s=1.0, backoff_factor=2.0,
                                  retry_on=("bad_status", "timeout")), 3, False),
    "fetch_webpage": (30, P.ALONE, I.PURE, False,
                      l3.RetryPolicy(max_attempts=3, backoff_s=1.0, backoff_factor=2.0,
                                     retry_on=("bad_status", "timeout")), 3, False),
}


def test_every_builtin_spec_is_pinned():
    specs = {s["tool"]: s for s in builtin._SPECS}
    assert list(specs) == list(_EXPECT) and len(builtin._SPECS) == 9
    assert builtin._NET_RETRY == _EXPECT["web_search"][4]
    for name, (timeout, perm, idem, personal, retry, secs, has_observe) in _EXPECT.items():
        s = specs[name]
        assert s["timeout_s"] == timeout and s["permission"] == perm and s["idempotency"] == idem, name
        assert s["personal"] is personal and s["retry"] == retry, name
        assert s["cost"] == l3.CostEstimate(seconds=secs), name
        assert (s["observe"] is not None) is has_observe, name
        assert s["verify"] is getattr(builtin, "verify_" + name.removeprefix("get_")), name
        assert len(s["verify_text"]) > 10, name
    assert specs["write_file"]["observe"] is builtin.observe_write_file


def test_contract_built_from_a_spec():
    spec = {s["tool"]: s for s in builtin._SPECS}["web_search"]
    td = ToolDefinition(name="web_search", description="Search", input_schema=_PLAIN, handler=lambda: 1)
    c = builtin._contract(spec, td, "legacy")
    assert (c.name, c.version, c.tool_name, c.adapter, c.description) == ("web_search", 1, "web_search", "legacy", "Search")
    assert c.timeout_s == 30 and c.permission == P.ALONE and c.idempotency == I.PURE and c.personal is False
    assert c.cost == l3.CostEstimate(seconds=3) and c.retry == builtin._NET_RETRY
    assert c.has_lookup is False and c.migrated == l3.MigrationStatus.CONTRACT and c.not_migrated_reason is None
    assert c.verify == spec["verify_text"] and c.updated_at
    assert c.args_schema == {"type": "object", "properties": {}, "required": [], "additionalProperties": False}


def test_spec_builder_defaults_and_keyword_only():
    s = builtin._spec("t", timeout_s=5, permission=P.ALONE, idempotency=I.PURE, verify_text="v", verify=None)
    assert s["retry"] == l3.RetryPolicy() and s["cost"] == l3.CostEstimate(seconds=0.1)
    assert s["personal"] is True and s["observe"] is None and s["tool"] == "t"
    r, c = l3.RetryPolicy(max_attempts=2), l3.CostEstimate(seconds=9)
    s2 = builtin._spec("t", timeout_s=5, permission=P.ALONE, idempotency=I.PURE, verify_text="v", verify=None,
                       retry=r, cost=c, personal=False, observe=len)
    assert s2["retry"] is r and s2["cost"] is c and s2["personal"] is False and s2["observe"] is len
    with pytest.raises(TypeError):
        builtin._spec("t", 5, P.ALONE, I.PURE, "v", None)


def test_schema_of_closes_checks_types_and_bounds_the_command_timeout():
    src = {"type": "object", "properties": {"timeout": {"type": "integer"}, "command": {"type": "string"}},
           "required": ["command", "ghost"]}
    out = builtin._schema_of(src, "run_command")
    assert out["properties"]["timeout"] == {"type": "integer", "minimum": 1, "maximum": 570}
    assert out["required"] == ["command"] and out["additionalProperties"] is False
    assert "minimum" not in src["properties"]["timeout"]  # the tool's own schema is untouched
    other = builtin._schema_of(src, "read_file")
    assert other["properties"]["timeout"] == {"type": "integer"}
    with pytest.raises(ValueError, match=r"read_file\.x has no type"):
        builtin._schema_of({"type": "object", "properties": {"x": {}}}, "read_file")
    assert builtin._schema_of({"type": "object", "properties": {}}, "t")["required"] == []


def test_not_migrated_contract():
    c = builtin._not_migrated("x", "", {"type": "object"}, "browser")
    assert (c.name, c.version, c.tool_name, c.adapter, c.description) == ("x", 1, "x", "legacy", "x")
    assert c.timeout_s == 10.0 and c.permission == P.GATED and c.cost == l3.CostEstimate()
    assert c.retry == l3.RetryPolicy() and c.idempotency == I.NONE and c.has_lookup is False
    assert c.verify == "not migrated: no verification step yet" and c.personal is True and c.updated_at
    assert c.migrated == l3.MigrationStatus.NOT_MIGRATED and c.args_schema == {"type": "object"}
    assert c.not_migrated_reason == builtin._NOT_MIGRATED_REASONS["browser"]
    assert builtin._not_migrated("x", "desc", {}, "zzz").description == "desc"
    assert builtin._not_migrated("x", "d", {}, "zzz").not_migrated_reason == (
        "not migrated yet: it has no typed contract or state check")
    assert builtin._not_migrated("x", "d", {}, "browser", "because").not_migrated_reason == "because"
    assert builtin._not_migrated("x", "d", {}, "", "").not_migrated_reason.startswith("not migrated yet")


# ---------------------------------------------------------------- the inventory


def _tool(name, schema=None, category="general", **kw):
    return ToolDefinition(name=name, description=f"the {name}", input_schema=schema, handler=lambda **k: "ok",
                          category=category, **kw)


def _db_rows():
    c = sqlite3.connect(db.resolve_path())
    try:
        return {r[0]: r[1:] for r in c.execute(
            "SELECT name, migrated, not_migrated_reason, args_schema, adapter, description FROM capability_contracts")}
    finally:
        c.close()


def test_register_builtin_lists_and_migrates():
    r = ToolRegistry()
    r.register(_tool("get_datetime", {"type": "object", "properties": {}}))
    r.register(_tool("odd_a", {"type": "object", "properties": {"p": {"type": "string"}}, "required": ["p"]},
                     category="browser"))
    r.register(_tool("odd_b", None))
    r.register(_tool("odd_c", {}))
    r.register(_tool("odd_d", ["list"], category="weird"))
    out = builtin.register_builtin(r)
    assert out["migrated"] == ["get_datetime"]
    assert out["not_migrated"][:4] == ["odd_a", "odd_b", "odd_c", "odd_d"]
    assert out["not_migrated"][4:] == list(builtin._UNREGISTERED)
    assert set(r.contracts) == {"get_datetime"} and core.contract_for("get_datetime").personal is False
    rows = _db_rows()
    assert rows["odd_a"][0] == "not_migrated" and rows["odd_a"][1] == builtin._NOT_MIGRATED_REASONS["browser"]
    assert '"p"' in rows["odd_a"][2] and '"required": ["p"]' in rows["odd_a"][2].replace('":["', '": ["')
    closed_empty = '"additionalProperties": false'
    for n in ("odd_b", "odd_c", "odd_d"):
        assert rows[n][0] == "not_migrated" and closed_empty in rows[n][2].replace('":false', '": false')
    assert rows["odd_d"][1].startswith("not migrated yet")
    assert rows["page_screenshot"][1] == builtin._UNREGISTERED["page_screenshot"] and rows["page_screenshot"][3] == "legacy"
    assert rows["odd_a"][4] == "the odd_a" and rows["get_datetime"][0] == "contract"
    assert rows["get_datetime"][4] == "the get_datetime"
    for n in builtin._UNREGISTERED:
        assert rows[n][0] == "not_migrated"


def test_register_builtin_skips_registered_tools_and_is_safe_twice():
    r = ToolRegistry()
    r.register(_tool("page_screenshot", {"type": "object", "properties": {}}))
    r.register(_tool("read_file", {"type": "object", "properties": {"path": {"type": "string"}},
                                   "required": ["path"]}))
    first = builtin.register_builtin(r)
    assert "page_screenshot" in first["not_migrated"] and first["migrated"] == ["read_file"]
    assert first["not_migrated"].count("page_screenshot") == 1
    again = builtin.register_builtin(r)
    assert again["migrated"] == [] and "read_file" not in again["not_migrated"]
    assert "page_screenshot" in again["not_migrated"]  # an unregistered-list name that IS a tool still gets its row


def test_register_builtin_survives_a_database_that_cannot_be_written(monkeypatch, caplog):
    r = ToolRegistry()
    r.register(_tool("list_directory", {"type": "object", "properties": {"path": {"type": "string"}}}))
    r.register(_tool("odd_e", {"type": "object", "properties": {}}))

    real = builtin.store.persist_contracts

    def boom(rows):
        if any(c.migrated == l3.MigrationStatus.NOT_MIGRATED for c in rows):
            raise sqlite3.OperationalError("locked")
        return real(rows)

    monkeypatch.setattr(builtin.store, "persist_contracts", boom)
    with caplog.at_level(logging.WARNING, logger="tanishi.capabilities.builtin"):
        out = builtin.register_builtin(r)
    assert out["migrated"] == ["list_directory"] and "list_directory" in r.contracts
    assert "could not list the not-migrated tools in the Core State: OperationalError" in caplog.text


def test_register_builtin_keeps_the_plain_tool_when_a_contract_cannot_register(monkeypatch, caplog):
    r = ToolRegistry()
    r.register(_tool("list_directory", {"type": "object", "properties": {}}))
    plain = r.tools["list_directory"]

    def boom(*a, **k):
        raise ValueError("bad contract")

    monkeypatch.setattr(builtin.core, "register_capability", boom)
    with caplog.at_level(logging.WARNING, logger="tanishi.capabilities.builtin"):
        out = builtin.register_builtin(r)
    assert out["migrated"] == ["list_directory"] and r.tools["list_directory"] is plain and not r.contracts
    assert "could not register the contract of list_directory: ValueError" in caplog.text


def test_register_builtin_gives_a_migrated_tool_its_spec_and_observe_step():
    r = ToolRegistry()
    r.register(_tool("write_file", {"type": "object", "properties": {"path": {"type": "string"},
                                                                      "content": {"type": "string"}},
                                    "required": ["path", "content"]}, requires_approval=True, risk_level="high",
                     category="filesystem"))
    builtin.register_builtin(r)
    e = r.contracts["write_file"]
    assert e.observe is builtin.observe_write_file and e.verify is builtin.verify_write_file
    assert e.adapter_name == "legacy" and e.contract.permission == P.GATED and e.lookup is None
    assert r.tools["write_file"].requires_approval is True and r.tools["write_file"].category == "filesystem"
    assert r.tools["write_file"].risk_level == "high"
