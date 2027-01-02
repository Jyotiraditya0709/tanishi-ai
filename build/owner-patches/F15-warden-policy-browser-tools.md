# F15: name the four browser tools in the Warden policy (owner only)

**Why.** The Warden fails closed: a tool the signed policy does not name is denied. F15's verifier (2027-01-02, fresh
clone of agent/land/sprint-2 at 115e83f) saw `browser_open` and `browser_snapshot` denied with "tool 'browser_open' is
not named in the policy" until a stand-in Warden allowed them. So the browser hands cannot work in real use until the
policy names them. The Warden and its policy are owner-only; no agent edits them.

**What to add** to the signed policy in ~/Personal/tanishi-warden (same shape as the existing tool entries):

| Tool | Suggested policy (PLAN.md "What she may do alone") |
|---|---|
| `browser_open` | alone, only origins listed in TANISHI_BROWSER_ORIGINS |
| `browser_snapshot` | alone (read only) |
| `browser_click` | alone on listed origins; form submits that send messages or money need approval |
| `browser_fill` | alone on listed origins; never password fields (the adapter refuses them) |

Then re-sign the policy and restart the Warden as you did for the F01 patches. Set `TANISHI_BROWSER_ORIGINS` to the
sites you want her to use (default: none, so every open is refused).

## F18: the Mac tools too

F18's verifier (2027-01-02, a3baae6) saw `mac_read` denied the same way ("tool 'mac_read' is not named in the policy").
Add, with the same care:

| Tool | Suggested policy |
|---|---|
| `mac_read` | alone, only apps in $TANISHI_HOME/mac_apps.json (the adapter refuses password fields) |
| `mac_press` | alone on listed apps; buttons that send, pay or delete need approval |
| `mac_set_value` | alone on listed apps; never password fields, never System Settings security panes (the adapter refuses them) |
| `mac_new_document` | alone on listed apps |

F18 also needs macOS Accessibility (and, for AppleScript, Automation) permission for the Python that runs Tanishi,
granted by you in System Settings > Privacy & Security.
