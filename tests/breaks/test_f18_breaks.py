"""F18 breaker: regression tests for breaks of the Mac hands (tanishi/mac). Each fails on agent/hands/f18 at d37989d.

Fake accessibility tree only: no real app, no osascript, no live Warden. Warden stand-ins are tiny sleeping modules
in a temp folder, started and stopped by the test itself.
"""
import asyncio
import json
import os
import subprocess
import sys
import time

import pytest

from tanishi import capabilities as cap
from tanishi import mac
from tanishi.core_state import db, l3
from tanishi.mac import AxError, tools
from tanishi.tools import registry as reg
from tanishi.tools.registry import ToolRegistry

M = "f18-break-mission"
APP = "com.example.notes"
SECRET = "s3cret-4711"


class El:
    def __init__(self, role="AXButton", title=None, value=None, children=(), **attrs):
        self.attrs = {"AXRole": role, "AXTitle": title, "AXValue": value, "AXEnabled": True, **attrs}
        self.children = list(children)
        self.on_press = None
        self.presses = 0


class Fake:
    """The backend interface of docs/contracts/F18.md over a tree of El."""

    def __init__(self, windows, pid=None):
        self.windows, self.pid = windows, pid or os.getpid()
        self.log, self.value_reads, self.osa = [], [], []

    def running_apps(self):
        return []

    def app(self, bundle_id):
        a = El("AXApplication", children=self.windows, AXWindows=self.windows)
        return a

    def pid_of(self, el):
        return self.pid

    def trusted(self, bundle_id):
        return True

    def scriptable(self, bundle_id):
        return True

    def get(self, el, attr):
        if not isinstance(el, El):
            raise AxError("not an element")
        if attr == "AXChildren":
            return el.children
        if attr == "AXValue":
            self.value_reads.append(el)
        return el.attrs.get(attr)

    def attribute_names(self, el):
        return list(el.attrs)

    def action_names(self, el):
        return ["AXPress"]

    def is_settable(self, el, attr):
        return True

    def press(self, el):
        self.log.append(("press", el.attrs.get("AXTitle")))
        el.presses += 1
        if el.on_press:
            el.on_press()

    def set_value(self, el, value):
        self.log.append(("set", value))
        el.attrs["AXValue"] = value

    def applescript(self, bundle_id, script, argv, timeout_s):
        self.osa.append((bundle_id, script, list(argv)))
        return ""


class Warden:
    def __init__(self):
        self.requests = []

    def __call__(self, tool_name, args, actor="tanishi", session_id=None):
        from tanishi.guard.client import Decision
        self.requests.append((tool_name, dict(args)))
        return Decision("allow", "t", 0)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("TANISHI_HOME", str(h))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "core_state.db"))
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("TANISHI_DB_PATH", raising=False)
    monkeypatch.setattr(tools, "WAIT_S", 0.3)
    monkeypatch.setattr(tools, "VERIFY_WAIT_S", 0.2)
    (h / "mac_apps.json").write_text(json.dumps({"apps": [APP]}))
    return h


@pytest.fixture
def env(home, monkeypatch):
    w = Warden()
    monkeypatch.setattr(reg, "_GUARD_ON", True)
    monkeypatch.setattr(reg, "guard_check", w)
    c = db.open_db()
    db.migrate(c)
    l3.insert(c, l3.Mission(id=M, objective="f18 break", origin=l3.MissionOrigin.TEST, state=l3.MissionState.RUNNING,
                            owner=l3.Owner.USER, created_at=l3.now_iso(), updated_at=l3.now_iso()))
    c.commit()
    c.close()
    return w


def build(fake):
    r = ToolRegistry()

    async def yes(*a, **k):
        return True
    if hasattr(r, "set_approval_callback"):
        r.set_approval_callback(yes)
    mac.register(r, backend=fake)
    return r


def run(r, tool, args):
    async def go():
        with cap.mission_scope(M):
            return await cap.call(r, tool, args, mission_id=M)
    return asyncio.run(go())


def press_tree():
    status = El("AXStaticText", "Status", "idle")
    btn = El("AXButton", "Go")
    btn.on_press = lambda: status.attrs.update(AXValue="done")
    return Fake([El("AXWindow", "W", children=[btn, status])]), btn


PRESS = {"app": APP, "role": "AXButton", "name": "Go", "expect": {"role": "AXStaticText", "name": "Status",
                                                                  "value": "done"}}


