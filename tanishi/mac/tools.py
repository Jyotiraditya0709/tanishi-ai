"""The four Mac tools, registered through F14: mac_read, mac_press, mac_set_value, mac_new_document.

Each adapter does the whole cycle itself (policy, find, act once, wait for the state), so the rules also hold on a plain
`ToolRegistry.execute()` outside a mission. The contract's verify step then looks at the app again, on its own.
Elements are never kept between calls: every phase asks the backend for the app and finds the control again.
"""
from __future__ import annotations

import json
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from tanishi.core_state import l3
from tanishi.tools.registry import ToolFailure

from . import policy
from .errors import AxDenied, AxError, AxUnknown
from .policy import Refused

WAIT_S = 4.0  # how long an effect is waited for (the contract asks for at least 3 seconds)
VERIFY_WAIT_S = 1.5  # the verify step's own look
POLL_S = 0.1
SEARCH_BUDGET_S = 8.0
MAX_NODES = 3000
OSA_TIMEOUT_S = 10.0
TEXT_AREA = "AXTextArea"

NAMES = ("mac_read", "mac_press", "mac_set_value", "mac_new_document")


class ArgError(Exception):
    pass


# ---------------------------------------------------------------- arguments


def _strings(args: dict, required: tuple[str, ...], *, nonempty: tuple[str, ...] = ()) -> dict:
    if not isinstance(args, dict):
        raise ArgError("arguments must be an object")
    extra = set(args) - set(required) - ({"expect"} if "expect" in required else set())
    missing = [k for k in required if k not in args]
    if extra or missing:
        raise ArgError("arguments must be exactly: " + ", ".join(required))
    for k in required:
        if k == "expect":
            continue
        if not isinstance(args[k], str):
            raise ArgError(f"{k} must be a string")
        if k in nonempty and not args[k].strip():
            raise ArgError(f"{k} must not be empty")
    return args


