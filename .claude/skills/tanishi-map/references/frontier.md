# frontier

### tanishi/frontier/__init__.py (8 lines)
The frontier map: what she can and cannot do (E3).

### tanishi/frontier/clustering.py (422 lines)
Nightly failure clustering (E3): failures no capability explains become `missing` candidates.
- L58 class **Cluster**
  - L64 `size()`; L68 `candidate_id()`
- L247 class **Skipped** What a clustering pass left out, for the nightly report.
- L349 class **NightlyReport**
- L77 `decisive_step(spans)` The span where the failure began: the earliest `error` span with no `error` child. None for a clean trace.
- L92 `step_text(span)` What a decisive step is clustered on: span name and error class only.
- L97 `failed_attempt(spans)` The spans of a task's last attempt when its root span errored, else None.
- L123 `steps_from_spans(records, families)` One step per failed task in OBS1 span records (grouped by `task_id`; spans with none are skipped).
- L169 `failure_kind(error)` The closed kind of a tool failure message: timeout, denied, bad_status, not_found, nonzero_exit,
- L177 `recorded_kind(payload)` A failed tool_result's kind: the one recorded with the call when it is known, else read from its error.
- L185 `steps_from_events(events, families)` One step per task that had a failed tool call: its earliest `tool_result` with `success` false.
- L210 `events_on(day)` The `tool_result` events written on one UTC day (YYYY-MM-DD), oldest first, from the Core State log.
- L254 `cluster_failures(steps, min_size)` Dense clusters of similar decisive steps, largest first. Input order never changes the result.
- L337 `explained(cluster, nodes)` A node explains a cluster when every failed task is one of its own instances and it is weak or missing (A12).
- L355 `nightly(graph, steps, min_size)` Cluster tonight's decisive steps; register each dense cluster no node explains as a `missing` node.
- L365 `nightly_report(graph, steps, min_size)` `nightly`, returning the new nodes with the counts of what the pass skipped.
- L387 `main(argv)` Run the nightly pass over one UTC day's trace file and failed tool calls. Without task families every step

### tanishi/frontier/graph.py (500 lines)
The Capability Graph (E3): a living map of what she can and cannot do.
- L82 class **Node**
- L98 class **Edge**
- L223 class **CapabilityGraph** The graph, stored in the Core State db (its own tables, created on open; no migration needed).
  - L267 `add_node(id, task_family, verifier, instances, state)`; L292 `node(id)`; L296 `nodes()`; L330 `record_outcome(node_id, instance_id, passed)`; L347 `set_predicted_rate(node_id, p)`; L356 `forecast_from_ledger(node_id, prediction_id)`; L385 `refresh(node_id)`; L406 `add_edge(src, dst, kind)`; L424 `edges(kind)`; L431 `requirements(id)`; L451 `seed()`
- L104 `no_verifier(task, output)` A `missing` capability has no verifier yet; it never scores.
- L128 `state_for(observed, predicted, n, total)` The state that n outcomes at pass rate `observed` and her forecast `predicted` earn.
- L149 `ability_for(passes, n)`
- L153 `confidence_for(n)`
- L175 `valid_id(value)` True when `value` can be a node or instance id.
