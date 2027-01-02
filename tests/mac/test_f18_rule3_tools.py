"""Rule-3 strengthening for tanishi.mac.tools: the four adapters, their verify steps and their contracts, called
directly against a fake accessibility tree. No real app, no Accessibility call, no subprocess, no sleeping."""
import inspect
import json
import types

import pytest

from tanishi.core_state import l3
from tanishi.mac import AxDenied, AxError, AxUnknown, policy, tools
from tanishi.mac.policy import Refused
from tanishi.tools.registry import ToolFailure

APP = "com.example.notes"


class Node:
    def __init__(self, role="AXButton", title=None, value=None, children=(), **attrs):
        self.attrs = {"AXRole": role, "AXTitle": title, "AXValue": value, "AXEnabled": True, **attrs}
        self.children = list(children)
        self.on_press = None
        self.presses = 0


class FB:
    """A fake backend: the windows are Nodes. An Exception stored as an attribute is raised when read."""

    def __init__(self, windows=(), pid=4242, scriptable=True, trusted=True):
        self.windows = list(windows)
        self.pid, self._script, self._trusted = pid, scriptable, trusted
        self.value_reads, self.osa, self.sets, self.apps = [], [], [], 0
        self.press_fault = self.set_fault = self.trusted_error = self.pid_error = self.app_error = None
        self.osa_mode = "ok"
        self.settable = True

    def app(self, b):
        self.apps += 1
        if self.app_error:
            raise self.app_error
        a = Node("AXApplication")
        a.children = list(self.windows)
        a.attrs["AXWindows"] = list(self.windows)
        return a

    def pid_of(self, el):
        if self.pid_error:
            raise self.pid_error
        return self.pid

    def trusted(self, b):
        if self.trusted_error:
            raise self.trusted_error
        return self._trusted

    def scriptable(self, b):
        return self._script

    def get(self, el, attr):
        v = el.children if attr == "AXChildren" else el.attrs.get(attr)
        if attr == "AXValue":
            self.value_reads.append(el)
        if isinstance(v, Exception):
            raise v
        return v

    def is_settable(self, el, attr):
        return self.settable

    def press(self, el):
        el.presses += 1
        if self.press_fault == "lost_before":
            raise AxUnknown("lost")
        if el.on_press:
            el.on_press()
        if self.press_fault == "lost_after":
            raise AxUnknown("lost")

    def set_value(self, el, value):
        self.sets.append(value)
        if self.set_fault != "ignore":
            el.attrs["AXValue"] = value
        if self.set_fault == "lost_after":
            raise AxUnknown("lost")

    def applescript(self, b, script, argv, timeout_s):
        self.osa.append((b, script, list(argv), timeout_s))
        if self.osa_mode in ("ok", "lost_after"):
            self.windows.append(Node("AXWindow", "Untitled", children=[Node("AXTextArea", "body", argv[0])]))
        if self.osa_mode in ("lost_after", "lost_before"):
            raise AxUnknown("lost")


@pytest.fixture
def home(tmp_path, monkeypatch):
    (tmp_path / "mac_apps.json").write_text(json.dumps({"apps": [APP]}))
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    monkeypatch.setattr(policy, "is_warden_pid", lambda pid: False)
    monkeypatch.setattr(tools, "WAIT_S", 0.0)
    monkeypatch.setattr(tools, "VERIFY_WAIT_S", 0.0)
    return tmp_path


def adapters(fb):
    return tools.make_adapters(lambda: fb)


def verifiers(fb):
    return tools.make_verifiers(lambda: fb)


def press_tree():
    status = Node("AXStaticText", "Status", "idle")
    btn = Node("AXButton", "Go")
    btn.on_press = lambda: status.attrs.update(AXValue="done")
    return FB([Node("AXWindow", "W", children=[btn, status])]), btn, status


EXPECT = {"role": "AXStaticText", "name": "Status", "value": "done"}


def pargs(**kw):
    a = {"app": APP, "role": "AXButton", "name": "Go", "expect": dict(EXPECT)}
    a.update(kw)
    return a


def field_tree(value="abc", **attrs):
    f = Node("AXTextField", "Field", value, **attrs)
    return FB([Node("AXWindow", "W", children=[f])]), f


def fail_kind(res, kind):
    assert isinstance(res, ToolFailure), res
    assert res.kind == kind, (res.kind, str(res))


# ---------------------------------------------------------------- module constants and signatures


def test_the_limits_the_contract_asks_for():
    assert tools.WAIT_S == 4.0
    assert tools.VERIFY_WAIT_S == 1.5
    assert tools.POLL_S == 0.1
    assert tools.SEARCH_BUDGET_S == 8.0
    assert tools.MAX_NODES == 3000
    assert tools.OSA_TIMEOUT_S == 10.0
    assert tools.TEXT_AREA == "AXTextArea"
    assert tools.NAMES == ("mac_read", "mac_press", "mac_set_value", "mac_new_document")


def test_strings_takes_nonempty_by_keyword_only():
    assert inspect.signature(tools._strings).parameters["nonempty"].kind is inspect.Parameter.KEYWORD_ONLY
    with pytest.raises(TypeError):
        tools._strings({"a": "x"}, ("a",), ("a",))


