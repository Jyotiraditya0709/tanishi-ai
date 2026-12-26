"""Smoke tests for the real CLI: `python -m tanishi.cli`, driven through stdin, against a private test Warden.

One behaviour per test (decision D7)."""

from __future__ import annotations

import pytest
from smoke_harness import (
    closed_port_url,
    fake_models,
    product_env,
    product_home,
    run_cli,
    wardens,
)

CRASH_MARKERS = ("Traceback (most recent call last)", "No module named", "ModuleNotFoundError",
                 "Even I crash sometimes", "Crew error", "Fatal error")

FACT = "My bicycle lock code word is Brimble"
QUESTION = "What is the code word for my bicycle lock?"


@pytest.fixture
def place(tmp_path):
    return product_home(tmp_path)


@pytest.fixture
def make_warden():
    with wardens() as make:
        yield make


@pytest.fixture
def make_ollama():
    with fake_models() as make:
        yield make


def no_crash(text: str) -> list[str]:
    return [m for m in CRASH_MARKERS if m in text]


def after(output: str, command: str) -> str:
    """What the CLI printed in answer to `command`: from its echoed prompt line to the next prompt."""
    marker = f"› {command}"
    start = output.find(marker)
    assert start >= 0, f"the CLI never showed {command!r}:\n{output[-3000:]}"
    rest = output[start + len(marker):]
    end = rest.find("] › ")
    return rest if end < 0 else rest[:end]


def test_cli_starts_saves_a_fact_and_quits_cleanly(place, make_warden):
    warden = make_warden()
    env = product_env(place, warden, closed_port_url())
    run = run_cli(place, env, ["Sam", f"/remember {FACT}", "/recall Brimble", "/quit"])
    assert run.returncode == 0, run.stderr[-3000:]
    assert no_crash(run.stdout + run.stderr) == []
    assert "Brimble" in after(run.stdout, "/recall Brimble")


def test_cli_answers_from_a_fact_saved_in_an_earlier_run(place, make_warden, make_ollama):
    warden = make_warden()
    model = make_ollama({QUESTION: "Brimble"})
    env = product_env(place, warden, model.url)
    first = run_cli(place, env, ["Sam", f"/remember {FACT}", "/quit"])
    assert first.returncode == 0, first.stderr[-3000:]

    second = run_cli(place, env, [QUESTION, "/quit"])
    assert second.returncode == 0, second.stderr[-3000:]
    sent = model.chats_about(QUESTION)
    assert sent, "the question never reached the local model"
    assert any("Brimble" in str(chat) for chat in sent), "the saved fact was not in what the model was sent"
    assert "Brimble" in after(second.stdout, QUESTION)


def test_cli_crews_lists_the_agents_without_crashing(place, make_warden):
    warden = make_warden()
    env = product_env(place, warden, closed_port_url())
    run = run_cli(place, env, ["Sam", "/crews", "/agents", f"/remember {FACT}", "/quit"])
    assert run.returncode == 0, run.stderr[-3000:]
    assert no_crash(run.stdout + run.stderr) == []
    assert "agent" in after(run.stdout, "/crews").lower()
    assert "Researcher" in after(run.stdout, "/agents")
    assert "Locked in" in after(run.stdout, f"/remember {FACT}")


def test_cli_crew_asks_the_warden_and_stops_on_a_deny(place, make_warden):
    warden = make_warden()  # allows nothing
    env = product_env(place, warden, closed_port_url())
    run = run_cli(place, env, ["Sam", "/crew plan a picnic for the club", "/quit"])
    assert run.returncode == 0, run.stderr[-3000:]
    assert "multi_agent_task" in warden.tools_asked()
    shown = after(run.stdout, "/crew plan a picnic for the club")
    assert "Warden denied" in shown
    assert no_crash(run.stdout + run.stderr) == []


def test_cli_chat_with_no_model_says_so_and_carries_on(place, make_warden):
    warden = make_warden()
    env = product_env(place, warden, closed_port_url())
    run = run_cli(place, env, ["Sam", "hello there", f"/remember {FACT}", "/quit"])
    assert run.returncode == 0, run.stderr[-3000:]
    assert "No model is available" in after(run.stdout, "hello there")
    assert "Locked in" in after(run.stdout, f"/remember {FACT}")
    assert no_crash(run.stdout + run.stderr) == []
