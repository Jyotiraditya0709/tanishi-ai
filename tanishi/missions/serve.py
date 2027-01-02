"""`python -m tanishi.missions run`: the one runner, as launchd starts it (F17's glue over F12, F13, F14, F15, F16).

It runs every runnable mission and recovers after a SIGKILL at any point:

- an **objective** (a mission with F16's `objective_set` event) is driven by F16's `PlanRunner`: the brain writes
  the plan, every task runs through F14's `capabilities.call()` (so `ToolRegistry.execute()` and the Warden), F12's
  intent / act / verify / commit with its lease and fence, and F12's lookup for an unknown outcome. A non-personal
  objective gets the hands of `tanishi.missions.hands`, limited to the origins its own text names.
- any other mission (F12 steps, F13's, F19's started ones) is run by F12's `Runner`, which is kept away from
  objectives.

F13's caps are reserved before every act and every brain call, and a cap that refuses pauses the mission
(`pause_code = 'budget'`). A restart after a crash is not an intervention: only the owner's commands write one.
After a mission ends, F21's `after_mission` hook compiles it, once. While a proof run is open, F26's tick is written.

It keeps running until SIGTERM (launchd's KeepAlive), or with `--until-idle` exits 0 when nothing is runnable.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import sys
import time
from typing import Any

from tanishi.core_state import events, l3
from tanishi.missions import budget, hands
from tanishi.missions.runner import EXIT_UNSAFE_SQLITE, Runner, Step
from tanishi.missions.store import connect, tx

logger = logging.getLogger(__name__)

ACTOR = "l3.f17"
POLL_S = 2.0
PLAN_LIMIT_RETRY_S = 300.0  # a plan limit pauses; try again after this long
TICK_S = 300.0
MAX_UNMET = 8  # research, then the effect, then the deliverable: each is a round of "not met yet, here is what ran"
MAX_PARALLEL = 2
_OBJECTIVES = "SELECT session_id FROM events WHERE kind='objective_set'"
OPEN_WEB = ("web_search", "fetch_webpage")  # replaced, for an objective, by browser_read and http_get on its origins


def plan_brain_chosen() -> bool:
    """TANISHI_PLAN_BRAIN=claude[:model] is the owner's own choice of the Claude plan brain for this runner."""
    return os.environ.get("TANISHI_PLAN_BRAIN", "").strip().split(":", 1)[0] == "claude"


# ---------------------------------------------------------------- objectives


