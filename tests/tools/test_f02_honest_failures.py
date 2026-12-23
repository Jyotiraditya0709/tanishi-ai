"""F02: kill_process, set_clipboard, fetch_webpage and search_files say so when they fail, and never run model text.

Each tool runs through the real registry, so the result and the logged tool_result event are both checked.
"""
import asyncio
import http.server
import os
import stat
import subprocess
import sys
import threading
import time
import uuid

import pytest

from tanishi.core_state import events
from tanishi.tools import filesystem, web_search, windows_auto
from tanishi.tools.registry import ToolDefinition, ToolFailure, ToolRegistry


def call(handler, payload):
    """One call through the registry: (result, the tool_result event it logged)."""
    registry = ToolRegistry()
    registry.register(ToolDefinition(name="t", description="", input_schema={}, handler=handler, timeout_override=0))
    result = asyncio.run(registry.execute("t", payload))
    return result, list(events.iter_events("tool_result"))[-1].payload


def failed(outcome, text=""):
    result, event = outcome
    assert result.success is False and result.output == ""
    assert text in result.error
    assert event["success"] is False and text in event["error"]


# ---------------------------------------------------------------- kill_process

@pytest.fixture
def posix(monkeypatch):
    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Linux")


def test_kill_process_with_no_match_is_a_failure(posix):
    failed(call(windows_auto.kill_process, {"name": f"f02_nomatch_{uuid.uuid4().hex}"}), "no process matched")


def test_kill_process_kills_a_matching_process(posix):
    marker = f"f02_kill_{uuid.uuid4().hex}"
    proc = subprocess.Popen([sys.executable, "-c", f"import time\ntime.sleep(60)  # {marker}"])
    try:
        time.sleep(0.3)
        result, event = call(windows_auto.kill_process, {"name": marker})
        assert result.success and event["success"] is True
        assert proc.wait(timeout=5) is not None
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.parametrize("fmt", ['x"$(touch {f})"', 'x"; touch {f}; echo "', "x'; touch {f}; echo '", "x`touch {f}`"])
def test_kill_process_runs_nothing_from_the_name(posix, tmp_path, fmt):
    target = tmp_path / "ran"
    name = fmt.format(f=target) + uuid.uuid4().hex
    result, _ = call(windows_auto.kill_process, {"name": name})
    assert not target.exists()
    assert result.success is False  # nothing has that command line


def test_kill_process_name_is_text_not_a_pattern(posix):
    """`.*` would match every process if it were read as a regular expression."""
    failed(call(windows_auto.kill_process, {"name": ".*"}), "no process matched")


@pytest.mark.parametrize("name", ["", "   "])
def test_kill_process_refuses_an_empty_name(posix, name):
    failed(call(windows_auto.kill_process, {"name": name}), "name is required")


def test_kill_process_handler_returns_tool_failure(posix):
    assert isinstance(asyncio.run(windows_auto.kill_process(f"f02_nomatch_{uuid.uuid4().hex}")), ToolFailure)


# ---------------------------------------------------------------- set_clipboard

def fake_program(directory, name, exit_code):
    """A clipboard program that records its stdin and argv, then exits with exit_code."""
    script = directory / name
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{directory}/{name}.argv"\n'
        f'cat > "{directory}/{name}.stdin"\n'
        f'[ {exit_code} -eq 0 ] || echo "{name} broke" >&2\n'
        f"exit {exit_code}\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def clip(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return bin_dir


@pytest.mark.parametrize("system, program", [("Darwin", "pbcopy"), ("Linux", "xclip"), ("Linux", "xsel")])
def test_set_clipboard_hands_the_text_to_the_program(clip, monkeypatch, system, program):
    monkeypatch.setattr(windows_auto.platform, "system", lambda: system)
    fake_program(clip, program, 0)
    result, event = call(windows_auto.set_clipboard, {"text": "hello world"})
    assert result.success and event["success"] is True
    assert (clip / f"{program}.stdin").read_text() == "hello world"


def test_set_clipboard_passes_text_to_wl_copy_as_an_argument(clip, monkeypatch):
    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Linux")
    fake_program(clip, "wl-copy", 0)
    assert call(windows_auto.set_clipboard, {"text": "-n two words"})[0].success
    assert (clip / "wl-copy.argv").read_text().splitlines() == ["--", "-n two words"]


def test_set_clipboard_reports_a_program_that_exits_non_zero(clip, monkeypatch):
    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Linux")
    fake_program(clip, "xclip", 1)
    failed(call(windows_auto.set_clipboard, {"text": "hi"}), "xclip exited with code 1: xclip broke")


def test_set_clipboard_without_a_program_is_a_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Linux")
    monkeypatch.setenv("PATH", str(tmp_path))  # nothing on it
    failed(call(windows_auto.set_clipboard, {"text": "hi"}), "no clipboard program")


@pytest.mark.parametrize("program", ["xclip", "wl-copy"])
@pytest.mark.parametrize("fmt", ['a"$(touch {f})"', 'a"; touch {f}; echo "', "a`touch {f}`", "a'; touch {f}; echo '"])
def test_set_clipboard_runs_nothing_from_the_text(clip, monkeypatch, tmp_path, program, fmt):
    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Linux")
    fake_program(clip, program, 0)  # the only clipboard program on PATH, so it is the one chosen
    target = tmp_path / "ran"
    text = fmt.format(f=target)
    assert call(windows_auto.set_clipboard, {"text": text})[0].success
    assert not target.exists()
    received = (clip / f"{program}.stdin").read_text() if program == "xclip" else \
        (clip / "wl-copy.argv").read_text().splitlines()[1]
    assert received == text


# ---------------------------------------------------------------- fetch_webpage

class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        code = {"/gone": 404, "/broken": 500}.get(self.path, 200)
        body = (b"<html><body><p>page body text</p></body></html>" if code == 200 else b"<p>error page</p>")
        self.send_response(code)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.parametrize("path, code", [("/gone", "404"), ("/broken", "500")])
def test_fetch_webpage_reports_an_http_error_status(server, path, code):
    failed(call(web_search.fetch_webpage, {"url": server + path}), f"HTTP {code}")


def test_fetch_webpage_still_reads_a_good_page(server):
    result, event = call(web_search.fetch_webpage, {"url": server + "/ok"})
    assert result.success and event["success"] is True
    assert "page body text" in result.output


# ---------------------------------------------------------------- search_files

def test_search_files_in_a_missing_directory_is_a_failure(tmp_path):
    failed(call(filesystem.search_files, {"directory": str(tmp_path / "nope"), "pattern": "*.txt"}),
           "Directory not found")


def test_search_files_in_a_file_is_a_failure(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("x")
    failed(call(filesystem.search_files, {"directory": str(f), "pattern": "*.txt"}), "Not a directory")


def test_search_files_finds_a_match_and_an_empty_answer_is_not_a_failure(tmp_path):
    (tmp_path / "notes.txt").write_text("x")
    found, _ = call(filesystem.search_files, {"directory": str(tmp_path), "pattern": "*.txt"})
    assert found.success and "notes.txt" in found.output
    empty, event = call(filesystem.search_files, {"directory": str(tmp_path), "pattern": "*.md"})
    assert empty.success and event["success"] is True and "No files matching" in empty.output
