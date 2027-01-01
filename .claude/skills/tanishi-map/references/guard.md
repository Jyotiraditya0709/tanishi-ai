# guard

### tanishi/guard/__init__.py (4 lines)
The guard: Tanishi's only door to the Warden. See client.py. Protected path.

### tanishi/guard/client.py (85 lines)
The guard client: the ONLY thing that talks to the Warden.
- L26 class **Decision**
  - L32 `allowed()`; L36 `needs_approval()`
- L44 `check(tool_name, args, actor, session_id)` Ask the Warden about one tool call. Fails closed (deny) on any error.
- L77 `check_spend(cost_estimate, actor)` Ask the Warden whether a paid model call fits under today's spend cap. Deny = over cap.
- L82 `record_spend(actual_cost, actor)` Tell the Warden the real cost of a paid call just made, so the daily total stays current.
