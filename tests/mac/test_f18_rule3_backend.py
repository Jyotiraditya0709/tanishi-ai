"""Rule-3 strengthening for tanishi.mac.backend: the PyObjC backend against fake ApplicationServices and AppKit
modules, and `osascript` replaced by a fake `subprocess.run`. Nothing real is touched."""
import inspect
import subprocess
import sys
import types

import pytest

from tanishi.mac import AxDenied, AxError, AxUnknown, backend
from tanishi.mac.backend import PyObjCBackend, may_control

SUCCESS, NO_VALUE, ATTR_UNSUP, API_DISABLED = 0, -25212, -25205, -25211
ACTION_UNSUP, ILLEGAL, INVALID_EL, NOT_IMPL, CANNOT = -25206, -25201, -25202, -25208, -25204


class FakeAS(types.ModuleType):
    kAXErrorSuccess = SUCCESS
    kAXErrorNoValue = NO_VALUE
    kAXErrorAttributeUnsupported = ATTR_UNSUP
    kAXErrorAPIDisabled = API_DISABLED
    kAXErrorActionUnsupported = ACTION_UNSUP
    kAXErrorIllegalArgument = ILLEGAL
    kAXErrorInvalidUIElement = INVALID_EL
    kAXErrorNotImplemented = NOT_IMPL
    kAXErrorCannotComplete = CANNOT

    def __init__(self):
        super().__init__("ApplicationServices")
        self.timeouts, self.performed, self.sets = [], [], []
        self.copy_result = (SUCCESS, None)
        self.names_result = (SUCCESS, None)
        self.settable_result = (SUCCESS, True)
        self.perform_result = SUCCESS
        self.set_result = SUCCESS
        self.pid_result = (SUCCESS, 0)
        self.trusted_calls = []

    def AXUIElementCreateSystemWide(self):
        return "SYSTEM"

    def AXUIElementSetMessagingTimeout(self, el, t):
        self.timeouts.append((el, t))

    def AXUIElementCreateApplication(self, pid):
        return ("APP", pid)

    def AXUIElementGetPid(self, el, _):
        return self.pid_result

    def AXUIElementCopyAttributeValue(self, el, attr, _):
        return self.copy_result

    def AXUIElementCopyAttributeNames(self, el, _):
        return self.names_result

    def AXUIElementCopyActionNames(self, el, _):
        return self.names_result

    def AXUIElementIsAttributeSettable(self, el, attr, _):
        return self.settable_result

    def AXUIElementPerformAction(self, el, action):
        self.performed.append((el, action))
        return self.perform_result

    def AXUIElementSetAttributeValue(self, el, attr, value):
        self.sets.append((el, attr, value))
        return self.set_result

    def AXIsProcessTrusted(self):
        self.trusted_calls.append("plain")
        return 1


@pytest.fixture
def AS(monkeypatch):
    m = FakeAS()
    monkeypatch.setitem(sys.modules, "ApplicationServices", m)
    return m


def make(AS):
    return PyObjCBackend()


# ---------------------------------------------------------------- may_control


def test_may_control_without_the_per_app_key_uses_the_plain_grant(AS):
    AS.AXIsProcessTrusted = lambda: 1
    assert may_control("com.x") is True
    AS.AXIsProcessTrusted = lambda: 0
    assert may_control("com.x") is False


def test_may_control_with_the_per_app_key_asks_for_that_app(AS):
    asked = []
    AS.kAXTrustedCheckOptionTargetBundleIdentifier = "KEY"
    AS.AXIsProcessTrustedWithOptions = lambda opts: asked.append(opts) or 1
    AS.AXIsProcessTrusted = lambda: 0
    assert may_control("com.x") is True
    assert asked == [{"KEY": "com.x"}]
    AS.AXIsProcessTrustedWithOptions = lambda opts: 0
    AS.AXIsProcessTrusted = lambda: 1
    assert may_control("com.x") is False


def test_may_control_is_false_when_pyobjc_is_missing_or_the_call_fails(monkeypatch, AS):
    def boom():
        raise RuntimeError("x")
    AS.AXIsProcessTrusted = boom
    assert may_control("com.x") is False
    monkeypatch.setitem(sys.modules, "ApplicationServices", None)
    assert may_control("com.x") is False