def test_mac_register_takes_backend_by_keyword_only():
    from tanishi import mac
    assert inspect.signature(mac.register).parameters["backend"].kind is inspect.Parameter.KEYWORD_ONLY
    with pytest.raises(TypeError):
        mac.register(object(), FB())


# ---------------------------------------------------------------- arguments


def test_strings_checks_shape_exactly():
    with pytest.raises(tools.ArgError) as e:
        tools._strings("x", ("a",))
    assert str(e.value) == "arguments must be an object"
    with pytest.raises(tools.ArgError) as e:
        tools._strings({"a": "1", "zz": "2"}, ("a", "b"))
    assert str(e.value) == "arguments must be exactly: a, b"
    with pytest.raises(tools.ArgError) as e:  # extra only
        tools._strings({"a": "1", "zz": "2"}, ("a",))
    assert str(e.value) == "arguments must be exactly: a"
    with pytest.raises(tools.ArgError) as e:  # missing only
        tools._strings({"a": "1"}, ("a", "b"))
    assert str(e.value) == "arguments must be exactly: a, b"
    assert tools._strings({"a": "1", "b": ""}, ("a", "b")) == {"a": "1", "b": ""}


def test_strings_expect_is_allowed_only_when_required_and_is_not_type_checked_here():
    with pytest.raises(tools.ArgError, match="exactly: a$"):
        tools._strings({"a": "1", "expect": {}}, ("a",))
    assert tools._strings({"a": "1", "expect": {"x": 1}}, ("a", "expect"))["expect"] == {"x": 1}
    # a non-string `expect` is skipped even when it comes first, and later keys are still checked
    with pytest.raises(tools.ArgError) as e:
        tools._strings({"expect": {}, "a": 5}, ("expect", "a"))
    assert str(e.value) == "a must be a string"


def test_strings_type_and_emptiness():
    with pytest.raises(tools.ArgError) as e:
        tools._strings({"a": 5}, ("a",))
    assert str(e.value) == "a must be a string"
    with pytest.raises(tools.ArgError) as e:
        tools._strings({"a": "  "}, ("a",), nonempty=("a",))
    assert str(e.value) == "a must not be empty"
    assert tools._strings({"a": "", "b": "x"}, ("a", "b"), nonempty=("b",))["a"] == ""


def test_expect_shapes():
    assert tools._expect({"role": "r", "name": "n"}) == {"role": "r", "name": "n"}
    assert tools._expect({"role": "r", "name": "n", "value": ""})["value"] == ""
    for bad, msg in [
        ("x", "expect must be an object"),
        ({"role": "r"}, "expect holds role, name and optionally value"),
        ({"name": "n"}, "expect holds role, name and optionally value"),
        ({"role": "r", "name": "n", "x": "y"}, "expect holds role, name and optionally value"),
        ({"role": 5, "name": "n"}, "expect.role must be a string"),
        ({"role": "r", "name": "n", "value": 5}, "expect.value must be a string"),
        ({"role": " ", "name": "n"}, "expect.role and expect.name must not be empty"),
        ({"role": "r", "name": " "}, "expect.role and expect.name must not be empty"),
    ]:
        with pytest.raises(tools.ArgError) as e:
            tools._expect(bad)
        assert str(e.value) == msg


# ---------------------------------------------------------------- the gate


def test_gate_refuses_in_order_and_returns_the_app_element(home):
    fb = FB()
    assert tools.gate(fb, APP).attrs["AXRole"] == "AXApplication"
    with pytest.raises(Refused, match="not in the owner's list"):
        tools.gate(fb, "com.other.app")
    fb = FB(trusted=False)
    with pytest.raises(Refused, match=r"^this process may not control that app$"):
        tools.gate(fb, APP)
    assert fb.apps == 0
    fb = FB()
    fb.trusted_error = AxError("x")
    with pytest.raises(Refused, match=r"^no permission for that app$"):
        tools.gate(fb, APP)
    fb = FB()
    fb.trusted_error = AxDenied("x")
    with pytest.raises(Refused, match=r"^no permission for that app$"):
        tools.gate(fb, APP)


def test_gate_pid_errors_and_the_wardens_own_process(home, monkeypatch):
    fb = FB()
    fb.pid_error = AxDenied("no")
    with pytest.raises(AxDenied):
        tools.gate(fb, APP)
    fb.pid_error = AxError("no")
    with pytest.raises(Refused, match=r"^could not tell which process owns the app$"):
        tools.gate(fb, APP)
    fb.pid_error = None
    seen = []
    monkeypatch.setattr(policy, "is_warden_pid", lambda pid: seen.append(pid) or True)
    with pytest.raises(Refused, match="Warden's own process"):
        tools.gate(fb, APP)
    assert seen == [4242]


def test_safe_swallows_ax_errors_but_not_denied():
    fb = FB()
    n = Node(AXTitle=AxError("x"))
    assert tools._safe(fb, n, "AXTitle") is None
    n2 = Node(AXTitle=AxDenied("x"))
    with pytest.raises(AxDenied):
        tools._safe(fb, n2, "AXTitle")
    assert tools._safe(fb, Node(title="t"), "AXTitle") == "t"


