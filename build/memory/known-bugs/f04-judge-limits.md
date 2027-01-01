# F04 judge: known limits (builder, 2026-12-24)

- **macOS only for real judgements.** The executor reaches the model through the sandbox's loopback grant
  (`Sandbox(loopback_ports=...)`), which only sandbox-exec can confine to one host and port. On Linux (Landlock
  filters TCP by port only, any host; Docker has no-network or a whole bridge) the grant raises SandboxUnavailable,
  so every attempt scores 0 as infra and the gate rejects. The decision's reason says how many attempts could not
  run. A Linux version needs a network namespace or a broker on an inherited socket.
- **No model digest in the record.** Asking Ollama for it (`/api/show`) is a model request that belongs to no attempt,
  which the F04 contract forbids. F06 receipts that need the digest must get it outside the judged attempt.
- **Caps count by stored text.** `need` is compared as the event log stored it (redacted, clipped to 4000 chars), the
  same text for every attempt with the same need. Two needs differing only after 4000 characters count as one.
- **In-flight attempts count.** An earlier attempt with no decision yet counts against the caps (it may be running,
  or it died). If it is about to be refused for another reason, a later attempt started in that window of
  milliseconds can be refused at the cap. Errs towards fewer looks at the held-out tasks.
- **Infra failures still decide (sandbox only).** If the sandbox fails, attempts score 0 (runner rule) and the gate
  decides on those zeros, usually "rejected"; the reason text shows the infra count. Since the 2026-12-26 fix a
  model server that does not answer no longer decides: nothing listening at the endpoint is a refusal (bare TCP
  probe, not counted), and an attempt with no reply (ModelUnreachable, ModelError) stops the judgement with an
  error (counted). Left open: a server that dies between the probe and the first attempt costs a counted look, and
  a server that accepts connections but never answers makes attempts time out, which still score 0.
- **Cloud models by name only (fixer, 2026-12-26).** A `cloud` or `*-cloud` tag is refused. A local alias of a
  cloud model (`ollama cp gemma4:cloud mine`) is not: telling it apart needs /api/tags or /api/show, a request
  that belongs to no attempt (see the digest item above).
