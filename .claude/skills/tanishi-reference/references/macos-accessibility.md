# macOS Accessibility adapter with PyObjC: reference

Checked 1 January 2027 against the sources at the end. Code follows the documented APIs but was **not executed**. Anything not confirmed is marked UNVERIFIED. Standard-library imports are left out of the snippets. **macOS 27.3 (14 December 2026) changed how this permission works: read section 2 before coding.**

## 1. Install

```text
# requirements: the marker keeps Linux CI from trying to build it
pyobjc-framework-ApplicationServices==13.1 ; sys_platform == "darwin"
```

- 13.1 (24 November 2026) is the newest on PyPI. Python 3.11+, universal2 wheels for CPython 3.11 to 3.15. It pulls in `pyobjc-core`, `-Cocoa` (AppKit), `-Quartz` and `-CoreText`. Do not install the umbrella `pyobjc`.
- The changelog already lists 13.1.1, which fixes reference leaks, but it was not on PyPI. Until it is, run Accessibility work in a short-lived helper process.
- 13.1 is also the minimum for macOS 27.3: the per-app permission constants in section 2 are in its v13.1 tag.

## 2. Permission

| macOS | Pane in Privacy & Security | What a grant covers |
| --- | --- | --- |
| 26 and older | Accessibility | Every app |
| 27.0 to 27.2 | Device Control and Data Access | Every app |
| 27.3+ | System & App Protection Override. "Accessibility" is now only for entitled assistive apps | Either every app, or **only the apps the owner picks** ("Choose Apps"), each of which can be set to ask every time |

The owner's Mac reported Darwin 25.2 (macOS 26) on 1 January 2027. Support both models. Grants given before the upgrade stay in effect.

```python
def may_control(bundle_id: str) -> bool:
    import ApplicationServices as AS
    key = getattr(AS, "kAXTrustedCheckOptionTargetBundleIdentifier", None)   # exists on 27.3+ only
    if key is None:
        return bool(AS.AXIsProcessTrusted())
    return bool(AS.AXIsProcessTrustedWithOptions({key: bundle_id}))          # one bundle ID, as a string

def ask_owner():   # returns at once; the prompt is asynchronous and the return value is the current state
    import ApplicationServices as AS
    return AS.AXIsProcessTrustedWithOptions({AS.kAXTrustedCheckOptionPrompt: True})
```