# ---------------------------------------------------------------- construction


def test_constructor_sets_the_messaging_timeout_default_of_two_seconds(AS):
    assert inspect.signature(PyObjCBackend.__init__).parameters["timeout_s"].default == 2.0
    b = PyObjCBackend()
    assert AS.timeouts == [("SYSTEM", 2.0)] and b.AS is AS
    PyObjCBackend(timeout_s=0.5)
    assert AS.timeouts[-1] == ("SYSTEM", 0.5)


def test_trusted_is_may_control(AS, monkeypatch):
    seen = []
    monkeypatch.setattr(backend, "may_control", lambda b: seen.append(b) or "yes")
    assert make(AS).trusted("com.x") == "yes" and seen == ["com.x"]


# ---------------------------------------------------------------- AppKit


class RunApp:
    def __init__(self, bid="com.a", pid=7, name="A", dead=False):
        self.bid, self.pid, self.name, self.dead = bid, pid, name, dead

    def isTerminated(self):
        return self.dead

    def bundleIdentifier(self):
        return self.bid

    def processIdentifier(self):
        return self.pid

    def localizedName(self):
        return self.name


@pytest.fixture
def appkit(monkeypatch):
    m = types.ModuleType("AppKit")
    m.by_bundle, m.running, m.urls, m.infos, m.raise_in_url = {}, [], {}, {}, False

    class RA:
        @staticmethod
        def runningApplicationsWithBundleIdentifier_(b):
            return m.by_bundle.get(b, [])

    class WS:
        @staticmethod
        def sharedWorkspace():
            return WS()

        def runningApplications(self):
            return m.running

        def URLForApplicationWithBundleIdentifier_(self, b):
            if m.raise_in_url:
                raise RuntimeError("no")
            return m.urls.get(b)

    class NB:
        @staticmethod
        def bundleWithURL_(url):
            return types.SimpleNamespace(infoDictionary=lambda: m.infos.get(url, m.infos.get(None)))
    m.NSRunningApplication, m.NSWorkspace, m.NSBundle = RA, WS, NB
    monkeypatch.setitem(sys.modules, "AppKit", m)
    return m


def test_live_drops_terminated_copies(AS, appkit):
    a, dead = RunApp(pid=1), RunApp(pid=2, dead=True)
    appkit.by_bundle["com.a"] = [dead, a]
    assert make(AS)._live("com.a") == [a]


def test_running_apps_lists_id_pid_and_name_with_blanks_for_missing(AS, appkit):
    appkit.running = [RunApp("com.a", 12, "Alpha"), RunApp(None, 13, None)]
    assert make(AS).running_apps() == [{"bundle_id": "com.a", "pid": 12, "name": "Alpha"},
                                       {"bundle_id": "", "pid": 13, "name": ""}]


def test_app_needs_exactly_one_live_copy(AS, appkit):
    b = make(AS)
    appkit.by_bundle["com.a"] = []
    with pytest.raises(AxError, match=r"^0 running copies of the app$"):
        b.app("com.a")
    appkit.by_bundle["com.a"] = [RunApp(pid=1), RunApp(pid=2)]
    with pytest.raises(AxError, match=r"^2 running copies of the app$"):
        b.app("com.a")
    appkit.by_bundle["com.a"] = [RunApp(pid=1, dead=True), RunApp(pid=4242)]
    assert b.app("com.a") == ("APP", 4242)


def test_pid_of(AS):
    b = make(AS)
    AS.pid_result = (SUCCESS, 99)
    assert b.pid_of("el") == 99
    AS.pid_result = (CANNOT, 5)
    with pytest.raises(AxError, match=r"^pid: -25204$"):
        b.pid_of("el")


def test_scriptable_reads_the_bundle_info(AS, appkit):
    b = make(AS)
    appkit.urls["com.a"] = "URL"
    appkit.infos["URL"] = {"NSAppleScriptEnabled": True}
    assert b.scriptable("com.a") is True
    appkit.infos["URL"] = {"OSAScriptingDefinition": "x.sdef"}
    assert b.scriptable("com.a") is True
    appkit.infos["URL"] = {"Other": 1}
    assert b.scriptable("com.a") is False
    appkit.infos["URL"] = {"NSAppleScriptEnabled": False}
    assert b.scriptable("com.a") is False
    appkit.infos["URL"] = {}
    assert b.scriptable("com.a") is False