# ---------------------------------------------------------------- walking


def test_walk_roots_are_the_windows_else_the_children_else_nothing():
    fb = FB()
    w, other = Node(title="w"), Node(title="o")
    app = Node("AXApplication", AXWindows=[w])
    app.children = [other]
    assert tools._walk(fb, app, lambda e: True) == [w]
    app = Node("AXApplication", AXWindows=None)
    app.children = [other]
    assert tools._walk(fb, app, lambda e: True) == [other]
    app = Node("AXApplication", AXWindows=[])
    app.children = [other]
    assert tools._walk(fb, app, lambda e: True) == [other]
    app = Node("AXApplication", AXWindows=None)
    assert tools._walk(fb, app, lambda e: True) == []


def test_walk_is_breadth_first_and_ignores_non_list_children():
    fb = FB()
    c1, c2, g = Node(title="c1"), Node(title="c2"), Node(title="g")
    c1.children = [g]
    root = Node("AXWindow", children=[c1, c2])
    app = Node("AXApplication", AXWindows=[root])
    assert tools._walk(fb, app, lambda e: True) == [root, c1, c2, g]
    odd = Node("AXWindow")
    odd.children = "not a list"
    assert tools._walk(fb, Node(AXWindows=[odd]), lambda e: True) == [odd]


def chain_app(n):
    """An app with exactly n elements in all (a window and n-1 below it)."""
    kids = [Node(title=str(i)) for i in range(n - 1)]
    return Node("AXApplication", AXWindows=[Node("AXWindow", children=kids)])


def test_walk_node_limit_is_exact(monkeypatch):
    monkeypatch.setattr(tools, "MAX_NODES", 5)
    assert len(tools._walk(FB(), chain_app(5), lambda e: True)) == 5
    with pytest.raises(AxError, match=r"^tree too large or app too slow$"):
        tools._walk(FB(), chain_app(6), lambda e: True)


def test_walk_default_node_limit_is_three_thousand():
    assert len(tools._walk(FB(), chain_app(3000), lambda e: True)) == 3000
    with pytest.raises(AxError, match="too large"):
        tools._walk(FB(), chain_app(3001), lambda e: True)


class FakeTime:
    def __init__(self, times):
        self.times, self.slept, self.calls = list(times), [], 0

    def monotonic(self):
        self.calls += 1
        return self.times.pop(0) if len(self.times) > 1 else self.times[0]

    def sleep(self, s):
        self.slept.append(s)


def test_walk_time_budget_is_exactly_eight_seconds(monkeypatch):
    app = Node("AXApplication", AXWindows=[Node("AXWindow")])
    monkeypatch.setattr(tools, "time", FakeTime([100.0, 108.0]))
    assert len(tools._walk(FB(), app, lambda e: True)) == 1
    monkeypatch.setattr(tools, "time", FakeTime([100.0, 108.0001]))
    with pytest.raises(AxError, match=r"^tree too large or app too slow$"):
        tools._walk(FB(), app, lambda e: True)


def test_find_named_matches_role_and_any_of_title_description_identifier():
    fb = FB()
    t = Node("AXButton", "Go")
    d = Node("AXButton", None, AXDescription="Go")
    i = Node("AXButton", None, AXIdentifier="Go")
    wrong_role = Node("AXLink", "Go")
    other_name = Node("AXButton", "Stop", AXDescription="Halt")
    app = Node("AXApplication", AXWindows=[Node("AXWindow", children=[t, d, i, wrong_role, other_name])])
    assert tools.find_named(fb, app, "AXButton", "Go") == [t, d, i]
    assert tools.find_named(fb, app, "AXButton", "Nope") == []


def test_one_control_picks_the_single_enabled_match():
    fb, f = field_tree()
    assert tools.one_control(fb, fb.app(APP), "AXTextField", "Field") is f


def test_one_control_none_many_disabled():
    fb, f = field_tree()
    with pytest.raises(AxError, match=r"^no control matches$"):
        tools.one_control(fb, fb.app(APP), "AXTextField", "Other")
    two = FB([Node("AXWindow", children=[Node("AXButton", "A"), Node("AXButton", "A")])])
    with pytest.raises(AxError, match=r"^2 controls match; nothing was acted on$"):
        tools.one_control(two, two.app(APP), "AXButton", "A")
    f.attrs["AXEnabled"] = False
    with pytest.raises(AxError, match=r"^the control is disabled$"):
        tools.one_control(fb, fb.app(APP), "AXTextField", "Field")
    f.attrs["AXEnabled"] = None  # unknown: allowed
    assert tools.one_control(fb, fb.app(APP), "AXTextField", "Field") is f


def test_one_control_refuses_a_password_field_even_among_several():
    sec = Node("AXTextField", "Code", AXSubrole="AXSecureTextField")
    fb = FB([Node("AXWindow", children=[sec])])
    with pytest.raises(Refused, match="password fields are refused"):
        tools.one_control(fb, fb.app(APP), "AXTextField", "Code")
    both = FB([Node("AXWindow", children=[Node("AXTextField", "Code"), sec])])
    with pytest.raises(Refused, match="password fields are refused"):
        tools.one_control(both, both.app(APP), "AXTextField", "Code")


