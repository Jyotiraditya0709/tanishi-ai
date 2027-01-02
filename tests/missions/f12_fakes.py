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


def register(registry):
    """A contracted capability whose service acts and then drops the connection before replying (F12.md section 4)."""
    from tanishi.capabilities import register_capability
    from tanishi.core_state import l3

    def adapter(n, idem_key):
        with open(os.environ["F12_FAKE_LOG"], "a") as f:
            f.write(json.dumps({"key": idem_key, "input": {"n": n}}) + "\n")
        raise ConnectionResetError("connection reset by peer")

    def verify(args, before, res):
        return l3.Verification(ok=True, checked="fake service log", evidence={"seen": True}, at=l3.now_iso())

    def lookup(idem_key):
        return l3.LookupResult.DONE if any(c["key"] == idem_key for c in _calls()) else l3.LookupResult.ABSENT

    contract = l3.CapabilityContract(
        name="fake.contracted", version=1, tool_name="fake.contracted", adapter="fake", description="d",
        args_schema={"type": "object", "properties": {"n": {"type": "integer"}}}, timeout_s=5,
        permission=l3.Permission.ALONE, cost=l3.CostEstimate(), retry=l3.RetryPolicy(max_attempts=1),
        idempotency=l3.Idempotency.LOOKUP, has_lookup=True, verify="the service log", personal=False,
        migrated=l3.MigrationStatus.CONTRACT, updated_at=l3.now_iso())
    register_capability(registry, contract, adapter, verify=verify, lookup=lookup)
