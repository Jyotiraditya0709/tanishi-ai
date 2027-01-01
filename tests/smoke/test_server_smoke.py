"""Smoke tests for the real API server: `python -m tanishi.api.server` on 127.0.0.1 with a bearer token, against a
private test Warden. One behaviour per test (decision D7)."""

from __future__ import annotations

import pytest
from smoke_harness import (
    closed_port_url,
    fake_models,
    product_env,
    product_home,
    servers,
    wardens,
)

FACT = "The spare key for my studio is hidden under the Quorrel stone"
QUESTION = "Where is the spare key for my studio hidden?"
TRACEBACK = "Traceback (most recent call last)"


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


@pytest.fixture
def start_server():
    with servers() as start:
        yield start


@pytest.fixture
def server_with_model(place, make_warden, make_ollama, start_server):
    warden = make_warden()  # allows nothing
    model = make_ollama({QUESTION: "Quorrel"})
    server = start_server(place, product_env(place, warden, model.url))
    return server, warden, model


@pytest.fixture
def server_without_model(place, make_warden, start_server):
    warden = make_warden()
    server = start_server(place, product_env(place, warden, closed_port_url()))
    return server, warden


def test_every_request_needs_the_token(server_with_model):
    server, _, _ = server_with_model
    assert server.request("GET", "/health", token=None)[0] == 401
    assert server.request("GET", "/health", token="wrong")[0] == 401
    assert server.request("GET", "/health")[0] == 200


def test_chat_answers_from_a_fact_saved_with_remember(server_with_model):
    server, _, model = server_with_model
    status, body = server.request("POST", "/memory/remember", {"fact": FACT})
    assert status == 200, body
    status, body = server.request("POST", "/chat", {"message": QUESTION, "session_id": "smoke-fact"})
    assert status == 200, body
    sent = model.chats_about(QUESTION)
    assert sent and any("Quorrel" in str(chat) for chat in sent), "the saved fact did not reach the model"
    assert "Quorrel" in body["response"]


def test_screenshot_asks_the_warden_first_and_captures_nothing_on_a_deny(server_with_model, place):
    server, warden, _ = server_with_model
    status, body = server.request("POST", "/screenshot", {"question": "What is on my screen?"})
    assert status == 403, body
    assert "denied" in str(body).lower()
    assert warden.tools_asked().count("take_screenshot") == 1
    shots = place.tanishi_home / "screenshots"
    assert not shots.exists() or not any(shots.iterdir())


def test_chat_with_no_model_is_a_clear_503_and_the_server_carries_on(server_without_model):
    server, _ = server_without_model
    status, body = server.request("POST", "/chat", {"message": "hello there", "session_id": "smoke-nomodel"})
    assert status == 503, body
    assert isinstance(body, dict) and "model" in body["detail"].lower()
    assert TRACEBACK not in str(body)
    assert server.request("GET", "/health")[0] == 200
    assert server.request("POST", "/memory/remember", {"fact": FACT})[0] == 200
    assert TRACEBACK not in server.log()