# ---------------------------------------------------------------- values


def test_text_and_jsonable():
    assert tools._text(None) == ""
    assert tools._text("a") == "a"
    assert tools._text(5) == "5" and isinstance(tools._text(5), str)
    assert tools._text(2.5) == "2.5"
    assert tools._jsonable(None) is None
    assert tools._jsonable(True) is True
    assert tools._jsonable(0) == 0 and isinstance(tools._jsonable(0), int)
    assert tools._jsonable(2.5) == 2.5
    assert tools._jsonable("short") == "short"
    assert tools._jsonable(["a", 1]) == "['a', 1]"
    exact = "x" * 20000
    assert tools._jsonable(exact) == exact
    assert tools._jsonable("x" * 20001) == "x" * 20000 + "...[clipped]"
    assert tools._jsonable("y" * 30000) == "y" * 20000 + "...[clipped]"


def test_read_value_refuses_a_password_field_and_reads_otherwise():
    fb, f = field_tree("v")
    assert tools._read_value(fb, f) == "v"
    fb, f = field_tree("v", AXSubrole="AXSecureTextField")
    with pytest.raises(Refused, match="password fields are refused"):
        tools._read_value(fb, f)
    assert fb.value_reads == []


def test_state_matches_cases():
    fb, f = field_tree("abc")
    app = fb.app(APP)
    want = {"role": "AXTextField", "name": "Field"}
    assert tools._state_matches(fb, app, want) == (True, "ok")
    assert tools._state_matches(fb, app, {**want, "value": "abc"}) == (True, "ok")
    assert tools._state_matches(fb, app, {**want, "value": "abd"}) == (False, "the expected control holds a different value")
    assert tools._state_matches(fb, app, {**want, "name": "Nope"}) == (False, "0 controls match the expected state")
    f2 = Node("AXTextField", "Field", "x")
    two = FB([Node("AXWindow", children=[f, f2])])
    assert tools._state_matches(two, two.app(APP), want) == (False, "2 controls match the expected state")
    fb, _ = field_tree("abc", AXSubrole="AXSecureTextField")
    assert tools._state_matches(fb, fb.app(APP), want) == (False, "the expected control is a password field")
    assert fb.value_reads == []


def test_state_matches_compares_the_text_of_a_non_string_value():
    fb, _ = field_tree(7)
    assert tools._state_matches(fb, fb.app(APP), {"role": "AXTextField", "name": "Field", "value": "7"}) == (True, "ok")


# ---------------------------------------------------------------- polling


def test_poll_returns_on_first_success_without_sleeping(monkeypatch):
    ft = FakeTime([1.0])
    monkeypatch.setattr(tools, "time", ft)
    assert tools._poll(lambda: (True, "fine"), 5.0) == (True, "fine")
    assert ft.slept == []


def test_poll_stops_when_the_time_is_exactly_up(monkeypatch):
    ft = FakeTime([10.0, 12.0, 13.0])
    monkeypatch.setattr(tools, "time", ft)
    calls = []
    assert tools._poll(lambda: calls.append(1) or (False, "nope"), 2.0) == (False, "nope")
    assert calls == [1] and ft.slept == []


def test_poll_sleeps_the_poll_interval_between_looks(monkeypatch):
    ft = FakeTime([10.0, 10.5, 11.0, 13.0])
    monkeypatch.setattr(tools, "time", ft)
    results = iter([(False, "a"), (False, "b"), (True, "c")])
    assert tools._poll(lambda: next(results), 2.0) == (True, "c")
    assert ft.slept == [0.1, 0.1]


def test_poll_default_reason_and_error_reasons(monkeypatch):
    monkeypatch.setattr(tools, "time", FakeTime([1.0, 9.0]))
    assert tools._poll(lambda: (False, "x"), 1.0) == (False, "x")

    def raises():
        raise AxUnknown("lost")
    monkeypatch.setattr(tools, "time", FakeTime([1.0, 9.0]))
    assert tools._poll(raises, 1.0) == (False, "AxUnknown")

    def raises2():
        raise AxError("lost")
    monkeypatch.setattr(tools, "time", FakeTime([1.0, 9.0]))
    assert tools._poll(raises2, 1.0) == (False, "AxError")


def test_poll_lets_denied_and_refused_through():
    def denied():
        raise AxDenied("d")

    def refused():
        raise Refused("r")
    with pytest.raises(AxDenied):
        tools._poll(denied, 5.0)
    with pytest.raises(Refused):
        tools._poll(refused, 5.0)


def test_fresh_asks_the_backend_again():
    fb = FB()
    tools._fresh(fb, APP)
    tools._fresh(fb, APP)
    assert fb.apps == 2


# ---------------------------------------------------------------- the guard around every adapter


