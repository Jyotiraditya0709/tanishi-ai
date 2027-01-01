"""
Tanishi's Brain v2 — Now with hands.

The Hybrid LLM Router + Tool Use Engine.

When Tanishi needs to act (search the web, read files, run commands),
Claude returns tool_use blocks. We execute them and feed results back.
This loop continues until Claude has a final text response.
"""

import asyncio
import json
import logging
import os
import re
import threading
import time
import uuid
import warnings
import httpx
import anthropic
from contextvars import ContextVar
from typing import AsyncGenerator, Callable, Optional
from dataclasses import dataclass, field

from tanishi.config import routing as routing_cfg
from tanishi.core import get_config
from tanishi.core.chat_context import saved_facts_context
from tanishi.core_state.events import emit, task_scope
from tanishi.core.personality import get_system_prompt
from tanishi.core.privacy import CloudBlockedError, cloud_block_reason, ensure_cloud_allowed, is_local_model
# F01: the spend gate for every paid call (check before, real cost after), shared with auto-learn and the tools
# that call the paid model themselves.
from tanishi.core.spend_gate import SPEND_REFUSED
from tanishi.core.spend_gate import report_cost as _report_cost
from tanishi.core.spend_gate import spend_check as _spend_check
from tanishi.memory.manager import MemoryManager
from tanishi.tools.registry import ToolRegistry, ToolResult

logger = logging.getLogger(__name__)


def _record(kind: str, payload: dict, session_id: str | None) -> None:
    """Emit an event; a broken log must not break the conversation, which is not an action (decision 0008)."""
    try:
        emit(kind, payload, session_id=session_id)
    except Exception as e:  # noqa: BLE001 - never log the payload: it is the user's own text
        logger.warning("could not record %s event: %s", kind, type(e).__name__)


def _substrate_enabled() -> bool:
    """TANISHI_SUBSTRATE=1 sends think() through the SUB2 loop. Same test as `substrate.loop.enabled()`, read here
    so that with the flag off think() never imports the loop. (The default path does use the router's price table
    and spend check, `tanishi.substrate.router`, before every paid call: F01.)"""
    return os.environ.get("TANISHI_SUBSTRATE", "").strip() == "1"


class NoModelAvailableError(RuntimeError):
    """No model can answer: no API key and no local model reachable, or offline/privacy mode with the local model
    down. The message says which and what to do. Entry points report it as a clear error (the API answers 503),
    never as a crash."""


# How long a turn waits for the user's verdict before it can no longer become a skill.
SKILL_CANDIDATE_TTL_S = 30 * 60

# The turn think() is answering: (the session it started in, the user's message). A ContextVar, so two turns that
# overlap on one shared brain (the API server: one brain, many sessions, a tool turn awaits) each keep their own.
# Without it a slow turn's skill candidate was filed under whichever session was active when the turn ended.
_CURRENT_TURN: ContextVar[tuple[str, str] | None] = ContextVar("tanishi_brain_turn", default=None)


class _ToolOutcomes:
    """The tool registry as the SUB2 loop sees it, noting every tool call that did not succeed.

    The loop lists a tool in `tools_used` whether or not the call worked, so the brain cannot tell from its Result
    that every tool call succeeded (the rule for a skill candidate). Everything else passes straight through to the
    real registry, so the Warden gate in `ToolRegistry.execute()` is the same."""

    def __init__(self, registry):
        self._registry = registry
        self.failed: list[str] = []

    def __getattr__(self, name):
        return getattr(self._registry, name)

    async def execute(self, name, *args, **kwargs):
        try:
            result = await self._registry.execute(name, *args, **kwargs)
        except BaseException:
            self.failed.append(name)
            raise
        if getattr(result, "success", False) is not True:
            self.failed.append(name)
        return result


@dataclass
class Message:
    role: str
    content: str
    timestamp: str = ""
    metadata: dict = field(default_factory=dict)


@dataclass
class BrainResponse:
    content: str
    model_used: str
    tokens_in: int = 0
    tokens_out: int = 0
    cached: bool = False
    tools_used: list[str] = field(default_factory=list)
    canvas_frames: list[dict] = field(default_factory=list)
    error: str = ""  # set when the model call failed and `content` is only an apology
    tools_failed: list[str] = field(default_factory=list)  # the tool calls in this turn that did not succeed

    @property
    def failed(self) -> bool:
        return bool(self.error) or (self.model_used or "").endswith("(error)")


