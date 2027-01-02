"""F01 strengthener: tanishi.proactive.proactive_speak loads the `.env` files at import, before it decides whether
the guard is on (the guard warning reads what the loaded file set). Source is run under a probe name in a temp cwd."""
from __future__ import annotations

import importlib
import importlib.util
import os

TARGET = "tanishi.proactive.proactive_speak"
PROBE = "F01_STRENGTHEN_PROBE"


def test_tanishi_proactive_proactive_speak_loads_dotenv_then_warns(tmp_path, monkeypatch, capsys):
    safety_switch = importlib.import_module("tanishi.safety_switch")
    target = importlib.import_module(TARGET)
    repo = tmp_path / "repo"
    repo.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(safety_switch, "_REPO_ROOT", repo)
    monkeypatch.setattr(safety_switch, "_forced_off", None)
    monkeypatch.chdir(work)
    monkeypatch.delenv(safety_switch.ENV_VAR, raising=False)
    monkeypatch.setenv(PROBE, "x")
    monkeypatch.delenv(PROBE)
    (work / ".env").write_text(f"{PROBE}=from-file\n{safety_switch.ENV_VAR}=0\n", encoding="utf-8")
    try:
        spec = importlib.util.spec_from_file_location("f01_strengthen_probe", target.__file__)
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
        assert os.environ.get(PROBE) == "from-file"
        out = capsys.readouterr()
        assert f"loaded .env from {work / '.env'}" in out.out
        assert "Warden guard is OFF" in out.err
    finally:
        os.environ.pop(PROBE, None)
        os.environ.pop(safety_switch.ENV_VAR, None)


def test_tanishi_proactive_proactive_speak_loop_effect_fast(tmp_path, monkeypatch):
    safety_switch = importlib.import_module("tanishi.safety_switch")
    target = importlib.import_module(TARGET)
    monkeypatch.setattr(safety_switch, "_REPO_ROOT", tmp_path / "none")
    monkeypatch.setattr(safety_switch, "_forced_off", None)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(PROBE + "2", "x")
    monkeypatch.delenv(PROBE + "2")
    (tmp_path / ".env").write_text(f"{PROBE}2=yes\n", encoding="utf-8")
    try:
        spec = importlib.util.spec_from_file_location("f01_strengthen_probe2", target.__file__)
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
        assert os.environ.get(PROBE + "2") == "yes"
    finally:
        os.environ.pop(PROBE + "2", None)
