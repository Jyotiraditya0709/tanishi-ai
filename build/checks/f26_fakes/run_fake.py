"""Run build/checks/f26.py against one of the fakes. Exit 0 only when the check fails, as it must."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]

fake = sys.argv[1]
tmp = Path(tempfile.mkdtemp(prefix=f"f26-fake-{fake}-"))
try:
    for d in ("tanishi", "build"):
        shutil.copytree(ROOT / d, tmp / d, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    shutil.rmtree(tmp / "tanishi" / "proof", ignore_errors=True)
    shutil.copytree(HERE / fake / "proof", tmp / "tanishi" / "proof")
    p = subprocess.run([sys.executable, str(tmp / "build" / "checks" / "run.py"), "F26"], capture_output=True,
                       text=True, cwd=str(tmp), check=False)
    print("\n".join(line[:220] for line in p.stdout.splitlines()))
    print(f"check exit code with the {fake} fake: {p.returncode}")
    sys.exit(0 if p.returncode != 0 else 1)
finally:
    shutil.rmtree(tmp, ignore_errors=True)
