"""The local brain that proposes browser steps: the product's Ollama at OLLAMA_BASE_URL, one request per step.

Page text reaches it only as a tool result, so it stays on this machine: a page may hold personal data, and a step
with personal data never goes to the Claude plan (L3-shared section 13). The plan brain is therefore not used here.
"""
from __future__ import annotations

import json
import os
import urllib.request
from typing import Any

from tanishi.arena.ollama import parse_endpoint
from tanishi.config.models import OLLAMA_DEFAULT
from tanishi.core.privacy import is_local_model
from tanishi.core_state import l3

TIMEOUT_S = 120
MAX_REPLY_BYTES = 1_000_000
MODEL_ENV = "TANISHI_BROWSER_MODEL"


class BrainError(RuntimeError):
    pass


def model_name() -> str:
    model = (os.getenv(MODEL_ENV) or OLLAMA_DEFAULT).strip()
    if not is_local_model(model):
        raise BrainError("The browser brain must be a local model.")
    return model


def chat(messages: list[dict]) -> tuple[str, str]:
    """(reply text, model that answered) for one step. Raises BrainError."""
    try:
        endpoint = parse_endpoint(os.getenv("OLLAMA_BASE_URL"))
        model = model_name()
    except ValueError as e:
        raise BrainError(str(e)) from None
    body = json.dumps({"model": model, "messages": messages, "stream": False, "format": "json",
                       "options": {"temperature": 0}}).encode()
    req = urllib.request.Request(endpoint.url + "/api/chat", data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310 - loopback only, checked above
            data = json.loads(resp.read(MAX_REPLY_BYTES))
        text = data["message"]["content"]
    except Exception as e:  # noqa: BLE001
        raise BrainError(f"The local model did not answer ({type(e).__name__}).") from None
    if not isinstance(text, str):
        raise BrainError("The local model sent no text.")
    answered = data.get("model") if isinstance(data.get("model"), str) and data.get("model") else model
    try:
        l3.ollama(answered)
    except ValueError:
        answered = model
    return text, answered


def parse_reply(text: str) -> dict[str, Any] | None:
    """The one JSON object in a reply (fences and chatter around it are tolerated), or None."""
    dec = json.JSONDecoder()
    i = text.find("{")
    while i != -1:
        try:
            obj, _ = dec.raw_decode(text[i:])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        i = text.find("{", i + 1)
    return None
