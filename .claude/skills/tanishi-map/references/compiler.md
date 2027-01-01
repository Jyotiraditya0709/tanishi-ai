# compiler

### tanishi/compiler/__init__.py (2 lines)
The Learning Compiler: experiences in, outcome analysis, beliefs with evidence and skill candidates out.

### tanishi/compiler/experience.py (252 lines)
The Experience record (L1): one attempt at one task, as the Learning Compiler reads it.
- L41 class **Experience** One attempt. Every field is required; `__post_init__` refuses a malformed record.
  - L92 `passed()`; L96 `to_dict()`; L100 `from_dict(d)`
- L138 `canonical(value, depth)` A JSON-ready copy whose dict keys are strings, so mixed-type keys (`{1: "a", "b": 2}`) sort instead of raising
- L151 `digest(value)` sha256 of the canonical JSON of `value`. Never raises on content.
- L157 `attempt_key(exp)` The attempt's identity: its prediction id, the writer of the record, and a hash of its actions. A retry that
- L163 `content_hash(exp)`
- L167 `is_sealed(exp)`
- L172 `sealed(exp)` For a Frontier or Sealed Vault task, the same Experience with only the verdict kept from the verifier: its
- L185 `record(exp)` Write one `experience` event (redacted by emit()) and return its id.
- L199 `find_recorded(exp)` The id of the `experience` event already written for this exact attempt, or None.
- L221 `record_once(exp)` The id of this attempt's record, writing it only when none exists. Find and write happen under
- L233 `attempt_lock()` Serialise compilers that share one Core State db: a thread lock plus an flock on a file next to the db.

### tanishi/compiler/passes.py (799 lines)
The Learning Compiler (L1): passes 1, 3 and 4, a versioned registry, and the landing law.
- L57 class **Pass**
- L64 class **Registry** Passes by name and integer version (>= 1). `get(name)` is the latest version.
  - L70 `register(name, version, run, check)`; L87 `get(name, version)`; L97 `names()`; L101 `versions(name)`
- L106 class **Emission**
- L153 `outcome_analysis(exp)` Success (the verifier's verdict), surprise (CS5 Brier score of the prediction) and the decisive step.
- L504 `run_skill_test(code, test, timeout_s, *, from_template)` Run a candidate's test against its code, in SB1's sandbox when it is present, else in a clean, isolated
- L574 `default_registry()`
- L586 `compile_experience(exp, registry)` Check `exp` against the ledger, record it once per attempt, resolve its prediction, run every pass and land
