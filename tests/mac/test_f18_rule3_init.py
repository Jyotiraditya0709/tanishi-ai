"""Rule-3 strengthening for tanishi.mac (the package __init__): `register` and the lazily made real backend."""
import sys
import types

import pytest

from tanishi import mac
from tanishi.mac import backend, tools

APP = "com.example.notes"


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, registry, contract, adapter, *, verify=None):
        self.calls.append((registry, contract, adapter, verify))


@pytest.fixture
def rec(monkeypatch):
    import tanishi.capabilities as caps
    r = Recorder()
    monkeypatch.setattr(caps, "register_capability", r)
    return r


def test_register_registers_each_tool_with_its_own_contract_adapter_and_verifier(rec):
    reg = object()
    assert mac.register(reg, backend=object()) == list(tools.NAMES)
    assert [c[1].name for c in rec.calls] == list(tools.NAMES)
    assert all(c[0] is reg for c in rec.calls)
    verify_names = {"mac_read": "v_read", "mac_press": "v_press", "mac_set_value": "v_set",
                    "mac_new_document": "v_doc"}
    for _, contract, adapter, verify in rec.calls:
        assert verify.__name__ == verify_names[contract.name]
        assert callable(adapter)
    by = {c[1].name: c[2] for c in rec.calls}
    assert len({id(a) for a in by.values()}) == 4
    assert by["mac_read"](app=APP).startswith("arguments must be exactly: app, role, name")
    assert by["mac_new_document"](app=APP, extra="x") == "arguments must be exactly: app, text"


def test_register_uses_the_given_backend_and_never_builds_the_real_one(rec, monkeypatch, tmp_path):
    (tmp_path / "mac_apps.json").write_text('{"apps": ["' + APP + '"]}')
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    made = []
    monkeypatch.setattr(backend, "PyObjCBackend", lambda: made.append(1))
    used = []

    class B:
        def trusted(self, b):
            used.append("trusted")
            raise tools.AxError("stop here")
    mac.register(object(), backend=B())
    by = {c[1].name: c[2] for c in rec.calls}
    out = by["mac_read"](app=APP, role="r", name="n")
    assert used == ["trusted"] and made == []
    assert out.kind in ("denied", "other")


def test_register_builds_the_real_backend_once_on_first_use(rec, monkeypatch, tmp_path):
    (tmp_path / "mac_apps.json").write_text('{"apps": ["' + APP + '"]}')
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    built = []

    class Real:
        def __init__(self):
            built.append(self)

        def trusted(self, b):
            return False
    monkeypatch.setattr(backend, "PyObjCBackend", Real)
    assert mac.register(object()) == list(tools.NAMES)
    assert built == []  # not at registration
    by = {c[1].name: c[2] for c in rec.calls}
    first = by["mac_read"](app=APP, role="r", name="n")
    second = by["mac_press"](app=APP, role="r", name="n", expect={"role": "r", "name": "n"})
    assert len(built) == 1  # one backend, shared by every tool
    assert first.kind == "denied" and second.kind == "denied"


def test_package_exports():
    assert mac.__all__ == ["AxDenied", "AxError", "AxUnknown", "may_control", "register"]
    assert mac.may_control is backend.may_control
    assert issubclass(mac.AxDenied, mac.AxError) and issubclass(mac.AxUnknown, mac.AxError)


def test_may_control_is_false_without_pyobjc(monkeypatch):
    monkeypatch.setitem(sys.modules, "ApplicationServices", None)
    assert mac.may_control("com.x") is False
    fake = types.ModuleType("ApplicationServices")
    monkeypatch.setitem(sys.modules, "ApplicationServices", fake)
    assert mac.may_control("com.x") is False  # no AXIsProcessTrusted either
