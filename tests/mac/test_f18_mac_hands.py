"""F18 builder's own tests for tanishi.mac. A fake accessibility tree stands in for PyObjC; no real app is touched."""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tanishi import capabilities as cap
from tanishi import mac
from tanishi.core_state import db, l3
from tanishi.mac import AxDenied, AxError, AxUnknown, policy, tools
from tanishi.tools import registry as reg
from tanishi.tools.registry import ToolRegistry

M = "f18-mission"
APP = "com.example.notes"


class El:
    def __init__(self, role="AXButton", title=None, value=None, children=(), **attrs):
        self.attrs = {"AXRole": role, "AXTitle": title, "AXValue": value, "AXEnabled": True, **attrs}
        self.children = list(children)
        self.on_press = None
        self.presses = 0
        self.sets = []


class Fake:
    def __init__(self, windows, pid=None, scriptable=True, trusted=True):
        self.windows, self.pid, self._script, self._trusted = windows, pid or os.getpid(), scriptable, trusted
        self.log, self.value_reads, self.osa = [], [], []
        self.set_fault = self.press_fault = None
        self.osa_mode = "ok"

    def running_apps(self):
        return []

    def app(self, b):
        a = El("AXApplication")
        a.children = self.windows
        a.attrs["AXWindows"] = self.windows
        return a

    def pid_of(self, el):
        return self.pid

    def trusted(self, b):
        return self._trusted

    def scriptable(self, b):
        return self._script

    def get(self, el, attr):
        if attr == "AXChildren":
            return el.children
        if attr == "AXValue":
            self.value_reads.append(el)
        if attr == "AXSubrole" and el.attrs.get("subrole_raises"):
            raise AxError("cannot read")
        return el.attrs.get(attr)

    def is_settable(self, el, attr):
        return True

    def press(self, el):
        self.log.append(("press", el.attrs["AXTitle"]))
        el.presses += 1
        if self.press_fault == "lost_before":
            raise AxUnknown("lost")
        if el.on_press:
            el.on_press()
        if self.press_fault == "lost_after":
            raise AxUnknown("lost")

    def set_value(self, el, value):
        self.log.append(("set", value))
        if self.set_fault != "ignore":
            el.attrs["AXValue"] = value if self.set_fault != "change" else value + "!"
        if self.set_fault == "lost_after":
            raise AxUnknown("lost")

    def applescript(self, b, script, argv, timeout_s):
        self.osa.append((b, script, list(argv)))
        if self.osa_mode == "denied":
            raise AxDenied("-1743")
        if self.osa_mode == "ok" and "make new document" in script:
            self.windows.append(El("AXWindow", "Untitled", children=[El("AXTextArea", "body", argv[0])]))


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("TANISHI_HOME", str(h))
    monkeypatch.setattr(tools, "WAIT_S", 0.5)
    monkeypatch.setattr(tools, "VERIFY_WAIT_S", 0.2)
    (h / "mac_apps.json").write_text(json.dumps({"apps": [APP]}))
    return h


class Warden:
    def __init__(self):
        self.requests = []

    def __call__(self, tool_name, args, actor="tanishi", session_id=None):
        from tanishi.guard.client import Decision
        self.requests.append((tool_name, dict(args)))
        return Decision("deny" if "DENYME" in json.dumps(args) else "allow", "t", 0)


@pytest.fixture
def env(home, monkeypatch):
    w = Warden()
    monkeypatch.setattr(reg, "_GUARD_ON", True)
    monkeypatch.setattr(reg, "guard_check", w)
    c = db.open_db()
    db.migrate(c)
    l3.insert(c, l3.Mission(id=M, objective="f18 test", origin=l3.MissionOrigin.TEST, state=l3.MissionState.RUNNING,
                            owner=l3.Owner.USER, created_at=l3.now_iso(), updated_at=l3.now_iso()))
    c.commit()
    c.close()
    return w


def build(fake):
    r = ToolRegistry()

    async def yes(*a, **k):
        return True
    r.set_approval_callback(yes) if hasattr(r, "set_approval_callback") else None
    assert mac.register(r, backend=fake) == list(tools.NAMES)
    return r


