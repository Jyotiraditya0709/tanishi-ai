# F14 rule 3: product problems found while strengthening the tests

## 1. `capabilities.before_verify()` is never called by `call()` (tanishi/capabilities/core.py)

`before_verify(hook)` stores `hook` in the context variable `_before_verify`, and its docstring says the hook "runs
after a successful act and before the verify step" so that the F12 mission runner can recheck its fence before a stale
runner inspects the service. `tanishi/missions/runner.py` (line 741) enters `before_verify(lambda: self._recheck(...))`
around `call()`.

Nothing in `core.py` ever reads `_before_verify` (`grep -n _before_verify tanishi/capabilities/core.py` shows only the
definition, `before_verify()` and its reset). `_attempt()` goes from the successful act straight to
`_invoke(state_check or entry.verify, ...)`. So the fence recheck the runner relies on does not happen on the F14 path.

What I would do: in `_attempt()`, after `if not res.success: ...` and before the verify `try`, read
`hook = _before_verify.get()` and call `hook()` when it is not None, letting its exception propagate (the docstring
says "An exception from `hook` is not caught"). I did not change product code. No test of mine asserts the intended
behaviour (it would fail today); the tests only pin that `before_verify()` sets and restores the variable.
