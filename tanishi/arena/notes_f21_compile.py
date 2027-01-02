"""F22: the confined half of the default learner. Runs inside the learner's process (see notes_trial.HostedLearner).

It turns one practice run into F21 candidate skills (`compile_mission`: no model, no Arena) in the history's own
Core State, writes their ids to `candidates.json` in its work folder, and returns the notes F21 has kept so far. The
harness promotes the candidates afterwards (`notes_f21_learner.promote_reported`), because the Arena's sandbox
cannot start inside this one.
"""
from __future__ import annotations

import json
from pathlib import Path

from tanishi.arena.notes_f21_learner import kept_notes, mission_of


def learn_step(context: dict, record: dict, notes: list[str]) -> list[str]:
    from tanishi.compiler import learn

    work = Path(context["workdir"])
    work.mkdir(parents=True, exist_ok=True)
    ids = learn.compile_mission(mission_of(context, record), Path(context["baseline"]))
    (work / "candidates.json").write_text(json.dumps({"candidates": list(ids), "family": record["family"]}),
                                          encoding="utf-8")
    return kept_notes(work.parent / "core_state.db")