def run(r, tool, args):
    async def go():
        with cap.mission_scope(M):
            return await cap.call(r, tool, args, mission_id=M)
    return asyncio.run(go())


def press_args(**kw):
    a = {"app": APP, "role": "AXButton", "name": "Go", "expect": {"role": "AXStaticText", "name": "Status", "value": "done"}}
    a.update(kw)
    return a


def tree(delay=0.0):
    status = El("AXStaticText", "Status", "idle")
    btn = El("AXButton", "Go")
    btn.on_press = lambda: status.attrs.update(AXValue="done")
    return Fake([El("AXWindow", "W", children=[btn, status])]), btn, status


def test_import_without_pyobjc_and_errors():
    code = ("import sys\nfor m in ('ApplicationServices','AppKit','Quartz','objc'): sys.modules[m]=None\n"
            "import tanishi.mac as m\nassert m.may_control('com.apple.TextEdit') is False\n"
            "assert issubclass(m.AxDenied,m.AxError) and issubclass(m.AxUnknown,m.AxError)\nprint('ok')")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=Path(__file__).parents[2],
                         check=False)
    assert out.stdout.strip() == "ok", out.stderr


def test_contract_rows(env):
    build(tree()[0])
    for n in tools.NAMES:
        c = cap.contract_for(n)
        assert c.migrated == l3.MigrationStatus.CONTRACT and c.personal and len(c.verify) >= 10
        assert c.args_schema["additionalProperties"] is False
        assert "timeout" not in c.retry.retry_on
    assert cap.contract_for("mac_read").idempotency == l3.Idempotency.PURE
    assert "applescript" in cap.contract_for("mac_new_document").adapter
    assert cap.contract_for("mac_press").args_schema["properties"]["expect"]["type"] == "object"


def test_press_verified_once(env):
    fake, btn, _ = tree()
    res = run(build(fake), "mac_press", press_args())
    assert res.status == l3.CallStatus.OK and res.verification.ok and btn.presses == 1
    assert env.requests[0][1]["app"] == APP


def test_press_effect_never_appears_not_repeated(env):
    fake, btn, _status = tree()
    btn.on_press = None
    res = run(build(fake), "mac_press", press_args())
    assert res.status != l3.CallStatus.OK and btn.presses == 1


def test_press_lost_reply_after_effect_is_ok(env):
    fake, btn, _ = tree()
    fake.press_fault = "lost_after"
    res = run(build(fake), "mac_press", press_args())
    assert res.status == l3.CallStatus.OK and btn.presses == 1


def test_press_lost_without_effect(env):
    fake, btn, _ = tree()
    fake.press_fault = "lost_before"
    res = run(build(fake), "mac_press", press_args())
    assert res.status != l3.CallStatus.OK and btn.presses == 1


def test_slow_effect_is_waited_for(env, monkeypatch):
    monkeypatch.setattr(tools, "WAIT_S", 2.0)
    fake, btn, status = tree()
    import threading
    btn.on_press = lambda: threading.Timer(0.6, lambda: status.attrs.update(AXValue="done")).start()
    res = run(build(fake), "mac_press", press_args())
    assert res.status == l3.CallStatus.OK and btn.presses == 1


def test_ambiguity_disabled_and_bad_args_act_on_nothing(env):
    fake, _btn, _ = tree()
    fake.windows.append(El("AXWindow", "W2", children=[El("AXButton", "Go")]))
    r = build(fake)
    assert run(r, "mac_press", press_args()).status != l3.CallStatus.OK
    fake2, btn2, _ = tree()
    btn2.attrs["AXEnabled"] = False
    r2 = build(fake2)
    for bad in (press_args(), press_args(name=""), press_args(name=3)):
        assert run(r2, "mac_press", bad).status != l3.CallStatus.OK
    a = press_args()
    del a["expect"]
    assert run(r2, "mac_press", a).status != l3.CallStatus.OK
    assert run(r2, "mac_press", press_args(extra="x")).status != l3.CallStatus.OK
    assert fake.log == [] and fake2.log == []


