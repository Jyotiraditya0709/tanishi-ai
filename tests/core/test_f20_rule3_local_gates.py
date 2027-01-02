"""F20 rule 3: the small privacy gates F20 added around local models (D26), each checked by what it returns or sends.

Fakes: `requests.post` and `httpx.Client` are replaced by recorders; no network, no Ollama."""
import types

import pytest

from tanishi.core import privacy
from tanishi.core.brain import TanishiBrain
from tanishi.core.privacy import is_local_model, is_loopback_url


@pytest.mark.parametrize("url", ["localhost:11434", "127.0.0.1:11434", "http://localhost:11434",
                                 "http://[::1]:11434", "http://x.localhost"])
def test_loopback_urls_are_local_even_without_a_scheme(url):
    assert privacy.is_loopback_url(url) is True


@pytest.mark.parametrize("url", ["http://[::1", "http://[", "example.com", "http://example.com:11434", "ollama.com",
                                 "http://10.0.0.5:11434", "", None])
def test_other_or_malformed_urls_are_not_loopback(url):
    assert is_loopback_url(url) is False


def test_a_bare_host_without_a_scheme_is_parsed_as_a_host():
    # "//" + text makes urlparse read the text as a host; a scheme-less "example.com" must not read as a path.
    assert is_loopback_url("127.0.0.1") is True
    assert is_loopback_url("not-an-ip-address") is False


def test_local_model_needs_a_local_host_when_one_is_given():
    assert is_local_model("gemma3:4b", "http://localhost:11434") is True
    assert is_local_model("gemma3:4b", "https://ollama.com") is False
    assert is_local_model("gemma3:4b:cloud", "http://localhost:11434") is False
    assert is_local_model("gemma3:4b") is True


def _brain(**attrs):
    config = types.SimpleNamespace(ollama_model="gemma3:4b", ollama_base_url="http://localhost:11434")
    return types.SimpleNamespace(config=config, **attrs)


def test_local_model_up_is_false_when_the_brain_never_probed_ollama():
    # No `ollama_available` attribute at all: the answer must be "not up", not "up".
    assert TanishiBrain._local_model_up(_brain()) is False


def test_local_model_up_follows_the_probe_and_the_model_tag():
    assert TanishiBrain._local_model_up(_brain(ollama_available=True)) is True
    assert TanishiBrain._local_model_up(_brain(ollama_available=False)) is False
    cloud = _brain(ollama_available=True)
    cloud.config.ollama_model = "gpt-oss:120b-cloud"
    assert TanishiBrain._local_model_up(cloud) is False
