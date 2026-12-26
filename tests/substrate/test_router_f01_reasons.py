"""tanishi.substrate.router (F01): a refusal says why it will or will not pass by waiting, and `call_cost` is exactly
the documented formula, USD per million tokens. The Warden is a stand-in on `guard.check_spend`."""
from __future__ import annotations

import math

import pytest

from tanishi import guard
from tanishi.config import models as M
from tanishi.substrate import router
from tanishi.substrate.state import Step


@pytest.fixture
def warden(monkeypatch):
    answer = {"decision": "deny"}
    monkeypatch.setattr(guard, "check_spend", lambda estimate, actor="tanishi": guard.Decision(answer["decision"],
                                                                                              "fake"))
    monkeypatch.setattr(router, "_GUARD_ON", None)
    monkeypatch.delenv("TANISHI_GUARD", raising=False)
    return answer


def _refusal(context):
    with pytest.raises(router.RouteRefused) as refused:
        router.route(Step(id="f01", description="hi"), context)
    return refused.value


@pytest.mark.parametrize("context", [router.RouteContext(needs_tools=True, local_up=True),
                                     router.RouteContext(needs_tools=False, local_up=False)])
def test_a_denied_spend_waits_for_the_cap_and_says_so(warden, context):
    r = _refusal(context)
    assert r.wait is True
    assert r.reason.endswith("so it waits for the cap")


@pytest.mark.parametrize("context", [router.RouteContext(needs_tools=True, local_up=True),
                                     router.RouteContext(needs_tools=False, local_up=False)])
def test_a_nan_price_does_not_wait_and_says_so(warden, monkeypatch, context):
    for model in list(router._PRICES):
        monkeypatch.setitem(router._PRICES, model, (math.nan, math.nan))
    r = _refusal(context)
    assert r.wait is False
    assert r.reason.endswith("so it fails until the price table is fixed")


def test_call_cost_is_usd_per_million_tokens_exactly():
    p_in, p_out = router._PRICES[M.CLAUDE_DEFAULT]
    assert router.call_cost(M.CLAUDE_DEFAULT, 1_000_000, 0) == p_in
    assert router.call_cost(M.CLAUDE_DEFAULT, 0, 1_000_000) == p_out
    assert router.call_cost(M.CLAUDE_DEFAULT, 2_000_000, 3_000_000) == 2 * p_in + 3 * p_out