def test_guarded_maps_each_error_to_a_failure_kind():
    def raiser(exc):
        def f(*a, **kw):
            raise exc
        return tools._guarded(f)
    r = raiser(tools.ArgError("bad arg"))()
    fail_kind(r, "invalid_args")
    assert r == "bad arg"
    r = raiser(Refused("no way", "denied"))()
    fail_kind(r, "denied")
    assert r == "no way"
    r = raiser(Refused("odd", "invalid_args"))()
    fail_kind(r, "invalid_args")
    r = raiser(AxDenied("d" * 300))()
    fail_kind(r, "denied")
    assert r == "denied: " + "d" * 200
    r = raiser(AxUnknown("u" * 300))()
    fail_kind(r, "timeout")
    assert r == "outcome unknown: " + "u" * 200
    r = raiser(AxError("e" * 300))()
    fail_kind(r, "other")
    assert r == "e" * 200
    r = raiser(AxError("no control matches"))()
    fail_kind(r, "not_found")
    assert r == "no control matches"


def test_guarded_passes_arguments_and_results_through():
    assert tools._guarded(lambda *a, **kw: (a, kw))(1, 2, x=3) == ((1, 2), {"x": 3})


def test_fail_default_kind_is_other():
    fail_kind(tools._fail("m"), "other")
    fail_kind(tools._fail("m", "denied"), "denied")


# ---------------------------------------------------------------- mac_read


def test_read_returns_the_value_as_json(home):
    fb, f = field_tree("héllo")
    out = adapters(fb)["mac_read"](app=APP, role="AXTextField", name="Field")
    assert out == '{"value": "héllo", "role": "AXTextField", "name": "Field"}'
    f.attrs["AXValue"] = 42
    assert json.loads(adapters(fb)["mac_read"](app=APP, role="AXTextField", name="Field"))["value"] == 42


def test_read_argument_and_policy_failures(home):
    ad = adapters(field_tree()[0])["mac_read"]
    fail_kind(ad(app=APP, role="AXTextField"), "invalid_args")
    fail_kind(ad(app=APP, role="AXTextField", name="Field", expect={}), "invalid_args")
    fail_kind(ad(app=APP, role="", name="Field"), "invalid_args")
    fail_kind(ad(app=" ", role="r", name="Field"), "invalid_args")
    fail_kind(ad(app="com.other.app", role="AXTextField", name="Field"), "denied")
    fail_kind(ad(app=APP, role="AXTextField", name="Nope"), "not_found")
    fb, _ = field_tree("s", AXSubrole="AXSecureTextField")
    fail_kind(adapters(fb)["mac_read"](app=APP, role="AXTextField", name="Field"), "denied")


# ---------------------------------------------------------------- mac_press


def test_press_verified_reports_exactly_what_happened(home):
    fb, btn, _ = press_tree()
    out = adapters(fb)["mac_press"](**pargs())
    assert json.loads(out) == {"verified": True, "pressed": True, "lost_reply": False,
                               "expect": {"role": "AXStaticText", "name": "Status"}}
    assert btn.presses == 1


def test_press_lost_reply_after_the_effect_is_still_verified(home):
    fb, btn, _ = press_tree()
    fb.press_fault = "lost_after"
    out = json.loads(adapters(fb)["mac_press"](**pargs()))
    assert out["verified"] is True and out["lost_reply"] is True and btn.presses == 1


def test_press_lost_reply_and_no_effect_is_an_unknown_outcome(home):
    fb, btn, _ = press_tree()
    fb.press_fault = "lost_before"
    res = adapters(fb)["mac_press"](**pargs())
    fail_kind(res, "timeout")
    assert res == ("outcome unknown: press reply lost and the expected state did not appear "
                   "(the expected control holds a different value)")
    assert btn.presses == 1


def test_press_no_effect_is_a_plain_failure_and_never_pressed_twice(home):
    fb, btn, _ = press_tree()
    btn.on_press = None
    res = adapters(fb)["mac_press"](**pargs())
    fail_kind(res, "other")
    assert res == "pressed once, but the expected state did not appear (the expected control holds a different value)"
    assert btn.presses == 1


def test_press_expected_state_already_true_is_not_verified(home):
    fb, btn, status = press_tree()
    status.attrs["AXValue"] = "done"
    res = adapters(fb)["mac_press"](**pargs())
    fail_kind(res, "other")
    assert res == ("pressed once, but the expected state was already true before the press, so no change "
                   "was observed and the press is not verified")
    assert btn.presses == 1


def test_press_refuses_an_expected_state_that_names_a_password_field(home):
    for expect in ({"role": "AXSecureTextField", "name": "Status"}, {"role": "AXStaticText", "name": "Password"}):
        fb, btn, _ = press_tree()
        res = adapters(fb)["mac_press"](**pargs(expect=expect))
        fail_kind(res, "denied")
        assert res == "an expected state that names a password field is refused"
        assert btn.presses == 0


def test_press_refuses_when_an_expected_control_is_a_password_field_by_its_subrole(home):
    secret = Node("AXTextField", "Code", "x", AXSubrole="AXSecureTextField")
    btn = Node("AXButton", "Go")
    fb = FB([Node("AXWindow", children=[btn, secret])])
    res = adapters(fb)["mac_press"](**pargs(expect={"role": "AXTextField", "name": "Code"}))
    fail_kind(res, "denied")
    assert res == "an expected state that names a password field is refused"
    assert btn.presses == 0 and fb.value_reads == []


