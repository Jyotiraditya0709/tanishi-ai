"""tanishi.tools.autonomous_learn: the GitHub scan sends search queries to api.github.com, so privacy or offline mode
stops it. The modes are read before each topic's request, because /privacy can be switched on while the scan runs,
and a scan cut short stays stopped (F08, "Gating them the same way is encouraged").

Hermetic: a temp TANISHI_HOME for the learner's folders, no API key (so no Claude client), every outgoing httpx
request is answered by a fake transport, sockets and DNS are refused, the modes live on a stand-in config object.
"""
import asyncio
import socket
import types

import httpx
import pytest

from tanishi import core
from tanishi.tools import autonomous_learn

MODES = pytest.mark.parametrize(("privacy", "offline", "word"), [(True, False, "privacy"), (False, True, "offline")])
REPOS = {"items": [{"full_name": "example/tool", "stargazers_count": 7, "description": "an example"}]}


class Modes:
    """A stand-in config. `privacy_mode` can be scripted: `script` is a list of answers for the next reads."""

    def __init__(self, home, privacy=False, offline=False):
        self.tanishi_home = home
        self.offline_mode = offline
        self._privacy = privacy
        self.script = []

    @property
    def privacy_mode(self):
        return self.script.pop(0) if self.script else self._privacy


@pytest.fixture
def env(monkeypatch, tmp_path):
    state = types.SimpleNamespace(sent=[], on_request=None, modes=Modes(tmp_path / "tanishi_home"))

    async def handle(self, request):
        state.sent.append(str(request.url))
        if state.on_request:
            state.on_request(len(state.sent))
        return httpx.Response(200, json=REPOS, request=request)

    def refuse(*a, **k):
        raise OSError("network refused by the test")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(core, "_config", state.modes)
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "tanishi_home"))
    for name in ("TANISHI_OFFLINE", "ANTHROPIC_API_KEY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy",
                 "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    state.learner = autonomous_learn.AutonomousLearner(tmp_path / "tanishi_home")
    state.status = []
    state.learner.on_status = state.status.append
    return state


def github_searches(sent):
    return [u for u in sent if u.startswith("https://api.github.com/search/repositories")]


def test_scan_with_modes_off_searches_every_topic(env):
    asyncio.run(env.learner.scan_github())
    assert len(github_searches(env.sent)) == 3
    assert len(env.sent) == 3
    assert env.learner._current_report.scans_run == 1


@MODES
def test_scan_in_either_mode_sends_nothing(env, privacy, offline, word):
    env.modes._privacy, env.modes.offline_mode = privacy, offline
    assert asyncio.run(env.learner.scan_github()) == []
    assert env.sent == []
    assert env.learner._current_report.scans_run == 0
    assert any(word in s.lower() for s in env.status)


def test_privacy_switched_on_during_the_scan_stops_the_next_topics(env):
    env.on_request = lambda n: setattr(env.modes, "_privacy", True)
    asyncio.run(env.learner.scan_github())
    assert len(env.sent) == 1


def test_a_scan_cut_short_by_privacy_stays_stopped(env):
    """Privacy goes on during the first topic's request and is off again a moment later. The scan was cut short when
    the second topic was refused; it does not resume and send the third topic's query."""
    env.on_request = lambda n: env.modes.script.extend([True]) if n == 1 else None
    asyncio.run(env.learner.scan_github())
    assert len(env.sent) == 1


@MODES
def test_learning_cycle_tool_is_refused_in_either_mode(env, monkeypatch, privacy, offline, word):
    async def nightly(self):
        return "report"

    monkeypatch.setattr(autonomous_learn.AutonomousLearner, "run_nightly", nightly)
    assert asyncio.run(autonomous_learn.run_learning_cycle()) == "report"
    env.modes._privacy, env.modes.offline_mode = privacy, offline
    refused = asyncio.run(autonomous_learn.run_learning_cycle())
    assert isinstance(refused, autonomous_learn.ToolFailure)
    assert word in refused.lower()
    assert env.sent == []