def _objective_runner_class():
    from tanishi.plans import brain as brains
    from tanishi.plans.engine import Outcome, PlanRunner

    class _BudgetStop(brains.PlanLimitReached):
        """A cap refused a brain call: the mission is already paused with pause_code 'budget'."""

    class ObjectiveRunner(PlanRunner):
        """F16's PlanRunner with F13's caps on acts and brain calls, and the step's key where the hands can see it."""

        def __init__(self, registry: Any, **kw: Any) -> None:
            super().__init__(registry, max_parallel=MAX_PARALLEL, **kw)
            self.max_unmet = MAX_UNMET
            self._holds: dict[int, tuple[dict[str, int], float]] = {}
            self._mid: str | None = None

        def _work(self, mid: str) -> int:
            self._mid = mid
            return super()._work(mid)

        # -------------------------------------------- caps (F13)

        def _claim_steps(self, sids: list[int]) -> list[Step]:
            claimed = super()._claim_steps(sids)
            go: list[Step] = []
            for i, step in enumerate(claimed):
                est = step.policy.estimate
                try:
                    budget.refuse_if_over(self.conn, step.mission_id, step.id)
                    hold = budget.reserve(step.mission_id, attempts=1, seconds=est.get("seconds", 0.0),
                                          tokens=est.get("tokens", 0), step_id=step.id, conn=self.conn)
                except budget.BudgetExceeded as exc:
                    for back in claimed[i:]:  # not run: back to ready, and this claim was no attempt
                        with tx(self.conn):
                            self._guard(back, "state='ready', attempt=attempt-1, lease_owner=NULL, lease_until_ms=0",
                                        ("claimed",))
                            self.conn.execute("UPDATE plan_nodes SET state='planned' WHERE goal_id=?", (back.node_id,))
                    self._pause(step.mission_id, "budget", f"a cap stopped a task: {exc}"[:300])
                    return go
                self._holds[step.id] = (hold, time.monotonic())
                go.append(step)
            return go

        def _settle(self, step: Step, out: Outcome) -> None:
            held = self._holds.pop(step.id, None)
            try:
                super()._settle(step, out)
            finally:
                if held:
                    hold, t0 = held
                    try:
                        if out.kind in ("denied", "plan_limit"):
                            budget.release(hold, conn=self.conn)
                        else:
                            budget.settle(hold, attempts=None, seconds=time.monotonic() - t0, conn=self.conn)
                    except (ValueError, KeyError) as exc:
                        logger.warning("budget hold not settled: %s", type(exc).__name__)

        def _ask(self, request: dict[str, Any]) -> dict[str, Any]:
            mid = self._mid
            hold: dict[str, int] = {}
            if mid is not None:
                try:
                    budget.refuse_if_over(self.conn, mid)
                    hold = budget.reserve(mid, brain_calls=1, conn=self.conn)
                except budget.BudgetExceeded as exc:
                    self._pause(mid, "budget", f"a cap stopped a call to the plan brain: {exc}"[:300])
                    raise _BudgetStop(str(exc)) from None
            t0 = time.monotonic()
            ok = False
            try:
                reply = super()._ask(request)
                ok = True
                return reply
            finally:
                if hold:
                    try:
                        if ok:
                            budget.settle(hold, brain_calls=1, conn=self.conn)
                        else:
                            budget.release(hold, conn=self.conn)
                        budget.charge(mid, "seconds", time.monotonic() - t0, conn=self.conn)
                    except (ValueError, KeyError) as exc:
                        logger.warning("brain call not settled: %s", type(exc).__name__)

        def _quarantine(self, step: Step, exc: BaseException) -> None:
            logger.warning("step %s of %s: %s", step.seq, step.mission_id, type(exc).__name__,
                           exc_info=(type(exc), exc, exc.__traceback__))
            super()._quarantine(step, exc)

        # -------------------------------------------- the key the hands see

        async def _act_and_check(self, step: Step, spec: dict[str, Any]) -> Outcome:
            token = hands.CURRENT_KEY.set(step.idem_key)
            try:
                return await super()._act_and_check(step, spec)
            finally:
                hands.CURRENT_KEY.reset(token)

        def _verify_after_lookup(self, step: Step) -> l3.Verification | None:
            token = hands.CURRENT_KEY.set(step.idem_key)
            try:
                return super()._verify_after_lookup(step)
            finally:
                hands.CURRENT_KEY.reset(token)

    return ObjectiveRunner


def _registry_for(obj: dict[str, Any]) -> tuple[Any, hands.Hands | None]:
    from tanishi.runner.__main__ import _build_registry

    registry, _adapters = _build_registry()
    if obj.get("personal", True):
        return registry, None  # a personal objective never gets the non-personal hands (D53)
    text = f"{obj.get('title') or ''}\n{obj.get('detail') or ''}"
    h = hands.Hands(hands.origins_in(text))
    h.register(registry)
    for name in OPEN_WEB:  # the objective's hands reach only its own origins; these would reach the open web
        registry.contracts.pop(name, None)
        registry.tools.pop(name, None)
    return registry, h


# ---------------------------------------------------------------- other missions


class StepRunner(Runner):
    """F12's runner for missions that are not objectives. Objectives are F16's: this one never claims or settles them."""

    _CLAIM = Runner._CLAIM.replace(
        "WHERE m.state IN ('pending', 'running')",
        "WHERE m.state IN ('pending', 'running') AND NOT EXISTS (SELECT 1 FROM events e WHERE e.session_id = m.id "
        "AND e.kind = 'objective_set')")

    def _settle_all(self) -> None:
        for r in self.conn.execute(f"SELECT id FROM missions WHERE state IN ('pending','running') AND id NOT IN "
                                   f"({_OBJECTIVES})").fetchall():
            self._settle(r["id"])

    def _settle(self, mission_id: str) -> None:
        if self.conn.execute(f"SELECT 1 FROM ({_OBJECTIVES}) WHERE session_id=?", (mission_id,)).fetchone():
            return
        super()._settle(mission_id)


# ---------------------------------------------------------------- the loop


