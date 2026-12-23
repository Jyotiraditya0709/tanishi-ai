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