def test_scriptable_unknown_app_is_false_without_opening_a_bundle(AS, appkit):
    appkit.infos[None] = {"NSAppleScriptEnabled": True}  # would say yes if a bundle were opened for no url
    assert make(AS).scriptable("com.unknown") is False


def test_scriptable_is_false_when_appkit_fails(AS, appkit):
    appkit.raise_in_url = True
    assert make(AS).scriptable("com.a") is False


# ---------------------------------------------------------------- the tree


def test_get_returns_the_value_and_copies_element_lists(AS):
    b = make(AS)
    AS.copy_result = (SUCCESS, ("x", "y"))
    got = b.get("el", "AXChildren")
    assert got == ["x", "y"] and isinstance(got, list)
    lst = ["x"]
    AS.copy_result = (SUCCESS, lst)
    got = b.get("el", "AXWindows")
    assert got == lst and got is not lst
    AS.copy_result = (SUCCESS, "single")
    assert b.get("el", "AXChildren") == "single"
    AS.copy_result = (SUCCESS, ("a", "b"))
    got = b.get("el", "AXSelectedText")
    assert got == ("a", "b") and isinstance(got, tuple)
    AS.copy_result = (SUCCESS, lst)
    assert b.get("el", "AXTitle") is lst


def test_get_no_value_and_unsupported_are_none(AS):
    b = make(AS)
    for err in (NO_VALUE, ATTR_UNSUP):
        AS.copy_result = (err, "ignored")
        assert b.get("el", "AXTitle") is None


def test_get_denied_and_other_errors(AS):
    b = make(AS)
    AS.copy_result = (API_DISABLED, None)
    with pytest.raises(AxDenied, match=r"^read AXTitle: -25211$"):
        b.get("el", "AXTitle")
    AS.copy_result = (CANNOT, None)
    with pytest.raises(AxError, match=r"^read AXTitle: -25204$") as e:
        b.get("el", "AXTitle")
    assert type(e.value) is AxError


def test_attribute_and_action_names(AS):
    b = make(AS)
    AS.names_result = (SUCCESS, ("AXRole", "AXTitle"))
    assert b.attribute_names("el") == ["AXRole", "AXTitle"]
    assert b.action_names("el") == ["AXRole", "AXTitle"]
    AS.names_result = (SUCCESS, None)
    assert b.attribute_names("el") == [] and b.action_names("el") == []
    AS.names_result = (SUCCESS, ())
    assert b.attribute_names("el") == [] and b.action_names("el") == []
    AS.names_result = (CANNOT, ("AXRole",))
    assert b.attribute_names("el") == [] and b.action_names("el") == []


def test_is_settable(AS):
    b = make(AS)
    AS.settable_result = (SUCCESS, True)
    assert b.is_settable("el", "AXValue") is True
    AS.settable_result = (SUCCESS, False)
    assert b.is_settable("el", "AXValue") is False
    AS.settable_result = (CANNOT, True)
    assert b.is_settable("el", "AXValue") is False


# ---------------------------------------------------------------- acting


def test_acted_maps_errors_to_the_three_classes(AS):
    b = make(AS)
    assert b._acted(SUCCESS, "press") is None
    with pytest.raises(AxDenied, match=r"^press: not allowed for this app$"):
        b._acted(API_DISABLED, "press")
    for code in (ACTION_UNSUP, ATTR_UNSUP, ILLEGAL, INVALID_EL, NOT_IMPL):
        with pytest.raises(AxError, match=rf"^press: {code}$") as e:
            b._acted(code, "press")
        assert type(e.value) is AxError
    for code in (CANNOT, -1, 12345):
        with pytest.raises(AxUnknown, match=rf"^press: {code}$"):
            b._acted(code, "press")


def test_press_performs_axpress_once(AS):
    b = make(AS)
    b.press("el")
    assert AS.performed == [("el", "AXPress")]
    AS.perform_result = CANNOT
    with pytest.raises(AxUnknown):
        b.press("el")