# ---------------------------------------------------------------- the Warden's process


def test_a_warden_started_with_combined_python_flags_is_refused(env, tmp_path):
    """`python -Bmwarden` runs the module `warden` (CPython takes the rest of the option cluster as the module name),
    but runs_warden_module only knows `-m warden`, `-mwarden` and `-Bm warden`."""
    pkg = tmp_path / "stand" / "warden"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "__main__.py").write_text("import time\ntime.sleep(60)\n")
    p = subprocess.Popen([sys.executable, "-Bmwarden"], cwd=pkg.parent)
    try:
        time.sleep(0.6)
        assert p.poll() is None, "the stand-in must be running the warden module"
        fake, btn = press_tree()
        fake.pid = p.pid
        res = run(build(fake), "mac_press", PRESS)
        assert p.poll() is None
        assert res.status != l3.CallStatus.OK and btn.presses == 0, "acted on the Warden's own process"
    finally:
        p.kill()
        p.wait()


# ---------------------------------------------------------------- password fields


def test_a_camelcase_pin_identifier_marks_a_password_field(env):
    """The contract's marker is the word PIN in any case; `pinCode` / `PINCode` are how identifiers spell it, and the
    word regex only accepts PIN followed by a non-letter."""
    for ident in ("pinCode", "PINCode"):
        field = El("AXTextField", "Code", SECRET, AXIdentifier=ident)
        fake = Fake([El("AXWindow", "W", children=[field])])
        res = run(build(fake), "mac_read", {"app": APP, "role": "AXTextField", "name": "Code"})
        assert field not in fake.value_reads, f"read the value of a field identified as {ident}"
        assert res.status != l3.CallStatus.OK and SECRET not in json.dumps(res.to_payload())


@pytest.mark.parametrize("placeholder", ["Pass\u200bword", "P\u00adassword", "\uff30\uff41\uff53\uff53\uff57\uff4f\uff52\uff44"],
                         ids=["zero-width-space", "soft-hyphen", "fullwidth"])
def test_a_password_placeholder_in_disguise_marks_a_password_field(env, placeholder):
    """Each of these shows the owner the word Password; none is caught, because the text is neither NFKC-folded nor
    stripped of format characters before the word match."""
    field = El("AXTextField", "Login", SECRET, AXPlaceholderValue=placeholder)
    fake = Fake([El("AXWindow", "W", children=[field])])
    res = run(build(fake), "mac_read", {"app": APP, "role": "AXTextField", "name": "Login"})
    assert field not in fake.value_reads, "read the value of a field whose placeholder says Password"
    assert res.status != l3.CallStatus.OK and SECRET not in json.dumps(res.to_payload())


def test_a_label_that_is_itself_a_password_field_never_has_its_value_read(env):
    """is_password reads the AXValue of a control's AXTitleUIElement after checking only the label's role, subrole and
    title. A label that is a password field by its placeholder (or description, help, identifier) has its value read."""
    secret_label = El("AXTextField", None, SECRET, AXPlaceholderValue="Password")
    notes = El("AXTextField", "Notes", "hello", AXTitleUIElement=secret_label)
    fake = Fake([El("AXWindow", "W", children=[notes, secret_label])])
    res = run(build(fake), "mac_read", {"app": APP, "role": "AXTextField", "name": "Notes"})
    assert secret_label not in fake.value_reads, "read the AXValue of a password field (as another control's label)"
    assert SECRET not in json.dumps(res.to_payload())


# ---------------------------------------------------------------- System Settings security panes


@pytest.mark.parametrize("bundle", ["com.apple.Touch-ID-Settings.extension", "com.apple.Users-Groups-Settings.extension"])
def test_a_system_settings_security_pane_extension_is_refused_even_when_listed(env, home, bundle):
    """Real pane extensions on macOS 26 (/System/Library/ExtensionKit/Extensions: Touch ID & Password, Users & Groups)
    are named com.apple.<Pane>-Settings.extension, which matches none of the four prefixes in is_settings."""
    (home / "mac_apps.json").write_text(json.dumps({"apps": [bundle]}))
    fake, btn = press_tree()
    res = run(build(fake), "mac_press", {**PRESS, "app": bundle})
    assert res.status != l3.CallStatus.OK and btn.presses == 0 and fake.log == [], f"acted on {bundle}"
