"""F07 strengthener (rule 3): definitions that only run when a module is imported.

A changed default, decorator or annotation on a `def` line executes once, at import, so a test that imports the module
at the top of its file never runs that line itself. These tests run the source of tanishi.core.brain and
tanishi.core.chat_context again, into a fresh namespace and inside the test, and check the definitions it makes. The
modules the rest of the suite uses are not touched."""
from __future__ import annotations

import importlib
import inspect
import runpy
import typing

brain = importlib.import_module("tanishi.core.brain")
chat_context = importlib.import_module("tanishi.core.chat_context")
manager = importlib.import_module("tanishi.memory.manager")


def _fresh(module) -> dict:
    return runpy.run_path(module.__file__, run_name="f07_fresh_copy_of_" + module.__name__.replace(".", "_"))


def test_brain_definitions_made_at_import():
    ns = _fresh(brain)
    cls = ns["TanishiBrain"]
    assert cls is not brain.TanishiBrain
    assert inspect.signature(cls._build_messages).parameters["for_cloud"].default is False
    for name in ("_learn_skill", "_history_for_cloud", "_response_ok_for_skill_learning", "_needs_realtime_tools"):
        assert isinstance(inspect.getattr_static(cls, name), staticmethod), name
    assert ns["SKILL_CANDIDATE_TTL_S"] == 1800


def test_a_fresh_brain_builds_messages_from_the_history_as_it_is():
    cls = _fresh(brain)["TanishiBrain"]
    obj = cls.__new__(cls)
    obj.config = type("C", (), {"max_conversation_history": 5})()
    obj.conversation_history = [
        brain.Message("user", "q"),
        brain.Message("assistant", "local answer", metadata={"model_used": "ollama"}),
    ]
    assert [m["content"] for m in obj._build_messages("next")] == ["q", "local answer", "next"]


def test_chat_context_annotations_resolve_in_a_fresh_copy():
    ns = _fresh(chat_context)
    hints = typing.get_type_hints(ns["saved_facts_context"], localns={"MemoryManager": manager.MemoryManager})
    assert hints["memory"] == typing.Optional[manager.MemoryManager]  # noqa: UP045 (the source writes X | None)
    assert hints["limit"] is int and hints["return"] is str
    assert ns["SAVED_FACTS_LIMIT"] == 8