def test_set_value_read_back(env):
    field = El("AXTextField", "Title", "")
    fake = Fake([El("AXWindow", children=[field])])
    r = build(fake)
    a = {"app": APP, "role": "AXTextField", "name": "Title", "value": "hello"}
    assert run(r, "mac_set_value", a).status == l3.CallStatus.OK
    for fault in ("ignore", "change"):
        fake.set_fault, field.attrs["AXValue"] = fault, ""
        fake.log.clear()
        assert run(r, "mac_set_value", a).status != l3.CallStatus.OK and len(fake.log) == 1
    fake.set_fault, field.attrs["AXValue"] = "lost_after", ""
    assert run(r, "mac_set_value", a).status == l3.CallStatus.OK


@pytest.mark.parametrize("make", [
    lambda: El("AXTextField", "Secret", "s3cret", AXSubrole="AXSecureTextField"),
    lambda: El("AXTextField", "Secret", "s3cret", subrole_raises=True),
    lambda: El("AXTextField", "Secret", "s3cret", AXTitleUIElement=El("AXStaticText", "Your Passcode", "Your Passcode")),
    lambda: El("AXTextField", "Secret", "s3cret", AXPlaceholderValue="Enter PIN"),
    lambda: El("AXTextField", "Secret", "s3cret", AXDescription="Master Passwort"),
])
def test_password_fields_never_read_or_acted_on(env, make):
    f = make()
    fake = Fake([El("AXWindow", children=[f])])
    r = build(fake)
    base = {"app": APP, "role": f.attrs["AXRole"], "name": "Secret"}
    for tool, extra in (("mac_read", {}), ("mac_set_value", {"value": "x"})):
        res = run(r, tool, {**base, **extra})
        assert res.status != l3.CallStatus.OK
    assert f not in fake.value_reads and fake.log == []
    assert "s3cret" not in json.dumps(res.to_payload())


def test_becomes_password_before_act_and_expect_target(env):
    fake, btn, _status = tree()
    real_press = fake.press
    btn.attrs["AXSubrole"] = None
    orig = fake.get

    def get(el, attr):
        if el is btn and attr == "AXSubrole":
            return "AXSecureTextField" if fake.log == [] and getattr(fake, "armed", False) else None
        return orig(el, attr)
    fake.get = get
    fake.armed = True
    r = build(fake)
    assert run(r, "mac_press", press_args()).status != l3.CallStatus.OK and btn.presses == 0
    fake.armed = False
    res = run(r, "mac_press", press_args(expect={"role": "AXSecureTextField", "name": "Status"}))
    assert res.status != l3.CallStatus.OK and btn.presses == 0
    assert real_press


@pytest.mark.parametrize("bundle", ["com.apple.systempreferences", "com.apple.systempreferences.GeneralSettings",
                                    "com.apple.preference.security", "com.apple.settings.Privacy", "COM.APPLE.SYSTEMPREFERENCES"])
def test_system_settings_refused_even_when_listed(env, home, bundle):
    (home / "mac_apps.json").write_text(json.dumps({"apps": [bundle]}))
    fake, _btn, _ = tree()
    r = build(fake)
    for tool, a in (("mac_press", press_args(app=bundle)), ("mac_read", {"app": bundle, "role": "AXButton", "name": "Go"}),
                    ("mac_set_value", {"app": bundle, "role": "AXTextField", "name": "x", "value": "v"}),
                    ("mac_new_document", {"app": bundle, "text": "t"})):
        assert run(r, tool, a).status != l3.CallStatus.OK
    assert fake.log == [] and fake.osa == []


def test_list_rules(env, home):
    fake, btn, _ = tree()
    r = build(fake)
    for apps in (["com.example.notes.extra"], ["com.example.note"], []):
        (home / "mac_apps.json").write_text(json.dumps({"apps": apps}))
        assert run(r, "mac_press", press_args()).status != l3.CallStatus.OK
    for raw in ("not json", json.dumps({"apps": "com.example.notes"}), json.dumps(["com.example.notes"])):
        (home / "mac_apps.json").write_text(raw)
        assert run(r, "mac_press", press_args()).status != l3.CallStatus.OK
    (home / "mac_apps.json").unlink()
    assert run(r, "mac_press", press_args()).status != l3.CallStatus.OK
    assert not (home / "mac_apps.json").exists() and btn.presses == 0
    (home / "mac_apps.json").write_text(json.dumps({"apps": ["COM.Example.Notes"]}))
    assert run(r, "mac_press", press_args()).status == l3.CallStatus.OK


