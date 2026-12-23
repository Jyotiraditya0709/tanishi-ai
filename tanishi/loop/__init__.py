"""The improvement loop (IL1): from one failing Practice task to a candidate that is accepted only on measured gain.

`tanishi.loop.runner.LoopRunner` runs one attempt: diagnose, hypothesise, predict, build a candidate in a copy of
the repo, test it, score both arms, and let the gate (`observability.attribution.is_real_gain`) decide. An accepted
candidate lands as a commit on its own `loop/...` branch; nothing else in the repo moves.
"""
