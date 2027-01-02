"""F05 strengthener: focused tests of tanishi.loop.sitewatch, from its docstrings (flip rule 3, F09 tooling).

Each test pins one documented behaviour of the site-area watch: which roots an interpreter reports, how reports
are taken in (and refused), what a call() sets up and puts back, and what problems() finds, shallow and deep, with
its skip/around rules and its limits. Each watch here is pointed at roots under tmp_path only (its own interpreter's
roots are cleared), so nothing outside the test's directory is read.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from tanishi.loop import sitewatch as S


def real(p) -> Path:
    return Path(os.path.realpath(p))


def watch_of(*deep, shallow=()) -> S.SiteWatch:
    """A watch over exactly these roots, started now (after everything that exists under them was made)."""
    w = S.SiteWatch()
    w.deep = {real(p) for p in deep}
    w.shallow = {real(p) for p in shallow}
    w.refused = []
    newest = 0
    for root in [*deep, *shallow]:
        for dirpath, dirnames, filenames in os.walk(root):
            for name in [dirpath, *[os.path.join(dirpath, n) for n in dirnames + filenames]]:
                newest = max(newest, os.lstat(name).st_ctime_ns)
    w.since = max(w.since, newest)
    return w


def put(root: Path, rel: str, text: str = "x") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


def touch(p: Path) -> None:
    p.write_text(p.read_text() + "#")


# ---------------------------------------------------------------- small helpers


def test_holds_and_within_mean_the_path_itself_or_below_it():
    assert S._holds("/a/b", "/a/b") and S._holds("/a/b", "/a/b/c") and S._holds("/a/b/", "/a/b/c")
    assert not S._holds("/a/b", "/a/bc") and not S._holds("/a/b/c", "/a/b")
    assert S._within(Path("/a/b"), Path("/a/b")) and S._within(Path("/a/b/c"), Path("/a"))
    assert not S._within(Path("/a"), Path("/a/b")) and not S._within(Path("/ab"), Path("/a"))


@pytest.mark.parametrize("name, ok", [
    ("x.pth", True), ("pyvenv.cfg", True), ("sitecustomize.py", True), ("usercustomize.py", True),
    ("sitecustomize", True), ("sitecustomize.cpython-312.pyc", True), ("x.pth.bak", False), ("pyvenv.cfg.old", False),
    ("mysitecustomize.py", False), ("site.py", False), ("pth", False),
])
def test_startup_names_are_pth_pyvenv_cfg_and_the_customize_modules(name, ok):
    assert S._startup(name) is ok


def test_own_roots_are_this_interpreters_site_stdlib_pythonpath_and_prefix(monkeypatch, tmp_path):
    import site
    import sysconfig

    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(["rel_entry", "", str(tmp_path / "abs")]))
    deep, shallow = S.own_roots()
    for p in site.getsitepackages():
        assert p in deep
    assert sysconfig.get_paths()["stdlib"] in deep
    assert deep[-2:] == [os.path.abspath("rel_entry"), str(tmp_path / "abs")]
    assert shallow == [sys.prefix, sys.exec_prefix, sys.executable, os.path.realpath(sys.executable)]


def test_own_roots_includes_the_user_site_only_when_it_is_enabled(monkeypatch):
    import site

    monkeypatch.setattr(site, "ENABLE_USER_SITE", True)
    assert site.getusersitepackages() in S.own_roots()[0]
    monkeypatch.setattr(site, "ENABLE_USER_SITE", False)
    monkeypatch.setattr(site, "getsitepackages", lambda: (_ for _ in ()).throw(AttributeError("embedded")))
    deep, _ = S.own_roots()
    assert site.getusersitepackages() not in deep and deep  # sysconfig's paths still come


def test_a_new_watch_knows_its_own_interpreter_and_starts_now():
    import time

    before = time.time_ns()
    w = S.SiteWatch()
    deep, shallow = S.own_roots()
    assert w.since >= before and w.interpreters == {sys.executable} and w.refused == []
    assert {real(p) for p in deep if os.path.isabs(p)} <= w.deep
    assert {real(p) for p in shallow} <= w.shallow


# ---------------------------------------------------------------- taking reports in


def test_add_takes_absolute_str_paths_once_as_real_paths_and_skips_the_rest(tmp_path):
    w = watch_of()
    (tmp_path / "d").mkdir()
    os.symlink(tmp_path / "d", tmp_path / "link")
    w._add([str(tmp_path / "link"), str(tmp_path / "d"), "relative/x", "", 3, "/bad\0path", None],
           [str(tmp_path / "s")])
    assert w.deep == {real(tmp_path / "d")} and w.shallow == {real(tmp_path / "s")}


def test_add_leaves_out_the_calls_own_hook_directory(tmp_path):
    w = watch_of()
    own = real(tmp_path / "base")
    w._add([str(own / "hook"), str(own), str(tmp_path / "other")], [], own)
    assert w.deep == {real(tmp_path / "other")}


def test_add_refuses_a_report_past_max_roots_once(monkeypatch, tmp_path):
    w = watch_of(tmp_path / "r0")
    monkeypatch.setattr(S, "MAX_ROOTS", 2)
    w._add([str(tmp_path / "r1"), str(tmp_path / "r2"), str(tmp_path / "r3")], [str(tmp_path / "s")])
    assert w.deep == {real(tmp_path / "r0"), real(tmp_path / "r1")}
    assert w.refused == ["more than 2 site directories were reported"]
    w._add([str(tmp_path / "r0")], [])  # a known root is not a new one
    assert len(w.refused) == 1


def test_accept_reads_the_hooks_json_and_ignores_anything_else(tmp_path):
    w = watch_of()
    for raw in (b"\xff\xfe", b"not json", b"[1, 2]", b'"text"'):
        w._accept(raw)
    assert w.deep == set() and w.interpreters == {sys.executable}
    w._accept(json.dumps({"executable": "/x/python", "deep": str(tmp_path), "shallow": [str(tmp_path / "s")]}).encode())
    assert w.interpreters == {sys.executable, "/x/python"} and w.deep == set()
    assert w.shallow == {real(tmp_path / "s")}
    w._accept(json.dumps({"executable": 3, "deep": [str(tmp_path / "d")], "shallow": None}).encode())
    assert w.deep == {real(tmp_path / "d")} and w.interpreters == {sys.executable, "/x/python"}


# ---------------------------------------------------------------- one call


def test_call_puts_its_hook_first_on_pythonpath_then_restores_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "theirs"))
    monkeypatch.delenv(S.SOCKET_ENV, raising=False)
    w = watch_of()
    with w.call():
        first = os.environ["PYTHONPATH"].split(os.pathsep)
        assert first[1:] == [str(tmp_path / "theirs")]
        hook = Path(first[0])
        assert (hook / "sitecustomize.py").read_text() == S.HOOK
        address = os.environ[S.SOCKET_ENV]
        assert Path(address).parent == hook.parent and len(address.encode()) <= 100
        assert stat_is_socket(address)
    assert os.environ["PYTHONPATH"] == str(tmp_path / "theirs") and S.SOCKET_ENV not in os.environ
    assert not hook.parent.exists()


def stat_is_socket(path: str) -> bool:
    import stat

    return stat.S_ISSOCK(os.lstat(path).st_mode)


def test_call_without_a_pythonpath_sets_only_the_hook_and_unsets_it_after(monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv(S.SOCKET_ENV, "/previous/socket")
    w = watch_of()
    with w.call():
        assert os.pathsep not in os.environ["PYTHONPATH"]
    assert "PYTHONPATH" not in os.environ and os.environ[S.SOCKET_ENV] == "/previous/socket"


def test_call_restores_the_environment_when_the_call_raises(monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    w = watch_of()
    with pytest.raises(KeyError), w.call():
        raise KeyError("x")
    assert "PYTHONPATH" not in os.environ


def test_a_child_interpreter_reports_its_roots_but_not_the_hook(monkeypatch, tmp_path):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    extra = tmp_path / "extra"
    extra.mkdir()
    w = watch_of()
    with w.call():
        hook = os.environ["PYTHONPATH"]
        env = {**os.environ, "PYTHONPATH": hook + os.pathsep + str(extra)}
        subprocess.run([sys.executable, "-c", "pass"], env=env, check=True, timeout=60)
    assert real(extra) in w.deep
    assert not [p for p in w.deep | w.shallow if str(p).startswith(os.path.realpath(Path(hook).parent))]
    assert real(sys.prefix) in w.shallow


def test_call_moves_its_socket_to_a_short_path_when_tmpdir_is_long(monkeypatch, tmp_path):
    long_dir = tmp_path / ("d" * 90)
    long_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(long_dir))
    w = watch_of()
    with w.call():
        address = os.environ[S.SOCKET_ENV]
        assert address.startswith("/tmp/tl-site-") and len(address.encode()) <= 100
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.connect(address)
        client.sendall(json.dumps({"executable": "/long/python", "deep": [], "shallow": []}).encode())
        client.close()
    assert "/long/python" in w.interpreters and os.listdir(long_dir) == []
    assert not os.path.exists(os.path.dirname(address))


def _send_in_background(address: str, data: bytes) -> threading.Thread:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(address)

    def go():
        try:
            client.sendall(data)
        except OSError:
            pass
        finally:
            client.close()

    t = threading.Thread(target=go)
    t.start()
    return t


def _report(exe: str, size: int) -> bytes:
    body = json.dumps({"executable": exe, "deep": [], "shallow": []})
    return (body + " " * (size - len(body))).encode()


def test_drain_takes_a_report_of_max_report_bytes_and_drops_a_longer_one():
    w = watch_of()
    with w.call():
        address = os.environ[S.SOCKET_ENV]
        threads = [_send_in_background(address, _report("/exact/python", S.MAX_REPORT)),
                   _send_in_background(address, _report("/over/python", S.MAX_REPORT + 1))]
    for t in threads:
        t.join(timeout=10)
    assert "/exact/python" in w.interpreters and "/over/python" not in w.interpreters


def test_drain_skips_a_connection_that_never_finishes_and_reads_the_next():
    w = watch_of()
    with w.call():
        address = os.environ[S.SOCKET_ENV]
        silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        silent.connect(address)
        silent.sendall(b'{"executable": "/silent/python"')
        _send_in_background(address, _report("/next/python", 100)).join(timeout=10)
    silent.close()
    assert "/next/python" in w.interpreters and "/silent/python" not in w.interpreters


# ---------------------------------------------------------------- problems


def test_a_shallow_check_sees_roots_and_startup_files_only(tmp_path):
    root = tmp_path / "site"
    pth, mod, nested = put(root, "a.pth"), put(root, "mod.py"), put(root, "pkg/x.py")
    custom = put(root, "sitecustomize.py")
    w = watch_of(root)
    assert w.problems(deep=False) == [] and w.problems(deep=True) == []
    touch(mod)
    touch(nested)
    assert w.problems(deep=False) == []
    touch(pth)
    touch(custom)
    assert sorted(w.problems(deep=False)) == sorted([f"{real(pth)} changed", f"{real(custom)} changed"])
    put(root, "new.py")
    assert f"{real(root)} changed" in w.problems(deep=False)


def test_a_deep_check_walks_every_path_under_a_root(tmp_path):
    root = tmp_path / "site"
    nested = put(root, "pkg/sub/x.py")
    w = watch_of(root)
    touch(nested)
    assert w.problems(deep=False) == []
    assert w.problems(deep=True) == [f"{real(nested)} changed"]


def test_a_deep_check_does_not_walk_another_site_dir_or_a_root_twice(tmp_path):
    root = tmp_path / "stdlib"
    other = put(root, "lib/site-packages/m.py")
    inner = put(root, "inner/x.py")
    w = watch_of(root, root / "inner")
    touch(other)
    touch(inner)
    assert w.problems(deep=True) == [f"{real(inner)} changed"]


def test_shallow_roots_are_checked_one_level_even_in_a_deep_check(tmp_path):
    prefix = tmp_path / "prefix"
    cfg, deep_file = put(prefix, "pyvenv.cfg"), put(prefix, "lib/x.py")
    exe = put(tmp_path, "bin/python")
    w = watch_of(shallow=(prefix, exe))
    touch(deep_file)
    assert w.problems(deep=True) == []
    touch(exe)
    touch(cfg)
    assert sorted(w.problems(deep=True)) == sorted([f"{real(cfg)} changed", f"{real(exe)} changed"])


def test_a_missing_root_is_not_a_problem_until_it_appears(tmp_path):
    w = watch_of()
    w.deep = {real(tmp_path) / "later"}
    assert w.problems(deep=True) == []
    # Linux stamps ctime from a coarse clock (one kernel tick, up to ~10 ms behind time.time_ns(), which is what
    # `since` is), so a directory made in the same tick as the watch's start can carry a ctime before `since`.
    time.sleep(0.05)
    (tmp_path / "later").mkdir()
    assert w.problems(deep=True) == [f"{real(tmp_path) / 'later'} changed"]


def test_problems_stop_at_max_problems_and_put_a_refusal_first(tmp_path):
    root = tmp_path / "site"
    files = [put(root, f"m{i}.pth") for i in range(S.MAX_PROBLEMS + 3)]
    w = watch_of(root)
    for f in files:
        touch(f)
    assert len(w.problems(deep=True)) == S.MAX_PROBLEMS == 5
    w.refused = ["more than 64 site directories were reported", "second"]
    got = w.problems(deep=False)
    assert got[0] == "more than 64 site directories were reported" and len(got) == S.MAX_PROBLEMS
    assert "second" not in got


def test_problems_stop_at_max_problems_across_roots(tmp_path):
    roots = [tmp_path / f"r{i}" for i in range(S.MAX_PROBLEMS + 2)]
    for r in roots:
        r.mkdir()
    w = watch_of(*roots)
    for r in roots:
        put(r, "x.pth")
    assert len(w.problems(deep=False)) == S.MAX_PROBLEMS


def test_problems_skip_roots_around_a_workspace_and_roots_holding_the_repo(tmp_path):
    ws, repo = tmp_path / "a" / "ws", tmp_path / "b" / "repo"
    ws.mkdir(parents=True)
    repo.mkdir(parents=True)
    inside_ws, venv = ws / "lib", repo / ".venv"
    inside_ws.mkdir()
    venv.mkdir()
    w = watch_of(tmp_path / "a", inside_ws, tmp_path / "b", venv)
    put(ws, "x.pth")
    put(inside_ws, "y.pth")
    put(repo, "z.pth")
    put(venv, "v.pth")
    assert sorted(w.problems(deep=True, skip=[ws], around=[repo])) == [f"{real(venv)} changed",
                                                                        f"{real(venv)}/v.pth changed"]
    assert [p for p in w.problems(deep=True, around=[repo]) if p.endswith("/ws/x.pth changed")]
    assert [p for p in w.problems(deep=True, skip=[ws]) if p.endswith("/repo/z.pth changed")]


def test_a_path_that_cannot_be_listed_or_read_is_a_problem(tmp_path):
    root = tmp_path / "site"
    locked = root / "locked"
    put(root, "locked/x.py")
    os.chmod(locked, 0)
    w = watch_of(root)
    try:
        assert w.problems(deep=True) == [f"{real(locked)} could not be listed (PermissionError)"]
        assert w.problems(deep=False) == []
    finally:
        os.chmod(locked, 0o755)


def test_a_root_whose_parent_cannot_be_searched_could_not_be_read(tmp_path):
    outer = tmp_path / "outer"
    root = outer / "site"
    root.mkdir(parents=True)
    w = watch_of(root)
    os.chmod(outer, 0)
    try:
        assert w.problems(deep=False) == [f"{real(root)} could not be read (PermissionError)"]
    finally:
        os.chmod(outer, 0o755)


def test_changed_reports_an_entry_removed_while_it_is_checked(tmp_path):
    p = put(tmp_path, "gone.pth")
    w = watch_of(tmp_path)
    entry = next(e for e in os.scandir(tmp_path) if e.name == "gone.pth")
    p.unlink()
    out: list[str] = []
    assert w._changed(entry.path, entry, out) is None
    assert out == [f"{entry.path} was removed while it was checked"]
    out.clear()
    assert w._changed(str(tmp_path / "never"), None, out) is None and out == []
    st = w._changed(str(tmp_path), None, out)
    assert st is not None and st.st_ino == os.lstat(tmp_path).st_ino


def test_a_site_area_past_max_entries_is_refused_not_walked(monkeypatch, tmp_path):
    root = tmp_path / "site"
    for i in range(4):
        put(root, f"d/m{i}.py")
    w = watch_of(root)
    monkeypatch.setattr(S, "MAX_ENTRIES", 5)
    assert w.problems(deep=True) == []  # 1 entry at the root, then 4 in d/: exactly at the limit
    monkeypatch.setattr(S, "MAX_ENTRIES", 4)
    assert w.problems(deep=True) == ["the site area holds more than 4 paths and was not checked"]


def test_a_watch_takes_at_most_max_roots_sixty_four(tmp_path):
    w = watch_of()
    w._add([str(tmp_path / f"r{i:02d}") for i in range(70)], [])
    assert len(w.deep) == S.MAX_ROOTS == 64
    assert w.refused == ["more than 64 site directories were reported"]


@contextmanager
def tempdir_of_length(n: int):
    """A directory under /tmp whose path is exactly `n` bytes long, as tempfile's default directory."""
    base = tempfile.mkdtemp(prefix="f05s-", dir="/tmp")
    pad = n - len(base) - 1
    assert pad > 0
    d = os.path.join(base, "p" * pad)
    os.mkdir(d)
    saved = tempfile.tempdir
    tempfile.tempdir = d
    try:
        yield d
    finally:
        tempfile.tempdir = saved
        shutil.rmtree(base, ignore_errors=True)


def test_the_socket_stays_in_the_temp_dir_up_to_a_100_byte_address():
    # address = tempdir + "/tl-site-" + 8 random characters + "/s": 19 bytes more than the directory.
    with tempdir_of_length(81) as d:
        w = watch_of()
        with w.call():
            address = os.environ[S.SOCKET_ENV]
            assert len(address.encode()) == 100 and address.startswith(d + "/tl-site-")
    with tempdir_of_length(82) as d:
        w = watch_of()
        with w.call():
            address = os.environ[S.SOCKET_ENV]
            assert address.startswith("/tmp/tl-site-") and not address.startswith(d)
