"""Fake services for the F12 breaker tests. Every act appends one line to $F12_BREAK_LOG (outside the database)."""
import json
import os


def _calls():
    try:
        with open(os.environ["F12_BREAK_LOG"]) as f:
            return [json.loads(line) for line in f]
    except FileNotFoundError:
        return []


def _record(idem_key, input):
    with open(os.environ["F12_BREAK_LOG"], "a") as f:
        f.write(json.dumps({"key": idem_key, "input": input}) + "\n")
        f.flush()
        os.fsync(f.fileno())


class Service:
    """An honest service: one effect per call, an authoritative lookup by idempotency key."""

    def act(self, input, idem_key):
        _record(idem_key, input)
        return {"receipt": "r-" + idem_key[:8]}

    def verify(self, input, output):
        seen = any(c["key"].startswith(output["receipt"][2:]) for c in _calls())
        return {"ok": seen, "checked": "fake service log", "evidence": {"proof": "p-" + output["receipt"]}}

    def lookup(self, idem_key):
        if any(c["key"] == idem_key for c in _calls()):
            return {"status": "done", "output": {"receipt": "r-" + idem_key[:8]},
                    "evidence": {"proof": "p-r-" + idem_key[:8]}}
        return {"status": "absent"}


class HostileReply(Service):
    """A service whose JSON reply carries a bare NaN (Python's json.loads accepts it): untrusted data, not a bug here."""

    def act(self, input, idem_key):
        _record(idem_key, input)
        return json.loads('{"receipt": "r-' + idem_key[:8] + '", "score": NaN}')

    def lookup(self, idem_key):
        if any(c["key"] == idem_key for c in _calls()):
            k = idem_key[:8]
            return json.loads('{"status": "done", "output": {"receipt": "r-' + k + '", "score": NaN}, '
                              '"evidence": {"proof": "p-r-' + k + '"}}')
        return {"status": "absent"}


CAPABILITIES = {"brk.do": Service(), "brk.hostile": HostileReply()}
