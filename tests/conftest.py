"""Suite-wide isolation: no test may read or write the real ~/.tanishi (CLAUDE.md)."""
import os
import tempfile

import pytest

# Never the live Warden. tanishi/guard/client.py reads TANISHI_WARDEN_SOCK once, when it is first imported, and that
# happens while tests are collected, before any fixture runs. With the guard on by default (F01), a test that turns it
# on and does not fake the client would otherwise reach ~/.tanishi/warden.sock. This path is never created, so such a
# test meets an unreachable Warden and the guard fails closed. Set unconditionally: a developer's shell may name the
# live socket.
os.environ["TANISHI_WARDEN_SOCK"] = os.path.join(tempfile.gettempdir(), f"tanishi-tests-no-warden-{os.getpid()}.sock")

# Never the owner's legacy database (D27). TanishiConfig reads DB_PATH (and TANISHI_DB_PATH as a fallback) from the
# environment, and a developer's shell may export the path of their real memory database. Cleared at import, before any
# test builds a config, and again in the fixture below in case a test or plugin sets them.
_LEGACY_DB_VARS = ("DB_PATH", "TANISHI_DB_PATH")
for _var in _LEGACY_DB_VARS:
    os.environ.pop(_var, None)


@pytest.fixture(autouse=True)
def _temporary_tanishi_home(tmp_path_factory):
    """Point HOME, and so the default TANISHI_HOME (~/.tanishi), and the Core State db at a temp dir.

    TANISHI_HOME itself is unset rather than set, so tests that move HOME still see the default
    path follow it (decision 0007). This uses its own MonkeyPatch, not the test's ``monkeypatch``
    fixture, so a test that calls ``monkeypatch.undo()`` cannot point HOME back at the real one.
    """
    home = tmp_path_factory.mktemp("home")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOME", str(home))
        mp.setenv("USERPROFILE", str(home))
        mp.delenv("TANISHI_HOME", raising=False)
        for var in _LEGACY_DB_VARS:
            mp.delenv(var, raising=False)
        mp.setenv("TANISHI_CORE_STATE_DB", str(home / ".tanishi" / "core_state.db"))
        # The guard is on unless explicitly turned off (F01). Tests run tools with no Warden, so the suite turns it
        # off explicitly; tests about the guard force it on (registry._GUARD_ON, router._GUARD_ON) or set this.
        mp.setenv("TANISHI_GUARD", "0")
        yield home
