"""The mission loop for F24: ask the plan brain for the next action(s), run them through `capabilities.call()`
(which acts through `ToolRegistry.execute()` and the Warden), feed the results back, and stop.

The brain decides. This loop carries out what the brain asked for, and only that: it never makes up a call, never
runs a second effect, and never runs an effect that came in the same reply as a lookup it would depend on.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import random
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from tanishi import capabilities
from tanishi.brains import claude_plan as cp
from tanishi.core_state import events, l3
from tanishi.speed import prompts
from tanishi.speed.brain import BrainCall, FailedCall, PlanBrain, Usage
from tanishi.speed.pricing import call_cost
from tanishi.speed.workload import RAW_TEXT, Mission, Workload, register_tools
from tanishi.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

MAX_BRAIN_CALLS = 24  # per mission, wasted cheap calls included: a brain that loops is stopped
MAX_STALLS = 2  # replies with no action that do not say done
PLAN_LIMIT_WAITS = (30.0, 120.0, 300.0)  # a plan limit pauses the mission; it is not a failed attempt
CLEAR_AT = 3  # clearing asks for notes (and drops results) once a prompt would hold this many results: the notes
# cost output time on every call, and a short prompt is not worth it
MAX_CALL_RETRIES = 2  # a call that ran and failed (D50: a known failed outcome) is asked again, at most this often


@dataclass
class ToolRec:
    tool: str
    input: dict
    t_start: float
    t_end: float
    ok: bool
    read_only: bool
    model: str


@dataclass
class MissionRun:
    mission: Mission
    calls: list[BrainCall] = field(default_factory=list)
    tools: list[ToolRec] = field(default_factory=list)
    pending: list = field(default_factory=list)  # call() tasks still recording; awaited before the mission ends
    trace: list[dict] = field(default_factory=list)  # what was asked, answered and returned, for --out
    effect_attempted: bool = False
    effect_ok: bool = False
    error: str | None = None
    paused: bool = False

    @property
    def t_first(self) -> float:
        ts = [c.t_start for c in self.calls] + [t.t_start for t in self.tools]
        return min(ts) if ts else 0.0

    @property
    def t_submit_end(self) -> float | None:
        ends = [t.t_end for t in self.tools if not t.read_only]
        return max(ends) if ends else None

    @property
    def t_last(self) -> float:
        ts = [c.t_end for c in self.calls] + [t.t_end for t in self.tools]
        return max(ts) if ts else 0.0

    @property
    def cost_usd(self) -> float:
        return sum(c.cost_usd for c in self.calls)


@dataclass
class Reply:
    actions: list[tuple[str, dict]]
    notes: str
    done: bool
    malformed: bool = False


def parse_reply(structured: dict, offered: set[str]) -> Reply:
    """The brain's structured output as actions, notes and done. An action for a tool that was not offered, and the
    "none" tool, are not actions."""
    raw: Any
    if "actions" in structured:
        raw = structured.get("actions")
    else:
        raw = [structured.get("action")]
    if not isinstance(raw, list):
        return Reply([], "", False, malformed=True)
    actions: list[tuple[str, dict]] = []
    bad = False
    for a in raw:
        if a is None:
            continue
        if not isinstance(a, dict) or not isinstance(a.get("tool"), str) or not isinstance(a.get("input", {}), dict):
            bad = True
            continue
        if a["tool"] == prompts.NONE_TOOL:
            continue
        if a["tool"] not in offered:
            bad = True
            continue
        actions.append((a["tool"], dict(a.get("input") or {})))
    notes = structured.get("notes")
    return Reply(actions, notes if isinstance(notes, str) else "", structured.get("done") is True, malformed=bad)


class Runner:
    def __init__(self, workload: Workload, cfg: prompts.Config, *, brain: PlanBrain | None = None,
                 on_done: Callable[[MissionRun], None] | None = None) -> None:
        self.on_done = on_done  # called as each mission ends, so what was delivered is recorded before the next starts
        self.workload = workload
        self.cfg = cfg
        self.brain = brain or PlanBrain()
        self.registry = ToolRegistry()
        register_tools(self.registry, workload)

    # ------------------------------------------------------------ one brain decision

    def _caps_json(self, m: Mission) -> str:
        offered = [{"tool": n, "description": self.workload.tools[n].description,
                    "args_schema": self.registry.contracts[n].contract.args_schema} for n in m.tools]
        return json.dumps(offered, sort_keys=True)

    async def _ask(self, run: MissionRun, prompt: str, schema: dict, model: str) -> BrainCall | None:
        waits = [*PLAN_LIMIT_WAITS, None]
        retries = 0
        i = 0
        while i < len(waits):
            wait = waits[i]
            i += 1
            try:
                structured, usage, t0, t1 = await self.brain.ask(prompts.SYSTEM, prompt, schema, model=model)
            except FailedCall as f:  # it ran and used tokens: it has a row and a cost like any other call
                run.calls.append(BrainCall(run.mission.id, model, f.t_start, f.t_end, f.usage, None,
                                           call_cost(model, f.usage.input_tokens, f.usage.cache_creation_input_tokens,
                                                     f.usage.cache_read_input_tokens, f.usage.output_tokens),
                                           kept=False, error=str(f.cause)[:200]))
                e = f.cause
                if isinstance(e, cp.PlanLimit):
                    if wait is None:
                        run.paused, run.error = True, f"plan limit: {str(e)[:200]}"
                        return None
                    await asyncio.sleep(wait)
                    continue
                if retries < MAX_CALL_RETRIES:  # it has its row and its cost; the next call is a fresh one
                    retries += 1
                    i -= 1  # a retry does not use up a plan-limit wait
                    continue
                run.error = f"brain error: {str(e)[-300:]}"
                return None
            except cp.PlanLimit as e:
                if wait is None:
                    run.paused, run.error = True, f"plan limit: {str(e)[:200]}"
                    return None
                await asyncio.sleep(wait)
                continue
            except cp.BrainRefused as e:
                if "did not answer" in str(e) and wait is not None:  # `claude auth status` timed out: try again
                    await asyncio.sleep(1.0)
                    continue
                run.error = f"brain refused: {e}"
                return None
            except cp.BrainError as e:
                run.error = f"brain error: {str(e)[-300:]}"
                return None
            call = BrainCall(run.mission.id, model, t0, t1, usage, structured,
                             call_cost(model, usage.input_tokens, usage.cache_creation_input_tokens,
                                       usage.cache_read_input_tokens, usage.output_tokens))
            run.calls.append(call)
            return call
        return None

    def _needs_strong(self, reply: Reply, run: MissionRun) -> bool:
        """A cheap model's reply is kept only when it is a plain lookup, or the end of a mission whose effect is
        done. Anything that would have an effect, or nothing at all, is asked again on the strong model."""
        if reply.malformed:
            return True
        if any(not self.workload.tools[t].read_only for t, _ in reply.actions):
            return True
        if not reply.actions:
            return not (reply.done and run.effect_attempted)
        return reply.done  # a cheap "done" with work still listed means nothing

    async def _decide(self, run: MissionRun, ctx: prompts.MissionContext, schema: dict, caps: str) -> Reply | None:
        prompt = prompts.build_prompt(self.cfg, ctx, caps)
        offered = set(run.mission.tools)
        for model in ([prompts.CHEAP, prompts.STRONG] if self.cfg.routing else [prompts.STRONG]):
            call = await self._ask(run, prompt, schema, model)
            if call is None:
                return None
            reply = parse_reply(call.structured or {}, offered)
            run.trace.append({"model": model, "prompt": prompt, "reply": call.structured,
                              "usage": dataclasses.asdict(call.usage), "t0": call.t_start, "t1": call.t_end})
            if model == prompts.CHEAP and self._needs_strong(reply, run):
                call.kept = False
                # The strong model decides the effect from every result itself, never from a cheaper model's
                # notes, so clearing does not apply to it. It need not write notes.
                prompt = prompts.build_prompt(self.cfg, prompts.MissionContext(ctx.objective, list(ctx.history)), caps)
                schema = prompts.schema_for(self.cfg, list(run.mission.tools), notes=False)
                continue
            return reply
        return None

    # ------------------------------------------------------------ acting

    async def _act(self, run: MissionRun, tool: str, args: dict, model: str) -> prompts.Entry:
        """Run one tool through `capabilities.call()`.

        A read-only tool's text goes to the brain as soon as the server has answered. Its verify step and its record
        (the database writes, which are many when lookups run together) finish in the background, off the path the
        next brain call waits on; `run_mission` awaits them before it ends. A tool with an effect is awaited in full."""
        loop = asyncio.get_running_loop()
        read_only = self.workload.tools[tool].read_only
        got: asyncio.Future[tuple[str, float]] = loop.create_future()

        def give(text: str, at: float) -> None:  # called in the adapter's thread
            loop.call_soon_threadsafe(lambda: got.done() or got.set_result((text, at)))

        token = RAW_TEXT.set(give)
        t0 = time.perf_counter()
        try:
            task = asyncio.ensure_future(capabilities.call(
                self.registry, tool, args, mission_id=run.mission.id, brain=l3.CLAUDE_PLAN, model=model,
                personal=False))
        finally:
            RAW_TEXT.reset(token)
        if read_only:
            await asyncio.wait({task, got}, return_when=asyncio.FIRST_COMPLETED)
            if got.done():
                text, t1 = got.result()
                text = events.redact(text)  # what a tool printed may hold a secret: the brain never sees it
                run.pending.append(task)
                run.tools.append(ToolRec(tool, args, t0, t1, True, True, model))
                run.trace.append({"tool": tool, "input": args, "ok": True, "text": text[:600], "t0": t0, "t1": t1})
                return prompts.Entry(tool, args, text, True)
        res = await task
        t1 = time.perf_counter()
        ok = res.status == l3.CallStatus.OK
        if got.done():
            text, t1 = got.result()
            text = events.redact(text)
        else:
            text = res.output if isinstance(res.output, str) else json.dumps(res.output)
        run.tools.append(ToolRec(tool, args, t0, t1, ok, read_only, model))
        run.trace.append({"tool": tool, "input": args, "ok": ok, "text": text[:600], "status": str(res.status),
                          "failure_kind": res.failure_kind, "t0": t0, "t1": t1})
        return prompts.Entry(tool, args, text, ok)

    async def run_mission(self, m: Mission) -> MissionRun:
        run = MissionRun(m)
        ctx = prompts.MissionContext(m.objective)
        caps = self._caps_json(m)
        stalls = 0
        try:
            with capabilities.mission_scope(m.id):
                while len(run.calls) < MAX_BRAIN_CALLS:
                    schema = prompts.schema_for(self.cfg, list(m.tools),
                                                notes=self.cfg.clearing and len(ctx.entries) >= CLEAR_AT)
                    reply = await self._decide(run, ctx, schema, caps)
                    if reply is None:
                        break
                    model = run.calls[-1].model
                    if reply.notes.strip():
                        if self.cfg.clearing:  # what the prompt held is now in the notes
                            ctx.dropped += len(ctx.entries)
                            ctx.entries.clear()
                        ctx.notes = reply.notes
                    reads = list(dict.fromkeys((t, json.dumps(a, sort_keys=True)) for t, a in reply.actions
                                               if self.workload.tools[t].read_only))
                    effects = [(t, a) for t, a in reply.actions if not self.workload.tools[t].read_only]
                    if reads and effects:
                        effects = []  # an effect is never run in the same breath as lookups it may depend on
                    if not reads and not effects:
                        if reply.done:
                            break
                        stalls += 1
                        if stalls > MAX_STALLS:
                            run.error = "the brain named no action"
                            break
                        continue
                    if reads:
                        todo = [(t, json.loads(a)) for t, a in reads]
                        if self.cfg.parallel:
                            got = await asyncio.gather(*(self._act(run, t, a, model) for t, a in todo))
                        else:
                            got = [await self._act(run, t, a, model) for t, a in todo]
                        ctx.entries.extend(got)
                        ctx.history.extend(got)
                    if effects and not run.effect_attempted:
                        t, a = effects[0]
                        run.effect_attempted = True
                        entry = await self._act(run, t, a, model)
                        run.effect_ok = entry.ok
                        ctx.entries.append(entry)
                        ctx.history.append(entry)
                    if reply.done:
                        break
                    if run.effect_ok and self.cfg.label != "none":
                        break  # a technique arm does not spend a call on hearing "done" after a receipt
        except Exception as e:  # noqa: BLE001 - one mission's failure is its outcome, not the run's
            run.error = f"{type(e).__name__}: {str(e)[:200]}"
            logger.warning("mission %s stopped: %s", m.id, run.error)
        finally:
            if run.pending:  # the records of the lookups that were handed on early
                await asyncio.gather(*run.pending, return_exceptions=True)
        return run

    async def run_all(self, concurrency: int, seed: int) -> list[MissionRun]:
        missions = list(self.workload.missions)
        random.Random(seed).shuffle(missions)
        gate = asyncio.Semaphore(max(1, concurrency))

        async def one(m: Mission) -> MissionRun:
            async with gate:
                run = await self.run_mission(m)
                if self.on_done is not None:
                    await asyncio.to_thread(self.on_done, run)
                return run

        return list(await asyncio.gather(*(one(m) for m in missions)))


def new_call_id() -> str:
    return uuid.uuid4().hex


__all__ = ["MissionRun", "Reply", "Runner", "ToolRec", "Usage", "parse_reply"]
