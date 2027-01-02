"""F05 rule-3 strengthener for tanishi.loop.sitewatch: the limits, the boundaries and the fallbacks of the site check.

Files are real, in a temp folder; sockets and the directory listing are stood in for where the order or the failure
has to be exact. No interpreter is started.
"""
from __future__ import annotations

import inspect
import os
import site
import tempfile
import time
import typing
from pathlib import Path

import pytest
from f04_rule3_helpers import fresh

from tanishi.loop import sitewatch as S


def _watch():
    w = S.SiteWatch()
    w.deep, w.shallow, w.refused = set(), set(), []
    return w


def test_every_annotation_in_sitewatch_resolves():
    copy = fresh("tanishi.loop.sitewatch")
    seen = 0
    for obj in vars(copy).values():
        if getattr(obj, "__module__", None) != copy.__name__:
            continue
        if inspect.isfunction(obj) or inspect.isclass(obj):
            typing.get_type_hints(obj)
            seen += 1
        if inspect.isclass(obj):
            for member in vars(obj).values():
                fn = getattr(member, "__wrapped__", member)
                if inspect.isfunction(fn):
                    typing.get_type_hints(fn)
                    seen += 1
    assert seen > 10


def test_problems_takes_deep_skip_and_around_by_keyword_only():
    p = inspect.signature(fresh("tanishi.loop.sitewatch").SiteWatch.problems).parameters
    assert [n for n, x in p.items() if x.kind is inspect.Parameter.KEYWORD_ONLY] == ["deep", "skip", "around"]
    with pytest.raises(TypeError):
        _watch().problems(True)


def test_limits_are_the_documented_ones():
    S = fresh("tanishi.loop.sitewatch")
    assert S.MAX_ROOTS == 64 and S.MAX_ENTRIES == 1_000_000 and S.MAX_REPORT == 65536 and S.MAX_PROBLEMS == 5


# ---------------------------------------------------------------- roots


def test_the_root_limit_counts_deep_and_shallow_roots_together():
    w = _watch()
    w.shallow = {Path(f"/tmp/tanishi-sw-shallow-{i}") for i in range(10)}
    w._add([f"/tmp/tanishi-sw-deep-{i}" for i in range(100)], [])
    assert len(w.deep) == S.MAX_ROOTS - 10 and len(w.deep) + len(w.shallow) == S.MAX_ROOTS
    assert w.refused == [f"more than {S.MAX_ROOTS} site directories were reported"]


def test_an_unusable_root_is_skipped_and_the_ones_after_it_are_kept():
    w = _watch()
    w._add(["relative/path", "", 7, "/tmp/tanishi-sw-ok\0bad", "/tmp/tanishi-sw-ok"], [])
    assert {p.name for p in w.deep} == {"tanishi-sw-ok"}


def test_own_roots_survive_a_site_module_that_raises(monkeypatch):
    monkeypatch.setattr(site, "getsitepackages", lambda: (_ for _ in ()).throw(RuntimeError("odd build")))
    monkeypatch.setattr(site, "ENABLE_USER_SITE", True)
    monkeypatch.setattr(site, "getusersitepackages", lambda: (_ for _ in ()).throw(RuntimeError("odd build")))
    deep, shallow = S.own_roots()
    assert deep and shallow  # sysconfig's paths and the prefixes are still there


# ---------------------------------------------------------------- one directory entry


def test_a_path_whose_ctime_equals_the_start_is_not_a_change(tmp_path):
    f = tmp_path / "f"
    f.write_text("x")
    w = _watch()
    w.since = os.lstat(f).st_ctime_ns
    out: list[str] = []
    assert w._changed(str(f), None, out) is not None and out == []
    w.since -= 1
    w._changed(str(f), None, out)
    assert out == [f"{f} changed"]


def test_a_link_is_judged_by_itself_not_by_what_it_points_at(tmp_path):
    link = tmp_path / "dangling"
    link.symlink_to(tmp_path / "nowhere")
    w = _watch()
    w.since = time.time_ns() + 10**12
    out: list[str] = []
    with os.scandir(tmp_path) as it:
        entry = next(iter(it))
    st = w._changed(str(link), entry, out)
    assert st is not None and out == []


