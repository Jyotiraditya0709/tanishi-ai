"""F19 rule 3: tanishi/initiative/policy.py, the defaults, the frozen dataclass and every refusal in load()."""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from tanishi.initiative.policy import RESOURCES, Policy, PolicyError, load


def write(tmp_path: Path, body: object) -> Path:
    f = tmp_path / "policy.json"
    f.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    return f


def test_defaults() -> None:
    p = Policy()
    assert p.allowed_capabilities == frozenset({"plan", "research"})
    assert p.caps == {}
    assert p.window_hours == 168.0
    assert p.deadline_horizon_hours == 48.0
    assert p.lookback_days == 7.0
    assert p.performance_drop == 0.10
    assert RESOURCES == ("usd", "tokens", "seconds")


def test_policy_is_frozen_and_caps_not_shared() -> None:
    p = Policy()
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.window_hours = 1.0  # type: ignore[misc]
    assert Policy().caps is not p.caps


def test_empty_object_gives_the_defaults(tmp_path: Path) -> None:
    assert load(write(tmp_path, {})) == Policy()


def test_full_file_is_read(tmp_path: Path) -> None:
    p = load(write(tmp_path, {
        "allowed_capabilities": ["files.read", "plan"],
        "budget": {"usd": 2, "tokens": 1000, "seconds": 0, "window_hours": 24},
        "deadline_horizon_hours": 6, "lookback_days": 3, "performance_drop": 0.25}))
    assert p.allowed_capabilities == {"files.read", "plan"}
    assert p.caps == {"usd": 2.0, "tokens": 1000.0, "seconds": 0.0}
    assert all(isinstance(v, float) for v in p.caps.values())
    assert (p.window_hours, p.deadline_horizon_hours, p.lookback_days, p.performance_drop) == (24.0, 6.0, 3.0, 0.25)


def test_missing_caps_stay_uncapped_and_null_is_missing(tmp_path: Path) -> None:
    p = load(write(tmp_path, {"budget": {"usd": 1.5, "tokens": None}, "allowed_capabilities": []}))
    assert p.caps == {"usd": 1.5}
    assert p.allowed_capabilities == frozenset()
    assert load(write(tmp_path, {"budget": None})).caps == {}


def test_unreadable_file_and_bad_json_are_policy_errors(tmp_path: Path) -> None:
    with pytest.raises(PolicyError, match="cannot read policy"):
        load(tmp_path / "missing.json")          # an OSError
    with pytest.raises(PolicyError, match="cannot read policy"):
        load(write(tmp_path, "{not json"))       # a ValueError
    with pytest.raises(PolicyError, match="cannot read policy"):
        load(tmp_path)                           # a directory: an OSError too
    f = tmp_path / "binary.json"
    f.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(PolicyError):
        load(f)                                  # UnicodeDecodeError is a ValueError


@pytest.mark.parametrize("body", ["[]", "3", '"x"', "null"])
def test_top_level_must_be_an_object(tmp_path: Path, body: str) -> None:
    with pytest.raises(PolicyError, match="JSON object"):
        load(write(tmp_path, body))


@pytest.mark.parametrize("allowed", ["plan", 3, {"a": "b"}, [1], ["plan", 2], [None]])
def test_allowed_capabilities_must_be_a_list_of_names(tmp_path: Path, allowed: object) -> None:
    with pytest.raises(PolicyError, match="allowed_capabilities"):
        load(write(tmp_path, {"allowed_capabilities": allowed}))


@pytest.mark.parametrize("budget", [[1], "x", 3])
def test_budget_must_be_an_object(tmp_path: Path, budget: object) -> None:
    with pytest.raises(PolicyError, match="budget must be an object"):
        load(write(tmp_path, {"budget": budget}))


BAD_NUMBERS = ["true", "false", '"5"', "[1]", "{}", "-0.5", "-1", "Infinity", "-Infinity", "NaN"]


@pytest.mark.parametrize("raw", BAD_NUMBERS)
@pytest.mark.parametrize("where", ["usd", "tokens", "seconds", "window_hours", "deadline_horizon_hours",
                                   "lookback_days", "performance_drop"])
def test_every_number_refuses_non_numbers_negatives_and_non_finite(tmp_path: Path, where: str, raw: str) -> None:
    if where in ("usd", "tokens", "seconds", "window_hours"):
        text = '{"budget": {"%s": %s}}' % (where, raw)
    else:
        text = '{"%s": %s}' % (where, raw)
    with pytest.raises(PolicyError, match="finite number"):
        load(write(tmp_path, text))


def test_zero_is_fine_except_for_the_window(tmp_path: Path) -> None:
    p = load(write(tmp_path, {"budget": {"usd": 0, "tokens": 0, "seconds": 0},
                              "deadline_horizon_hours": 0, "lookback_days": 0, "performance_drop": 0}))
    assert p.caps == {"usd": 0.0, "tokens": 0.0, "seconds": 0.0}
    assert (p.deadline_horizon_hours, p.lookback_days, p.performance_drop) == (0.0, 0.0, 0.0)
    with pytest.raises(PolicyError, match="budget.window_hours"):
        load(write(tmp_path, {"budget": {"window_hours": 0}}))
    assert load(write(tmp_path, {"budget": {"window_hours": 0.5}})).window_hours == 0.5
    assert load(write(tmp_path, {"budget": {"window_hours": 1e-9}})).window_hours == 1e-9
    with pytest.raises(PolicyError):
        load(write(tmp_path, {"budget": {"window_hours": 1e-10}}))


def test_error_names_the_field(tmp_path: Path) -> None:
    with pytest.raises(PolicyError, match=r"policy budget\.usd .*-3"):
        load(write(tmp_path, {"budget": {"usd": -3}}))
    with pytest.raises(PolicyError, match="policy lookback_days"):
        load(write(tmp_path, {"lookback_days": -1}))
