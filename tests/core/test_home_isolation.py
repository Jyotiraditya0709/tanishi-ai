"""D23: a TanishiConfig resolves its default tanishi_home when it is built, never once at import.

The hole (found by the F07 breaker): ``tanishi_home`` defaulted to ``Path.home() / ".tanishi"`` evaluated when
``tanishi.core`` was imported, which in the suite happens at collection, before the autouse fixture moves HOME. A test
that later built a fresh config therefore pointed at the import-time home, and ``model_post_init`` made folders there.

Every check runs in a child process whose HOME is a temp folder from the start, so nothing here can reach the real
home even when the product is wrong: the "import-time home" is itself a temp folder, and the assertions name it.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _run_child(tmp_path: Path, body: str) -> None:
    """Run ``body`` in a fresh interpreter with HOME=<tmp>/import_home and no TANISHI_HOME; fail on non-zero exit."""
    import_home = tmp_path / "import_home"
    import_home.mkdir()
    work = tmp_path / "cwd"
    work.mkdir()
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TMPDIR") if k in os.environ}
    env.update(
        HOME=str(import_home),
        USERPROFILE=str(import_home),
        LANG="C.UTF-8",
        PYTHONPATH=str(ROOT),
        PYTHONDONTWRITEBYTECODE="1",
        TANISHI_CORE_STATE_DB=str(tmp_path / "core_state.db"),
        TANISHI_GUARD="0",
        TANISHI_WARDEN_SOCK=str(tmp_path / "no-warden.sock"),
        T_ROOT=str(tmp_path),
    )
    proc = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(body)],
        cwd=work, env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert proc.returncode == 0, f"child failed\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"


_PRELUDE = """
    import os
    from pathlib import Path
    root = Path(os.environ["T_ROOT"])
    import_home = root / "import_home"
    import tanishi.core as core                      # import with HOME = import_home, as at test collection
    from tanishi.core import TanishiConfig
    later = root / "later_home"
    later.mkdir()
    os.environ["HOME"] = str(later)                  # what tests/conftest.py does in its fixture, after import
    os.environ["USERPROFILE"] = str(later)
    os.environ.pop("TANISHI_HOME", None)
"""


def test_config_built_after_home_moves_follows_the_new_home(tmp_path):
    _run_child(tmp_path, _PRELUDE + """
    cfg = TanishiConfig(_env_file=None)
    assert cfg.tanishi_home == later / ".tanishi", cfg.tanishi_home
    for p in (cfg.memory_path, cfg.skills_path, cfg.logs_path, cfg.db_path):
        assert later in Path(p).parents, p
    assert (later / ".tanishi" / "memory").is_dir()
    assert not (import_home / ".tanishi").exists(), "config wrote under the import-time home"
    """)


def test_get_config_singleton_built_after_home_moves_follows_it(tmp_path):
    _run_child(tmp_path, _PRELUDE + """
    core._config = None
    cfg = core.get_config()
    assert cfg.tanishi_home == later / ".tanishi", cfg.tanishi_home
    assert not (import_home / ".tanishi").exists(), "get_config wrote under the import-time home"
    """)


def test_tanishi_home_env_set_after_import_wins(tmp_path):
    _run_child(tmp_path, _PRELUDE + """
    chosen = root / "chosen"
    os.environ["TANISHI_HOME"] = str(chosen)
    cfg = TanishiConfig(_env_file=None)
    assert cfg.tanishi_home == chosen, cfg.tanishi_home
    assert (chosen / "logs").is_dir()
    assert not (import_home / ".tanishi").exists()
    assert not (later / ".tanishi").exists()
    """)


def test_tilde_and_empty_tanishi_home_resolve_against_the_current_home(tmp_path):
    _run_child(tmp_path, _PRELUDE + """
    os.environ["TANISHI_HOME"] = "~/th"
    cfg = TanishiConfig(_env_file=None)
    assert cfg.tanishi_home == later / "th", cfg.tanishi_home
    assert not Path("~").exists(), "a literal '~' folder was made in the working directory"

    os.environ["TANISHI_HOME"] = ""
    cfg = TanishiConfig(_env_file=None)
    assert cfg.tanishi_home == later / ".tanishi", cfg.tanishi_home
    assert not Path("memory").exists(), "an empty TANISHI_HOME made folders in the working directory"
    assert not (import_home / ".tanishi").exists()
    """)


def test_mcp_client_config_lives_under_the_current_tanishi_home(tmp_path):
    _run_child(tmp_path, _PRELUDE + """
    chosen = root / "chosen"
    os.environ["TANISHI_HOME"] = str(chosen)
    core._config = None
    from tanishi.tools.mcp_client import MCPClientManager
    mgr = MCPClientManager()
    assert mgr.config_path == chosen / "mcp_servers.json", mgr.config_path
    assert not (import_home / ".tanishi").exists()
    assert not (later / ".tanishi").exists()
    """)
