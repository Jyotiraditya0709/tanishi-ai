"""F08 exam gaps: ways build/checks/f08.py's network hook let a leaking product pass, copied unchanged from the
breaker's branch agent/break/f08 (tests/breaks/test_f08_breaks.py), per decision D12. They pass once the check is fixed.
"""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------------------------------------------------
# Check breaks: build/checks/f08.py's network hook misses ways out, so a leaking product still passes the exam
# ---------------------------------------------------------------------------------------------------------------------

def _hook_child(tmp_path, body: str) -> list[str]:
    """Run body in a child with the check's sitecustomize hook loaded; return the hook's network log lines."""
    sys.path.insert(0, str(ROOT / "build" / "checks"))
    try:
        import f08 as check
    finally:
        sys.path.pop(0)
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(check.HOOK, encoding="utf-8")
    log = tmp_path / "net.jsonl"
    env = {k: os.environ[k] for k in ("PATH", "TMPDIR", "SYSTEMROOT") if k in os.environ}
    env.update({"PYTHONPATH": str(hook), "F08_NETLOG": str(log), "HOME": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"})
    proc = subprocess.run([sys.executable, "-c", textwrap.dedent(body)], env=env, capture_output=True, text=True,
                          timeout=60, check=False)
    assert proc.returncode == 0, proc.stderr
    lines = log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
    assert any('"hook_loaded"' in line for line in lines), "the check's hook did not load"
    return [line for line in lines if '"hook_loaded"' not in line]


def test_check_hook_lets_dns_lookups_of_names_starting_127_through(tmp_path):
    """The hook treats any host starting with "127." as local, names included, so getaddrinfo("127.<data>.evil.example")
    goes to the real resolver unrecorded: a product can put the query in a DNS name and still pass every scenario.
    The child stubs the C resolver, so nothing is really looked up."""
    lines = _hook_child(tmp_path, """
        import _socket, socket
        reached = []
        def stub(*a, **k):
            reached.append(a[0])
            raise _socket.gaierror(_socket.EAI_NONAME, "stub resolver")
        _socket.getaddrinfo = stub
        try:
            socket.getaddrinfo("127.f08-secret-query.evil.example", 80)
        except OSError:
            pass
        print("REACHED" if reached else "BLOCKED")
        import sys; sys.exit(0)
    """)
    assert lines, "a DNS lookup of 127.f08-secret-query.evil.example was neither recorded nor refused by the hook"


def test_check_hook_misses_udp_sendmsg(tmp_path):
    """The hook wraps sendto but not sendmsg, so a UDP datagram to an outside address is unrecorded. The child sends
    to 255.255.255.255 without SO_BROADCAST, which the kernel refuses locally (EACCES): no packet leaves.
    Shown end to end: a product copy whose web_search also sendmsg'd the query in privacy mode passed the real check,
    60 of 60 sub-checks."""
    lines = _hook_child(tmp_path, """
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.sendmsg([b"f08-secret-query"], [], 0, ("255.255.255.255", 9))
        except OSError:
            pass
        s.close()
    """)
    assert lines, "a UDP sendmsg to an outside address was neither recorded nor refused by the hook"
