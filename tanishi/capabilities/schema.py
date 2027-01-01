"""Strict argument checking for a capability contract: the subset of JSON Schema the contracts use.

No coercion. A string is not an integer, `true` is not an integer, 8.5 is not an integer. An undeclared property is
an error (contracts close their objects), and so is a missing required one.
"""
from __future__ import annotations

import math
from typing import Any


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


_TYPES = {
    "string": lambda v: isinstance(v, str),
    "integer": _is_int,
    "number": _is_num,
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
    "null": lambda v: v is None,
}


def validate(value: Any, schema: dict, path: str = "args") -> list[str]:
    """Every way `value` breaks `schema`, as short messages. Empty when it conforms."""
    errors: list[str] = []
    t = schema.get("type")
    if t is not None:
        kinds = t if isinstance(t, list) else [t]
        if not any(k in _TYPES and _TYPES[k](value) for k in kinds):
            return [f"{path}: expected {'|'.join(map(str, kinds))}, got {type(value).__name__}"]
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: not one of the allowed values")
    if _is_num(value):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: below the minimum")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: above the maximum")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: too short")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: too long")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            errors.extend(validate(item, schema["items"], f"{path}[{i}]"))
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for name in schema.get("required", ()):
            if name not in value:
                errors.append(f"{path}.{name}: required")
        extra = schema.get("additionalProperties", False)
        for name, item in value.items():
            if name in props:
                errors.extend(validate(item, props[name], f"{path}.{name}"))
            elif extra is False:
                errors.append(f"{path}.{name}: not a declared argument")
            elif isinstance(extra, dict):
                errors.extend(validate(item, extra, f"{path}.{name}"))
    return errors


def closed(schema: dict) -> dict:
    """A copy of an object schema with `additionalProperties: false` and `required` present, recursively shallow."""
    out = dict(schema)
    out["type"] = "object"
    out.setdefault("properties", {})
    out.setdefault("required", [])
    out["additionalProperties"] = False
    return out
