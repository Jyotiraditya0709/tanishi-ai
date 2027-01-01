"""A fake service for the F12 runner tests: every call appends one line to $F12_FAKE_LOG (outside the database)."""
import json
import os


def _calls():
    try:
        with open(os.environ["F12_FAKE_LOG"]) as f:
            return [json.loads(line) for line in f]
    except FileNotFoundError:
        return []


class Service:
    def act(self, input, idem_key):
        with open(os.environ["F12_FAKE_LOG"], "a") as f:
            f.write(json.dumps({"key": idem_key, "input": input}) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return {"receipt": "r-" + idem_key[:8]}

    def verify(self, input, output):
        seen = any(c["key"].startswith(output["receipt"][2:]) for c in _calls())
        return {"ok": seen, "checked": "fake service log", "evidence": {"proof": "p-" + output["receipt"]}}

    def lookup(self, idem_key):
        if any(c["key"] == idem_key for c in _calls()):
            return {"status": "done", "output": {"receipt": "r-" + idem_key[:8]},
                    "evidence": {"proof": "p-r-" + idem_key[:8]}}
        return {"status": "absent"}


class NoLookup:
    act = Service.act
    verify = Service.verify


class Refuses:
    def act(self, input, idem_key):
        raise ConnectionRefusedError("nothing listening")


CAPABILITIES = {"fake.do": Service(), "fake.blind": NoLookup(), "fake.refused": Refuses()}
