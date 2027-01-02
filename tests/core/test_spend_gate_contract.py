"""tanishi.core.spend_gate: the spend gate every paid call passes (F01), tested through its documented interface.

`spend_check()` sizes the whole request (`system`, `messages`, `tools` as JSON) at the router's `_PRICES` with the
call's `max_tokens` out, and asks `router.spend_allowed()`; it never raises. `report_cost()` reports
`router.call_cost()` of the reply's usage and never raises. `paid_create()` refuses (raises `SpendRefused`, no call)
when no model is named or the check is refused, and otherwise calls the client and reports the cost.

The router's seams are replaced per test with monkeypatch; no Warden, network or database is touched.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import types

import pytest

from tanishi.config import models
from tanishi.core import spend_gate
from tanishi.core.spend_gate import (
    SPEND_REFUSED,
    SpendRefused,
    paid_create,
    report_cost,
    spend_check,
)
from tanishi.substrate import router

MODEL = models.CLAUDE_DEFAULT


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def asked(monkeypatch):
    """router.spend_allowed replaced by a recorder that allows; the estimates it saw are in the list."""
    seen: list = []

    def spend_allowed(estimate):
        seen.append(estimate)
        return True, "fake allow"

    monkeypatch.setattr(router, "spend_allowed", spend_allowed)
    return seen


@pytest.fixture
def reported(monkeypatch):
    """router.report_spend replaced by a recorder; (decision, cost) pairs are in the list."""
    seen: list = []
    monkeypatch.setattr(router, "report_spend", lambda decision, cost: seen.append((decision, cost)))
    return seen


def _sized(api_kwargs):
    return json.dumps({k: api_kwargs.get(k) for k in ("system", "messages", "tools")},
                      default=repr, ensure_ascii=False)


# ---------------------------------------------------------------- spend_check


def test_spend_check_estimates_the_whole_request_with_max_tokens_out(asked):
    kwargs = {"model": MODEL, "max_tokens": 700, "system": "be brief",
              "messages": [{"role": "user", "content": "hello there " * 40}], "tools": [{"name": "t"}]}
    allowed, why = _run(spend_check(MODEL, kwargs))
    assert (allowed, why) == (True, "fake allow")
    assert asked == [pytest.approx(router.estimate_cost(MODEL, _sized(kwargs), output_tokens=700), rel=1e-12)]


def test_spend_check_counts_non_ascii_text_as_its_utf8_bytes_not_escapes(asked):
    """The request is sized as the text it is (UTF-8), not as JSON \\u escapes, which are 6 bytes a character."""
    text = "日本語のテキスト" * 30
    kwargs = {"model": MODEL, "max_tokens": 10, "messages": [{"role": "user", "content": text}]}
    _run(spend_check(MODEL, kwargs))
    expected = router.estimate_cost(MODEL, _sized(kwargs), output_tokens=10)
    escaped = router.estimate_cost(MODEL, json.dumps({k: kwargs.get(k) for k in ("system", "messages", "tools")}),
                                   output_tokens=10)
    assert expected != escaped
    assert asked == [pytest.approx(expected, rel=1e-12)]


def test_spend_check_without_max_tokens_counts_no_output(asked):
    kwargs = {"model": MODEL, "messages": [{"role": "user", "content": "x" * 400}]}
    _run(spend_check(MODEL, kwargs))
    assert asked == [pytest.approx(router.estimate_cost(MODEL, _sized(kwargs), output_tokens=0), rel=1e-12)]
    kwargs["max_tokens"] = None
    _run(spend_check(MODEL, kwargs))
    assert asked[1] == pytest.approx(asked[0], rel=1e-12)


def test_spend_check_sizes_sdk_objects_in_the_history_by_their_text_form(asked):
    block = types.SimpleNamespace(type="text", text="an SDK content block")
    kwargs = {"model": MODEL, "max_tokens": 5, "messages": [{"role": "assistant", "content": [block]}]}
    allowed, _ = _run(spend_check(MODEL, kwargs))
    assert allowed is True
    assert asked == [pytest.approx(router.estimate_cost(MODEL, _sized(kwargs), output_tokens=5), rel=1e-12)]


def test_spend_check_passes_the_refusal_through(monkeypatch):
    monkeypatch.setattr(router, "spend_allowed", lambda estimate: (False, "cap reached"))
    assert _run(spend_check(MODEL, {"max_tokens": 1, "messages": []})) == (False, "cap reached")


def test_spend_check_prices_a_table_of_non_numbers_as_nan(monkeypatch, asked):
    """A price that is not a number raises TypeError in the router: an unknown price, sent on as NaN."""
    monkeypatch.setitem(router._PRICES, MODEL, (None, None))
    _run(spend_check(MODEL, {"max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}))
    assert len(asked) == 1 and math.isnan(asked[0])


def test_spend_check_prices_an_empty_table_as_nan(monkeypatch, asked):
    """No entries at all: the unknown model's price, max() of nothing, raises ValueError; sent on as NaN."""
    monkeypatch.setattr(router, "_PRICES", {})
    _run(spend_check("claude-unknown", {"max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}))
    assert len(asked) == 1 and math.isnan(asked[0])


def test_spend_check_with_a_broken_table_is_refused_by_the_real_router(monkeypatch):
    monkeypatch.setattr(router, "_PRICES", {})
    allowed, why = _run(spend_check("claude-unknown", {"max_tokens": 10, "messages": []}))
    assert allowed is False and "nan" in why


def test_spend_check_never_raises_a_failing_check_is_a_deny(monkeypatch):
    def boom(estimate):
        raise RuntimeError("socket gone")

    monkeypatch.setattr(router, "spend_allowed", boom)
    allowed, why = _run(spend_check(MODEL, {"max_tokens": 1, "messages": []}))
    assert allowed is False
    assert why == "spend check failed (RuntimeError); treated as deny"


# ---------------------------------------------------------------- report_cost


def test_report_cost_reports_the_real_cost_as_a_paid_decision(reported):
    usage = types.SimpleNamespace(input_tokens=1234, output_tokens=567)
    assert _run(report_cost(MODEL, usage)) is None
    assert len(reported) == 1
    decision, cost = reported[0]
    assert cost == pytest.approx(router.call_cost(MODEL, 1234, 567), rel=1e-12)
    assert decision.model_id == MODEL and decision.provider == router.PAID_PROVIDER


def test_report_cost_never_raises_and_logs_a_warning(reported, caplog):
    with caplog.at_level(logging.WARNING, logger=spend_gate.__name__):
        assert _run(report_cost(MODEL, None)) is None
    assert reported == []
    assert any("could not report the cost" in r.getMessage() and MODEL in r.getMessage() for r in caplog.records)


def test_report_cost_survives_a_failing_report(monkeypatch, caplog):
    def boom(decision, cost):
        raise OSError("warden down")

    monkeypatch.setattr(router, "report_spend", boom)
    with caplog.at_level(logging.WARNING, logger=spend_gate.__name__):
        _run(report_cost(MODEL, types.SimpleNamespace(input_tokens=1, output_tokens=1)))
    assert any("OSError" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------- paid_create


class _Client:
    def __init__(self):
        self.calls: list = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return types.SimpleNamespace(usage=types.SimpleNamespace(input_tokens=10, output_tokens=20), content=[])


@pytest.mark.parametrize("model", [None, "", 123, ["claude"]])
def test_paid_create_refuses_without_a_model_name_and_makes_no_call(model, asked):
    c = _Client()
    kwargs = {"max_tokens": 5, "messages": []}
    if model is not None:
        kwargs["model"] = model
    with pytest.raises(SpendRefused) as err:
        _run(paid_create(c, **kwargs))
    assert c.calls == [] and asked == []
    assert err.value.reason == "no model named for the paid call"
    assert str(err.value) == f"{SPEND_REFUSED}: no model named for the paid call"


def test_paid_create_refused_check_raises_and_makes_no_call(monkeypatch, reported):
    monkeypatch.setattr(router, "spend_allowed", lambda estimate: (False, "kill switch on"))
    c = _Client()
    with pytest.raises(SpendRefused) as err:
        _run(paid_create(c, model=MODEL, max_tokens=5, messages=[]))
    assert err.value.reason == "kill switch on"
    assert c.calls == [] and reported == []


def test_paid_create_allowed_calls_once_and_reports_the_real_cost(asked, reported):
    c = _Client()
    resp = _run(paid_create(c, model=MODEL, max_tokens=50, messages=[{"role": "user", "content": "hi"}]))
    assert c.calls == [{"model": MODEL, "max_tokens": 50, "messages": [{"role": "user", "content": "hi"}]}]
    assert resp.usage.input_tokens == 10
    assert len(asked) == 1
    assert len(reported) == 1 and reported[0][1] == pytest.approx(router.call_cost(MODEL, 10, 20), rel=1e-12)


def test_spend_refused_is_a_runtime_error_with_its_reason():
    e = SpendRefused("over the cap")
    assert isinstance(e, RuntimeError)
    assert e.reason == "over the cap" and str(e) == f"{SPEND_REFUSED}: over the cap"
