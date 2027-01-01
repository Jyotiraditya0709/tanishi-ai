"""One rule for every cloud call: in privacy or offline mode, nothing the user said leaves this machine.

Each place that sends the user's text, voice or screen to a cloud model asks here first. So does each tool that sends
a search query or a URL to the web: the words leave the machine just the same. The flags are read at call
time, because the CLI's /privacy command flips them while Tanishi is running.
"""

import os

from tanishi.core import get_config


class CloudBlockedError(RuntimeError):
    """A cloud model call was refused because privacy or offline mode is on."""


def cloud_block_reason(config=None) -> str:
    """Why cloud models are off limits right now, or "" when they are allowed."""
    config = config if config is not None else get_config()
    if getattr(config, "offline_mode", False) or (
        os.getenv("TANISHI_OFFLINE", "").strip().lower() in {"1", "true", "on", "yes"}
    ):
        return "offline mode is on"
    if getattr(config, "privacy_mode", False):
        return "privacy mode is on"
    return ""


def ensure_cloud_allowed(config=None) -> None:
    """Raise CloudBlockedError when privacy or offline mode is on."""
    reason = cloud_block_reason(config)
    if reason:
        raise CloudBlockedError(f"Cloud model call refused: {reason}.")


def web_block_reason(action: str, config=None) -> str:
    """The refusal message for a web tool (search, page fetch) while privacy or offline mode is on, else "".

    `action` says what was refused, for example "Web search". The message names the mode, says nothing was sent and
    does not repeat the query or the URL.
    """
    reason = cloud_block_reason(config)
    if not reason:
        return ""
    mode = reason.removesuffix(" is on")
    return f"{action} is unavailable in {mode}. Nothing was sent to the web."


def is_cloud_model_tag(model: str | None) -> bool:
    """True when an Ollama model name is one of Ollama's cloud models: the local daemon only relays the prompt to
    ollama.com, so it is not a local model even when Ollama runs on 127.0.0.1 (D26). Ollama marks them in the tag
    (`gpt-oss:120b-cloud`, `qwen3-coder:480b-cloud`, `minimax-m2:cloud`); a part of the name that is `cloud` or ends
    in `-cloud` counts, whichever side of the colon it is on."""
    parts = (model or "").strip().lower().split(":")
    return any(p == "cloud" or p.endswith("-cloud") for p in parts)


def is_loopback_url(url: str | None) -> bool:
    """True when `url` points at this machine: localhost or a loopback address (127.0.0.0/8, ::1)."""
    import ipaddress
    from urllib.parse import urlparse

    text = (url or "").strip()
    try:
        host = (urlparse(text if "://" in text else "//" + text).hostname or "").lower()
    except ValueError:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_local_model(model: str | None, base_url: str | None = None) -> bool:
    """True when the named Ollama model runs on this machine: a name is given and it is not cloud-tagged. When
    `base_url` is given, the Ollama host must also be this machine: an untagged name on ollama.com or on another host
    is not local, whatever it is called."""
    if not (model or "").strip() or is_cloud_model_tag(model):
        return False
    return base_url is None or is_loopback_url(base_url)
