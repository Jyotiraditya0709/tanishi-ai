"""F26: the harness for the Level 3 proof run (7 days, then 30). The clock lives in the event log only.

`tick(runner)` is what the F12 runner calls every `tick_s` seconds of its life. `open_run()` tells it the
`tick_s` to use. Commands: `python -m tanishi.proof --help`. Numbers: `tanishi/proof/derive.py`.
"""
from __future__ import annotations

from tanishi.proof.harness import ACTOR, open_run, tick

__all__ = ["ACTOR", "open_run", "tick"]