def test_press_refuses_a_password_button_target_and_bad_arguments(home):
    secret = Node("AXButton", "Go", AXSubrole="AXSecureTextField")
    fb = FB([Node("AXWindow", children=[secret, Node("AXStaticText", "Status", "idle")])])
    res = adapters(fb)["mac_press"](**pargs())
    fail_kind(res, "denied")
    assert secret.presses == 0
    ad = adapters(press_tree()[0])["mac_press"]
    res = ad(app=APP, role="AXButton", name="Go")
    fail_kind(res, "invalid_args")
    assert res == "arguments must be exactly: app, role, name, expect"
    fail_kind(ad(**pargs(expect="x")), "invalid_args")
    fail_kind(ad(**pargs(expect={"role": "r"})), "invalid_args")
    fail_kind(ad(**pargs(name="")), "invalid_args")
    fail_kind(ad(**pargs(extra="x")), "invalid_args")


def test_press_missing_or_ambiguous_target(home):
    fb, btn, _ = press_tree()
    fail_kind(adapters(fb)["mac_press"](**pargs(name="Nope")), "not_found")
    assert btn.presses == 0
    fb.windows[0].children.append(Node("AXButton", "Go"))
    res = adapters(fb)["mac_press"](**pargs())
    fail_kind(res, "other")
    assert res == "2 controls match; nothing was acted on"


# ---------------------------------------------------------------- mac_set_value


def sargs(**kw):
    a = {"app": APP, "role": "AXTextField", "name": "Field", "value": "new"}
    a.update(kw)
    return a


def test_set_value_verified_reports_exactly_what_happened(home):
    fb, f = field_tree("old")
    out = adapters(fb)["mac_set_value"](**sargs(value="nou\u00e9"))
    assert out == '{"verified": true, "value": "nou\u00e9", "lost_reply": false}'
    assert f.attrs["AXValue"] == "nou\u00e9" and fb.sets == ["nou\u00e9"]


def test_set_value_allows_an_empty_value(home):
    fb, f = field_tree("old")
    assert json.loads(adapters(fb)["mac_set_value"](**sargs(value="")))["verified"] is True
    assert f.attrs["AXValue"] == ""


def test_set_value_lost_reply_cases(home):
    fb, _ = field_tree("old")
    fb.set_fault = "lost_after"
    out = json.loads(adapters(fb)["mac_set_value"](**sargs()))
    assert out == {"verified": True, "value": "new", "lost_reply": True}
    fb, _ = field_tree("old")
    fb.set_fault = "ignore"
    res = adapters(fb)["mac_set_value"](**sargs())
    fail_kind(res, "other")
    assert res == "set once, but the app does not hold the value (the app shows a different value)"
    assert fb.sets == ["new"]
    fb, _ = field_tree("old")
    fb.set_fault = "ignore"
    original = fb.set_value

    def lost(el, value):
        original(el, value)
        raise AxUnknown("lost")
    fb.set_value = lost
    res = adapters(fb)["mac_set_value"](**sargs())
    fail_kind(res, "timeout")
    assert res == "outcome unknown: set reply lost and the value is not there (the app shows a different value)"


def test_set_value_refusals(home):
    fb, _ = field_tree("old", AXSubrole="AXSecureTextField")
    fail_kind(adapters(fb)["mac_set_value"](**sargs()), "denied")
    assert fb.sets == []
    fb, _ = field_tree("old")
    fb.settable = False
    res = adapters(fb)["mac_set_value"](**sargs())
    fail_kind(res, "other")
    assert res == "the value is not settable" and fb.sets == []
    fail_kind(adapters(fb)["mac_set_value"](**sargs(value=5)), "invalid_args")
    fail_kind(adapters(fb)["mac_set_value"](app=APP, role="AXTextField", name="Field"), "invalid_args")
    fail_kind(adapters(fb)["mac_set_value"](**sargs(name=" ")), "invalid_args")


# ---------------------------------------------------------------- mac_new_document


def test_script_source_has_the_bundle_placeholder_and_no_data():
    assert "@@BUNDLE@@" in tools.SCRIPT
    assert 'tell application id "@@BUNDLE@@" to make new document with properties {text:item 1 of argv}' in tools.SCRIPT


def test_new_document_runs_the_script_once_with_the_text_as_an_argument(home):
    fb = FB([])
    out = adapters(fb)["mac_new_document"](app=APP, text="hello 'world'")
    assert json.loads(out) == {"verified": True, "text_areas_before": 0, "lost_reply": False}
    assert len(fb.osa) == 1
    bundle, script, argv, timeout = fb.osa[0]
    assert bundle == APP and argv == ["hello 'world'"] and timeout == 10.0
    assert script == tools.SCRIPT.replace("@@BUNDLE@@", APP)
    assert "@@BUNDLE@@" not in script and "hello" not in script and f'application id "{APP}"' in script


def test_new_document_counts_what_was_there_before(home):
    old = Node("AXWindow", "Old", children=[Node("AXTextArea", "body", "same")])
    fb = FB([old])
    out = json.loads(adapters(fb)["mac_new_document"](app=APP, text="same"))
    assert out["text_areas_before"] == 1 and out["verified"] is True