class Serve:
    def __init__(self, until_idle: bool = False) -> None:
        self.until_idle = until_idle
        self.stopping = False
        self.current: Any = None
        self.runner_id = f"missions-run-{os.getpid()}"
        self._last_tick = 0.0

    def stop(self, *_: Any) -> None:
        self.stopping = True
        if self.current is not None:
            self.current.stop()

    def _install(self) -> None:
        signal.signal(signal.SIGTERM, self.stop)

    def runnable_objectives(self, conn: Any) -> list[str]:
        cutoff = time.time() - PLAN_LIMIT_RETRY_S
        out = []
        rows = conn.execute(f"SELECT id, state, pause_code, updated_at FROM missions WHERE id IN ({_OBJECTIVES}) "
                            "AND state IN ('pending','running','paused') ORDER BY created_at").fetchall()
        for r in rows:
            if r["state"] in ("pending", "running") or r["pause_code"] == "plan_limit" and _epoch(r["updated_at"]) < cutoff:
                out.append(r["id"])
        return out

    def other_missions(self, conn: Any) -> bool:
        return conn.execute(f"SELECT 1 FROM missions WHERE state IN ('pending','running') AND id NOT IN "
                            f"({_OBJECTIVES}) LIMIT 1").fetchone() is not None

    def drive(self, mid: str) -> int:
        from tanishi.missions.objective import ensure_caps
        from tanishi.plans import store as plans

        conn = connect()
        try:
            obj = plans.load_objective(conn, mid)
            ensure_caps(conn, mid)
        finally:
            conn.close()
        if obj is None:
            return 2
        registry, h = _registry_for(obj)
        runner = _objective_runner_class()(registry)
        self.current = runner
        try:
            code = runner.resume(mid)
        finally:
            self.current = None
            self._install()  # resume() put its own SIGTERM handler in place
            if h is not None:
                h.close()
        return code

    def run_others(self) -> None:
        from tanishi.runner.__main__ import _build_registry

        registry, adapters = _build_registry()
        runner = StepRunner(registry, adapters=adapters, until_idle=True, require_contract=True)
        self.current = runner
        try:
            runner.run()
        finally:
            self.current = None

    def hooks(self, conn: Any) -> None:
        """F21's after_mission, once for every objective or mission that ended; and F26's tick while a run is open."""
        done = {json.loads(r[0]).get("mission_id") for r in
                conn.execute("SELECT payload FROM events WHERE kind='after_mission_hook'")}
        ended = [r[0] for r in conn.execute("SELECT id FROM missions WHERE state IN ('succeeded','failed','cancelled') "
                                            "ORDER BY finished_at")]
        for mid in ended:
            if mid in done:
                continue
            result: dict[str, Any] = {"mission_id": mid}
            try:
                from tanishi.compiler.learn import after_mission
                result["candidates"] = len(after_mission(mid))
                result["ok"] = True
            except Exception as exc:  # noqa: BLE001 - learning must never stop the runner
                result["ok"] = False
                result["error"] = type(exc).__name__
            try:
                events.emit("after_mission_hook", result, actor=ACTOR, session_id=mid)
            except Exception as exc:  # noqa: BLE001
                logger.warning("after_mission marker not written: %s", type(exc).__name__)
        now = time.monotonic()
        if now - self._last_tick >= TICK_S:
            self._last_tick = now
            try:
                from tanishi.proof import harness
                harness.tick(self.runner_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("proof tick not written: %s", type(exc).__name__)

    def run(self) -> int:
        from tanishi.missions.safety import UnsafeSQLite, require_safe_sqlite

        try:
            require_safe_sqlite()
        except UnsafeSQLite as exc:
            print(str(exc), file=sys.stderr)
            return EXIT_UNSAFE_SQLITE
        from tanishi.core_state import db
        db.set_durable(True)
        if plan_brain_chosen():
            os.environ.setdefault("TANISHI_CLAUDE_PLAN", "1")  # choosing the plan brain is the owner's switch for it
        self._install()
        while not self.stopping:
            conn = connect()
            try:
                objectives = self.runnable_objectives(conn)
                others = self.other_missions(conn)
            finally:
                conn.close()
            for mid in objectives:
                if self.stopping:
                    break
                t0 = time.monotonic()
                try:
                    self.drive(mid)
                except Exception as exc:
                    logger.warning("objective %s stopped with %s", mid, type(exc).__name__, exc_info=True)
                if time.monotonic() - t0 < 1.0:
                    _sleep(POLL_S, self)  # it could not move now (lock, lease): do not spin
            if others and not self.stopping:
                self.run_others()
            conn = connect()
            try:
                self.hooks(conn)
            finally:
                conn.close()
            if self.until_idle and not objectives and not others:
                break
            if not objectives:
                _sleep(POLL_S, self)
        return 0


def _sleep(seconds: float, serve: Serve) -> None:
    end = time.monotonic() + seconds
    while not serve.stopping and time.monotonic() < end:
        time.sleep(0.1)


def _epoch(iso: str | None) -> float:
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(iso)).timestamp()
    except ValueError:
        return 0.0


def main(until_idle: bool = False) -> int:
    return Serve(until_idle=until_idle).run()


__all__ = ["Serve", "StepRunner", "main", "plan_brain_chosen"]
