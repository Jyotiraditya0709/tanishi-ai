"""F14 rule 3: fast, exact tests of tanishi.capabilities.schema (no I/O)."""
import math

from tanishi.capabilities import schema
from tanishi.capabilities.schema import closed, validate


def test_type_table_accepts_and_rejects():
    t = schema._TYPES
    assert set(t) == {"string", "integer", "number", "boolean", "array", "object", "null"}
    assert t["string"]("a") and not t["string"](1)
    assert t["integer"](3) and not t["integer"](3.0) and not t["integer"](True) and not t["integer"]("3")
    assert t["number"](3) and t["number"](2.5) and not t["number"](True) and not t["number"]("1")
    assert not t["number"](math.nan) and not t["number"](math.inf) and not t["number"](-math.inf)
    assert t["boolean"](False) and not t["boolean"](0)
    assert t["array"]([]) and not t["array"](()) and not t["array"]({})
    assert t["object"]({}) and not t["object"]([])
    assert t["null"](None) and not t["null"](0) and not t["null"]("")


def test_is_num_and_is_int():
    assert schema._is_num(1) and schema._is_num(1.5) and schema._is_num(0)
    assert not schema._is_num(True) and not schema._is_num(False) and not schema._is_num(math.nan)
    assert not schema._is_num("1") and not schema._is_num(None)
    assert schema._is_int(7) and not schema._is_int(True) and not schema._is_int(7.0)


def test_type_mismatch_message_and_early_return():
    assert validate("x", {"type": "integer"}) == ["args: expected integer, got str"]
    assert validate(True, {"type": "integer"}, "p") == ["p: expected integer, got bool"]
    assert validate(1, {"type": ["string", "null"]}) == ["args: expected string|null, got int"]
    assert validate(None, {"type": ["string", "null"]}) == []
    assert validate("s", {"type": ["string", "null"]}) == []
    # an unknown type name matches nothing
    assert validate(1, {"type": "decimal"}) == ["args: expected decimal, got int"]
    # a type failure stops there: the enum is not also reported
    assert validate(1, {"type": "string", "enum": ["a"]}) == ["args: expected string, got int"]
    assert validate(None, {"type": "null"}) == []
    assert validate(0, {"type": "null"}) == ["args: expected null, got int"]


def test_no_type_means_any_value():
    assert validate(object(), {}) == []
    assert validate([1, "a"], {}) == []


def test_enum():
    assert validate("a", {"enum": ["a", "b"]}) == []
    assert validate("c", {"enum": ["a", "b"]}, "x") == ["x: not one of the allowed values"]


def test_minimum_and_maximum_boundaries():
    s = {"type": "number", "minimum": 1, "maximum": 5}
    assert validate(1, s) == [] and validate(5, s) == [] and validate(3.5, s) == []
    assert validate(0.5, s) == ["args: below the minimum"]
    assert validate(5.5, s) == ["args: above the maximum"]
    assert validate(0, {"minimum": 0}) == []
    assert validate(-1, {"minimum": 0}) == ["args: below the minimum"]
    assert validate(1, {"maximum": 1}) == []
    assert validate(2, {"maximum": 1}) == ["args: above the maximum"]


def test_min_max_ignore_non_numbers():
    assert validate("zzz", {"minimum": 5, "maximum": 1}) == []
    assert validate(True, {"minimum": 5}) == []
    assert validate(math.inf, {"maximum": 1}) == []
    assert validate(None, {"minimum": 5}) == []


def test_length_boundaries():
    s = {"type": "string", "minLength": 2, "maxLength": 4}
    assert validate("ab", s) == [] and validate("abcd", s) == []
    assert validate("a", s) == ["args: too short"]
    assert validate("abcde", s) == ["args: too long"]
    assert validate("", {"minLength": 1}) == ["args: too short"]
    assert validate([1, 2, 3], {"minLength": 5, "maxLength": 1}) == []  # a list has no string length rules
    assert validate(12345, {"maxLength": 1}) == []


def test_array_items_are_checked_with_their_index():
    s = {"type": "array", "items": {"type": "integer"}}
    assert validate([1, 2], s) == []
    assert validate([1, "a", 2.5], s, "v") == ["v[1]: expected integer, got str", "v[2]: expected integer, got float"]
    assert validate([], s) == []
    assert validate([[1, "x"]], {"items": {"items": {"type": "integer"}}}) == [
        "args[0][1]: expected integer, got str"]


def test_items_only_apply_to_lists_and_only_when_a_dict():
    assert validate("abc", {"items": {"type": "integer"}}) == []
    assert validate({"a": 1}, {"items": {"type": "string"}, "additionalProperties": True}) == []
    assert validate([1, 2], {}) == []
    assert validate([1, "x"], {"items": ["not", "a", "dict"]}) == []


def test_required_and_undeclared_properties():
    s = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}
    assert validate({"a": 1}, s) == []
    assert validate({}, s) == ["args.a: required"]
    assert validate({"a": 1, "b": 2}, s) == ["args.b: not a declared argument"]
    assert validate({"a": "x"}, s, "q") == ["q.a: expected integer, got str"]
    assert validate({"z": 1}, {"properties": {}}) == ["args.z: not a declared argument"]
    assert validate({}, {"properties": {"a": {"type": "integer"}}}) == []


def test_several_errors_come_in_order():
    s = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a", "b"]}
    assert validate({"c": 1}, s) == ["args.a: required", "args.b: required", "args.c: not a declared argument"]


def test_additional_properties_true_false_or_schema():
    assert validate({"x": 1}, {"additionalProperties": True}) == []
    assert validate({"x": 1}, {"additionalProperties": False}) == ["args.x: not a declared argument"]
    assert validate({"x": 1}, {}) == ["args.x: not a declared argument"]  # closed unless said otherwise
    s = {"additionalProperties": {"type": "integer"}, "properties": {"k": {"type": "string"}}}
    assert validate({"x": 1, "k": "s"}, s) == []
    assert validate({"x": "no"}, s) == ["args.x: expected integer, got str"]
    assert validate({"k": 1}, s) == ["args.k: expected string, got int"]


def test_objects_nest():
    s = {"type": "object", "properties": {"o": {"type": "object", "properties": {"n": {"type": "integer"}},
                                                "required": ["n"]}}}
    assert validate({"o": {"n": 1}}, s) == []
    assert validate({"o": {}}, s) == ["args.o.n: required"]
    assert validate({"o": {"n": 1, "m": 2}}, s) == ["args.o.m: not a declared argument"]
    assert validate([], {"properties": {"a": {}}, "required": ["a"]}) == []  # only a dict has properties


def test_closed_makes_a_closed_copy():
    src = {"type": "string", "properties": {"a": {"type": "integer"}}, "required": ["a"],
           "additionalProperties": True}
    out = closed(src)
    assert out == {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"],
                   "additionalProperties": False}
    assert src["type"] == "string" and src["additionalProperties"] is True and out is not src
    assert out["properties"] is src["properties"]  # shallow by design
    assert closed({}) == {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