def test_new_document_no_new_text_area_is_a_failure(home):
    old = Node("AXWindow", "Old", children=[Node("AXTextArea", "body", "same")])
    fb = FB([old])
    fb.osa_mode = "noop"
    res = adapters(fb)["mac_new_document"](app=APP, text="same")
    fail_kind(res, "other")
    assert res == "the script ran once, but no new document holds the text (no new document holds the text)"
    assert len(fb.osa) == 1


def test_new_document_lost_reply_cases(home):
    fb = FB([])
    fb.osa_mode = "lost_after"
    out = json.loads(adapters(fb)["mac_new_document"](app=APP, text="t"))
    assert out == {"verified": True, "text_areas_before": 0, "lost_reply": True}
    fb = FB([])
    fb.osa_mode = "lost_before"
    res = adapters(fb)["mac_new_document"](app=APP, text="t")
    fail_kind(res, "timeout")
    assert res == "outcome unknown: script reply lost and no document holds the text (no new document holds the text)"
    assert len(fb.osa) == 1


def test_new_document_refusals(home):
    fb = FB([], scriptable=False)
    res = adapters(fb)["mac_new_document"](app=APP, text="t")
    fail_kind(res, "other")
    assert res == "that app does not support AppleScript" and fb.osa == []
    ad = adapters(FB([]))["mac_new_document"]
    fail_kind(ad(app="com.other.app", text="t"), "denied")
    fail_kind(ad(app=APP), "invalid_args")
    fail_kind(ad(app="  ", text="t"), "invalid_args")
    assert json.loads(ad(app=APP, text=""))["verified"] is True  # empty text is allowed


# ---------------------------------------------------------------- count_text


def test_count_text_counts_exact_matches_only():
    fb = FB()
    areas = [Node("AXTextArea", "a", "t"), Node("AXTextArea", "b", "t"), Node("AXTextArea", "c", "other"),
             Node("AXTextField", "d", "t")]
    app = Node("AXApplication", AXWindows=[Node("AXWindow", children=areas)])
    assert tools.count_text(fb, app, "t") == 2
    assert tools.count_text(fb, app, "zzz") == 0
    assert tools.count_text(fb, app, "t") == 2  # repeatable
    assert tools.count_text(fb, Node("AXApplication", AXWindows=[]), "t") == 0


def test_count_text_skips_password_like_areas_and_unreadable_ones_and_keeps_going():
    fb = FB()
    secret = Node("AXTextArea", "Password", "t")
    broken = Node("AXTextArea", "b", AxError("x"))
    good = Node("AXTextArea", "g", "t")
    app = Node("AXApplication", AXWindows=[Node("AXWindow", children=[secret, broken, good])])
    assert tools.count_text(fb, app, "t") == 1
    assert secret not in fb.value_reads


def test_count_text_denied_propagates():
    app = Node("AXApplication", AXWindows=[Node("AXWindow", children=[Node("AXTextArea", "g", AxDenied("x"))])])
    with pytest.raises(AxDenied):
        tools.count_text(FB(), app, "t")


# ---------------------------------------------------------------- verify steps


def res(**out):
    return types.SimpleNamespace(output=json.dumps(out))


def test_out_reads_a_json_object_or_nothing():
    assert tools._out(res(a=1)) == {"a": 1}
    assert tools._out(types.SimpleNamespace(output="not json")) == {}
    assert tools._out(types.SimpleNamespace(output="[1, 2]")) == {}
    assert tools._out(types.SimpleNamespace(output=None)) == {}


def test_v_is_a_timestamped_verification():
    v = tools._v(True, "what", a=1)
    assert isinstance(v, l3.Verification) and v.ok is True and v.checked == "what" and v.evidence == {"a": 1}
    assert v.at and "T" in v.at


def test_verify_read(home):
    fb, f = field_tree("abc")
    v = verifiers(fb)["mac_read"]
    args = {"app": APP, "role": "AXTextField", "name": "Field"}
    ok = v(args, None, res(value="abc"))
    assert ok.ok is True and ok.evidence == {"matches": 1}
    assert ok.checked == "the named control still exists once and holds the value that was returned"
    assert v(args, None, res(value="other")).ok is False
    assert v(args, None, types.SimpleNamespace(output="junk")).ok is False
    f.attrs["AXValue"] = 5
    assert v(args, None, res(value=5)).ok is True


def test_verify_read_records_refusals_and_errors_instead_of_raising(home):
    fb, _ = field_tree("abc", AXSubrole="AXSecureTextField")
    args = {"app": APP, "role": "AXTextField", "name": "Field"}
    bad = verifiers(fb)["mac_read"](args, None, res(value="abc"))
    assert bad.ok is False and bad.evidence == {"refused": "password fields are refused by policy"}
    fb, _ = field_tree("abc")
    fb.app_error = AxError("boom")
    bad = verifiers(fb)["mac_read"](args, None, res(value="abc"))
    assert bad.ok is False and bad.evidence == {"error": "AxError"}
    fb.app_error = AxUnknown("boom")
    assert verifiers(fb)["mac_read"](args, None, res(value="abc")).evidence == {"error": "AxUnknown"}


