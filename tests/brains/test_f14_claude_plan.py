"""F14 builder's own tests for the Claude-plan brain, against a fake `claude` on PATH (never the real one)."""
import json
import stat
import sys
import threading

import pytest

from tanishi.brains import claude_plan as cp

FAKE = """#!{py}
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
mode = open(os.path.join(here, "mode")).read().strip()
with open(os.path.join(here, "log"), "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "env": sorted(os.environ), "cwd": os.getcwd()}}) + "\\n")
if sys.argv[1:3] == ["auth", "status"]:
    if mode == "signedout":
        sys.exit(1)
    print(json.dumps({{"loggedIn": True, "authMethod": "apiKey" if mode == "apikey" else "claude.ai"}}))
    sys.exit(0)
sys.stdin.read()
if mode == "limit":
    print(json.dumps({{"type": "result", "is_error": True, "result": "You've hit your usage limit"}}))
    sys.exit(1)
if mode == "text":
    print(json.dumps({{"type": "result", "is_error": False, "result": "{{\\"tool\\": \\"x\\"}}"}}))
    sys.exit(0)
print(json.dumps({{"type": "result", "is_error": False, "result": "", "structured_output": {{"answer": "hi"}}}}))
"""


@pytest.fixture
def fake(tmp_path, monkeypatch):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    exe = bin_ / "claude"
    exe.write_text(FAKE.format(py=sys.executable))
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    (bin_ / "mode").write_text("ok")
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    monkeypatch.setenv("TANISHI_CLAUDE_PLAN", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-fake")
    monkeypatch.setenv("TANISHI_OFFLINE", "0")
    monkeypatch.setattr(cp, "_auth_ok_until", 0.0)
    return bin_


def mode(bin_, m):
    (bin_ / "mode").write_text(m)
    cp._auth_ok_until = 0.0


def starts(bin_):
    lines = [json.loads(x) for x in (bin_ / "log").read_text().splitlines()] if (bin_ / "log").exists() else []
    return [x for x in lines if x["argv"][:1] == ["-p"]], lines


SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}


def test_off_by_default_never_starts_claude(fake, monkeypatch):
    monkeypatch.delenv("TANISHI_CLAUDE_PLAN")
    with pytest.raises(cp.BrainRefused):
        cp.ask_plan("s", "p", SCHEMA)
    assert not (fake / "log").exists()


def test_answer_has_no_tools_no_key_and_empty_cwd(fake, tmp_path):
    assert cp.ask_plan("sys", "prompt", SCHEMA) == {"answer": "hi"}
    p, _ = starts(fake)
    (start,) = p
    a = start["argv"]
    assert a[a.index("--tools") + 1] == "" and "mcp__*" in a and "--strict-mcp-config" in a
    assert not {"--bare", "--allowedTools", "--mcp-config", "--resume", "--continue"} & set(a)
    assert not [k for k in start["env"] if "KEY" in k or "TOKEN" in k or "ANTHROPIC" in k]
    assert not start["cwd"].startswith(str(tmp_path / "bin"))


def test_personal_offline_and_login_refusals(fake, monkeypatch):
    with pytest.raises(cp.BrainRefused):
        cp.ask_plan("s", "p", SCHEMA, personal=True)
    monkeypatch.setenv("TANISHI_OFFLINE", "1")
    with pytest.raises(cp.BrainRefused):
        cp.ask_plan("s", "p", SCHEMA)
    monkeypatch.setenv("TANISHI_OFFLINE", "0")
    for m in ("signedout", "apikey"):
        mode(fake, m)
        with pytest.raises(cp.BrainRefused):
            cp.ask_plan("s", "p", SCHEMA)
    assert not starts(fake)[0]


def test_limit_and_text(fake):
    mode(fake, "limit")
    with pytest.raises(cp.PlanLimit):
        cp.ask_plan("s", "p", SCHEMA)
    mode(fake, "text")
    with pytest.raises(cp.BrainError) as e:
        cp.ask_plan("s", "p", SCHEMA)
    assert not isinstance(e.value, cp.PlanLimit)


def test_one_call_at_a_time(fake):
    inside, worst = [0], [0]
    real = cp.subprocess.run

    def slow(*a, **k):
        if a[0][:2] == ["claude", "-p"]:
            inside[0] += 1
            worst[0] = max(worst[0], inside[0])
            import time
            time.sleep(0.3)
            inside[0] -= 1
        return real(*a, **k)

    cp.subprocess.run = slow
    try:
        out = []
        ts = [threading.Thread(target=lambda: out.append(cp.ask_plan("s", "p", SCHEMA))) for _ in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
    finally:
        cp.subprocess.run = real
    assert worst[0] == 1 and len(out) == 2


def test_settings_that_could_put_a_key_in_play_refuse(fake, tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    (home / ".claude" / "settings.json").write_text(json.dumps({"apiKeyHelper": "x"}))
    with pytest.raises(cp.BrainRefused):
        cp.ask_plan("s", "p", SCHEMA)
    (home / ".claude" / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_API_KEY": "x"}}))
    with pytest.raises(cp.BrainRefused):
        cp.ask_plan("s", "p", SCHEMA)
    assert not starts(fake)[0]
    (home / ".claude" / "settings.json").write_text(json.dumps({"theme": "dark"}))
    assert cp.ask_plan("s", "p", SCHEMA) == {"answer": "hi"}
