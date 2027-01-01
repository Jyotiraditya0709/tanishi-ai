# core

### tanishi/core/__init__.py (137 lines)
Tanishi Configuration — All settings in one place.
- L34 class **TanishiConfig** Central configuration for Project Tanishi.
  - L88 `model_post_init(__context)`
- L25 `default_tanishi_home()` $TANISHI_HOME, else ~/.tanishi, read when called (D23).
- L124 `get_config()` Get or create the global config instance.

### tanishi/core/autonomy.py (319 lines)
Tanishi Autonomy Engine — She works while you sleep.
- L27 class **ScheduledTask** A task that runs on a schedule.
- L42 class **Notification** A proactive notification from Tanishi.
- L52 class **AutonomyEngine** The background brain of Project Tanishi.
  - L163 `set_brain_callback(callback)`; L167 `set_notify_callback(callback)`; L175 `add_task(task)`; L181 `enable_task(task_id)`; L193 `disable_task(task_id)`; L201 `remove_task(task_id)`; L209 `list_tasks()`; L217 `add_notification(message, priority, source)`; L232 `get_unread_notifications()`; L236 `mark_all_read()`; L246 `async run_background()`; L305 `stop()`; L309 `get_status()`

### tanishi/core/brain.py (894 lines)
Tanishi's Brain v2 — Now with hands.
- L58 class **NoModelAvailableError** No model can answer: no API key and no local model reachable, or offline/privacy mode with the local model
- L99 class **Message**
- L107 class **BrainResponse**
  - L119 `failed()`
- L156 class **TanishiBrain** The central intelligence of Project Tanishi.
  - L186 `set_tool_status_callback(callback)`; L212 `get_status()`; L228 `async local_model_reply(prompt)`; L331 `async think(user_input, mood, style, extra_context)`; L823 `async stream_think(user_input, mood, extra_context)`; L851 `clear_history()`; L854 `load_session_history(session_id, max_turns)`; L882 `switch_session(session_id, max_turns)`; L890 `get_history_summary()`
- L140 `classify_sensitivity(text)`
- L150 `should_use_local(text, config)`

### tanishi/core/chat_context.py (56 lines)
Extra context passed into TanishiBrain.think — keep CLI, HTTP /chat, and /ws aligned.
- L28 `saved_facts_context(memory, query, limit)` The saved facts that bear on `query`, as a prompt block, or "" when there are none.
- L45 `chat_extra_context(memory, tool_registry)` The tool nudge for every chat turn (CLI, HTTP /chat, /ws).

### tanishi/core/config.py (10 lines)
Compatibility module for config imports.

### tanishi/core/personality.py (146 lines)
Tanishi's Personality Engine — Who she is.
- L77 `get_system_prompt(current_mode, style, extra_context, user_name)` Build Tanishi's system prompt with current context.
- L138 `get_mood_modifier(mood)` Get personality modifier for current detected mood.
- L143 `get_style_modifier(style)` Get response style modifier.

### tanishi/core/privacy.py (61 lines)
One rule for every cloud call: in privacy or offline mode, nothing the user said leaves this machine.
- L13 class **CloudBlockedError** A cloud model call was refused because privacy or offline mode is on.
- L17 `cloud_block_reason(config)` Why cloud models are off limits right now, or "" when they are allowed.
- L29 `ensure_cloud_allowed(config)` Raise CloudBlockedError when privacy or offline mode is on.
- L36 `web_block_reason(action, config)` The refusal message for a web tool (search, page fetch) while privacy or offline mode is on, else "".
- L49 `is_cloud_model_tag(model)` True when an Ollama model name is one of Ollama's cloud models: the local daemon only relays the prompt to
- L58 `is_local_model(model)` True when the named Ollama model runs on this machine: a name is given and it is not cloud-tagged.

### tanishi/core/spend_gate.py (85 lines)
The spend gate for every paid model call Tanishi makes (F01).
- L26 class **SpendRefused** A paid call was not made: its spend check was refused. `reason` is the Warden's (or the router's) reason.
- L39 `async spend_check(model_id, api_kwargs)` Before one paid call: estimate its cost from the router's `_PRICES` (the whole request in, `max_tokens` out)
- L57 `async report_cost(model_id, usage)` After one paid call: its real cost, `router.call_cost()` of the reply's token counts at `_PRICES`, goes to
- L71 `async paid_create(client, **api_kwargs)` `client.messages.create(**api_kwargs)` behind the spend gate: checked first, cost reported after.
