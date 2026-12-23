"""The model router: pick a model for one step by need, privacy and cost (node SUB3).

Rules, in order (decision 0020):

1. A personal step stays local while the rule is on (`personal_local_only`, default on; only the bool `False`
   switches it off, so an unset or malformed value never fails open). The local model has no
   tools, so a personal step that needs tools is refused, and so is a personal step when no local model is up.
   It never falls through to the cloud, and it never asks the Warden to spend.
2. Every other step goes to a paid Claude model, the simple or the complex one by size. This replaces
   `LOCAL_FIRST` in `tanishi/config/routing.py`, which sent short prompts to the tool-less local model.
3. A paid model is chosen only on a finite, positive cost estimate from `_PRICES` and, with the guard on (the
   default; `TANISHI_GUARD=0` turns it off, see `tanishi/safety_switch.py`), only after
   `guard.check_spend(estimate)` says allow. On anything else (a NaN or infinite estimate, deny, ask, an error) the
   step falls back to the local model if it needs no tools and one is up, and otherwise waits. It never goes to the
   paid model. With the guard off the Warden is not asked at all.

A refusal raises `RouteRefused`. Every decision, refusals included, is one `model_route` event carrying its reason.
The step text is never logged, since it can be personal. If the event cannot be written, `route()` raises: a decision
that is not in the log does not happen. Model ids come only from `tanishi.config.models`.

`route()` blocks on the Warden's socket when the gate is on. Async callers (the loop, the brain) must use
`aroute()`, which runs it in a thread, as `ToolRegistry.execute()` does for the tool gate. After a paid call, call
`report_spend()` with `call_cost()` of the real token counts; it writes one `model_spend` event.

`_PRICES` is the one price table: the estimate before a call, the cost recorded after it and the brain's default chat
path (`spend_allowed()`) all read it at call time, never a copy taken at import.
"""
from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass

from tanishi import guard, safety_switch
from tanishi.config import models, routing
from tanishi.core_state import events
from tanishi.substrate.state import Step

logger = logging.getLogger(__name__)

# The spend gate uses the same switch as the tool gate (tools/registry.py). None: follow TANISHI_GUARD, read at each
# call (on unless explicitly off). True or False forces it, for tests.
_GUARD_ON: bool | None = None


def guard_on() -> bool:
    """Is the spend gate on for this call? Off only when TANISHI_GUARD explicitly says so (or a test forces it)."""
    return safety_switch.guard_enabled() if _GUARD_ON is None else bool(_GUARD_ON)


EVENT_KIND = "model_route"
SPEND_EVENT_KIND = "model_spend"
LOCAL_PROVIDER = "local"  # served by Ollama; the name avoids looking like a model id
PAID_PROVIDER = "anthropic"

# List prices in USD per million tokens (input, output): the estimate sent to the Warden before a paid call and the
# cost recorded after it. A model missing here is priced as the dearest entry, so the cost errs high. Read at call
# time (see `price()`): no module-level copy, so a corrected table takes effect at once.
_PRICES: dict[str, tuple[float, float]] = {
    models.CLAUDE_SIMPLE: (1.0, 5.0),
    models.CLAUDE_DEFAULT: (3.0, 15.0),
    models.CLAUDE_COMPLEX: (5.0, 25.0),
}
EXPECTED_OUTPUT_TOKENS = 1024  # the reply is not known before the call; this is a typical cap


@dataclass(frozen=True)
class RouteContext:
    """What the router needs to know about a step that `Step` does not carry."""

    needs_tools: bool = False
    personal: bool = False
    local_up: bool = True  # a local model is reachable; probing for it is the caller's job
    personal_local_only: bool = True  # only the bool False switches the rule off; None, 0, "" etc. keep it on
    # Tokens the whole call will send (system prompt, memory, history and the step). None: estimate from the step.
    input_tokens: int | None = None

    def __post_init__(self):
        n = self.input_tokens
        if n is not None and (isinstance(n, bool) or not isinstance(n, int)):
            raise TypeError("input_tokens must be an int or None")
        if n is not None and n < 0:
            raise ValueError("input_tokens must be >= 0")


@dataclass(frozen=True)
class RouteDecision:
    model_id: str
    provider: str
    reason: str


class RouteRefused(RuntimeError):
    """No model may take this step now. `wait` is True if it may succeed later (local back up, cap reset)."""

    def __init__(self, reason: str, wait: bool):
        super().__init__(reason)
        self.reason = reason
        self.wait = wait


