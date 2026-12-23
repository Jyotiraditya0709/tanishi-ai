"""The spend gate for every paid model call Tanishi makes (F01).

Every `messages.create` on a paid client goes through `paid_create()`: a spend check first (the router's `_PRICES`,
the whole request in and `max_tokens` out, so the estimate errs high; a NaN or infinite estimate is refused; with
the guard on the Warden decides, and no answer is a deny), then the call, then its real cost reported to the Warden.
A refused check raises `SpendRefused` and nothing is paid for.

The default chat turn (`TanishiBrain.think()`) uses `spend_check()` and `report_cost()` directly. The other sites
on a chat turn use `paid_create()`: auto-learn after the reply (CLI, API, Telegram), and tools that call the paid
model themselves (spawn_agent, multi_agent_task, screenshot vision, the screen watcher, clipboard summary,
autonomous learning). With the guard off (`TANISHI_GUARD=0`) the Warden is not asked (decision D3), but a
non-finite estimate is still refused.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math

logger = logging.getLogger(__name__)

SPEND_REFUSED = "Paid model call not allowed"


class SpendRefused(RuntimeError):
    """A paid call was not made: its spend check was refused. `reason` is the Warden's (or the router's) reason."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"{SPEND_REFUSED}: {reason}")


def _json_default(value: object) -> str:
    """SDK content blocks in the message history are objects, not JSON; their text form is enough to size them."""
    return repr(value)


async def spend_check(model_id: str, api_kwargs: dict) -> tuple[bool, str]:
    """Before one paid call: estimate its cost from the router's `_PRICES` (the whole request in, `max_tokens` out)
    and ask `router.spend_allowed()`. Off the event loop: the Warden's socket blocks. Never raises: a failure is a
    deny."""
    from tanishi.substrate import router

    try:
        sized = json.dumps({k: api_kwargs.get(k) for k in ("system", "messages", "tools")},
                           default=_json_default, ensure_ascii=False)
        estimate = router.estimate_cost(model_id, sized, output_tokens=int(api_kwargs.get("max_tokens") or 0))
    except (TypeError, ValueError):  # a broken price table is an unknown price, and that is refused
        estimate = math.nan
    try:
        return await asyncio.to_thread(router.spend_allowed, estimate)
    except Exception as e:  # noqa: BLE001 - no answer is not permission
        return False, f"spend check failed ({type(e).__name__}); treated as deny"


async def report_cost(model_id: str, usage: object) -> None:
    """After one paid call: its real cost, `router.call_cost()` of the reply's token counts at `_PRICES`, goes to
    the Warden (`router.report_spend`, a no-op with the guard off). The call is already paid for, so a failure here
    is logged, never raised."""
    from tanishi.substrate import router

    try:
        cost = router.call_cost(model_id, int(usage.input_tokens), int(usage.output_tokens))
        decision = router.RouteDecision(model_id, router.PAID_PROVIDER, "spend gate")
        await asyncio.to_thread(router.report_spend, decision, cost)
    except Exception as e:  # noqa: BLE001 - never lose the reply over its bookkeeping
        logger.warning("could not report the cost of a %s call: %s", model_id, type(e).__name__)


async def paid_create(client: object, **api_kwargs: object) -> object:
    """`client.messages.create(**api_kwargs)` behind the spend gate: checked first, cost reported after.

    Raises `SpendRefused` (and makes no call) when the check is refused; any error from the call itself is raised as
    it is. `api_kwargs` must name the `model`."""
    model_id = api_kwargs.get("model")
    if not isinstance(model_id, str) or not model_id:
        raise SpendRefused("no model named for the paid call")
    allowed, why = await spend_check(model_id, api_kwargs)
    if not allowed:
        raise SpendRefused(why)
    response = await asyncio.to_thread(client.messages.create, **api_kwargs)
    await report_cost(model_id, getattr(response, "usage", None))
    return response
