# Open items from the audit fixes (branch fix/audit-top3, 2026-12-24)

Found while fixing audit items 1, 2 and 6 (privacy, API access, honest tool failures). Deliberately not fixed in that
branch. Most important first. Audit report: /Users/jmishra/Personal/tanishi-audit/STATE_OF_TANISHI.md (outside the repo).

- [ ] **Web search leaks the user's words in privacy and offline mode.** `web_search` and `fetch_webpage`
      (`tanishi/tools/web_search.py`) send the query or URL to DuckDuckGo or the site. Offline mode only skips
      `web_search` when nothing is cached; privacy mode does not check at all. Not a cloud model, so
      `tanishi/core/privacy.py` does not cover it. Decide: block both in privacy mode, or ask first.
- [x] **Tools that cannot tell they failed (fixed in F02).** They still report success:
      - `kill_process` (`tanishi/tools/windows_auto.py`) ignores the `pkill` exit code and always says "Killed".
      - `set_clipboard` ignores the `xclip` exit code.
      - `fetch_webpage` accepts any HTTP status, so a 404 page reads as content.
      - `search_files` on a missing directory answers "No files matching" instead of failing.
- [x] **Shell injection in two tools (fixed in F02).** `set_clipboard` runs `echo "{text}" | xclip ...` and `kill_process` runs
      `pkill -f "{name}"`, both through a shell with model-supplied text. A `"` in the text runs a command.
      `kill_process` needs approval; `set_clipboard` does not.
- [ ] **`/chat` returns a bare HTTP 500** when no model is available, or in privacy or offline mode with Ollama down
      (`RuntimeError` from `TanishiBrain._select_model`, uncaught in `tanishi/api/server.py`). Should be a clear 503.
- [ ] **One sandbox test depends on the machine's locale.** `tests/sandbox/test_sandbox_impl.py`
      `test_docker_environment_is_only_what_the_sandbox_built` fails with LANG=en_US.UTF-8 (an extra `LC_CTYPE` in
      the container) and passes with C.UTF-8, which CI uses.
- [ ] **Dashboards are disabled.** The API needs `Authorization: Bearer <TANISHI_API_TOKEN>` on every route, and a
      browser cannot send it when opening a page. Decided (2026-12-24): leave them off. If they are needed later, use
      this design: one login page, the only route open without the token, takes the token once and sets an HttpOnly,
      SameSite=Strict cookie for localhost; the middleware accepts that cookie as well as the header. The desktop
      avatar (`tanishi/desktop/avatar.html`) also polls `/status` without a token and needs the same fix.

## Known limits of the fixes themselves

- `run_command` treats exit code 1 as an answer only when the last program in the command is grep, egrep, fgrep, rg or
  diff. Anything it cannot read stays a failure: subshells `( ... )`, `! grep`, `time grep`, background `&`.
- A websocket without the token is refused with HTTP 403, not 401: the handshake is closed before it is accepted.
- In privacy or offline mode, voice input is off entirely: both speech recognisers (OpenAI Whisper, Google) are cloud
  services. There is no local recogniser.
- Your own `.env` overrides the new defaults: `TANISHI_HOST=0.0.0.0` there still opens the server to the network.