def test_a_missing_entry_is_reported_but_a_missing_root_is_not(tmp_path):
    w = _watch()
    out: list[str] = []
    assert w._changed(str(tmp_path / "gone"), None, out) is None and out == []
    assert w._check_root(str(tmp_path / "gone"), True, set(), out, [10]) is None and out == []


def _settled(tmp_path, names):
    """A folder of files whose ctimes are all after the watch began, in a root that itself did not change."""
    root = tmp_path / "root"
    root.mkdir()
    for n in names:
        (root / n).write_text("a")
    time.sleep(0.05)
    w = _watch()
    w.since = os.lstat(root).st_ctime_ns
    time.sleep(0.05)
    for n in names:
        with open(root / n, "a") as f:
            f.write("b")  # a write moves the file's ctime, not the folder's
    assert os.lstat(root).st_ctime_ns <= w.since
    return w, root


def test_a_full_problem_list_stops_the_walk(tmp_path):
    w, root = _settled(tmp_path, [f"f{i}" for i in range(6)])
    out = ["already"] * S.MAX_PROBLEMS
    w._check_root(str(root), True, {str(root)}, out, [100])
    assert out == ["already"] * S.MAX_PROBLEMS


def test_the_walk_stops_as_soon_as_the_list_is_full(tmp_path):
    w, root = _settled(tmp_path, [f"f{i}" for i in range(6)])
    out = ["already"] * (S.MAX_PROBLEMS - 2)
    w._check_root(str(root), True, {str(root)}, out, [100])
    assert len(out) == S.MAX_PROBLEMS


def test_the_root_loop_stops_once_the_list_is_full():
    w = _watch()
    w.deep = {Path(f"/tmp/tanishi-sw-root-{i}") for i in range(4)}
    calls = []
    w._check_root = lambda root, recurse, walked, out, budget: (calls.append(root), out.extend(["p"] * S.MAX_PROBLEMS))
    assert w.problems(deep=False) == ["p"] * S.MAX_PROBLEMS
    assert len(calls) == 1


class _FakeEntries:
    """os.scandir stand-in: listing `order_dir` gives these entries in this order; another folder fails."""

    def __init__(self, real, order_dir, names, broken=()):
        self.real, self.order_dir, self.names, self.broken = real, str(order_dir), list(names), {str(b) for b in broken}

    def __call__(self, path):
        path = str(path)
        if path in self.broken:
            raise PermissionError(path)
        if path != self.order_dir:
            return self.real(path)
        with self.real(path) as it:
            by_name = {e.name: e for e in it}
        entries = [by_name[n] for n in self.names]

        class _Ctx:
            def __enter__(self):
                return iter(entries)

            def __exit__(self, *exc):
                return False
        return _Ctx()


def test_an_unreadable_folder_does_not_end_the_walk(tmp_path, monkeypatch):
    root = tmp_path / "root"
    for d in "abc":
        (root / d).mkdir(parents=True)
    time.sleep(0.05)
    w = _watch()
    w.since = time.time_ns()
    time.sleep(0.05)
    for d in "bc":
        (root / d / "x").write_text("new")  # changed after the watch began
    monkeypatch.setattr(S.os, "scandir", _FakeEntries(os.scandir, root, ["b", "c", "a"], broken=[root / "a"]))
    out: list[str] = []
    w._check_root(str(root), True, {str(root)}, out, [100])
    assert sum("could not be listed" in line for line in out) == 1
    assert {Path(line.split(" ")[0]).parent.name for line in out if line.endswith(" changed") and "/x " in line} == {
        "b", "c"}


