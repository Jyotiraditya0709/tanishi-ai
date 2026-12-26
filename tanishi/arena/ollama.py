"""The model-backed Arena executor (F04): one attempt is one chat request to a local Ollama.

A candidate config is exactly which local model answers, with which system text and which Ollama options:

    {"name": "free text", "model": "gemma3:4b", "system": "the system text", "options": {"temperature": 0.7}}

For an attempt (one task, one seed) the executor sends `/api/chat` with that model, exactly two messages (system =
the config's system text, user = the task's prompt, both verbatim) and the config's options as given plus
`seed` = the attempt's seed. Nothing else reaches the model, and its reply text (surrounding whitespace stripped)
is the attempt's output, graded by the task's own verifier. No model is ever pulled, pushed, created or deleted.

Only a local Ollama and a local model: the endpoint must be http on the loopback address, and the model must not be
one of Ollama's cloud models (a `cloud` tag or a tag ending in `-cloud`, any letter case), which a signed-in Ollama
forwards to ollama.com without a pull. The runner's sandbox gives the executor TCP to that one port and nothing else
(`OllamaExecutor.loopback_ports`). At most one retry per attempt, and only for a connection that failed or a server
error (5xx), within the task's own time limit. An attempt that got no reply from the model server raises
`ModelUnreachable` (no HTTP answer) or `ModelError` (an answer that is not a reply): the judge gives no verdict on it.
"""
from __future__ import annotations

import http.client
import json
import socket
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from tanishi.arena.runner import Attempt
from tanishi.arena.task import TaskBrief

DEFAULT_BASE_URL = "http://127.0.0.1:11434"
CHAT_PATH = "/api/chat"
LOOPBACK_HOSTS = {"127.0.0.1": "127.0.0.1", "localhost": "127.0.0.1", "::1": "::1"}
CONFIG_KEYS = frozenset({"name", "model", "system", "options"})
MAX_REPLY_BYTES = 4 * 1024 * 1024
MIN_TRY_S = 0.5  # a retry with less time than this left is not started
PROBE_TIMEOUT_S = 3.0


class ConfigError(ValueError):
    """A candidate config file that is not exactly the documented shape."""


class EndpointError(ValueError):
    """An OLLAMA_BASE_URL that is not a local Ollama."""


class ModelError(RuntimeError):
    """The model server answered, but not with a reply (an error, or a malformed body)."""


class ModelUnreachable(ConnectionError):
    """No HTTP answer from the model server for an attempt, after the one retry."""


# Arena attempt errors (class names, as the runner records them) that mean no model replied to that attempt.
NO_REPLY_ERRORS = frozenset({"ModelUnreachable", "ModelError"})


def is_cloud_model(model: str) -> bool:
    """True for a model name Ollama sends to ollama.com: its tag is `cloud` or ends in `-cloud`, in any case
    (`gemma4:cloud`, `kimi-k2.5:Cloud`, `gpt-oss:120b-cloud`). The tag is the text after the last `:` of the last
    path part, as Ollama parses a name."""
    last = model.strip().rsplit("/", 1)[-1]
    if ":" not in last:
        return False
    tag = last.rsplit(":", 1)[1].strip().lower()
    return tag == "cloud" or tag.endswith("-cloud")


@dataclass(frozen=True)
class Endpoint:
    host: str  # what to connect to: 127.0.0.1 or ::1, never a name to resolve
    port: int

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"


def parse_endpoint(base_url: str | None) -> Endpoint:
    """The loopback endpoint named by `base_url` (OLLAMA_BASE_URL; unset or blank means the default port).

    Raises EndpointError for anything else: another scheme, another host, a path, credentials or a query."""
    text = (base_url or "").strip() or DEFAULT_BASE_URL
    if "://" not in text:
        text = f"http://{text}"  # OLLAMA_HOST style: host:port
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as e:
        raise EndpointError(f"OLLAMA_BASE_URL is not a URL: {e}") from None
    if parts.scheme != "http":
        raise EndpointError("OLLAMA_BASE_URL must be plain http on this machine")
    host = (parts.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise EndpointError("OLLAMA_BASE_URL must name the loopback address (127.0.0.1, localhost or ::1): "
                            "the judge uses a local model only")
    if parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
        raise EndpointError("OLLAMA_BASE_URL must be just http://host:port")
    return Endpoint(LOOPBACK_HOSTS[host], port or 11434)


def probe(endpoint: Endpoint, timeout_s: float = PROBE_TIMEOUT_S) -> None:
    """Raise ModelUnreachable unless something accepts a TCP connection at `endpoint`. Sends no bytes: no request
    reaches the model server, so a judge can refuse a server that is down before it runs (or counts) anything."""
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=timeout_s):
            pass
    except OSError as e:
        raise ModelUnreachable(f"nothing answers at {endpoint.url} ({type(e).__name__})") from None


@dataclass(frozen=True)
class CandidateConfig:
    name: str
    model: str
    system: str
    options: dict[str, Any] = field(default_factory=dict)


