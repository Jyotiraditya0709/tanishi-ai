"""D27: the suite never points TanishiConfig at a database named by the developer's shell (DB_PATH)."""
import os
import subprocess
import sys
from pathlib import Path


def test_suite_clears_db_path_variables():
    assert "DB_PATH" not in os.environ
    assert "TANISHI_DB_PATH" not in os.environ


def test_a_fresh_config_uses_the_temp_home_database():
    from tanishi.core import TanishiConfig

    cfg = TanishiConfig(_env_file=None)
    assert Path(cfg.db_path).resolve().is_relative_to(Path(os.environ["HOME"]).resolve())


def test_an_exported_db_path_does_not_reach_the_suite(tmp_path):
    """A pytest session started with DB_PATH exported, as a developer's shell may do, still sees neither variable."""
    if os.environ.get("_TANISHI_D27_CHILD"):
        return
    trap = tmp_path / "owner" / "db.sqlite"
    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "DB_PATH": str(trap), "TANISHI_DB_PATH": str(trap), "_TANISHI_D27_CHILD": "1"}
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           f"{Path(__file__).relative_to(root)}::test_suite_clears_db_path_variables",
                           f"{Path(__file__).relative_to(root)}::test_a_fresh_config_uses_the_temp_home_database"],
                          cwd=root, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "2 passed" in proc.stdout
    assert not trap.exists() and not trap.parent.exists()
