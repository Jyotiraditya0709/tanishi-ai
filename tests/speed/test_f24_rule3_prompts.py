"""F24 rule 3: direct tests for tanishi.speed.prompts (technique parsing, reply schemas, the operating manual and the
per-mission prompt in both layouts). Pure functions: no brain, no database."""
from __future__ import annotations

import dataclasses
import json
import typing

import pytest

from tanishi.brains import claude_plan
from tanishi.speed import prompts  # tanishi.speed.prompts
from tanishi.speed.prompts import (
    CHEAP,
    NONE_TOOL,
    STRONG,
    SYSTEM,
    TECHNIQUES,
    Config,
    Entry,
    MissionContext,
    TechniqueError,
    build_prompt,
    manual,
    parse_techniques,
    schema_for,
)

CAPS = '[{"tool": "look"}]'


def test_constants():
    assert SYSTEM is claude_plan._SYSTEM
    assert TECHNIQUES == ("caching", "parallel", "clearing", "routing")
    assert (STRONG, CHEAP, NONE_TOOL) == ("sonnet", "haiku", "none")
    assert issubclass(TechniqueError, ValueError)


def test_config_is_frozen_and_off_by_default():
    c = Config()
    assert (c.caching, c.parallel, c.clearing, c.routing) == (False, False, False, False)
    assert c.label == "none"
    with pytest.raises(dataclasses.FrozenInstanceError):
        c.caching = True  # type: ignore[misc]
    assert hash(Config(caching=True)) == hash(Config(caching=True))
    assert Config(routing=True).label == "routing"


def test_label_lists_the_switched_on_techniques_in_the_fixed_order():
    assert Config(routing=True, caching=True).label == "caching,routing"
    assert Config(True, True, True, True).label == "caching,parallel,clearing,routing"
    assert Config(clearing=True, parallel=True).label == "parallel,clearing"


def test_parse_techniques_accepts_none_and_any_subset():
    assert parse_techniques("none") == Config()
    assert parse_techniques("caching") == Config(caching=True)
    assert parse_techniques("routing,parallel") == Config(parallel=True, routing=True)
    assert parse_techniques(" clearing , caching ") == Config(caching=True, clearing=True)
    assert parse_techniques("caching,parallel,clearing,routing") == Config(True, True, True, True)
    assert parse_techniques("caching,caching") == Config(caching=True)


@pytest.mark.parametrize("text", ["turbo", "caching,turbo", "none,caching", "caching,none", "", ",", "caching,", " "])
def test_parse_techniques_refuses_everything_else_with_a_technique_error(text):
    with pytest.raises(TechniqueError):
        parse_techniques(text)


def test_parse_techniques_error_names_the_bad_words_and_the_choices():
    with pytest.raises(TechniqueError) as ei:
        parse_techniques("turbo,caching,fast")
    assert str(ei.value) == ("unknown technique 'turbo', 'fast'; "
                             "use none or a list of caching, parallel, clearing, routing")
    with pytest.raises(TechniqueError) as ei:
        parse_techniques("caching,none")
    assert str(ei.value).startswith("unknown technique 'none'; use none or a list of")


# ------------------------------------------------------------------ schemas


def _item(tools):
    return {"type": "object", "additionalProperties": False, "required": ["tool", "input"],
            "properties": {"tool": {"type": "string", "enum": [*tools, "none"]}, "input": {"type": "object"}}}


def test_item_schema_is_closed_and_offers_the_none_tool():
    assert prompts._item(["a", "b"]) == _item(["a", "b"])
    assert prompts._item([])["properties"]["tool"]["enum"] == ["none"]


def test_schema_for_each_arm_exactly():
    tools = ["look", "sub"]
    assert schema_for(Config(), tools) == {
        "type": "object", "additionalProperties": False, "required": ["action", "done"],
        "properties": {"action": _item(tools), "done": {"type": "boolean"}}}
    assert schema_for(Config(parallel=True), tools) == {
        "type": "object", "additionalProperties": False, "required": ["actions", "done"],
        "properties": {"actions": {"type": "array", "items": _item(tools)}, "done": {"type": "boolean"}}}
    assert schema_for(Config(clearing=True), tools) == {
        "type": "object", "additionalProperties": False, "required": ["action", "notes", "done"],
        "properties": {"action": _item(tools), "notes": {"type": "string"}, "done": {"type": "boolean"}}}
    both = schema_for(Config(parallel=True, clearing=True), tools)
    assert list(both["properties"]) == ["actions", "notes", "done"] and both["required"] == ["actions", "notes", "done"]
    # caching and routing do not change the shape
    assert schema_for(Config(caching=True, routing=True), tools) == schema_for(Config(), tools)


def test_schema_for_notes_override_wins_over_the_arm():
    tools = ["look"]
    assert "notes" not in schema_for(Config(clearing=True), tools, notes=False)["properties"]
    assert schema_for(Config(clearing=True), tools, notes=False)["required"] == ["action", "done"]
    assert "notes" in schema_for(Config(), tools, notes=True)["properties"]
    assert schema_for(Config(), tools, notes=True)["required"] == ["action", "notes", "done"]
    assert "notes" in schema_for(Config(clearing=True), tools, notes=None)["properties"]
    assert "notes" not in schema_for(Config(), tools, notes=None)["properties"]