# What a cloud model sees in place of an earlier answer it did not give (`TanishiBrain._history_for_cloud`).
LOCAL_ANSWER_STANDIN = "(An earlier answer, given on this machine, is not shared with the cloud model.)"


CANVAS_BLOCK_RE = re.compile(
    r'<canvas\s+kind="(mermaid|chart|html)"\s*>([\s\S]*?)</canvas>',
    re.IGNORECASE,
)


SENSITIVE_KEYWORDS = [
    "password", "secret", "private", "girlfriend", "boyfriend",
    "salary", "bank", "medical", "health", "ssn", "credit card",
    "affair", "cheat", "personal", "diary", "journal",
]


def classify_sensitivity(text: str) -> str:
    text_lower = text.lower()
    hits = sum(1 for kw in SENSITIVE_KEYWORDS if kw in text_lower)
    if hits >= 2:
        return "high"
    elif hits >= 1:
        return "medium"
    return "low"


def should_use_local(text: str, config=None) -> bool:
    if config and config.privacy_mode:
        return True
    return classify_sensitivity(text) == "high"


class TanishiBrain:
    """
    The central intelligence of Project Tanishi.

    Now with tool use: Claude can decide to search the web,
    read files, run commands, and more.
    """

    def __init__(self, tool_registry: Optional[ToolRegistry] = None):
        self.config = get_config()
        try:
            self.memory_manager = MemoryManager(self.config.db_path)
        except Exception:
            self.memory_manager = None
        self.conversation_history: list[Message] = []
        self.claude_client = None
        self.ollama_available = False
        self.tool_registry = tool_registry or ToolRegistry()
        if tool_registry is None:
            self._register_default_tools()
        self.max_tool_loops = 10
        self._tool_status_callback: Optional[Callable] = None
        self._init_clients()
        if not self.tool_registry.tools:
            warnings.warn(
                "TanishiBrain started with no tools registered; tool-use requests will fail.",
                RuntimeWarning,
                stacklevel=2,
            )

    def set_tool_status_callback(self, callback: Callable):
        """Set callback for tool execution status (for CLI display)."""
        self._tool_status_callback = callback

    def _register_default_tools(self):
        """Provide baseline tools when brain is used standalone."""
        try:
            from tanishi.tools.system_tools import get_system_tools
            wanted = {"get_datetime", "get_system_info"}
            for tool in get_system_tools():
                if tool.name in wanted:
                    self.tool_registry.register(tool)
        except Exception:
            pass

    def _init_clients(self):
        if self.config.anthropic_api_key:
            self.claude_client = anthropic.Anthropic(
                api_key=self.config.anthropic_api_key
            )
        try:
            resp = httpx.get(f"{self.config.ollama_base_url}/api/tags", timeout=0.5)
            self.ollama_available = resp.status_code == 200
        except Exception:
            self.ollama_available = False

    def get_status(self) -> dict:
        tool_count = len(self.tool_registry.tools) if self.tool_registry else 0
        return {
            "claude": "online" if self.claude_client else "no api key",
            "ollama": "online" if self.ollama_available else "offline",
            "default_llm": self.config.default_llm,
            "privacy_mode": self.config.privacy_mode,
            "history_length": len(self.conversation_history),
            "tools": tool_count,
        }

    def _local_model_up(self) -> bool:
        """The local model can be asked: Ollama answers and the configured model really runs here. A cloud-tagged
        Ollama model (`...:cloud`, `...-cloud`) is relayed to ollama.com, so it is a cloud model (D26)."""
        return bool(getattr(self, "ollama_available", False)) and is_local_model(
            getattr(self.config, "ollama_model", ""), getattr(self.config, "ollama_base_url", None))

    async def local_model_reply(self, prompt: str) -> str | None:
        """The local model's reply to one prompt, or None when there is no local model to ask (down, or the
        configured Ollama model is cloud-tagged). For background work on personal memory, such as AutoMemory (D26)."""
        if not self._local_model_up():
            return None
        resp = await self._think_ollama("", [{"role": "user", "content": prompt}])
        return None if resp.failed else resp.content

    def _refuse_cloud_tagged_model(self) -> None:
        """In offline or privacy mode only a model on this machine may answer, and a cloud-tagged one is not."""
        if not is_local_model(self.config.ollama_model, self.config.ollama_base_url):
            raise CloudBlockedError(
                f"{cloud_block_reason(self.config) or 'privacy mode is on'}, and OLLAMA_MODEL "
                f"({self.config.ollama_model or 'unset'}) is an Ollama cloud model, not a local one. "
                "Set OLLAMA_MODEL to a model that runs on this machine."
            )

    def _select_model(self, user_input: str) -> str:
        if self.config.offline_mode:
            if not self.ollama_available:
                raise NoModelAvailableError(
                    "Offline mode is enabled but Ollama is not running. Start Ollama first."
                )
            self._refuse_cloud_tagged_model()
            return "ollama"
        if self.config.privacy_mode:
            if not self.ollama_available:
                raise NoModelAvailableError(
                    "Privacy mode is on but Ollama is not running. Start Ollama, or turn privacy mode off."
                )
            self._refuse_cloud_tagged_model()
            return "ollama"
        if self._needs_realtime_tools(user_input) and self.claude_client:
            return "claude"
        if should_use_local(user_input, self.config) and self.ollama_available:
            return "ollama"
        if (
            routing_cfg.LOCAL_FIRST
            and self.ollama_available
            and self._approx_prompt_tokens(user_input) < routing_cfg.COMPLEXITY_THRESHOLD_TOKENS
        ):
            return "ollama"
        if self.config.default_llm == "ollama" and self.ollama_available:
            return "ollama"
        if self.config.default_llm == "claude" and self.claude_client:
            return "claude"
        if self.config.default_llm == "auto":
            if len(user_input) > 200 or "?" in user_input:
                if self.claude_client:
                    return "claude"
            if self.ollama_available:
                return "ollama"
        if self.claude_client:
            return "claude"
        if self.ollama_available:
            return "ollama"
        raise NoModelAvailableError(
            "No model is available: no Anthropic API key is set (ANTHROPIC_API_KEY) and the local model "
            f"(Ollama at {self.config.ollama_base_url}) is not reachable. Set the key or start Ollama."
        )

    @staticmethod
    def _approx_prompt_tokens(text: str) -> int:
        return max(1, len(text) // 4)

    @staticmethod
    def _needs_realtime_tools(user_input: str) -> bool:
        patterns = (
            r"\b(time|clock|date|today|now|current)\b",
            r"\b(cpu|ram|memory|battery|disk|system|process)\b",
            r"\b(weather|temperature)\b",
        )
        text = user_input.lower()
        return any(re.search(pattern, text) for pattern in patterns)

    def _claude_model_for_input(self, user_input: str) -> str:
        if self._approx_prompt_tokens(user_input) >= routing_cfg.COMPLEXITY_THRESHOLD_TOKENS:
            return routing_cfg.COMPLEX_QUERY_MODEL
        return routing_cfg.SIMPLE_QUERY_MODEL

    def _build_messages(self, user_input: str, for_cloud: bool = False) -> list[dict]:
        """The history and this message. `for_cloud`: the history a cloud model may see (`_history_for_cloud`)."""
        messages = []
        max_history = self.config.max_conversation_history
        for msg in self.conversation_history[-max_history:]:
            if msg.role in ("user", "assistant"):
                content = self._history_for_cloud(msg) if for_cloud else msg.content
                messages.append({"role": msg.role, "content": content})
        messages.append({"role": "user", "content": user_input})
        return messages

    @staticmethod
    def _history_for_cloud(msg: Message) -> str:
        """What a cloud model may see of one earlier message (D24, D26). The user's own words, and answers a cloud
        model gave, as they are. An answer from any other model (the local one, or one not recorded) may quote the
        saved facts, core memory or dream memories only the local model is given, so a cloud model sees a stand-in."""
        if msg.role != "assistant":
            return msg.content
        model_used = str((msg.metadata or {}).get("model_used") or "")
        if model_used.startswith("claude") and "(error)" not in model_used:
            return msg.content
        return LOCAL_ANSWER_STANDIN

    async def think(
        self,
        user_input: str,
        mood: str = "casual",
        style: str = "",
        extra_context: str = "",
    ) -> BrainResponse:
        """
        Process a thought with full tool use support.

        The agentic loop:
        1. Send message + tools to Claude
        2. If Claude returns tool_use -> execute tool -> send result back
        3. Repeat until Claude returns a text response

        The task is recorded in the Core State event log: task_start before, task_end after,
        even when it fails. Both carry one task_id, and tool events inside the task carry it too.
        """
        task_id = uuid.uuid4().hex
        session_id = getattr(self, "_active_session_id", None)
        session_id = session_id if isinstance(session_id, str) else None
        _record("task_start", {"task_id": task_id, "input": user_input, "mood": mood}, session_id)
        self._settle_skill_candidate(user_input)
        turn_token = _CURRENT_TURN.set((self._skill_session_key(), user_input))
        response: BrainResponse | None = None
        error = ""
        try:
            with task_scope(task_id, session_id):
                if _substrate_enabled():
                    response = await self._think_substrate(user_input, mood, style, extra_context)
                else:
                    response = await self._think(user_input, mood, style, extra_context)
            return response
        except BaseException as e:
            error = f"{type(e).__name__}: {e}"
            raise
        finally:
            _CURRENT_TURN.reset(turn_token)
            # _think turns some model errors into a normal-looking reply; those are failures too.
            if response is not None and response.failed and not error:
                error = response.error or f"model call failed ({response.model_used})"
            _record("task_end", {
                "task_id": task_id,
                "success": response is not None and not response.failed,
                "model_used": response.model_used if response else None,
                "tools_used": list(response.tools_used) if response else [],
                "error": error,
            }, session_id)

    async def _think(self, user_input: str, mood: str, style: str, extra_context: str) -> BrainResponse:
        model = self._select_model(user_input)
        facts_block = self._saved_facts(user_input)
        if facts_block and model == "claude" and self._saved_facts_keep_turn_local(user_input):
            model = "ollama"
        # D24, D26: saved facts, core memory and dream memories are personal, so they go only into a prompt for a
        # model on this machine. A cloud-tagged Ollama model is not one.
        personal = model == "ollama" and self._local_model_up()
        system_prompt = self._system_prompt(user_input, mood, style, extra_context,
                                            saved_facts=facts_block if personal else "", personal=personal)
        messages = self._build_messages(user_input, for_cloud=not personal)

        if model == "claude":
            response = await self._think_claude_with_tools(
                system_prompt, messages, user_input=user_input
            )
        else:
            response = await self._think_ollama(system_prompt, messages)

        self.conversation_history.append(Message(role="user", content=user_input))
        self.conversation_history.append(Message(role="assistant", content=response.content,
                                                 metadata={"model_used": response.model_used}))

        if self._response_ok_for_skill_learning(response):
            self._schedule_skill_extraction(response)

        return response

    def _saved_facts(self, user_input: str) -> str:
        """The facts saved with /remember that bear on this message, as a prompt block ("" when none).

        Personal data (D24): only a prompt for the local model may carry it (`_system_prompt(saved_facts=...)`)."""
        block = saved_facts_context(getattr(self, "memory_manager", None), user_input)
        # F20: memories in the marked store (known, believed, inferred, unknown), one retrieval interface for chat too.
        from tanishi.memory.store import chat_context

        stored = chat_context(user_input)
        return "\n\n".join(b for b in (block, stored) if b)

    def _saved_facts_keep_turn_local(self, user_input: str) -> bool:
        """A turn routed to the cloud whose message bears on saved facts goes to the local model instead, when it is
        up: the facts can only be offered there (D24), and without them the model would guess. A turn that needs the
        live tools (time, system, weather) stays on the model that has tools, and gets no saved facts."""
        if not self._local_model_up():
            return False
        return not (self._needs_realtime_tools(user_input) and getattr(self, "claude_client", None))

    def _system_prompt(self, user_input: str, mood: str, style: str, extra_context: str,
                       saved_facts: str = "", personal: bool = False) -> str:
        """The persona with matching skills; for a local model also the core memory and dream-cycle memories. Both
        think paths build it here.

        `personal` is True only when the prompt is for a model on this machine. Personal memory (core memory, the
        dream-cycle memories and `saved_facts`, from `_saved_facts`) goes into that prompt only (D24, D26); for any
        other model the core memory block is taken out of `extra_context` too, if a caller put it there."""
        skill_block = ""
        try:
            from tanishi.skills.skill_store import find_matching_skills, format_skills_for_context

            matches = find_matching_skills(user_input, top_k=3)
            if matches:
                skill_block = format_skills_for_context(matches)
                print(f"[skills] found {len(matches)} matching skill(s) for this query")
        except Exception:
            pass

        merged_extra = self._without_core_memory(extra_context or "").strip()
        if personal:
            core_block = self._core_memory_block()
            if core_block:
                merged_extra = (core_block + "\n\n" + merged_extra).strip() if merged_extra else core_block
        # F07: the facts the user saved that bear on this message. Without them the model invents an answer.
        facts_block = (saved_facts or "").strip() if personal else ""
        if facts_block:
            merged_extra = (merged_extra + "\n\n" + facts_block).strip() if merged_extra else facts_block
        if skill_block:
            merged_extra = (
                (merged_extra + "\n\n" + skill_block).strip() if merged_extra else skill_block
            )

        try:
            from tanishi.memory.dream import DreamCycle

            dream_ctx = ""
            if personal:
                dream = DreamCycle(self.memory_manager, self.config)
                dream_ctx = dream.get_dream_context(max_tokens=500)
            if dream_ctx:
                n_mem = sum(1 for ln in dream_ctx.splitlines() if ln.strip().startswith("- "))
                print(f"[dream] injected {n_mem} memories into context")
                merged_extra = (
                    (dream_ctx + "\n\n" + merged_extra).strip() if merged_extra else dream_ctx
                )
        except Exception:
            pass

        return get_system_prompt(
            current_mode=mood,
            style=style,
            extra_context=merged_extra,
        )

    def _core_memory_block(self) -> str:
        """Core memory as a prompt block ("" when there is none or it cannot be read). Personal: local prompts only."""
        memory = getattr(self, "memory_manager", None)
        if memory is None:
            return ""
        try:
            return (memory.build_core_context() or "").strip()
        except Exception as e:  # noqa: BLE001 - never log what it holds
            logger.warning("could not read core memory: %s", type(e).__name__)
            return ""

    def _without_core_memory(self, extra_context: str) -> str:
        """`extra_context` with the core memory block removed. Callers used to put it there for every model; the
        brain now adds it itself, only to prompts for a local model."""
        block = self._core_memory_block()
        if block and block in extra_context:
            extra_context = extra_context.replace(block, "")
        return extra_context

    async def _think_substrate(self, user_input: str, mood: str, style: str, extra_context: str) -> BrainResponse:
        """The SUB2 reasoning loop, used instead of `_think` when TANISHI_SUBSTRATE=1.

        A loop that cannot be built (a bad or missing program file, a broken substrate import) runs nothing, so this
        call falls back to `_think` and writes a `loop_fallback` event with the reason. A loop that was built never
        falls back, since it may already have acted: whatever it ends with is the reply."""
        session_id = getattr(self, "_active_session_id", None)
        session_id = session_id if isinstance(session_id, str) else None
        system_prompt = self._system_prompt(user_input, mood, style, extra_context)
        # D24, D26: personal memory (saved facts, core memory, dream memories) goes only into the prompt a model on
        # this machine gets; a cloud step never sees it.
        local_up = self._local_model_up()
        generate_kwargs = {}
        if local_up:
            generate_kwargs["local_system_prompt"] = self._system_prompt(
                user_input, mood, style, extra_context, saved_facts=self._saved_facts(user_input), personal=True)
        tools = _ToolOutcomes(self.tool_registry)
        recent = self.conversation_history[-self.config.max_conversation_history:]
        # Any step may go to the cloud, so the history is the one a cloud model may see.
        history = "\n".join(f"{m.role}: {self._history_for_cloud(m)}" for m in recent
                             if m.role in ("user", "assistant"))
        personal = bool(cloud_block_reason(self.config)) or classify_sensitivity(user_input) == "high"
        try:
            from tanishi.substrate import loop as substrate_loop
            from tanishi.substrate import router

            cognitive = substrate_loop.CognitiveLoop(
                router, self.memory_manager, tools,
                substrate_loop.StepBudget(max_steps=self.max_tool_loops),
                generate=self._substrate_generate(system_prompt, **generate_kwargs),
                context=f"Conversation so far:\n{history}" if history else "",
                personal=personal, local_up=local_up,
            )
        except Exception as e:  # noqa: BLE001 - nothing ran yet, so the legacy path can take this call
            _record("loop_fallback", {"reason": f"{type(e).__name__}: {e}"[:300]}, session_id)
            return await self._think(user_input, mood, style, extra_context)
        try:
            result = await cognitive.run(user_input)
        except Exception as e:  # noqa: BLE001 - run() reports its own failures; this is a last guard
            result = substrate_loop.Result(content="I stopped before finishing (internal_error).", success=False,
                                           stop_reason=substrate_loop.STOP_INTERNAL, steps=0,
                                           detail=type(e).__name__)
        error = ""
        if not result.success:
            error = f"loop stopped: {result.stop_reason}" + (f" ({result.detail})" if result.detail else "")
        response = BrainResponse(content=result.content, model_used=f"substrate ({result.model_used or 'none'})",
                                 tools_used=list(result.tools_used), error=error, tools_failed=list(tools.failed))
        self.conversation_history.append(Message(role="user", content=user_input))
        self.conversation_history.append(Message(role="assistant", content=response.content,
                                                 metadata={"model_used": response.model_used}))
        if result.success and self._response_ok_for_skill_learning(response):
            self._schedule_skill_extraction(response)
        return response

    def _substrate_generate(self, system_prompt: str, local_system_prompt: str | None = None) -> Callable:
        """`generate(decision, prompt)` for the loop: the routed model, with the persona as the system prompt.

        `local_system_prompt`, when given, is the prompt for the local model only: it carries the saved facts, which
        never go to a cloud model (D24)."""
        from tanishi.substrate import router

        local_prompt = system_prompt if local_system_prompt is None else local_system_prompt

        async def generate(decision, prompt: str) -> str:
            if decision.provider == router.LOCAL_PROVIDER:
                resp = await self._think_ollama(local_prompt, [{"role": "user", "content": prompt}])
                if resp.failed:
                    raise RuntimeError(resp.error or "local model failed")
                return resp.content
            ensure_cloud_allowed(self.config)
            client = getattr(self, "claude_client", None)
            if client is None:
                raise RuntimeError("no Claude client configured")
            resp = await asyncio.to_thread(
                client.messages.create, model=decision.model_id, max_tokens=4096, system=system_prompt,
                messages=[{"role": "user", "content": prompt}],
            )
            try:  # the real cost: the reply's token counts at the router's prices
                cost = router.call_cost(decision.model_id, int(resp.usage.input_tokens),
                                        int(resp.usage.output_tokens))
                await asyncio.to_thread(router.report_spend, decision, cost)
            except Exception as e:  # noqa: BLE001 - the call is already paid; reporting must not lose the reply
                logger.warning("could not report spend: %s", type(e).__name__)
            return "\n".join(b.text for b in resp.content if hasattr(b, "text"))

        return generate

    @staticmethod
    def _response_ok_for_skill_learning(response: BrainResponse) -> bool:
        text = (response.content or "").strip()
        if not text:
            return False
        mu = response.model_used or ""
        if mu.startswith("claude (error)") or mu.startswith("ollama (error)"):
            return False
        return True

    def _skill_session_key(self) -> str:
        session_id = getattr(self, "_active_session_id", None)
        return session_id if isinstance(session_id, str) else ""

    def _current_turn(self) -> tuple[str, str | None]:
        """(session key, user message) of the turn being answered: as think() saw them when the turn started.
        Outside think() (a direct call), the active session and no message."""
        turn = _CURRENT_TURN.get()
        if turn is None:
            return self._skill_session_key(), None
        return turn

    def _schedule_skill_extraction(self, response: BrainResponse) -> None:
        """Hold this turn as a skill candidate. It becomes a skill only if the user's next message in this session
        says it was right (`_settle_skill_candidate`); a correction, a new request, or nothing at all drops it.

        Only a turn that did something can be a candidate: it used tools that qualify (`should_extract_skill`) and
        every one of its tool calls succeeded. Only this turn is kept (its request and its reply), so nothing said
        earlier in the session, a wrong answer included, can end up in the skill."""
        from tanishi.skills.skill_extractor import should_extract_skill

        candidates: dict = self.__dict__.setdefault("_skill_candidates", {})
        # The session the turn started in, not the one active now: on a shared brain another session may have
        # switched in while this turn waited on its tools.
        key, user_input = self._current_turn()
        candidates.pop(key, None)  # a newer turn replaces an older one: the verdict that follows is about this one
        tools_used = list(response.tools_used or [])
        if response.failed or getattr(response, "tools_failed", None) or not (response.content or "").strip():
            return
        if user_input is None:
            history = self.conversation_history
            if len(history) < 2 or history[-1].role != "assistant" or history[-2].role != "user":
                return
            user_input = history[-2].content
        turn = [{"role": "user", "content": user_input},
                {"role": "assistant", "content": response.content}]
        if not should_extract_skill(turn, tools_used):
            return
        candidates[key] = {"turn": turn, "tools": tools_used, "at": time.monotonic()}

    def _settle_skill_candidate(self, user_input: str) -> None:
        """Called with each new user message, before it is answered: the verdict on the turn held as a candidate."""
        candidates = self.__dict__.get("_skill_candidates")
        if not candidates:
            return
        candidate = candidates.pop(self._skill_session_key(), None)
        if candidate is None or time.monotonic() - candidate["at"] > SKILL_CANDIDATE_TTL_S:
            return
        from tanishi.skills.skill_feedback import CONFIRMED, verdict

        said = verdict(user_input)
        session_id = self._skill_session_key() or None
        _record("skill_feedback", {"verdict": said, "tools": list(candidate["tools"])}, session_id)
        if said == CONFIRMED:
            self._learn_skill(candidate["turn"], candidate["tools"])

    @staticmethod
    def _learn_skill(turn: list[dict], tools_used: list[str]) -> None:
        """Distil a confirmed turn into a skill, in the background (extraction asks the local model)."""
        turn = [dict(m) for m in turn]
        tools_used = list(tools_used)

        def run() -> None:
            try:
                from tanishi.skills.skill_extractor import extract_skill
                from tanishi.skills.skill_store import save_skill

                extracted = extract_skill(turn, tools_used)
                if extracted:
                    save_skill(extracted)
                    print(f"[skills] extracted new skill: '{extracted.get('title', '')}'")
            except Exception as e:  # noqa: BLE001 - learning is optional; never break chat for it
                logger.warning("skill extraction failed: %s", type(e).__name__)

        threading.Thread(target=run, daemon=True).start()

    async def _think_claude_with_tools(
        self, system_prompt: str, messages: list[dict], user_input: str
    ) -> BrainResponse:
        """Claude with full agentic tool use loop."""
        ensure_cloud_allowed(self.config)
        tools = self.tool_registry.get_claude_tools()
        total_in = 0
        total_out = 0
        tools_used = []
        tools_failed: list[str] = []
        canvas_frames: list[dict] = []
        claude_model = self._claude_model_for_input(user_input)

        try:
            for loop_count in range(self.max_tool_loops):
                api_kwargs = {
                    "model": claude_model,
                    "max_tokens": 4096,
                    "system": system_prompt,
                    "messages": messages,
                }
                if tools:
                    api_kwargs["tools"] = tools

                # F01: no paid call without a spend check first (cap, kill switch, a sane estimate).
                allowed, why = await _spend_check(claude_model, api_kwargs)
                if not allowed:
                    return BrainResponse(
                        content=f"I can't use the paid model right now: {why}.",
                        model_used=f"claude ({claude_model})",
                        tokens_in=total_in,
                        tokens_out=total_out,
                        tools_used=tools_used,
                        canvas_frames=canvas_frames,
                        error=f"{SPEND_REFUSED}: {why}",
                    )

                response = await asyncio.to_thread(
                    self.claude_client.messages.create, **api_kwargs
                )
                await _report_cost(claude_model, response.usage)
                total_in += response.usage.input_tokens
                total_out += response.usage.output_tokens

                if response.stop_reason == "tool_use":
                    assistant_content = response.content
                    tool_results = []

                    for block in response.content:
                        if block.type == "tool_use":
                            tool_name = block.name
                            tool_input = block.input
                            tool_use_id = block.id

                            if self._tool_status_callback:
                                self._tool_status_callback("using", tool_name, tool_input)

                            result = await self.tool_registry.execute(tool_name, tool_input)
                            tools_used.append(tool_name)
                            if not result.success:
                                tools_failed.append(tool_name)

                            if self._tool_status_callback:
                                self._tool_status_callback(
                                    "done", tool_name,
                                    {"success": result.success, "ms": result.execution_time_ms}
                                )

                            tool_result_content = result.output if result.success else f"Error: {result.error}"
                            if result.success and tool_name == "emit_canvas":
                                try:
                                    canvas_obj = json.loads(result.output)
                                    if (
                                        isinstance(canvas_obj, dict)
                                        and canvas_obj.get("type") == "canvas"
                                        and canvas_obj.get("kind") in {"mermaid", "chart", "html"}
                                        and isinstance(canvas_obj.get("payload"), str)
                                    ):
                                        canvas_frames.append(canvas_obj)
                                        tool_result_content = "Canvas emitted."
                                except Exception:
                                    pass

                            tool_results.append({
                                "type": "tool_result",
                                "tool_use_id": tool_use_id,
                                "content": tool_result_content,
                            })

                    messages.append({"role": "assistant", "content": assistant_content})
                    messages.append({"role": "user", "content": tool_results})

                else:
                    # Final text response
                    text_parts = []
                    for block in response.content:
                        if hasattr(block, "text"):
                            text_parts.append(block.text)

                    final_text = "\n".join(text_parts) or "I thought about it... and got nothing."

                    return BrainResponse(
                        content=final_text,
                        model_used=f"claude ({claude_model})",
                        tokens_in=total_in,
                        tokens_out=total_out,
                        tools_used=tools_used,
                        canvas_frames=canvas_frames,
                        tools_failed=tools_failed,
                    )

            return BrainResponse(
                content="Hit my tool loop limit. Let me just answer directly.",
                model_used=f"claude ({claude_model})",
                tokens_in=total_in,
                tokens_out=total_out,
                tools_used=tools_used,
                canvas_frames=canvas_frames,
                tools_failed=tools_failed,
            )

        except anthropic.APIError as e:
            return BrainResponse(
                content=f"*sighs* Claude's having a moment. Error: {e.message}",
                model_used="claude (error)",
                error=f"{type(e).__name__}: {e.message}",
            )

    async def _think_ollama(self, system_prompt: str, messages: list[dict]) -> BrainResponse:
        try:
            ollama_messages = [{"role": "system", "content": system_prompt}] + messages
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.post(
                    f"{self.config.ollama_base_url}/api/chat",
                    json={
                        "model": self.config.ollama_model,
                        "messages": ollama_messages,
                        "stream": False,
                    },
                )
                data = response.json()
                return BrainResponse(
                    content=data.get("message", {}).get("content", "...I got nothing."),
                    model_used=f"ollama ({self.config.ollama_model})",
                    tokens_in=data.get("prompt_eval_count", 0),
                    tokens_out=data.get("eval_count", 0),
                )
        except Exception as e:
            return BrainResponse(
                content=f"Local brain is offline. Error: {str(e)}",
                model_used="ollama (error)",
                error=f"{type(e).__name__}: {e}",
            )

    async def stream_think(
        self, user_input: str, mood: str = "casual", extra_context: str = ""
    ) -> AsyncGenerator[dict, None]:
        response = await self.think(user_input, mood=mood, extra_context=extra_context)
        clean_text, canvases = self._extract_canvas_blocks(response.content or "")
        all_canvases = list(response.canvas_frames or []) + canvases
        if clean_text:
            chunk_size = 500
            for i in range(0, len(clean_text), chunk_size):
                yield {"type": "chunk", "text": clean_text[i : i + chunk_size]}
        for canvas in all_canvases:
            yield canvas
        yield {"type": "end"}

    @staticmethod
    def _extract_canvas_blocks(text: str) -> tuple[str, list[dict]]:
        canvases: list[dict] = []
        cleaned = text
        for match in CANVAS_BLOCK_RE.finditer(text or ""):
            kind = (match.group(1) or "").strip().lower()
            payload = (match.group(2) or "").strip()
            if kind and payload:
                canvases.append({"type": "canvas", "kind": kind, "payload": payload})
        cleaned = CANVAS_BLOCK_RE.sub("", cleaned)
        # Collapse extra blank lines after removing canvas tags.
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
        return cleaned, canvases

    def clear_history(self):
        self.conversation_history.clear()

    def load_session_history(self, session_id: str, max_turns: int = 30) -> int:
        """Load recent messages for session_id from SQLite into conversation_history."""
        import sys

        try:
            if not self.memory_manager:
                return 0
            cap = min(self.config.max_conversation_history, max_turns)
            rows = self.memory_manager.get_session_history(session_id, limit=cap)
            loaded: list[Message] = []
            for row in rows:
                role = row.get("role")
                if role not in ("user", "assistant"):
                    continue
                loaded.append(
                    Message(
                        role=role,
                        content=row.get("content") or "",
                        timestamp=row.get("timestamp") or "",
                        metadata={"model_used": row.get("model_used") or ""},
                    )
                )
            self.conversation_history = loaded[-cap:]
            return len(self.conversation_history)
        except Exception as exc:
            print(f"[brain] load_session_history failed: {exc}", file=sys.stderr)
            return 0

    def switch_session(self, session_id: str, max_turns: int = 30) -> int:
        """Switch in-RAM history to session_id (reload from SQLite when session changes)."""
        if getattr(self, "_active_session_id", None) == session_id:
            return len(self.conversation_history)
        self.conversation_history.clear()
        self._active_session_id = session_id
        return self.load_session_history(session_id, max_turns=max_turns)

    def get_history_summary(self) -> str:
        if not self.conversation_history:
            return "No conversation history yet."
        return f"{len(self.conversation_history)} messages in this session."
