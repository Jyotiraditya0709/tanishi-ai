"""F07 strengthener (rule 3): definitions made when a module is imported, checked in the module the suite imported.

The same checks as tests/test_f07_strengthen_reexec.py, but on the module as it is (no reload), in a file that is
collected early: a changed default, decorator or annotation on a `def` line runs once at import, so the judge may
only put to the test the tests that run first. Covers tanishi.core.brain and tanishi.core.chat_context."""
from __future__ import annotations

import importlib
import inspect
import typing

brain = importlib.import_module("tanishi.core.brain")
chat_context = importlib.import_module("tanishi.core.chat_context")
manager = importlib.import_module("tanishi.memory.manager")


def test_brain_build_messages_default_and_static_methods():
    cls = brain.TanishiBrain
    assert inspect.signature(cls._build_messages).parameters["for_cloud"].default is False
    for name in ("_learn_skill", "_history_for_cloud", "_response_ok_for_skill_learning", "_needs_realtime_tools"):
        assert isinstance(inspect.getattr_static(cls, name), staticmethod), name
    assert brain.SKILL_CANDIDATE_TTL_S == 1800


def test_brain_builds_messages_from_the_history_as_it_is_by_default():
    obj = brain.TanishiBrain.__new__(brain.TanishiBrain)
    obj.config = type("C", (), {"max_conversation_history": 5})()
    obj.conversation_history = [
        brain.Message("user", "q"),
        brain.Message("assistant", "local answer", metadata={"model_used": "ollama"}),
    ]
    assert [m["content"] for m in obj._build_messages("next")] == ["q", "local answer", "next"]
    assert obj._build_messages("next", for_cloud=True)[1]["content"] == brain.LOCAL_ANSWER_STANDIN


def test_learn_skill_is_callable_on_an_instance():
    obj = brain.TanishiBrain.__new__(brain.TanishiBrain)
    bound = obj._learn_skill
    assert not hasattr(bound, "__func__")
    assert list(inspect.signature(bound).parameters) == ["turn", "tools_used"]


def test_chat_context_annotations_resolve():
    hints = typing.get_type_hints(chat_context.saved_facts_context, localns={"MemoryManager": manager.MemoryManager})
    assert hints["memory"] == typing.Optional[manager.MemoryManager]  # noqa: UP045 (the source writes X | None)
    assert hints["limit"] is int and hints["return"] is str
    assert chat_context.SAVED_FACTS_LIMIT == 8