def test_schema_for_tools_are_keyword_only_for_notes_and_the_schema_is_closed():
    import inspect
    assert inspect.signature(schema_for).parameters["notes"].kind is inspect.Parameter.KEYWORD_ONLY
    assert inspect.signature(schema_for).parameters["notes"].default is None
    s = schema_for(Config(parallel=True), ["x"])
    assert s["additionalProperties"] is False and s["properties"]["actions"]["items"]["additionalProperties"] is False
    with pytest.raises(TypeError):
        schema_for(Config(), ["x"], True)  # type: ignore[misc]


def test_prompts_annotations_evaluate():
    # `from __future__ import annotations`: a broken annotation only shows when it is evaluated
    hints = typing.get_type_hints(schema_for)
    assert hints["notes"] == typing.Optional[bool]  # noqa: UP045
    assert hints["return"] is dict
    assert typing.get_type_hints(build_prompt)["return"] is str
    assert typing.get_type_hints(MissionContext)["dropped"] is int
    assert typing.get_type_hints(Config)["caching"] is bool


# ------------------------------------------------------------------ the manual


def test_manual_is_the_same_bytes_for_the_same_arm_and_starts_with_the_heading():
    for cfg in (Config(), Config(parallel=True), Config(clearing=True), Config(caching=True, routing=True)):
        assert manual(cfg) == manual(cfg)
        assert manual(cfg).startswith("OPERATING MANUAL (the same for every mission; it is not part of any one mission)\n")
    # routing and caching do not change the manual; parallel and clearing do
    assert manual(Config(caching=True)) == manual(Config(routing=True)) == manual(Config())
    assert manual(Config(parallel=True)) != manual(Config())
    assert manual(Config(clearing=True)) != manual(Config())


def test_manual_action_field_text_follows_parallel():
    single = manual(Config())
    assert "Return exactly one action in `action`." in single
    assert 'use the tool name "none" with an empty input.' in single
    assert "`actions`" not in single
    many = manual(Config(parallel=True))
    assert "Return every action you can already name in `actions` (a list, empty when there is none)." in many
    assert "Actions that only read are run at the same time" in many
    assert "Return exactly one action" not in many


def test_manual_notes_clause_only_with_clearing():
    plain = manual(Config())
    assert "`notes`" not in plain
    with_notes = manual(Config(clearing=True))
    assert "\n- `notes`: restate, in plain lines, every fact you have learned so far" in with_notes
    assert "Results that your notes already hold are removed from the next prompt" in with_notes
    assert "- `done`: true only when the objective is completely finished" in with_notes
    assert with_notes.count("- `notes`:") == 1
    # the notes bullet sits between the action field and done
    assert with_notes.index("- the action field:") < with_notes.index("- `notes`:") < with_notes.index("- `done`:")
    assert with_notes.endswith("K1 and K2. Step 4: the reply confirms the delivery, so the mission is done.\n")


# ------------------------------------------------------------------ prompt pieces


def test_entry_text_numbers_the_result_and_sorts_the_input_keys():
    e = Entry("look", {"b": 1, "a": 2}, "VALUE=3", True)
    assert prompts._entry_text(4, e) == '[result 4] look {"a": 2, "b": 1}\nVALUE=3'
    bad = Entry("sub", {}, "no such key", False)
    assert prompts._entry_text(1, bad) == "[result 1] sub {}\nERROR: no such key"


def test_tail_per_arm():
    done = 'When the objective is finished, set done to true (tool "none").'
    assert prompts._tail(Config()) == f"Return the one next action. {done}"
    assert prompts._tail(Config(parallel=True)) == (
        "Return every action you can already name in actions (a list). Actions that only read run together. " + done)
    assert prompts._tail(Config(clearing=True)) == (
        "Return the one next action. Put in notes every key, value and link learned so far; results your notes hold "
        "are dropped. " + done)
    assert prompts._tail(Config(parallel=True, clearing=True)).count("Put in notes") == 1
    assert prompts._tail(Config(caching=True)) == prompts._tail(Config())


def test_mission_context_defaults_are_fresh_and_empty():
    a, b = MissionContext("obj"), MissionContext("obj2")
    assert (a.objective, a.entries, a.notes, a.dropped, a.history) == ("obj", [], "", 0, [])
    assert a.entries is not b.entries and a.history is not b.history and a.history is not a.entries
    e = Entry("t", {"k": 1}, "x", True)
    assert (e.tool, e.input, e.text, e.ok) == ("t", {"k": 1}, "x", True)


# ------------------------------------------------------------------ build_prompt: plain layout


def test_plain_prompt_first_step_has_no_results_and_no_notes():
    ctx = MissionContext("Find the sum.")
    assert build_prompt(Config(), ctx, CAPS) == (
        "Objective:\nFind the sum.\n\nCapabilities you may choose from (JSON):\n" + CAPS + "\n\n"
        + prompts._tail(Config()))