def parse_config(data: bytes) -> CandidateConfig:
    """A candidate config from its file's bytes. Raises ConfigError unless it is exactly the documented shape."""
    try:
        obj = json.loads(data.decode("utf-8"), parse_constant=_no_constant)
    except (UnicodeDecodeError, ValueError) as e:
        raise ConfigError(f"not a JSON object: {e}") from None
    if not isinstance(obj, dict):
        raise ConfigError("a candidate config must be a JSON object")
    unknown = set(obj) - CONFIG_KEYS
    if unknown:
        raise ConfigError(f"unknown keys {sorted(unknown)}: a candidate is only name, model, system and options")
    name, model, system = obj.get("name", ""), obj.get("model"), obj.get("system")
    options = obj.get("options", {})
    if not isinstance(name, str):
        raise ConfigError("name must be a string")
    if not isinstance(model, str) or not model.strip():
        raise ConfigError("model must be a non-blank string naming a local model")
    if is_cloud_model(model):
        raise ConfigError(f"model {model.strip()[:80]!r} is an Ollama cloud model, which Ollama forwards to ollama.com: "
                          "the judge uses a local model only")
    if not isinstance(system, str):
        raise ConfigError("system must be a string")
    if not isinstance(options, dict):
        raise ConfigError("options must be an object")
    if "seed" in options:
        raise ConfigError("options must not set seed: the gate gives every attempt its seed")
    return CandidateConfig(name, model, system, options)


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


@dataclass(frozen=True)
class OllamaExecutor:
    """An Arena executor for one candidate config: `executor(brief, candidate, seed) -> Attempt`. Picklable."""

    config: CandidateConfig
    endpoint: Endpoint

    @property
    def loopback_ports(self) -> tuple[int, ...]:
        """The only network this executor needs: the model server's port on the loopback address."""
        return (self.endpoint.port,)

    def request_body(self, prompt: str, seed: int) -> dict[str, Any]:
        return {
            "model": self.config.model,
            "messages": [{"role": "system", "content": self.config.system}, {"role": "user", "content": prompt}],
            "options": {**self.config.options, "seed": seed},
            "stream": False,
        }

    def __call__(self, brief: TaskBrief, candidate: str, seed: int) -> Attempt:
        body = json.dumps(self.request_body(brief.prompt, seed), ensure_ascii=False, allow_nan=False).encode()
        deadline = time.monotonic() + max(float(brief.timeout_s) - 1.0, MIN_TRY_S)
        try:
            return Attempt(_chat(self.endpoint, body, deadline - time.monotonic()).strip())
        except _Transient as e:
            if deadline - time.monotonic() < MIN_TRY_S:
                raise ModelUnreachable(str(e)) from None
        try:
            return Attempt(_chat(self.endpoint, body, deadline - time.monotonic()).strip())  # the one retry
        except _Transient as e:
            raise ModelUnreachable(str(e)) from None


class _Transient(ConnectionError):
    """A connection that failed before a reply, or a 5xx: worth one retry."""


def _chat(endpoint: Endpoint, body: bytes, timeout_s: float) -> str:
    conn = http.client.HTTPConnection(endpoint.host, endpoint.port, timeout=max(timeout_s, MIN_TRY_S))
    try:
        try:
            conn.request("POST", CHAT_PATH, body=body, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
        except TimeoutError:
            raise  # the model is still answering: a retry would only ask it twice
        except (OSError, http.client.HTTPException) as e:  # refused, reset, closed before a status line
            raise _Transient(type(e).__name__) from None
        raw = resp.read(MAX_REPLY_BYTES + 1)
        if resp.status >= 500:
            raise _Transient(f"HTTP {resp.status}")
        if resp.status != 200:
            raise ModelError(f"HTTP {resp.status}")
        if len(raw) > MAX_REPLY_BYTES:
            raise ModelError("reply too long")
        return reply_text(raw)
    finally:
        conn.close()


def reply_text(raw: bytes) -> str:
    """The assistant text of an /api/chat reply: one JSON object, or (if the server streamed anyway) JSON lines whose
    message contents are joined. Raises ModelError for an error object or a body that is neither."""
    try:
        text = raw.decode("utf-8")
        objs = [json.loads(line) for line in text.splitlines() if line.strip()]
    except (UnicodeDecodeError, ValueError):
        raise ModelError("the model server sent a body that is not JSON") from None
    if not objs or not all(isinstance(o, dict) for o in objs):
        raise ModelError("the model server sent no reply object")
    parts = []
    for o in objs:
        if "error" in o:
            raise ModelError("the model server answered with an error")
        message = o.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise ModelError("a reply object has no message content")
        parts.append(content)
    return "".join(parts)


__all__ = ["NO_REPLY_ERRORS", "CandidateConfig", "ConfigError", "Endpoint", "EndpointError", "ModelError",
           "ModelUnreachable", "OllamaExecutor", "is_cloud_model", "parse_config", "parse_endpoint", "probe",
           "reply_text"]
