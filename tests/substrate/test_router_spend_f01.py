"""F01 builder tests: the router's price table is read at call time, and a NaN or infinite estimate never spends."""
import math

import pytest

from tanishi import guard
from tanishi.config import models as M
from tanishi.substrate import router
from tanishi.substrate.state import Step


class Spend:
    """Records every spend check the router makes; answers as told."""

    def __init__(self, answer="allow"):
        self.answer, self.estimates = answer, []

    def __call__(self, estimate, actor="tanishi"):
        self.estimates.append(estimate)
        return guard.Decision(self.answer, "fake")


@pytest.fixture
def spend(monkeypatch):
    s = Spend()
    monkeypatch.setattr(guard, "check_spend", s)
    monkeypatch.setattr(router, "_GUARD_ON", None)
    monkeypatch.delenv("TANISHI_GUARD", raising=False)  # the default: on
    return s


def _set_all_prices(monkeypatch, value):
    for model in list(router._PRICES):
        monkeypatch.setitem(router._PRICES, model, (value, value))


def test_price_and_call_cost_read_the_table_at_call_time(monkeypatch):
    assert router.call_cost(M.CLAUDE_SIMPLE, 1000, 2000) == pytest.approx((1000 * 1.0 + 2000 * 5.0) / 1e6)
    monkeypatch.setitem(router._PRICES, M.CLAUDE_SIMPLE, (2.0, 7.0))
    assert router.price(M.CLAUDE_SIMPLE) == (2.0, 7.0)
    assert router.call_cost(M.CLAUDE_SIMPLE, 1000, 2000) == pytest.approx((1000 * 2.0 + 2000 * 7.0) / 1e6)
    monkeypatch.setitem(router._PRICES, M.CLAUDE_COMPLEX, (50.0, 250.0))
    assert router.price("zz-not-in-the-table") == (50.0, 250.0), "unknown models cost the dearest entry, as it is now"


def test_every_price_is_finite_and_positive():
    assert router._PRICES
    for model, (p_in, p_out) in router._PRICES.items():
        assert math.isfinite(p_in) and p_in > 0 and math.isfinite(p_out) and p_out > 0, model


def test_estimate_cost_takes_an_output_bound():
    assert router.estimate_cost(M.CLAUDE_SIMPLE, "x", 100, output_tokens=4096) == \
        pytest.approx(router.call_cost(M.CLAUDE_SIMPLE, 100, 4096))
    assert router.estimate_cost(M.CLAUDE_SIMPLE, "x", 100) == \
        pytest.approx(router.call_cost(M.CLAUDE_SIMPLE, 100, router.EXPECTED_OUTPUT_TOKENS))


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, 0.0, -1.0, True, None, "0.1", float("nan")])
def test_unusable_estimates(value):
    assert router.estimate_usable(value) is False


@pytest.mark.parametrize("value", [1e-9, 0.01, 3, 1e6])
def test_usable_estimates(value):
    assert router.estimate_usable(value) is True


@pytest.mark.parametrize("bad", [math.nan, math.inf])
def test_spend_allowed_refuses_a_bad_estimate_without_asking(spend, bad):
    allowed, why = router.spend_allowed(bad)
    assert allowed is False and "not a finite amount" in why
    assert spend.estimates == []


def test_spend_allowed_asks_the_warden_when_on_and_not_when_off(spend, monkeypatch):
    assert router.spend_allowed(0.01)[0] is True and spend.estimates == [0.01]
    spend.answer = "deny"
    assert router.spend_allowed(0.02)[0] is False
    spend.answer = "ask"
    assert router.spend_allowed(0.03)[0] is False, "only allow allows"
    monkeypatch.setenv("TANISHI_GUARD", "0")
    assert router.spend_allowed(0.04) == (True, "guard off (TANISHI_GUARD); spend not checked")
    assert spend.estimates == [0.01, 0.02, 0.03]
    assert router.spend_allowed(math.nan)[0] is False, "a NaN estimate is refused with the guard off too"


def test_spend_allowed_treats_a_raising_warden_as_deny(spend, monkeypatch):
    def boom(estimate, actor="tanishi"):
        raise RuntimeError("socket on fire")

    monkeypatch.setattr(guard, "check_spend", boom)
    allowed, why = router.spend_allowed(0.01)
    assert allowed is False and "RuntimeError" in why


@pytest.mark.parametrize("bad", [math.nan, math.inf])
@pytest.mark.parametrize("guard_value", [None, "0"])
def test_route_never_picks_the_paid_model_on_bad_prices(spend, monkeypatch, bad, guard_value):
    if guard_value is not None:
        monkeypatch.setenv("TANISHI_GUARD", guard_value)
    _set_all_prices(monkeypatch, bad)
    step = Step(id="f01", description="Summarise this paragraph.")
    with pytest.raises(router.RouteRefused) as refused:
        router.route(step, router.RouteContext(needs_tools=True, local_up=True))
    assert refused.value.wait is False, "a broken price table does not fix itself by waiting"
    with pytest.raises(router.RouteRefused):
        router.route(step, router.RouteContext(needs_tools=False, local_up=False))
    local = router.route(step, router.RouteContext(needs_tools=False, local_up=True))
    assert local.provider == router.LOCAL_PROVIDER
    assert spend.estimates == [], "a NaN or infinite estimate is never sent to the Warden"


@pytest.mark.parametrize("junk", [None, "cheap", ()])
def test_route_refuses_a_price_table_that_is_not_numbers(spend, monkeypatch, junk):
    for model in list(router._PRICES):
        monkeypatch.setitem(router._PRICES, model, junk)
    with pytest.raises(router.RouteRefused):
        router.route(Step(id="f01", description="hi"), router.RouteContext(needs_tools=True, local_up=False))


def test_route_with_good_prices_and_room_still_pays_for_tools(spend):
    d = router.route(Step(id="f01", description="hi"), router.RouteContext(needs_tools=True, local_up=False))
    assert d.provider == router.PAID_PROVIDER
    assert len(spend.estimates) == 1 and spend.estimates[0] > 0


def test_route_with_the_guard_off_asks_nothing(spend, monkeypatch):
    monkeypatch.setenv("TANISHI_GUARD", "0")
    d = router.route(Step(id="f01", description="hi"), router.RouteContext(needs_tools=True, local_up=False))
    assert d.provider == router.PAID_PROVIDER and spend.estimates == []


def test_report_spend_follows_the_default_switch(monkeypatch):
    recorded = []
    monkeypatch.setattr(guard, "record_spend", lambda cost, actor="tanishi": recorded.append(cost) or
                        guard.Decision("allow", "ok"))
    monkeypatch.setattr(router, "_GUARD_ON", None)
    paid = router.RouteDecision(M.CLAUDE_SIMPLE, router.PAID_PROVIDER, "test")
    monkeypatch.delenv("TANISHI_GUARD", raising=False)
    assert router.report_spend(paid, 0.5).allowed is True
    monkeypatch.setenv("TANISHI_GUARD", "0")
    assert router.report_spend(paid, 0.25) is None
    assert recorded == [0.5]
