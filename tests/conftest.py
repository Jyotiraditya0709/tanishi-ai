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
        mp.setenv("TANISHI_CORE_STATE_DB", str(home / ".tanishi" / "core_state.db"))
        # The guard is on unless explicitly turned off (F01). Tests run tools with no Warden, so the suite turns it
        # off explicitly; tests about the guard force it on (registry._GUARD_ON, router._GUARD_ON) or set this.
        mp.setenv("TANISHI_GUARD", "0")
        yield home