def test_verify_press(home):
    fb, _, status = press_tree()
    v = verifiers(fb)["mac_press"]
    args = pargs()
    assert v(args, None, res()).ok is False  # not done yet
    status.attrs["AXValue"] = "done"
    ok = v(args, None, res())
    assert ok.ok is True and ok.evidence == {"detail": "ok"}
    assert ok.checked == "exactly one control matches the expected role and name (and value, if given) in the app now"
    status.attrs["AXValue"] = "idle"
    bad = v(args, None, res())
    assert bad.ok is False and bad.evidence == {"detail": "the expected control holds a different value"}
    fb.app_error = AxError("x")
    assert v(args, None, res()).evidence == {"error": "AxError"}


def test_verify_press_refusal_is_recorded(home):
    fb, _, _ = press_tree()
    fb.trusted_error = AxError("x")
    v = verifiers(fb)["mac_press"](pargs(), None, res())
    assert v.ok is False and v.evidence == {"refused": "no permission for that app"}


def test_verify_set_value(home):
    fb, f = field_tree("new")
    v = verifiers(fb)["mac_set_value"]
    ok = v(sargs(), None, res())
    assert ok.ok is True and ok.evidence == {"value_chars": 3}
    assert ok.checked == "the control's AXValue, read again from the app, equals the value that was set"
    f.attrs["AXValue"] = "different"
    assert v(sargs(), None, res()).ok is False
    fb2, _ = field_tree("new", AXSubrole="AXSecureTextField")
    bad = verifiers(fb2)["mac_set_value"](sargs(), None, res())
    assert bad.ok is False and "refused" in bad.evidence


def test_verify_new_document(home):
    body = Node("AXTextArea", "body", "txt")
    fb = FB([Node("AXWindow", children=[body])])
    v = verifiers(fb)["mac_new_document"]
    args = {"app": APP, "text": "txt"}
    assert v(args, None, res(text_areas_before=0)).ok is True
    ok = v(args, None, res(text_areas_before=0))
    assert ok.evidence == {"text_chars": 3, "areas_before": 0}
    assert ok.checked == "a text area in the app holds exactly the text, and one more does than before the script"
    same = v(args, None, res(text_areas_before=1))
    assert same.ok is False and same.evidence == {"text_chars": 3, "areas_before": 1}
    for missing in (res(), res(text_areas_before="1"), res(text_areas_before=None)):
        bad = v(args, None, missing)
        assert bad.ok is False and bad.evidence == {"error": "no count from before the script"}
    fb.app_error = AxError("x")
    assert v(args, None, res(text_areas_before=0)).evidence == {"error": "AxError"}


# ---------------------------------------------------------------- contracts


def test_contracts_are_exactly_the_four_documented_rows():
    cons = tools.contracts()
    assert list(cons) == list(tools.NAMES)
    P, I = l3.Permission, l3.Idempotency
    table = {
        "mac_read": ("pyobjc", P.ALONE, I.PURE, 30),
        "mac_press": ("pyobjc", P.GATED, I.NONE, 40),
        "mac_set_value": ("pyobjc", P.GATED, I.NONE, 40),
        "mac_new_document": ("applescript", P.GATED, I.NONE, 50),
    }
    for name, (adapter, perm, idem, timeout) in table.items():
        c = cons[name]
        assert (c.name, c.tool_name, c.version, c.adapter) == (name, name, 1, adapter)
        assert (c.permission, c.idempotency, c.timeout_s) == (perm, idem, timeout)
        assert c.cost == l3.CostEstimate(seconds=5) and c.cost.seconds == 5
        assert c.retry == l3.RetryPolicy() and c.retry.retry_on == ()
        assert c.has_lookup is False and c.personal is True
        assert c.migrated == l3.MigrationStatus.CONTRACT
        assert c.updated_at and c.description and len(c.verify) >= 10
        assert c.args_schema["type"] == "object" and c.args_schema["additionalProperties"] is False


def test_contract_schemas_name_their_arguments():
    cons = tools.contracts()
    assert cons["mac_read"].args_schema["required"] == ["app", "role", "name"]
    assert cons["mac_press"].args_schema["required"] == ["app", "role", "name", "expect"]
    assert cons["mac_set_value"].args_schema["required"] == ["app", "role", "name", "value"]
    assert cons["mac_new_document"].args_schema["required"] == ["app", "text"]
    for c in cons.values():
        assert set(c.args_schema["properties"]) == set(c.args_schema["required"])
        for k, p in c.args_schema["properties"].items():
            if k != "expect":
                assert p == {"type": "string"}
    expect = cons["mac_press"].args_schema["properties"]["expect"]
    assert expect == {"type": "object", "properties": {"role": {"type": "string"}, "name": {"type": "string"},
                                                       "value": {"type": "string"}},
                      "required": ["role", "name"], "additionalProperties": False}


def test_each_make_verifiers_key_matches_its_tool():
    fb = FB()
    v = verifiers(fb)
    assert set(v) == set(tools.NAMES) == set(adapters(fb))
    assert v["mac_read"].__name__ == "v_read" and v["mac_press"].__name__ == "v_press"
    assert v["mac_set_value"].__name__ == "v_set" and v["mac_new_document"].__name__ == "v_doc"
