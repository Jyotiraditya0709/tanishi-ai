"""Property tests for tanishi.core.privacy (F09): blocked exactly when privacy or offline mode is on.

The config is passed in explicitly (any object; a missing flag counts as off) and TANISHI_OFFLINE is set per
example with mock.patch.dict, read at call time. Hypothesis is pinned so verdicts never flap.
"""
from __future__ import annotations

import os
from types import SimpleNamespace
from unittest import mock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tanishi.core.privacy import (
    CloudBlockedError,
    cloud_block_reason,
    ensure_cloud_allowed,
    web_block_reason,
)

PINNED = settings(derandomize=True, database=None, deadline=None, max_examples=150)
ON_WORDS = {"1", "true", "on", "yes"}

_env_values = st.one_of(
    st.none(),
    st.sampled_from(["", "0", "1", "true", "TRUE", " on ", "Yes", "yes\t", "no", "off", "false", "maybe", "2"]),
    st.text(alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"), max_size=6),
)
_flag = st.sampled_from(["missing", False, True, 0, 1, "", None])


def _config(offline, privacy):
    cfg = SimpleNamespace()
    if offline != "missing":
        cfg.offline_mode = offline
    if privacy != "missing":
        cfg.privacy_mode = privacy
    return cfg


def _env(value):
    env = {k: v for k, v in os.environ.items() if k != "TANISHI_OFFLINE"}
    if value is not None:
        env["TANISHI_OFFLINE"] = value
    return mock.patch.dict(os.environ, env, clear=True)


@PINNED
@given(offline=_flag, privacy=_flag, env_value=_env_values)
def test_property_blocked_exactly_when_a_mode_is_on(offline, privacy, env_value):
    cfg = _config(offline, privacy)
    offline_on = (offline != "missing" and bool(offline)) or (
        env_value is not None and env_value.strip().lower() in ON_WORDS)
    privacy_on = privacy != "missing" and bool(privacy)
    with _env(env_value):
        reason = cloud_block_reason(cfg)
        if offline_on:
            assert reason == "offline mode is on"
        elif privacy_on:
            assert reason == "privacy mode is on"
        else:
            assert reason == ""
        if reason:
            with pytest.raises(CloudBlockedError) as err:
                ensure_cloud_allowed(cfg)
            assert reason in str(err.value)
            msg = web_block_reason("Web search", cfg)
            assert msg.startswith("Web search is unavailable in ") and "Nothing was sent" in msg
        else:
            assert ensure_cloud_allowed(cfg) is None
            assert web_block_reason("Web search", cfg) == ""


@PINNED
@given(env_value=_env_values)
def test_property_a_config_with_no_flags_is_blocked_only_by_the_environment(env_value):
    with _env(env_value):
        blocked = env_value is not None and env_value.strip().lower() in ON_WORDS
        assert cloud_block_reason(SimpleNamespace()) == ("offline mode is on" if blocked else "")


def test_a_config_without_an_offline_flag_is_not_offline():
    with _env(None):
        assert cloud_block_reason(object()) == ""
        assert cloud_block_reason(SimpleNamespace(privacy_mode=True)) == "privacy mode is on"
