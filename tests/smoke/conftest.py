"""Fixtures for the smoke tests. The harness itself (test Warden, fake Ollama, product launchers) is smoke_harness.py."""

from __future__ import annotations

import pytest
from smoke_harness import FakeOllama, ProductHome, Server, TestWarden


@pytest.fixture
def place(tmp_path) -> ProductHome:
    return ProductHome(tmp_path / "product")


@pytest.fixture
def make_warden():
    made: list[TestWarden] = []

    def make(policy: dict[str, str] | None = None) -> TestWarden:
        warden = TestWarden(policy)
        made.append(warden)
        return warden

    yield make
    for warden in made:
        warden.close()


@pytest.fixture
def make_ollama():
    made: list[FakeOllama] = []

    def make(answers: dict[str, str] | None = None) -> FakeOllama:
        fake = FakeOllama(answers)
        made.append(fake)
        return fake

    yield make
    for fake in made:
        fake.close()


@pytest.fixture
def start_server():
    started: list[Server] = []

    def start(place: ProductHome, env: dict[str, str]) -> Server:
        server = Server(place, env)
        started.append(server)
        server.wait_ready()
        return server

    yield start
    for server in started:
        server.stop()