def test_set_value_checks_settable_first(AS):
    b = make(AS)
    AS.settable_result = (SUCCESS, False)
    with pytest.raises(AxError, match=r"^value is not settable$"):
        b.set_value("el", "v")
    assert AS.sets == []
    AS.settable_result = (SUCCESS, True)
    b.set_value("el", "v")
    assert AS.sets == [("el", "AXValue", "v")]
    AS.set_result = API_DISABLED
    with pytest.raises(AxDenied, match="set value"):
        b.set_value("el", "v")


# ---------------------------------------------------------------- AppleScript


class Proc:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def run_with(monkeypatch, proc=None, exc=None):
    calls = []

    def fake(argv, **kw):
        calls.append((argv, kw))
        if exc:
            raise exc
        return proc
    monkeypatch.setattr(backend.subprocess, "run", fake)
    return calls


def test_applescript_runs_osascript_with_the_data_as_arguments(AS, monkeypatch):
    monkeypatch.setenv("HOME", "/home/x")
    calls = run_with(monkeypatch, Proc(0, "RESULT"))
    assert make(AS).applescript("com.a", "SCRIPT", ["one", "two"], 2.0) == "RESULT"
    argv, kw = calls[0]
    assert argv == ["/usr/bin/osascript", "-", "one", "two"]
    assert kw == {"input": "SCRIPT", "capture_output": True, "text": True, "check": False, "timeout": 12.0,
                  "env": {"PATH": "/usr/bin:/bin", "HOME": "/home/x"}}


def test_applescript_home_defaults_to_empty(AS, monkeypatch):
    monkeypatch.delenv("HOME", raising=False)
    calls = run_with(monkeypatch, Proc(0, ""))
    make(AS).applescript("com.a", "S", [], 1.0)
    assert calls[0][1]["env"] == {"PATH": "/usr/bin:/bin", "HOME": ""}


def test_applescript_error_codes(AS, monkeypatch):
    b = make(AS)
    run_with(monkeypatch, Proc(1, "", "execution error: Not authorized (-1743)"))
    with pytest.raises(AxDenied, match=r"^Automation is not allowed for this app$"):
        b.applescript("com.a", "S", [], 1.0)
    run_with(monkeypatch, Proc(1, "", "execution error: (-1712)"))
    with pytest.raises(AxUnknown, match=r"^AppleScript timed out$"):
        b.applescript("com.a", "S", [], 1.0)
    run_with(monkeypatch, Proc(2, "", "boom (-600)"))
    with pytest.raises(AxError, match=r"^osascript failed \(-600\)$") as e:
        b.applescript("com.a", "S", [], 1.0)
    assert type(e.value) is AxError
    run_with(monkeypatch, Proc(2, "", "boom (1743)"))
    with pytest.raises(AxError, match=r"^osascript failed \(1743\)$"):
        b.applescript("com.a", "S", [], 1.0)
    run_with(monkeypatch, Proc(2, "", "boom (1712)"))
    with pytest.raises(AxError, match=r"^osascript failed \(1712\)$"):
        b.applescript("com.a", "S", [], 1.0)
    run_with(monkeypatch, Proc(2, "", "no code here"))
    with pytest.raises(AxError, match=r"^osascript failed \(0\)$"):
        b.applescript("com.a", "S", [], 1.0)
    run_with(monkeypatch, Proc(2, "", None))
    with pytest.raises(AxError, match=r"^osascript failed \(0\)$"):
        b.applescript("com.a", "S", [], 1.0)
    run_with(monkeypatch, Proc(3, "", "(1743) and (-1743)"))
    with pytest.raises(AxError, match=r"^osascript failed \(1743\)$"):
        b.applescript("com.a", "S", [], 1.0)
    run_with(monkeypatch, Proc(-1, "out", "(-1743)"))
    with pytest.raises(AxDenied):
        b.applescript("com.a", "S", [], 1.0)


def test_applescript_timeout_and_start_failure(AS, monkeypatch):
    b = make(AS)
    run_with(monkeypatch, exc=subprocess.TimeoutExpired(["osascript"], 12))
    with pytest.raises(AxUnknown, match=r"^osascript timed out$"):
        b.applescript("com.a", "S", [], 1.0)
    run_with(monkeypatch, exc=FileNotFoundError("nope"))
    with pytest.raises(AxError, match=r"^osascript could not start: FileNotFoundError$") as e:
        b.applescript("com.a", "S", [], 1.0)
    assert type(e.value) is AxError
