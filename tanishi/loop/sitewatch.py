"""The interpreter's site area: what Python reads before it reads a workspace, and whether a loop run changed it.

Both arms are scored with the same interpreter, and code the candidate runs while it is scored can write wherever
that interpreter's user can. A `.pth` file or a `sitecustomize` in site-packages runs at the start of every later
interpreter, the parent's included; an edited installed or standard-library module is imported in place of the one
HEAD was scored with. Neither workspace changes, so no workspace hash can see it.

`SiteWatch` notes when a run starts and which directories make up the site area: for the runner's own interpreter
and for every interpreter started during a collaborator call, its site-packages directories (the user site too when
it is enabled), its standard-library directories and every PYTHONPATH entry, all of them walked in full, and its
prefix and executable (pyvenv.cfg, bin/), checked one level deep. An interpreter started during a call
reports itself through a small `sitecustomize` that `call()` puts first on PYTHONPATH, over a Unix socket that only
the runner reads. The report is sent before any other code in that process runs, so code run later in the process
cannot take it back. The hook then takes itself off `sys.path` and runs the next `sitecustomize`, as if it had
never been there. The directory and socket are new for each call and deleted after it.

`problems()` lists every path in the site area whose inode change time (ctime) is later than the start of the run.
The kernel sets ctime on every write, create, delete, rename and chmod, and an unprivileged process cannot set it
back. So a change that was undone (bytes written back, a file created and then deleted) still shows, and an
interpreter first seen late in a run is checked against the start of the run, not against whatever it held when it
was first seen. The runner checks each root and its direct entries (where `.pth` files and `sitecustomize` live)
before and after every call, and every path under every walked root once before it decides (a
site-packages directory under a standard library that is not one of the roots, a venv's base, is not walked).

The runner keeps Python's bytecode out of the site area for the whole run (a private PYTHONPYCACHEPREFIX), so an
honest interpreter that inherits its environment never writes there. Any change is refused, including one made by
another process on the machine: refusing is the safe direction.

Not covered here (process sandboxing, under "Needs the owner"): an interpreter started with -I, -E or -S (it never
imports the hook, so it is never reported), the directories a `.pth` file adds (editable installs), and files an
interpreter reads from anywhere else.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

SOCKET_ENV = "TANISHI_LOOP_SITE_SOCKET"
MAX_ROOTS = 64  # an interpreter reports a handful; more is someone else's report
MAX_ENTRIES = 1_000_000  # a deep check that would visit more than this is refused, not run
MAX_REPORT = 1 << 16
MAX_PROBLEMS = 5
SITE_DIR_NAMES = frozenset({"site-packages", "dist-packages"})
STARTUP_NAMES = frozenset({"sitecustomize", "usercustomize"})

# The sitecustomize every interpreter started during a call imports first. It must never fail and never change what
# the process does next: it sends its report, takes its own directory off sys.path and runs the next sitecustomize.
HOOK = r'''
def _tanishi_loop_site_report():
    import os
    import sys
    me = sys.modules.get(__name__)
    here = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
    try:
        sys.path[:] = [p for p in sys.path if os.path.realpath(os.path.abspath(p or os.curdir)) != here]
    except Exception:
        pass
    try:
        import json
        import site
        import socket
        import sysconfig
        address = os.environ.get("TANISHI_LOOP_SITE_SOCKET")
        if address:
            deep = []
            try:
                deep.extend(site.getsitepackages())
            except Exception:
                pass
            if site.ENABLE_USER_SITE:
                try:
                    deep.append(site.getusersitepackages())
                except Exception:
                    pass
            paths = sysconfig.get_paths()
            deep.extend(paths[k] for k in ("stdlib", "platstdlib", "purelib", "platlib") if paths.get(k))
            deep.extend(os.path.abspath(p) for p in os.environ.get("PYTHONPATH", "").split(os.pathsep)
                        if p and os.path.realpath(os.path.abspath(p)) != here)
            shallow = [sys.prefix, sys.exec_prefix, sys.executable, os.path.realpath(sys.executable)]
            report = json.dumps({"executable": sys.executable, "deep": deep, "shallow": shallow}).encode()
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.settimeout(2.0)
                s.connect(address)
                s.sendall(report)
            finally:
                s.close()
    except Exception:
        pass
    sys.modules.pop("sitecustomize", None)
    try:
        import sitecustomize  # noqa: F401 - the next one on sys.path, as without this hook
    except ImportError as e:
        if e.name != "sitecustomize":
            raise
    finally:
        if "sitecustomize" not in sys.modules and me is not None:
            sys.modules["sitecustomize"] = me


_tanishi_loop_site_report()
del _tanishi_loop_site_report
'''


def own_roots() -> tuple[list[str], list[str]]:
    """The site area of this interpreter, as the hook reports it for a child: (deep roots, shallow roots)."""
    import site
    import sysconfig

    deep: list[str] = []
    try:
        deep.extend(site.getsitepackages())
    except Exception:  # noqa: BLE001, S110 - an embedded or odd build without it still has sysconfig's paths
        pass
    if site.ENABLE_USER_SITE:
        try:
            deep.append(site.getusersitepackages())
        except Exception:  # noqa: BLE001, S110
            pass
    paths = sysconfig.get_paths()
    deep.extend(paths[k] for k in ("stdlib", "platstdlib", "purelib", "platlib") if paths.get(k))
    deep.extend(os.path.abspath(p) for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p)
    shallow = [sys.prefix, sys.exec_prefix, sys.executable, os.path.realpath(sys.executable)]
    return deep, shallow


def _within(path: Path, other: Path) -> bool:
    return path == other or other in path.parents


def _holds(outer: str, inner: str) -> bool:
    """`inner` is `outer` or below it (both real, absolute paths)."""
    return inner == outer or inner.startswith(outer.rstrip(os.sep) + os.sep)


def _startup(name: str) -> bool:
    """A name every interpreter's start reads: a venv's pyvenv.cfg in its prefix, and in a site directory or on
    sys.path a `.pth`, `sitecustomize` or `usercustomize`."""
    return name.endswith(".pth") or name == "pyvenv.cfg" or name.split(".", 1)[0] in STARTUP_NAMES


class SiteWatch:
    """The site area of every interpreter seen during one run, and every change made to it since the run began."""

    def __init__(self) -> None:
        self.since = time.time_ns()
        self.deep: set[Path] = set()
        self.shallow: set[Path] = set()
        self.interpreters: set[str] = {sys.executable}
        self.refused: list[str] = []  # reports that could not be accepted (too many roots): a reason to reject
        self._add(*own_roots())

    # ------------------------------------------------------------------ roots

    def _add(self, deep: Iterable[str], shallow: Iterable[str], own: Path | None = None) -> None:
        for kind, paths in ((self.deep, deep), (self.shallow, shallow)):
            for p in paths:
                if not isinstance(p, str) or not p or "\0" in p or not os.path.isabs(p):
                    continue
                path = Path(os.path.realpath(p))
                if path in kind or (own is not None and _within(path, own)):
                    continue  # known already, or this call's own hook directory
                if len(self.deep) + len(self.shallow) >= MAX_ROOTS:
                    self.refused.append(f"more than {MAX_ROOTS} site directories were reported")
                    return
                kind.add(path)

    def _accept(self, raw: bytes, own: Path | None = None) -> None:
        try:
            report = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return  # not the hook's report: nothing to learn from it
        if not isinstance(report, dict):
            return
        deep, shallow = report.get("deep"), report.get("shallow")
        exe = report.get("executable")
        if isinstance(exe, str):
            self.interpreters.add(exe)
        self._add(deep if isinstance(deep, list) else [], shallow if isinstance(shallow, list) else [], own)

    # ------------------------------------------------------------------ one call

    @contextmanager
    def call(self) -> Iterator[None]:
        """Run one collaborator call with the reporting hook first on PYTHONPATH; take in every report after it."""
        base = tempfile.mkdtemp(prefix="tl-site-")
        address = os.path.join(base, "s")
        if len(address.encode()) > 100:  # sun_path is 104 bytes on macOS
            shutil.rmtree(base, ignore_errors=True)
            base = tempfile.mkdtemp(prefix="tl-site-", dir="/tmp")  # a short path: the socket path must fit sun_path
            address = os.path.join(base, "s")
        hook = os.path.join(base, "hook")
        os.mkdir(hook, 0o700)
        with open(os.path.join(hook, "sitecustomize.py"), "w", encoding="utf-8") as f:
            f.write(HOOK)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        saved = {k: os.environ.get(k) for k in ("PYTHONPATH", SOCKET_ENV)}
        try:
            listener.bind(address)
            listener.listen(128)
            listener.setblocking(False)
            os.environ["PYTHONPATH"] = hook + (os.pathsep + saved["PYTHONPATH"] if saved["PYTHONPATH"] else "")
            os.environ[SOCKET_ENV] = address
            try:
                yield
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
                self._drain(listener, Path(os.path.realpath(base)))
        finally:
            listener.close()
            shutil.rmtree(base, ignore_errors=True)

    def _drain(self, listener: socket.socket, own: Path) -> None:
        """Every report waiting on the socket. A process that has exited has already sent all it will send."""
        while True:
            try:
                conn, _ = listener.accept()
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return
            with conn:
                conn.setblocking(True)
                conn.settimeout(0.5)
                chunks, size = [], 0
                try:
                    while size <= MAX_REPORT:
                        chunk = conn.recv(8192)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        size += len(chunk)
                except OSError:
                    continue  # a connection that never finished its report is not a report
                if size <= MAX_REPORT:
                    self._accept(b"".join(chunks), own)

    # ------------------------------------------------------------------ the check

    def problems(self, *, deep: bool, skip: Iterable[Path] = (), around: Iterable[Path] = ()) -> list[str]:
        """Every path in the site area changed since the run began (at most MAX_PROBLEMS), as readable lines.

        Always: each root itself (a root directory's ctime moves when an entry is added, removed or renamed in it)
        and, in it, every startup file (`*.pth`, `sitecustomize`, `usercustomize`, `pyvenv.cfg`). With `deep`: every path under
        every walked root as well (an installed module edited in place). Roots inside or around a path in `skip`
        (the workspaces), and roots that hold a path in `around` (the repo, whose .git moves while the runner reads
        it), are left to their own checks; a root inside the repo (its ignored .venv) is still checked."""
        out = list(self.refused[:1])
        skip_s = [os.path.realpath(x) for x in skip]
        around_s = [os.path.realpath(x) for x in around]
        walked = {str(p) for p in self.deep} if deep else set()
        budget = [MAX_ENTRIES]
        for root in sorted({str(p) for p in self.deep | self.shallow}):
            if len(out) >= MAX_PROBLEMS:
                break
            if any(_holds(root, x) or _holds(x, root) for x in skip_s) or any(_holds(root, a) for a in around_s):
                continue
            self._check_root(root, root in walked, walked, out, budget)
        return out[:MAX_PROBLEMS]

    def _changed(self, path: str, entry: os.DirEntry | None, out: list[str]) -> os.stat_result | None:
        try:
            st = entry.stat(follow_symlinks=False) if entry is not None else os.lstat(path)
        except FileNotFoundError:
            if entry is not None:
                out.append(f"{path} was removed while it was checked")
            return None  # a root that is not there: one made later has a later ctime and is found then
        except OSError as e:
            out.append(f"{path} could not be read ({type(e).__name__})")
            return None
        if st.st_ctime_ns > self.since:
            out.append(f"{path} changed")
        return st

    def _check_root(self, root: str, recurse: bool, walked: set[str], out: list[str], budget: list[int]) -> None:
        st = self._changed(root, None, out)
        if st is None or not stat.S_ISDIR(st.st_mode):
            return
        stack = [root]
        while stack and len(out) < MAX_PROBLEMS:
            d = stack.pop()
            try:
                with os.scandir(d) as it:
                    entries = list(it)
            except OSError as e:
                out.append(f"{d} could not be listed ({type(e).__name__})")
                continue
            budget[0] -= len(entries)
            if budget[0] < 0:
                out.append(f"the site area holds more than {MAX_ENTRIES} paths and was not checked")
                return
            for e in entries:
                if not recurse and not _startup(e.name):
                    continue
                est = self._changed(e.path, e, out)
                if len(out) >= MAX_PROBLEMS:
                    return
                # A root inside this one is walked as its own root; another interpreter's site-packages under a
                # standard library (a venv's base) is not on this interpreter's path.
                if (recurse and est is not None and stat.S_ISDIR(est.st_mode) and e.path not in walked
                        and e.name not in SITE_DIR_NAMES):
                    stack.append(e.path)