def test_a_shallow_root_still_finds_a_startup_file_after_other_names(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    for n in ("a.txt", "b.txt", "c.pth"):
        (root / n).write_text("x")
    w = _watch()
    w.since = 0
    monkeypatch.setattr(S.os, "scandir", _FakeEntries(os.scandir, root, ["a.txt", "b.txt", "c.pth"]))
    out: list[str] = []
    w._check_root(str(root), False, set(), out, [100])
    assert out[-1].endswith("c.pth changed") and not any("a.txt" in line or "b.txt" in line for line in out)


def test_the_entry_budget_is_spent_per_listing_and_its_message_names_the_limit(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    for i in range(3):
        (root / f"f{i}").write_text("x")
    w = _watch()
    w.since = time.time_ns() + 10**12
    out: list[str] = []
    budget = [3]
    w._check_root(str(root), True, {str(root)}, out, budget)
    assert out == [] and budget == [0]
    w._check_root(str(root), True, {str(root)}, out, budget)
    assert out == [f"the site area holds more than {S.MAX_ENTRIES} paths and was not checked"]


def test_the_startup_names():
    for name in ("x.pth", "pyvenv.cfg", "sitecustomize.py", "usercustomize.pyc", "sitecustomize"):
        assert S._startup(name), name
    for name in ("mod.py", "sitecustomizeX.py", "pyvenv.cfg.bak", "a.sitecustomize", "pth"):
        assert not S._startup(name), name
    assert S._startup("sitecustomize.cpython-312.pyc")


# ---------------------------------------------------------------- the report socket


class _Conn:
    def __init__(self, chunks):
        self.chunks, self.calls = list(chunks), []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def setblocking(self, flag):
        self.calls.append(("setblocking", flag))

    def settimeout(self, t):
        self.calls.append(("settimeout", t))

    def recv(self, n):
        self.calls.append(("recv", n))
        return self.chunks.pop(0) if self.chunks else b""


class _Listener:
    def __init__(self, *conns):
        self.conns = list(conns)

    def accept(self):
        if not self.conns:
            raise BlockingIOError
        return self.conns.pop(0), None


def _report(size, root):
    base = b'{"deep": ["' + root.encode() + b'"], "pad": "'
    tail = b'"}'
    return base + b"x" * (size - len(base) - len(tail)) + tail


def _drained(chunks):
    w = _watch()
    conn = _Conn(chunks)
    w._drain(_Listener(conn), Path("/tmp/tanishi-sw-own"))
    return w, conn


def test_drain_reads_blocking_with_a_half_second_timeout_in_8k_pieces():
    w, conn = _drained([_report(100, "/tmp/tanishi-sw-r1")])
    assert ("setblocking", True) in conn.calls and ("settimeout", 0.5) in conn.calls
    assert {c for c in conn.calls if c[0] == "recv"} == {("recv", 8192)}
    assert {p.name for p in w.deep} == {"tanishi-sw-r1"}


@pytest.mark.parametrize(("size", "taken"), [(50_000, True), (S.MAX_REPORT, True), (S.MAX_REPORT + 1, False),
                                             (70_000, False), (140_000, False)])
def test_a_report_is_taken_up_to_the_size_limit_and_not_beyond(size, taken):
    blob = _report(size, "/tmp/tanishi-sw-r2")
    chunks = [blob[i:i + 8192] for i in range(0, len(blob), 8192)]
    w, _ = _drained(chunks)
    assert bool(w.deep) is taken


def test_a_connection_that_never_finishes_is_dropped_quietly():
    class Stuck(_Conn):
        def recv(self, n):
            raise TimeoutError("no report")

    w = _watch()
    w._drain(_Listener(Stuck([]), _Conn([_report(100, "/tmp/tanishi-sw-r3")])), Path("/tmp/tanishi-sw-own"))
    assert {p.name for p in w.deep} == {"tanishi-sw-r3"}  # and the next connection is still read


# ---------------------------------------------------------------- one call


def test_the_hook_folder_is_private_and_the_socket_queue_is_128(monkeypatch):
    old = os.umask(0)
    try:
        real_socket = S.socket.socket
        seen = {}

        class Rec(real_socket):
            def listen(self, backlog=None):
                seen["backlog"] = backlog
                return super().listen(backlog)

        monkeypatch.setattr(S, "socket", type("NS", (), {"socket": Rec, "AF_UNIX": S.socket.AF_UNIX,
                                                         "SOCK_STREAM": S.socket.SOCK_STREAM}))
        w = _watch()
        with w.call():
            hook = Path(os.environ["PYTHONPATH"].split(os.pathsep)[0])
            assert (hook.stat().st_mode & 0o777) == 0o700
            assert (hook / "sitecustomize.py").read_text() == S.HOOK
        assert seen["backlog"] == 128
    finally:
        os.umask(old)


def test_the_call_cleans_up_leniently_even_with_a_long_temp_path(tmp_path, monkeypatch):
    long_dir = tmp_path / ("d" * 90)
    long_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(long_dir))
    removed = []
    real = S.shutil.rmtree
    monkeypatch.setattr(S.shutil, "rmtree", lambda path, **kw: (removed.append(kw), real(path, **kw)))
    w = _watch()
    with w.call():
        assert len(os.environ[S.SOCKET_ENV].encode()) <= 100  # it fell back to a short path
    assert removed == [{"ignore_errors": True}, {"ignore_errors": True}]


def test_the_watch_methods_run_here_and_keep_annotations_that_resolve(tmp_path):
    w = _watch()
    w._add(["/tmp/tanishi-sw-x"], ["/tmp/tanishi-sw-y"], own=None)
    w._accept(b'{"deep": ["/tmp/tanishi-sw-z"], "executable": "/x/python"}', own=tmp_path)
    assert {p.name for p in w.deep} == {"tanishi-sw-x", "tanishi-sw-z"} and "/x/python" in w.interpreters
    f = tmp_path / "f"
    f.write_text("x")
    out: list[str] = []
    assert w._changed(str(f), None, out) is not None
    assert w.problems(deep=False, skip=[tmp_path], around=[tmp_path]) == []
    for fn in (S.SiteWatch._add, S.SiteWatch._accept, S.SiteWatch._changed, S.SiteWatch.problems,
               S.SiteWatch._check_root, S.SiteWatch._drain, S.SiteWatch.call.__wrapped__, S.own_roots, S._startup):
        typing.get_type_hints(fn)
    assert typing.get_type_hints(S.SiteWatch._add)["own"] == Path | None
    assert typing.get_type_hints(S.SiteWatch._changed)["entry"] == os.DirEntry | None
    kinds = {n: p.kind for n, p in inspect.signature(S.SiteWatch.problems).parameters.items()}
    assert kinds["deep"] is inspect.Parameter.KEYWORD_ONLY and kinds["skip"] is inspect.Parameter.KEYWORD_ONLY


def test_an_accept_that_fails_with_an_os_error_ends_the_drain_quietly():
    class Broken:
        def accept(self):
            raise OSError("the listener was closed")

    w = _watch()
    w._drain(Broken(), Path("/tmp/tanishi-sw-own"))  # returns; reads nothing
    assert w.deep == set() and w.refused == []


def test_accept_takes_a_report_and_keeps_its_annotations(tmp_path):
    w = _watch()
    w._accept(b'{"deep": ["/tmp/tanishi-sw-a1"], "shallow": ["/tmp/tanishi-sw-a2"]}')
    w._accept(b"not json")
    w._accept(b"[1, 2]")
    assert {p.name for p in w.deep} == {"tanishi-sw-a1"} and {p.name for p in w.shallow} == {"tanishi-sw-a2"}
    hints = typing.get_type_hints(S.SiteWatch._accept)
    assert hints["own"] == Path | None and hints["raw"] is bytes and hints["return"] is type(None)


def test_problems_is_called_by_keyword_and_keeps_its_annotations(tmp_path):
    w = _watch()
    w.deep = {tmp_path}
    w.since = time.time_ns() + 10**12
    assert w.problems(deep=True) == [] and w.problems(deep=False, skip=(), around=()) == []
    with pytest.raises(TypeError):
        w.problems(True)
    hints = typing.get_type_hints(S.SiteWatch.problems)
    assert hints["deep"] is bool and hints["return"] == list[str]
    assert inspect.signature(S.SiteWatch.problems).parameters["deep"].kind is inspect.Parameter.KEYWORD_ONLY


def test_entry_budget_constant_is_a_million():
    assert S.MAX_ENTRIES == 1_000_000 and isinstance(S.MAX_ENTRIES, int)
    assert str(S.MAX_ENTRIES) == "1000000"
