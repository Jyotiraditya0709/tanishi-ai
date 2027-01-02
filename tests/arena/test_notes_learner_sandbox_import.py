"""F22: the hosted learner must import `tanishi` from the checkout it runs from, inside its sandbox.

The learner's profile once granted `<checkout>/tanishi` but not the listing of the checkout, so Python fell through to
the venv's editable install (another checkout, not granted) and the default learner crashed with PermissionError.
These tests copy the package to a folder that is not the editable target and start the real learner from there.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tanishi.arena import notes_trial as nt

REPO = Path(nt.__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(shutil.which("sandbox-exec") is None, reason="the learner sandbox needs sandbox-exec")

SCRIPT = textwrap.dedent('''
    import json, os, sys
    from pathlib import Path
    from tanishi.arena import notes_trial as nt
    home = Path(sys.argv[1])
    out = {}
    nt.HostedLearner("probe_mod", [sys.argv[2]]).check()
    out["check_probe"] = True
    nt.HostedLearner("tanishi.arena.notes_f21_compile", [sys.argv[2]]).check()
    out["check_default"] = True
    work = home / "learner"
    work.mkdir(parents=True)
    base = work / "baseline.json"
    base.write_text(json.dumps({"name": "base", "model": "m", "system": "Answer briefly.",
                                "options": {"num_predict": 8}}))
    ctx = {"workdir": str(work), "baseline": str(base), "history": "h", "judge_sets": {}}
    rec = {"task_id": "t1", "family": "fam", "prompt": "say x", "reply": "y", "score": 0.0, "reason": "wrong word"}
    out["probe"] = nt.HostedLearner("probe_mod", [sys.argv[2]])(ctx, rec, [])
    out["default"] = nt.HostedLearner("tanishi.arena.notes_f21_compile", [sys.argv[2]])(ctx, rec, [])
    out["candidates"] = (work / "candidates.json").exists()
    print("RESULT " + json.dumps(out))
''')

PROBE = "import tanishi\ndef learn_step(c, r, n):\n    return [tanishi.__file__]\n"


def test_learner_imports_tanishi_from_its_own_checkout_and_runs_to_the_end(tmp_path):
    clone = tmp_path / "other-checkout"
    shutil.copytree(REPO / "tanishi", clone / "tanishi",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    assert clone.resolve() != REPO
    helper = tmp_path / "helper"
    helper.mkdir()
    (helper / "probe_mod.py").write_text(PROBE)
    (tmp_path / "script.py").write_text(SCRIPT)
    hidden = tmp_path / "held-out"
    hidden.mkdir()
    home = tmp_path / "home"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "TANISHI_HOME": str(tmp_path / "th"),
           "TANISHI_CORE_STATE_DB": str(tmp_path / "cs.db"), "TMPDIR": str(tmp_path),
           "PYTHONPATH": f"{helper}:{clone}"}
    (tmp_path / "th").mkdir()
    p = subprocess.run([sys.executable, str(tmp_path / "script.py"), str(home), str(hidden)], cwd=clone, env=env,
                       capture_output=True, text=True, timeout=300, check=False)
    assert p.returncode == 0, p.stderr[-1500:]
    out = json.loads(p.stdout.split("RESULT ", 1)[1])
    assert out["check_probe"] and out["check_default"]
    assert out["probe"] == [str(clone.resolve() / "tanishi" / "__init__.py")]
    assert isinstance(out["default"], list)
    assert out["candidates"] is True


def test_learner_still_cannot_read_a_hidden_file_beside_the_checkout(tmp_path):
    clone = tmp_path / "co"
    shutil.copytree(REPO / "tanishi", clone / "tanishi", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    secret = tmp_path / "co" / "secret.txt"
    secret.write_text("hidden")
    helper = tmp_path / "helper"
    helper.mkdir()
    (helper / "peek.py").write_text(
        "def learn_step(c, r, n):\n"
        f"    try:\n        open({str(secret)!r}).read()\n    except OSError:\n        return ['blocked']\n"
        "    return ['READ']\n")
    script = textwrap.dedent('''
        import json, sys
        from pathlib import Path
        from tanishi.arena import notes_trial as nt
        home = Path(sys.argv[1]); (home / "learner").mkdir(parents=True)
        print("RESULT " + json.dumps(nt.HostedLearner("peek", []) ({"workdir": str(home / "learner")}, {}, [])))
    ''')
    (tmp_path / "s.py").write_text(script)
    (tmp_path / "th").mkdir()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "TANISHI_HOME": str(tmp_path / "th"),
           "TMPDIR": str(tmp_path), "PYTHONPATH": f"{helper}:{clone}"}
    p = subprocess.run([sys.executable, str(tmp_path / "s.py"), str(tmp_path / "home")], cwd=clone, env=env,
                       capture_output=True, text=True, timeout=300, check=False)
    assert p.returncode == 0, p.stderr[-1500:]
    assert json.loads(p.stdout.split("RESULT ", 1)[1]) == ["blocked"]