def _expect(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ArgError("expect must be an object")
    if set(value) - {"role", "name", "value"} or not {"role", "name"} <= set(value):
        raise ArgError("expect holds role, name and optionally value")
    for k in value:
        if not isinstance(value[k], str):
            raise ArgError(f"expect.{k} must be a string")
    if not value["role"].strip() or not value["name"].strip():
        raise ArgError("expect.role and expect.name must not be empty")
    return value


# ---------------------------------------------------------------- finding controls


def gate(be, bundle_id: Any):
    """The policy, in order. Returns the app element. Raises Refused or an Ax error."""
    bundle = policy.check_bundle(bundle_id)
    try:
        allowed = be.trusted(bundle)
    except AxError as e:
        raise Refused("no permission for that app") from e
    if not allowed:
        raise Refused("this process may not control that app")
    app_el = be.app(bundle)
    try:
        pid = be.pid_of(app_el)
    except AxDenied:
        raise
    except AxError as e:
        raise Refused("could not tell which process owns the app") from e
    if policy.is_warden_pid(pid):
        raise Refused("the Warden's own process is refused by policy")
    return app_el


def _safe(be, el, attr: str) -> Any:
    try:
        return be.get(el, attr)
    except AxDenied:
        raise
    except AxError:
        return None


def _walk(be, app_el, want: Callable[[Any], bool]) -> list:
    """Every element of the app (all windows) for which `want(el)` is true. Reads no AXValue."""
    roots = _safe(be, app_el, "AXWindows") or _safe(be, app_el, "AXChildren") or []
    queue, hits, seen = deque(roots), [], 0
    stop = time.monotonic() + SEARCH_BUDGET_S
    while queue:
        el = queue.popleft()
        seen += 1
        if seen > MAX_NODES or time.monotonic() > stop:
            raise AxError("tree too large or app too slow")
        if want(el):
            hits.append(el)
        kids = _safe(be, el, "AXChildren")
        if isinstance(kids, (list, tuple)):
            queue.extend(kids)
    return hits


def find_named(be, app_el, role: str, name: str) -> list:
    def want(el) -> bool:
        if _safe(be, el, "AXRole") != role:
            return False
        return any(_safe(be, el, a) == name for a in ("AXTitle", "AXDescription", "AXIdentifier"))
    return _walk(be, app_el, want)


def one_control(be, app_el, role: str, name: str):
    """The single control with this role and name. Refuses a password field; fails on none, many or disabled."""
    hits = find_named(be, app_el, role, name)
    for el in hits:
        if policy.is_password(be, el):
            raise Refused("password fields are refused by policy")
    if not hits:
        raise AxError("no control matches")
    if len(hits) > 1:
        raise AxError(f"{len(hits)} controls match; nothing was acted on")
    enabled = _safe(be, hits[0], "AXEnabled")
    if enabled is not None and not enabled:
        raise AxError("the control is disabled")
    return hits[0]


def _text(v: Any) -> str:
    return "" if v is None else (v if isinstance(v, str) else str(v))


def _read_value(be, el) -> Any:
    """The AXValue of a control that just passed the password check."""
    if policy.is_password(be, el):
        raise Refused("password fields are refused by policy")
    return be.get(el, "AXValue")


def _jsonable(v: Any) -> Any:
    if v is None or isinstance(v, (bool, int, float)):
        return v
    s = v if isinstance(v, str) else str(v)
    return s if len(s) <= 20000 else s[:20000] + "...[clipped]"


def _state_matches(be, app_el, expect: dict) -> tuple[bool, str]:
    """Whether exactly one control matches `expect` and (if given) holds the value. Never reads a password field."""
    hits = find_named(be, app_el, expect["role"], expect["name"])
    if len(hits) != 1:
        return False, f"{len(hits)} controls match the expected state"
    if policy.is_password(be, hits[0]):
        return False, "the expected control is a password field"
    if "value" in expect and _text(be.get(hits[0], "AXValue")) != expect["value"]:
        return False, "the expected control holds a different value"
    return True, "ok"


def _poll(check: Callable[[], tuple[bool, str]], wait_s: float) -> tuple[bool, str]:
    end, why = time.monotonic() + wait_s, "not seen"
    while True:
        try:
            ok, why = check()
            if ok:
                return True, why
        except AxDenied:
            raise
        except Refused:
            raise
        except AxError as e:
            why = f"{type(e).__name__}"
        if time.monotonic() >= end:
            return False, why
        time.sleep(POLL_S)


def _fresh(be, bundle_id: str):
    """The app element again (never kept between polls). The policy already held at the start of the phase."""
    return be.app(bundle_id)


# ---------------------------------------------------------------- adapters


def _fail(message: str, kind: str = "other") -> ToolFailure:
    return ToolFailure(message, kind=kind)


def _guarded(fn: Callable[..., Any]) -> Callable[..., Any]:
    def run(*a: Any, **kw: Any) -> Any:
        try:
            return fn(*a, **kw)
        except ArgError as e:
            return _fail(str(e), "invalid_args")
        except Refused as e:
            return _fail(str(e), e.kind)
        except AxDenied as e:
            return _fail(f"denied: {str(e)[:200]}", "denied")
        except AxUnknown as e:
            return _fail(f"outcome unknown: {str(e)[:200]}", "timeout")
        except AxError as e:
            return _fail(str(e)[:200], "not_found" if "no control" in str(e) else "other")
    return run


def make_adapters(get_backend: Callable[[], Any]) -> dict[str, Callable[..., Any]]:
    def read(**args: Any) -> str:
        a = _strings(args, ("app", "role", "name"), nonempty=("app", "role", "name"))
        be = get_backend()
        el = one_control(be, gate(be, a["app"]), a["role"], a["name"])
        value = _jsonable(_read_value(be, el))
        return json.dumps({"value": value, "role": a["role"], "name": a["name"]}, ensure_ascii=False)

    def press(**args: Any) -> str:
        a = _strings(args, ("app", "role", "name", "expect"), nonempty=("app", "role", "name"))
        expect = _expect(a["expect"])
        be = get_backend()
        app_el = gate(be, a["app"])
        if expect["role"] == "AXSecureTextField" or policy.name_looks_secret(expect["name"]):
            raise Refused("an expected state that names a password field is refused")
        for el in find_named(be, app_el, expect["role"], expect["name"]):
            if policy.is_password(be, el):
                raise Refused("an expected state that names a password field is refused")
        el = one_control(be, app_el, a["role"], a["name"])
        already = _state_matches(be, app_el, expect)[0]
        if policy.is_password(be, el):  # again, immediately before the act
            raise Refused("password fields are refused by policy")
        unknown = False
        try:
            be.press(el)  # the one and only press of this call
        except AxUnknown:
            unknown = True
        ok, why = _poll(lambda: _state_matches(be, _fresh(be, a["app"]), expect), WAIT_S)
        if ok and already:  # D44: the verification must observe a change the press caused
            return _fail("pressed once, but the expected state was already true before the press, so no change "
                         "was observed and the press is not verified")
        if ok:
            return json.dumps({"verified": True, "pressed": True, "lost_reply": unknown,
                               "expect": {k: v for k, v in expect.items() if k != "value"}})
        if unknown:
            raise AxUnknown(f"press reply lost and the expected state did not appear ({why})")
        return _fail(f"pressed once, but the expected state did not appear ({why})")

    def set_value(**args: Any) -> str:
        a = _strings(args, ("app", "role", "name", "value"), nonempty=("app", "role", "name"))
        be = get_backend()
        el = one_control(be, gate(be, a["app"]), a["role"], a["name"])
        if policy.is_password(be, el):
            raise Refused("password fields are refused by policy")
        if not be.is_settable(el, "AXValue"):
            raise AxError("the value is not settable")
        unknown = False
        try:
            be.set_value(el, a["value"])  # once
        except AxUnknown:
            unknown = True

        def check() -> tuple[bool, str]:
            ctl = one_control(be, _fresh(be, a["app"]), a["role"], a["name"])
            got = _text(_read_value(be, ctl))
            return (got == a["value"], "ok" if got == a["value"] else "the app shows a different value")
        ok, why = _poll(check, WAIT_S)
        if ok:
            return json.dumps({"verified": True, "value": a["value"], "lost_reply": unknown}, ensure_ascii=False)
        if unknown:
            raise AxUnknown(f"set reply lost and the value is not there ({why})")
        return _fail(f"set once, but the app does not hold the value ({why})")

    def new_document(**args: Any) -> str:
        a = _strings(args, ("app", "text"), nonempty=("app",))
        be = get_backend()
        app_el = gate(be, a["app"])
        if not be.scriptable(a["app"]):
            raise Refused("that app does not support AppleScript", "other")
        before = count_text(be, app_el, a["text"])
        script = SCRIPT.replace("@@BUNDLE@@", a["app"])
        unknown = False
        try:
            be.applescript(a["app"], script, [a["text"]], OSA_TIMEOUT_S)  # once
        except AxUnknown:
            unknown = True
        ok, why = _poll(lambda: (count_text(be, _fresh(be, a["app"]), a["text"]) > before, "no new document holds the text"),
                        WAIT_S)
        if ok:
            return json.dumps({"verified": True, "text_areas_before": before, "lost_reply": unknown})
        if unknown:
            raise AxUnknown(f"script reply lost and no document holds the text ({why})")
        return _fail(f"the script ran once, but no new document holds the text ({why})")

    return {"mac_read": _guarded(read), "mac_press": _guarded(press), "mac_set_value": _guarded(set_value),
            "mac_new_document": _guarded(new_document)}


SCRIPT = """on run argv
  with timeout of 10 seconds
    tell application id "@@BUNDLE@@" to make new document with properties {text:item 1 of argv}
  end timeout
end run
"""


def count_text(be, app_el, text: str) -> int:
    """How many text areas of the app hold exactly `text`. A password-like text area is never read."""
    n = 0
    for el in _walk(be, app_el, lambda e: _safe(be, e, "AXRole") == TEXT_AREA):
        if policy.is_password(be, el):
            continue
        try:
            if _text(be.get(el, "AXValue")) == text:
                n += 1
        except AxDenied:
            raise
        except AxError:
            continue
    return n


# ---------------------------------------------------------------- verify steps (the app looked at again)


def _v(ok: bool, checked: str, **evidence: Any) -> l3.Verification:
    return l3.Verification(ok=ok, checked=checked, evidence=evidence, at=l3.now_iso())


def _out(result) -> dict:
    try:
        o = json.loads(result.output)
        return o if isinstance(o, dict) else {}
    except (ValueError, TypeError):
        return {}


def make_verifiers(get_backend: Callable[[], Any]) -> dict[str, Callable[..., l3.Verification]]:
    def safely(fn: Callable[[], l3.Verification], what: str) -> l3.Verification:
        try:
            return fn()
        except Refused as e:
            return _v(False, what, refused=str(e))
        except AxError as e:
            return _v(False, what, error=type(e).__name__)

    def v_read(args: dict, before: Any, result) -> l3.Verification:
        what = "the named control still exists once and holds the value that was returned"

        def go() -> l3.Verification:
            be = get_backend()
            el = one_control(be, gate(be, args["app"]), args["role"], args["name"])
            got = _jsonable(_read_value(be, el))
            return _v(got == _out(result).get("value"), what, matches=1)
        return safely(go, what)

    def v_press(args: dict, before: Any, result) -> l3.Verification:
        what = "exactly one control matches the expected role and name (and value, if given) in the app now"

        def go() -> l3.Verification:
            be = get_backend()
            expect = _expect(args["expect"])
            gate(be, args["app"])
            ok, why = _poll(lambda: _state_matches(be, _fresh(be, args["app"]), expect), VERIFY_WAIT_S)
            return _v(ok, what, detail=why)
        return safely(go, what)

    def v_set(args: dict, before: Any, result) -> l3.Verification:
        what = "the control's AXValue, read again from the app, equals the value that was set"

        def go() -> l3.Verification:
            be = get_backend()
            gate(be, args["app"])

            def check() -> tuple[bool, str]:
                ctl = one_control(be, _fresh(be, args["app"]), args["role"], args["name"])
                return (_text(_read_value(be, ctl)) == args["value"], "compared")
            ok, _ = _poll(check, VERIFY_WAIT_S)
            return _v(ok, what, value_chars=len(args["value"]))
        return safely(go, what)

    def v_doc(args: dict, before: Any, result) -> l3.Verification:
        what = "a text area in the app holds exactly the text, and one more does than before the script"

        def go() -> l3.Verification:
            be = get_backend()
            gate(be, args["app"])
            was = _out(result).get("text_areas_before")
            if not isinstance(was, int):
                return _v(False, what, error="no count from before the script")
            ok, _ = _poll(lambda: (count_text(be, _fresh(be, args["app"]), args["text"]) > was, "compared"),
                            VERIFY_WAIT_S)
            return _v(ok, what, text_chars=len(args["text"]), areas_before=was)
        return safely(go, what)

    return {"mac_read": v_read, "mac_press": v_press, "mac_set_value": v_set, "mac_new_document": v_doc}


# ---------------------------------------------------------------- contracts


def _schema(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


_S = {"type": "string"}
_EXPECT = {"type": "object", "properties": {"role": _S, "name": _S, "value": _S}, "required": ["role", "name"],
           "additionalProperties": False}


def contracts() -> dict[str, l3.CapabilityContract]:
    P, I = l3.Permission, l3.Idempotency
    cost = l3.CostEstimate(seconds=5)

    def c(name: str, desc: str, schema: dict, *, adapter: str, permission, idem, timeout_s: float, verify: str):
        return l3.CapabilityContract(
            name=name, version=1, tool_name=name, adapter=adapter, description=desc, args_schema=schema,
            timeout_s=timeout_s, permission=permission, cost=cost, retry=l3.RetryPolicy(), idempotency=idem,
            has_lookup=False, verify=verify, migrated=l3.MigrationStatus.CONTRACT, updated_at=l3.now_iso(),
            personal=True)

    return {
        "mac_read": c("mac_read", "Read the value of one named control in a native Mac app the owner listed. App is a "
                      "bundle id; role is an Accessibility role; name matches the control's title, description or "
                      "identifier exactly.",
                      _schema({"app": _S, "role": _S, "name": _S}, ["app", "role", "name"]), adapter="pyobjc",
                      permission=P.ALONE, idem=I.PURE, timeout_s=30,
                      verify="the control still exists once in the app and holds the value that was returned"),
        "mac_press": c("mac_press", "Press one named control in a native Mac app the owner listed, then check that "
                       "the expected control (role, name, optionally value) is in the app.",
                       _schema({"app": _S, "role": _S, "name": _S, "expect": _EXPECT},
                               ["app", "role", "name", "expect"]), adapter="pyobjc", permission=P.GATED,
                       idem=I.NONE, timeout_s=40,
                       verify="exactly one control matches the expected role and name (and value) in the app now"),
        "mac_set_value": c("mac_set_value", "Set the value of one named control in a native Mac app the owner "
                           "listed, then read it back from the app.",
                           _schema({"app": _S, "role": _S, "name": _S, "value": _S},
                                   ["app", "role", "name", "value"]), adapter="pyobjc", permission=P.GATED,
                           idem=I.NONE, timeout_s=40,
                           verify="the control's value, read again from the app, equals the value that was set"),
        "mac_new_document": c("mac_new_document", "Make a new document with the given text in a scriptable native "
                              "Mac app the owner listed, using AppleScript, then check that a text area holds it.",
                              _schema({"app": _S, "text": _S}, ["app", "text"]), adapter="applescript",
                              permission=P.GATED, idem=I.NONE, timeout_s=50,
                              verify="a text area in the app holds exactly the text, read through the Accessibility tree"),
    }
