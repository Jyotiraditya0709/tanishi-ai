"""F04 builder tests: the Ollama executor's request, reply, retry and refusals (called directly, no sandbox)."""
import json
import socket

import pytest
from judge_fakes import FakeOllama

from tanishi.arena.ollama import (
    CandidateConfig,
    ConfigError,
    Endpoint,
    EndpointError,
    ModelError,
    OllamaExecutor,
    parse_config,
    parse_endpoint,
    reply_text,
)
from tanishi.arena.task import TaskBrief

BRIEF = TaskBrief("t1", "arith", "heldout", "  What is 2+2?\n", 10.0, ())


def _executor(port, **cfg):
    config = CandidateConfig(cfg.get("name", "n"), cfg.get("model", "gemma3:4b"), cfg.get("system", " Sys text \n"),
                             cfg.get("options", {"temperature": 0.7, "num_predict": 80}))
    return OllamaExecutor(config, Endpoint("127.0.0.1", port))


def test_request_is_exactly_the_config_the_prompt_and_the_seed():
    with FakeOllama(lambda body: (200, FakeOllama.chat_reply("  4 \n"))) as fake:
        out = _executor(fake.port)(BRIEF, "config:abc", 13)
    assert out.output == "4"
    assert fake.paths == ["/api/chat"]
    (body,) = fake.requests
    assert body["model"] == "gemma3:4b"
    assert body["messages"] == [{"role": "system", "content": " Sys text \n"},
                                {"role": "user", "content": "  What is 2+2?\n"}]
    assert body["options"] == {"temperature": 0.7, "num_predict": 80, "seed": 13}
    assert set(body) == {"model", "messages", "options", "stream"}


def test_reply_is_not_changed_beyond_surrounding_whitespace():
    text = "\n Step 1: 2+2.\nAnswer: 4 \t"
    with FakeOllama(lambda body: (200, FakeOllama.chat_reply(text))) as fake:
        assert _executor(fake.port)(BRIEF, "c", 1).output == text.strip()


def test_one_retry_on_a_server_error_and_no_more():
    with FakeOllama(lambda body: (500, b'{"error":"busy"}')) as fake, pytest.raises(ConnectionError):
        _executor(fake.port)(BRIEF, "c", 1)
    assert len(fake.requests) == 2


def test_a_retry_that_works_gives_the_reply():
    answers = iter([(503, b"{}"), (200, FakeOllama.chat_reply("ok"))])
    with FakeOllama(lambda body: next(answers)) as fake:
        assert _executor(fake.port)(BRIEF, "c", 1).output == "ok"
    assert len(fake.requests) == 2
    assert fake.requests[0] == fake.requests[1]


def test_a_client_error_is_not_retried():
    with FakeOllama(lambda body: (404, b'{"error":"model not found"}')) as fake, pytest.raises(ModelError):
        _executor(fake.port)(BRIEF, "c", 1)
    assert len(fake.requests) == 1


def test_an_error_object_is_not_a_reply():
    with FakeOllama(lambda body: (200, b'{"error":"out of memory"}')) as fake, pytest.raises(ModelError):
        _executor(fake.port)(BRIEF, "c", 1)


def test_nobody_listening_raises_after_one_retry():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(ConnectionError):
        _executor(port)(BRIEF, "c", 1)


def test_streamed_lines_are_joined():
    raw = b'{"message":{"content":"The "}}\n{"message":{"content":"answer is 4"}}\n{"message":{"content":""},"done":true}\n'
    assert reply_text(raw) == "The answer is 4"
    with pytest.raises(ModelError):
        reply_text(b"not json")
    with pytest.raises(ModelError):
        reply_text(b'{"done": true}')


def test_executor_is_picklable_and_names_only_its_port():
    import pickle

    ex = _executor(4321)
    assert pickle.loads(pickle.dumps(ex)) == ex
    assert ex.loopback_ports == (4321,)


@pytest.mark.parametrize("url,host,port", [
    (None, "127.0.0.1", 11434), ("", "127.0.0.1", 11434), ("http://127.0.0.1:5001", "127.0.0.1", 5001),
    ("http://localhost:5002/", "127.0.0.1", 5002), ("http://[::1]:5003", "::1", 5003), ("127.0.0.1:5004", "127.0.0.1", 5004),
])
def test_endpoint_accepts_loopback_only(url, host, port):
    assert parse_endpoint(url) == Endpoint(host, port)


@pytest.mark.parametrize("url", [
    "https://127.0.0.1:5000", "http://10.0.0.5:11434", "http://api.example.com", "http://127.0.0.2:1",
    "http://user:pw@127.0.0.1:1", "http://127.0.0.1:1/v1", "http://127.0.0.1:99999", "http://127.0.0.1:1?x=1",
])
def test_endpoint_refuses_anything_else(url):
    with pytest.raises(EndpointError):
        parse_endpoint(url)


def test_config_is_exactly_the_documented_shape():
    cfg = parse_config(b'{"name": "a", "model": "gemma3:4b", "system": "s", "options": {"temperature": 0.25}}')
    assert cfg == CandidateConfig("a", "gemma3:4b", "s", {"temperature": 0.25})
    assert parse_config(b'{"model": "m", "system": ""}').options == {}


@pytest.mark.parametrize("data", [
    b"[]", b"not json", b'{"model": "m"}', b'{"model": "", "system": "s"}', b'{"model": "m", "system": 3}',
    b'{"model": "m", "system": "s", "tools": []}', b'{"model": "m", "system": "s", "options": []}',
    b'{"model": "m", "system": "s", "options": {"seed": 1}}', b'{"model": "m", "system": "s", "options": {"t": NaN}}',
    b'\xff\xfe',
])
def test_config_refuses_anything_else(data):
    with pytest.raises(ConfigError):
        parse_config(data)


def test_request_body_is_plain_json():
    body = _executor(1).request_body("p", 2)
    assert json.loads(json.dumps(body)) == body