def test_untrusted_app_refused(env):
    fake, _btn, _ = tree()
    fake._trusted = False
    assert run(build(fake), "mac_press", press_args()).status != l3.CallStatus.OK and fake.log == []


def test_warden_process_refused_ordinary_allowed(env, tmp_path):
    pkg = tmp_path / "stand" / "warden"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "killswitch.py").write_text("")
    for mod in ("warden", "warden.killswitch"):
        code = "import time; time.sleep(60)"
        (pkg / "__main__.py").write_text(code)
        (pkg / "killswitch.py").write_text(code)
        p = subprocess.Popen([sys.executable, "-m", mod], cwd=pkg.parent)
        try:
            time.sleep(0.5)
            fake, btn, _ = tree()
            fake.pid = p.pid
            res = run(build(fake), "mac_press", press_args())
            assert res.status != l3.CallStatus.OK and btn.presses == 0 and p.poll() is None
        finally:
            p.kill()
            p.wait()
    plain = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        time.sleep(0.3)
        fake, btn, _ = tree()
        fake.pid = plain.pid
        assert run(build(fake), "mac_press", press_args()).status == l3.CallStatus.OK
    finally:
        plain.kill()
        plain.wait()


def test_warden_denial_and_plain_execute(env, home):
    fake, btn, _ = tree()
    r = build(fake)
    res = run(r, "mac_press", press_args(name="DENYME"))
    assert res.status != l3.CallStatus.OK and res.warden == l3.WardenDecision.DENY and fake.log == []
    ok = asyncio.run(r.execute("mac_press", press_args()))
    assert ok.success and btn.presses == 1
    bad = asyncio.run(r.execute("mac_press", press_args(app="com.other.app")))
    assert not bad.success and btn.presses == 1


def test_new_document(env):
    fake = Fake([])
    r = build(fake)
    res = run(r, "mac_new_document", {"app": APP, "text": "hello 'quoted' \"x\""})
    assert res.status == l3.CallStatus.OK
    (_b, script, argv), = fake.osa
    assert f'application id "{APP}"' in script and "System Events" not in script and argv == ["hello 'quoted' \"x\""]
    assert "hello" not in script
    for mode in ("nothing", "denied"):
        fake2 = Fake([])
        fake2.osa_mode = mode
        assert run(build(fake2), "mac_new_document", {"app": APP, "text": "t"}).status != l3.CallStatus.OK
        assert len(fake2.osa) == 1
    fake3 = Fake([], scriptable=False)
    assert run(build(fake3), "mac_new_document", {"app": APP, "text": "t"}).status != l3.CallStatus.OK and fake3.osa == []


def test_pattern_words():
    assert policy._texts_flag("Enter PIN") and policy._texts_flag("pin code") and policy._texts_flag("EnterPIN")
    assert not policy._texts_flag("Spinner") and not policy._texts_flag("Pinterest") and not policy._texts_flag(None)
    assert policy.runs_warden_module(["python", "-m", "warden.killswitch"])
    assert not policy.runs_warden_module(["python", "-m", "wardenx"])


@pytest.mark.parametrize("label", ["Kennwort", "Contraseña", "Mot de passe", "パスワード", "पासवर्ड", "pinCode",
                                   "PINCode", "pin_code", "passcodeField", "Pass\u200bword"])
def test_localised_and_identifier_password_words(label):
    assert policy._texts_flag(label)


def test_already_true_expected_state_is_not_verified(env):
    fake, btn, status = tree()
    status.attrs["AXValue"] = "done"
    res = run(build(fake), "mac_press", press_args())
    assert res.status != l3.CallStatus.OK and btn.presses <= 1