def test_plain_prompt_lists_results_so_far_numbered_from_one():
    ctx = MissionContext("O")
    ctx.entries = [Entry("look", {"key": "a"}, "VALUE=1", True), Entry("look", {"key": "b"}, "boom", False)]
    assert build_prompt(Config(), ctx, CAPS) == (
        "Objective:\nO\n\nCapabilities you may choose from (JSON):\n" + CAPS + "\n\n"
        "Results so far:\n[result 1] look {\"key\": \"a\"}\nVALUE=1\n[result 2] look {\"key\": \"b\"}\nERROR: boom\n\n"
        + prompts._tail(Config()))


def test_results_numbering_goes_on_after_the_cleared_ones():
    ctx = MissionContext("O", dropped=5)
    ctx.entries = [Entry("look", {}, "t1", True), Entry("look", {}, "t2", True)]
    text = build_prompt(Config(), ctx, CAPS)
    assert "[result 6] look {}\nt1\n[result 7] look {}\nt2\n\n" in text
    assert "[result 1]" not in text and "[result 5]" not in text and "[result 8]" not in text


def test_notes_are_shown_only_when_clearing_is_on_and_they_say_something():
    ctx = MissionContext("O", notes="K1=5 links K2")
    on = build_prompt(Config(clearing=True), ctx, CAPS)
    assert ("Your notes from the previous step (they cover everything learned before the results below):\n"
            "K1=5 links K2\n\n") in on
    assert on.index("Capabilities you may choose from") < on.index("Your notes from the previous step")
    assert on.endswith(prompts._tail(Config(clearing=True)))
    off = build_prompt(Config(), ctx, CAPS)
    assert "Your notes" not in off and "K1=5" not in off
    blank = build_prompt(Config(clearing=True), MissionContext("O", notes="  \n "), CAPS)
    assert "Your notes" not in blank
    empty = build_prompt(Config(clearing=True), MissionContext("O"), CAPS)
    assert empty == build_prompt(Config(clearing=True), MissionContext("O", notes=""), CAPS)
    assert "Your notes" not in empty


def test_notes_come_before_the_results_in_the_plain_layout():
    ctx = MissionContext("O", notes="N")
    ctx.entries = [Entry("look", {}, "R", True)]
    text = build_prompt(Config(clearing=True), ctx, CAPS)
    assert text.index("Your notes") < text.index("Results so far:") < text.index("Return the one next action.")


def test_plain_prompt_tail_follows_the_arm():
    assert build_prompt(Config(parallel=True), MissionContext("O"), CAPS).endswith(prompts._tail(Config(parallel=True)))
    assert build_prompt(Config(routing=True), MissionContext("O"), CAPS) == build_prompt(Config(), MissionContext("O"), CAPS)


# ------------------------------------------------------------------ build_prompt: caching layout


def test_caching_prompt_front_is_the_same_bytes_for_every_mission():
    cfg = Config(caching=True)
    a = build_prompt(cfg, MissionContext("Mission A"), CAPS)
    b = build_prompt(cfg, MissionContext("Mission B", notes="x"), CAPS)
    front = manual(cfg) + "\nCapabilities you may choose from (JSON):\n" + CAPS + "\n\nOBJECTIVE:\n"
    assert a.startswith(front) and b.startswith(front)
    assert a == front + "Mission A\n\nReturn the next action."


def test_caching_prompt_only_appends_at_the_end():
    cfg = Config(caching=True, clearing=True)
    ctx = MissionContext("O", notes="NOTE")
    first = build_prompt(cfg, ctx, CAPS)
    ctx.entries.append(Entry("look", {"k": 1}, "V", True))
    second = build_prompt(cfg, ctx, CAPS)
    assert second.startswith(first[:-len("Return the next action.")])
    assert second.endswith('Results so far:\n[result 1] look {"k": 1}\nV\n\nReturn the next action.')
    assert "OBJECTIVE:\nO\n\nYour notes from the previous step (they cover everything learned before the results " \
           "below):\nNOTE\n\nResults so far:" in second
    assert "Objective:\n" not in second  # not the plain layout


def test_caching_prompt_leaves_notes_out_unless_clearing():
    ctx = MissionContext("O", notes="NOTE")
    assert "NOTE" not in build_prompt(Config(caching=True), ctx, CAPS)
    assert "NOTE" in build_prompt(Config(caching=True, clearing=True), ctx, CAPS)
    assert "NOTE" not in build_prompt(Config(caching=True, clearing=True), MissionContext("O", notes=" "), CAPS)


def test_caching_prompt_manual_follows_the_other_techniques():
    p = build_prompt(Config(caching=True, parallel=True, clearing=True), MissionContext("O"), CAPS)
    assert "`actions`" in p and "`notes`" in p
    p2 = build_prompt(Config(caching=True), MissionContext("O"), CAPS)
    assert "Return exactly one action in `action`." in p2 and "`notes`:" not in p2
    assert json.loads(CAPS) == [{"tool": "look"}]
