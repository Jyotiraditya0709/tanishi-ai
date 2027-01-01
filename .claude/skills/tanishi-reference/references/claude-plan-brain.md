# Tanishi's brain on the owner's Claude subscription

Checked 1 January 2027 against the official docs. The Python below was run against a stand-in `claude`, not the real one. Try the real one once before building on it.

## What is allowed
- Signed in with a Claude plan, `claude -p` [draws from the plan's limits](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan). No API key and no API bill.
- [Anthropic's rules](https://code.claude.com/docs/en/legal-and-compliance): plan limits assume ordinary, individual use. An app may not offer Claude.ai login or send other people's requests through someone's plan. So this brain is **off by default**, runs the unmodified `claude` the owner installed and signed in to himself, and never reads, stores or passes on a login token. Anyone else who installs Tanishi uses their own login, an API key or Ollama.

## The call
```python
ENV_KEEP = ("HOME", "PATH", "USER", "LOGNAME", "TMPDIR", "LANG")   # a short list: an API key always beats the login

class PlanLimit(Exception): pass        # wait for the reset, then retry the same step
class BrainError(Exception): pass

def ask_plan(system: str, prompt: str, schema: dict, model="sonnet", timeout=300) -> dict:
    env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ}
    with tempfile.TemporaryDirectory() as empty:                    # no project files in reach
        r = subprocess.run(
            ["claude", "-p", "--safe-mode", "--tools", "", "--disallowedTools", "mcp__*", "--strict-mcp-config",
             "--permission-mode", "dontAsk", "--no-session-persistence", "--model", model, "--system-prompt", system,
             "--output-format", "json", "--json-schema", json.dumps(schema)],
            input=prompt, text=True, capture_output=True, cwd=empty, env=env, timeout=timeout)
    try:
        out = json.loads(r.stdout)
    except ValueError:
        raise BrainError((r.stderr or r.stdout)[-400:])
    if out.get("is_error") or r.returncode:
        text = str(out.get("result", ""))
        raise (PlanLimit if re.search(r"hit your .*limit|usage limit|rate.?limit", text, re.I) else BrainError)(text[:400])
    if "structured_output" not in out:
        raise BrainError("no structured output")                    # never guess an action from plain text
    return out["structured_output"]
```

## Rules
- **Claude only thinks here. It never acts.** `--tools ""` and `mcp__*` remove every tool. It returns the next action as JSON, and Tanishi runs it through `ToolRegistry.execute()` and the Warden. Giving this process tools would bypass both.
- **No personal data.** Steps that carry memory, saved facts or private files go to Ollama. Decide in the router, before the prompt is built.
- **Never `--bare`:** it ignores the subscription login. The docs say it will become the default for `-p` later, so check `claude auth status` and pin the Claude Code version that was tested.
- `claude auth status` prints JSON and exits 1 when signed out. Refuse to start this brain unless `authMethod` shows a claude.ai login.
- A plan limit is not a failed step. Pause the mission until the reset; do not count it as an attempt.
- The limits are shared with the agents that build her. One call at a time, a cap on calls per mission (F13), and no experiments with hundreds of runs: those stay on Ollama.
- If the owner has usage credits turned on, work past the limit costs money. He keeps them off.
- Record the brain and the model on every step. `total_cost_usd` in the output is an estimate, not a bill.
- Each call starts a new process, so measure the added seconds for F24.

UNVERIFIED: how `--json-schema` behaves together with `--tools ""`, and whether `--safe-mode` also skips every user-level hook. Test both first. If the schema does not work without tools, ask for JSON in the system prompt and validate it strictly.