- On 27.3+ plain `AXIsProcessTrusted()` is true as soon as **one** app is allowed. Apps that are not allowed refuse every call with `kAXErrorAPIDisabled`. Check per target, and treat that error as "no permission for this app".
- For "allowed everywhere?" pass `AS.kAXTrustedCheckTargetAllApplications` as the value.
- On 27.3 several developers report that the prompt never appears unless the app is already in the list. Show the owner written steps, and open the pane with `open "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"`.
- "Ask First" on a target raises a system dialog, which stalls an unattended mission. Ask the owner for a standing grant per app.
- 27.3 shows a Live Activity indicator while another app is being controlled. That is expected.
- One project found `AXIsProcessTrusted()` keeps its first answer for the life of the process (not in Apple's docs). Check from a fresh helper process after a grant.
- Reset while testing: `tccutil reset Accessibility com.apple.Terminal` (the service name on 27.3 is UNVERIFIED).

### Which process gets the permission

macOS looks for the *responsible* code, usually by following the chain from child to parent. Apple does not document the algorithm and says it may change.

| Python started from | Responsible code | What to do |
| --- | --- | --- |
| Terminal.app | Terminal (`com.apple.Terminal`) | Grant Terminal. Everything run in Terminal then has it too |
| VS Code terminal or debugger | VS Code, by the same rule (UNVERIFIED) | Grant it for development only |
| launchd, plain `venv/bin/python` | The Python binary itself. Terminal's grant does **not** carry over | Avoid: the grant covers every script that interpreter runs and breaks when Python is upgraded |
| launchd, via a small signed `.app` | That app, by its own bundle ID | **Use this.** Its native executable starts Python as a child and waits for it |

- On 27.3 the pane was reported to accept only `.app` bundles, so a bare Python binary may not be grantable at all (UNVERIFIED on the final release). Plan for the wrapper app.
- The launcher must stay alive: launchd kills the process group when the job's main process exits. Keep its signature stable, because a changed signature can lose the grant.
- The job must run in the GUI session: `launchctl bootstrap gui/$(id -u) ...`, not a LaunchDaemon.

## 3. Read, press, set

PyObjC rule: pass `None` for each output argument and get `(error, value)` back. Errors are return codes, not exceptions.

```python
class AxError(Exception): pass
class AxDenied(AxError): pass           # permission or policy
class AxUnknown(AxError): pass          # the action may or may not have happened

class PyObjCBackend:                    # imports live inside, so Linux can import this module
    def __init__(self, timeout_s=2.0):
        import ApplicationServices as AS
        self.AS = AS
        AS.AXUIElementSetMessagingTimeout(AS.AXUIElementCreateSystemWide(), timeout_s)   # whole process

    def app(self, bundle_id):
        from AppKit import NSRunningApplication as RA
        live = [a for a in RA.runningApplicationsWithBundleIdentifier_(bundle_id) if not a.isTerminated()]
        if len(live) != 1: raise AxError(f"{len(live)} running copies of {bundle_id}")
        return self.AS.AXUIElementCreateApplication(live[0].processIdentifier())

    def get(self, el, attr):
        err, value = self.AS.AXUIElementCopyAttributeValue(el, attr, None)
        if err == self.AS.kAXErrorSuccess: return value
        if err in (self.AS.kAXErrorNoValue, self.AS.kAXErrorAttributeUnsupported): return None
        raise (AxDenied if err == self.AS.kAXErrorAPIDisabled else AxError)(f"read {attr}: {err}")

    def _acted(self, err, what):
        AS = self.AS
        if err == AS.kAXErrorSuccess: return
        if err == AS.kAXErrorAPIDisabled: raise AxDenied(f"{what}: not allowed for this app")
        if err in (AS.kAXErrorActionUnsupported, AS.kAXErrorAttributeUnsupported, AS.kAXErrorIllegalArgument):
            raise AxError(f"{what}: {err}")
        raise AxUnknown(f"{what}: {err}")          # includes kAXErrorCannotComplete, i.e. a timeout

    def press(self, el):
        self._acted(self.AS.AXUIElementPerformAction(el, "AXPress"), "press")

    def set_value(self, el, text):
        err, ok = self.AS.AXUIElementIsAttributeSettable(el, "AXValue", None)
        if err != self.AS.kAXErrorSuccess or not ok: raise AxError("value is not settable")
        self._acted(self.AS.AXUIElementSetAttributeValue(el, "AXValue", text), "set value")
```

The rest is plain Python over `be` (the backend), so the same code runs against a fake:

```python
def find_one(be, root, role, name=None, identifier=None, max_nodes=3000, budget_s=10.0):
    if name is None and identifier is None: raise ValueError("name the control")
    stop, queue, hits, seen = time.monotonic() + budget_s, deque([root]), [], 0
    while queue:
        el, seen = queue.popleft(), seen + 1
        if seen > max_nodes or time.monotonic() > stop: raise AxError("tree too large or app too slow")
        if (be.get(el, "AXRole") == role
                and (identifier is None or be.get(el, "AXIdentifier") == identifier)
                and (name is None or name in (be.get(el, "AXTitle"), be.get(el, "AXDescription")))):
            hits.append(el)
        queue.extend(be.get(el, "AXChildren") or ())
    if len(hits) != 1: raise AxError(f"{len(hits)} controls match")      # never press "the first one"
    return hits[0]

def press_and_verify(be, el, happened, wait_s=5.0):
    guard(be, el)
    try: be.press(el)
    except AxUnknown: pass                         # fall through and look at the app's state
    stop = time.monotonic() + wait_s
    while time.monotonic() < stop:
        if happened(): return
        time.sleep(0.1)
    raise AxUnknown("pressed, but the expected state did not appear")

# be = PyObjCBackend(); app = be.app("com.apple.TextEdit")
# button = find_one(be, app, "AXButton", name="Save")
```

List what a control offers with `AXUIElementCopyAttributeNames(el, None)` and `AXUIElementCopyActionNames(el, None)`.

## 4. Password fields and refused targets

```python
def guard(be, el):                                 # call before every read of a value, press or set
    if be.get(el, "AXSubrole") == "AXSecureTextField": raise AxDenied("password field")
    enabled = be.get(el, "AXEnabled")
    if enabled is not None and not enabled: raise AxError("control is disabled")
```

- Check the subrole again just before acting: a page can swap a field after you found it. If the subrole read **fails**, refuse.
- A custom-drawn password box may not set this subrole. Refuse fields whose title, description or placeholder mentions a password, PIN or code.
- Allow by bundle ID, never by app name. Refuse System Settings, the Warden's process, terminals, password managers and login or authorisation dialogs even if listed. Get IDs with `osascript -e 'id of app "System Settings"'` (expected `com.apple.systempreferences`, UNVERIFIED).
- Never log `AXValue` unless the field passed `guard`.

## 5. Timeouts and hung apps

- Every call waits for the target app. `AXUIElementSetMessagingTimeout` on the system-wide element sets the limit for the whole process; 0 restores the default. Apple does not state the default.
- `kAXErrorCannotComplete` (-25204) after a press does **not** mean it failed: an app that opens a dialog inside its handler often replies late. Apple suggests retrying. For a mission step do not: treat it as unknown and check the state.
- Others: `APIDisabled` -25211, `InvalidUIElement` -25202 (the element is gone: find it again, never cache elements between steps), `NoValue` -25212, `AttributeUnsupported` -25205, `ActionUnsupported` -25206.
- Give the helper process an overall deadline and kill it when it passes. Killed after a press was sent = unknown.

## 6. AppleScript fallback

```python
SCRIPT = '''on run argv
  with timeout of 10 seconds
    tell application id "com.apple.TextEdit" to make new document with properties {text:item 1 of argv}
  end timeout
end run'''
p = subprocess.run(["/usr/bin/osascript", "-", text], input=SCRIPT, capture_output=True, text=True, timeout=20)
```

- Pass data as arguments (`"-"` means the script comes from stdin). Never build a script from model or web text.
- Permission is separate: **Automation**, granted per pair of controlling app and target. Refusal is error -1743 (widely reported, missing from Apple's archived error table). A wrapper app needs `NSAppleEventsUsageDescription` in its Info.plist. Reset with `tccutil reset AppleEvents <bundle id>`.
- AppleScript waits two minutes by default. Error -1712 is a timeout: for anything that changes state, the outcome is unknown.
- Clicking through "System Events" needs Automation **and** the section 2 permission (UNVERIFIED on 27.3). Use section 3 instead.

## 7. Testing on Linux, without a desktop

```python
@dataclass
class FakeEl:
    attrs: dict; children: list = field(default_factory=list); on_press: object = None; presses: int = 0

class FakeBackend:
    def __init__(self, apps, fault=None): self.apps, self.fault = apps, fault
    def app(self, bundle_id): return self.apps[bundle_id]
    def get(self, el, attr): return el.children if attr == "AXChildren" else el.attrs.get(attr)
    def press(self, el):
        if self.fault == "lost_before": raise AxUnknown("timeout")
        el.presses += 1
        if el.on_press: el.on_press()
        if self.fault == "lost_after": raise AxUnknown("timeout")     # it happened, the reply did not arrive
```

- Cover: no match, two matches, disabled, secure field, denied app, `lost_before` (ends unknown), `lost_after` (verified, pressed once), element gone, node limit.
- Keep fakes honest: on the Mac, dump a real tree to JSON and replay it in CI. Run the same tests against TextEdit under `@pytest.mark.macos_desktop`, skipped unless `sys.platform == "darwin"` and `may_control(...)`.

## Gotchas

- Electron apps can show an almost empty tree until you set `AXManualAccessibility` to `True` on the app element. Do it only for listed apps.
- Titles are localised. Prefer `AXIdentifier` where the app sets one.
- Setting `AXValue` may not trigger the app's own change handling. Verify the result the app shows, not only the value you wrote.
- `NSWorkspace.runningApplications()` updates only while the main run loop runs. A plain script has none, so look apps up by bundle ID each time.
- Wrap work in long-lived processes and extra threads in `with objc.autorelease_pool():`.

## Sources (all checked 1 January 2027)

- Apple: [macOS 27.3 release notes](https://developer.apple.com/documentation/macos-release-notes/macos-27_3-release-notes), [macOS 27 for enterprise](https://support.apple.com/en-us/148830), [AXIsProcessTrustedWithOptions](https://developer.apple.com/documentation/applicationservices/1459186-axisprocesstrustedwithoptions), [AXUIElementPerformAction](https://developer.apple.com/documentation/applicationservices/1462091-axuielementperformaction), [SetMessagingTimeout](https://developer.apple.com/documentation/applicationservices/1459345-axuielementsetmessagingtimeout), [runningApplications](https://developer.apple.com/documentation/appkit/nsworkspace/runningapplications), [AppleScript errors](https://developer.apple.com/library/archive/documentation/AppleScript/Conceptual/AppleScriptLangGuide/reference/ASLR_error_codes.html)
- Apple forums: [responsible code](https://developer.apple.com/forums/thread/756510), [child processes](https://developer.apple.com/forums/thread/805245), [scripts under launchd](https://developer.apple.com/forums/thread/769918), [no prompt on 27.3](https://developer.apple.com/forums/thread/860570), [27.3 behaviour table](https://developer.apple.com/forums/thread/863041)
- PyObjC: [PyPI](https://pypi.org/project/pyobjc-framework-ApplicationServices/), [changelog](https://pyobjc.readthedocs.io/en/latest/changelog.html), [output arguments](https://pyobjc.readthedocs.io/en/latest/core/intro.html), [v13.1 AX tests](https://github.com/ronaldoussoren/pyobjc/blob/v13.1/pyobjc-framework-ApplicationServices/PyObjCTest/test_axuielement.py)
- Third party: [Rectangle on 27.3, quotes the SDK header](https://github.com/rxhanson/Rectangle/pull/2015), [cua per-app check](https://github.com/trycua/cua/pull/10398), [launchd Python and the wrapper app](https://github.com/drajb/whisper-local/issues/19), [Huntress on pane names](https://www.huntress.com/blog/macos-tcc-privacy-controls), [Electron](https://www.electronjs.org/docs/latest/tutorial/accessibility)