def estimate_tokens(text: str) -> int:
    """About four UTF-8 bytes per token. Bytes, not characters: CJK, emoji and accented text cost far more tokens
    per character than ASCII, and a character count would undercount both the size and the spend estimate.
    `surrogatepass` so a lone surrogate counts as its three bytes instead of raising."""
    return max(1, len(text.encode("utf-8", "surrogatepass")) // 4)


def price(model_id: str) -> tuple[float, float]:
    """(USD per million input tokens, USD per million output tokens) for `model_id`, from `_PRICES` as it is now.
    A model not in the table is priced at `max(_PRICES.values())`. The values are not checked here: a NaN or
    infinite price gives a NaN or infinite cost, which `spend_allowed()` and `route()` refuse."""
    found = _PRICES.get(model_id)
    if found is None:
        found = max(_PRICES.values())
    return found


def call_cost(model_id: str, input_tokens: int, output_tokens: int) -> float:
    """USD for a call that used these token counts (the SDK's `usage`), at `_PRICES` for `model_id`."""
    price_in, price_out = price(model_id)
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


def estimate_cost(model_id: str, text: str, input_tokens: int | None = None,
                  output_tokens: int = EXPECTED_OUTPUT_TOKENS) -> float:
    """Estimated USD for one call to a paid model: the input (`input_tokens` if given, else the step text) in,
    `output_tokens` out (default: a typical reply; pass the call's `max_tokens` for an upper bound)."""
    tokens_in = estimate_tokens(text) if input_tokens is None else input_tokens
    return call_cost(model_id, tokens_in, output_tokens)


def estimate_usable(estimate: object) -> bool:
    """A spend estimate may be sent to the Warden only if it is a real, finite number above zero. NaN, infinity, a
    negative or zero amount, a bool or a non-number means the price is unknown, and an unknown price is not free."""
    return (not isinstance(estimate, bool) and isinstance(estimate, int | float) and math.isfinite(estimate)
            and estimate > 0)


def spend_allowed(estimate: float) -> tuple[bool, str]:
    """May a paid call with this estimate go ahead? An unusable estimate (NaN, infinite, <= 0) is refused here, guard
    on or off, without asking the Warden. Otherwise, with the guard on, the Warden decides (`guard.check_spend`; no
    answer is a deny); with the guard off the Warden is not asked."""
    if not estimate_usable(estimate):
        return False, f"cost estimate {estimate!r} is not a finite amount above zero; refused without asking"
    if not guard_on():
        return True, "guard off (TANISHI_GUARD); spend not checked"
    return _ask_spend(float(estimate))


def route(step: Step, context: RouteContext) -> RouteDecision:
    """Pick the model for `step`. Raises `RouteRefused` when it must wait or fail; logs the decision either way."""
    text = step.description
    if not isinstance(text, str):
        raise TypeError("step.description must be a str")
    rule_on = context.personal_local_only is not False  # a privacy rule must not fail open on None or 0
    tokens_in = estimate_tokens(text) if context.input_tokens is None else context.input_tokens
    record: dict = {
        "step_id": step.id,
        "input_tokens": tokens_in,
        "input_tokens_given": context.input_tokens is not None,
        "needs_tools": bool(context.needs_tools),
        "personal": bool(context.personal),
        "local_up": bool(context.local_up),
        "personal_local_only": rule_on,
        "guard_on": guard_on(),
    }

    if context.personal and rule_on:
        if context.needs_tools:
            return _refuse(record, "personal step needs tools but the local model has none; "
                                   "personal steps never go to the cloud", wait=False)
        if not context.local_up:
            return _refuse(record, "personal step and no local model is up; waiting, never the cloud", wait=True)
        return _decide(record, _local("personal step stays on the local model"))

    # The threshold is read per call, not copied at import: autoresearch mutates tanishi/config/routing.py.
    paid = models.CLAUDE_COMPLEX if tokens_in >= routing.COMPLEXITY_THRESHOLD_TOKENS \
        else models.CLAUDE_SIMPLE
    why = "needs tools, so a model with tool support" if context.needs_tools else "not personal, so a cloud model"
    if context.personal:
        why += " (personal rule switched off)"

    try:
        estimate = estimate_cost(paid, text, tokens_in)
    except (TypeError, ValueError):  # a broken price table (not numbers, or empty) is an unknown price
        estimate = math.nan
    if record["guard_on"] or not estimate_usable(estimate):
        allowed, warden_reason = spend_allowed(estimate)
        # A NaN or infinite estimate is logged as its text: the event log stores strict JSON.
        logged = estimate if math.isfinite(estimate) else repr(estimate)
        record["spend"] = {"model_id": paid, "estimate": logged, "allowed": allowed, "reason": warden_reason}
        if not allowed:
            refusal = f"spend not allowed for {paid} ({warden_reason})"
            # A cap resets tomorrow; a price table that gives NaN does not, so that refusal is not a wait.
            wait = estimate_usable(estimate)
            then = "so it waits for the cap" if wait else "so it fails until the price table is fixed"
            if context.needs_tools:
                return _refuse(record, f"{refusal}; the step needs tools and the local model has none, {then}",
                               wait=wait)
            if not context.local_up:
                return _refuse(record, f"{refusal}; no local model is up, {then}", wait=wait)
            return _decide(record, _local(f"{refusal}; falling back to the local model"))

    return _decide(record, RouteDecision(paid, PAID_PROVIDER, why))


async def aroute(step: Step, context: RouteContext) -> RouteDecision:
    """`route()` for async callers: same contract, run in a worker thread so the Warden's blocking socket call
    (up to its timeout) never stalls the event loop. The current task scope is carried into the thread."""
    return await asyncio.to_thread(route, step, context)


def report_spend(decision: RouteDecision, actual_cost: float, step_id: str | None = None) -> guard.Decision | None:
    """After a paid call, tell the Warden what it really cost. Does nothing for a local call or with the gate off.

    Every report is one `model_spend` event (ids and the amount, never step text). The guard client fails closed by
    returning deny, not by raising, so a report the Warden did not take is logged as a warning and the event says
    `recorded: false`: an undercounted day stays visible. A Warden that raises is handled the same way.
    """
    if isinstance(actual_cost, bool) or not isinstance(actual_cost, int | float) or not math.isfinite(actual_cost) \
            or actual_cost < 0:
        raise ValueError("actual_cost must be a finite number >= 0")
    if not guard_on() or decision.provider != PAID_PROVIDER:
        return None
    cost = float(actual_cost)
    try:
        answer = guard.record_spend(cost)
    except Exception as e:  # noqa: BLE001 - the call is already paid for; record the loss, do not lose the result
        answer = guard.Decision("deny", f"warden error ({type(e).__name__}); spend not recorded")
    if not answer.allowed:
        logger.warning("spend report of %.6f USD for %s not recorded by the Warden (%s): the daily total undercounts",
                       cost, decision.model_id, answer.decision)
    task_id, session_id = events.current_task()
    events.emit(SPEND_EVENT_KIND, {"model_id": decision.model_id, "provider": decision.provider, "actual_cost": cost,
                                   "recorded": answer.allowed, "warden": answer.decision, "warden_reason": answer.reason,
                                   "step_id": step_id, "task_id": task_id}, actor="router", session_id=session_id)
    return answer


def _ask_spend(estimate: float) -> tuple[bool, str]:
    """The Warden's answer to one spend check. Only "allow" allows; an error is a deny."""
    try:
        answer = guard.check_spend(estimate)
    except Exception as e:  # noqa: BLE001 - no answer from the Warden is not permission
        return False, f"warden error ({type(e).__name__}); treated as deny"
    return answer.allowed, f"warden said {answer.decision}: {answer.reason}"


def _local(reason: str) -> RouteDecision:
    return RouteDecision(models.OLLAMA_DEFAULT, LOCAL_PROVIDER, reason)


def _decide(record: dict, decision: RouteDecision) -> RouteDecision:
    _log(record, "routed", decision.reason, decision.model_id, decision.provider)
    return decision


def _refuse(record: dict, reason: str, wait: bool) -> RouteDecision:
    _log(record, "wait" if wait else "fail", reason, None, None)
    raise RouteRefused(reason, wait=wait)


def _log(record: dict, outcome: str, reason: str, model_id: str | None, provider: str | None) -> None:
    task_id, session_id = events.current_task()
    payload = {"outcome": outcome, "model_id": model_id, "provider": provider, "reason": reason,
               "task_id": task_id, **record}
    events.emit(EVENT_KIND, payload, actor="router", session_id=session_id)
