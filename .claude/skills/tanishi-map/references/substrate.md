# substrate

### tanishi/substrate/__init__.py (2 lines)
Substrate: the working, planning and goal state of a running task, kept in the Core State.

### tanishi/substrate/loop.py (600 lines)
The reasoning loop: attend, recall, deliberate, predict, act, reflect, under a step budget (node SUB2).
- L130 class **StepBudget** How many passes through the program one task may take.
- L143 class **Result**
- L253 class **CognitiveLoop**
  - L267 `async run(task)`
- L88 `enabled()` True when `TANISHI_SUBSTRATE=1`. Read on every call.
- L93 `load_program(path)` The loop program as stored. Raises ValueError (or TypeError) for one the loop cannot run.
- L199 `parse_reply(text, tools)` An `_Action` when `text` is exactly an action request, else `text` itself, the final answer.
- L230 `key_terms(task)` The words of `task` worth searching memory for: 3+ letters, not a stop word, longest first, at most

### tanishi/substrate/router.py (270 lines)
The model router: pick a model for one step by need, privacy and cost (node SUB3).
- L69 class **RouteContext** What the router needs to know about a step that `Step` does not carry.
- L88 class **RouteDecision**
- L94 class **RouteRefused** No model may take this step now. `wait` is True if it may succeed later (local back up, cap reset).
- L47 `guard_on()` Is the spend gate on for this call? Off only when TANISHI_GUARD explicitly says so (or a test forces it).
- L103 `estimate_tokens(text)` About four UTF-8 bytes per token. Bytes, not characters: CJK, emoji and accented text cost far more tokens
- L110 `price(model_id)` (USD per million input tokens, USD per million output tokens) for `model_id`, from `_PRICES` as it is now.
- L120 `call_cost(model_id, input_tokens, output_tokens)` USD for a call that used these token counts (the SDK's `usage`), at `_PRICES` for `model_id`.
- L126 `estimate_cost(model_id, text, input_tokens, output_tokens)` Estimated USD for one call to a paid model: the input (`input_tokens` if given, else the step text) in,
- L134 `estimate_usable(estimate)` A spend estimate may be sent to the Warden only if it is a real, finite number above zero. NaN, infinity, a
- L141 `spend_allowed(estimate)` May a paid call with this estimate go ahead? An unusable estimate (NaN, infinite, <= 0) is refused here, guard
- L152 `route(step, context)` Pick the model for `step`. Raises `RouteRefused` when it must wait or fail; logs the decision either way.
- L209 `async aroute(step, context)` `route()` for async callers: same contract, run in a worker thread so the Warden's blocking socket call
- L215 `report_spend(decision, actual_cost, step_id)` After a paid call, tell the Warden what it really cost. Does nothing for a local call or with the gate off.

### tanishi/substrate/state.py (235 lines)
Working, planning and goal state of one task, saved in the Core State (node SUB1).
- L44 class **Step**
- L53 class **Plan**
  - L56 `next_step()`
- L62 class **TaskState**
- L184 `save(state)` Replace the saved state of `state.task_id` with a snapshot of `state`, atomically.
- L207 `load(task_id)` The last saved state of `task_id`, as fresh objects.

### tanishi/substrate/uncertainty.py (269 lines)
Uncertainty and the Self Model v0 (node SUB4): resolved predictions become a calibration table per capability.
- L56 class **CapabilityReading** One capability as the router sees it. `ability` and `calibration_error` are None with no evidence.
  - L70 `low_evidence()`
- L101 `tag_of(expected)` The capability a prediction's `expected` is tagged with, or None when it carries no usable tag.
- L195 `update_calibration(capability)` Recompute `capability`'s ability and calibration_error from its resolved predictions and store them.
- L209 `resolve_prediction(prediction_id, actual)` Resolve a prediction with CS5 and update the capability it is tagged with. Returns the Brier score.
- L234 `get_capability(capability)` What the router reads: ability, calibration_error and the evidence count of `capability`.
