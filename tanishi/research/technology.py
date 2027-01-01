"""One external technology through the whole path (F25, docs/contracts/F25.md section 2).

read -> prototyped -> compared -> adopted or rejected, and the only judge is F23: the technology is adopted if and
only if the version F23 built for it is promoted. Nothing the technology's pages say, and nothing a reader returned,
reaches the state, the evidence or the live branch.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from tanishi.core_state import db, l3
from tanishi.research.scouts import emit_candidate

TERMINAL = (l3.VersionState.PROMOTED, l3.VersionState.REJECTED, l3.VersionState.ROLLED_BACK)


def _write(conn, candidate_id: str, **cols: Any) -> l3.ResearchCandidate:
    cols["updated_at"] = l3.now_iso()
    if "evidence" in cols and cols["evidence"] is not None:
        cols["evidence"] = json.dumps(cols["evidence"], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    if "state" in cols:
        cols["state"] = l3.ResearchState(cols["state"]).value
    sets = ", ".join(f"{k} = ?" for k in cols)
    conn.execute(f"UPDATE research_candidates SET {sets} WHERE id = ?", (*cols.values(), candidate_id))
    conn.commit()
    rec = l3.get(conn, l3.ResearchCandidate, candidate_id)
    emit_candidate(rec)
    return rec


def _with_candidate(observer, payload: dict):
    """The observer the engine gets: every observation carries the candidate, so it reaches the researcher and the
    hypothesiser as `problem["research_candidate"]`."""
    def observe() -> list[dict]:
        return [{**o, "research_candidate": payload} if isinstance(o, dict) else o for o in observer()]
    return observe


def take_through(candidate_id: str, *, export_dir: Path | None = None, **engine_kwargs: Any) -> dict:
    """Take a candidate in state `read` through one F23 cycle. Returns the final record as a payload.

    `engine_kwargs` are the `EvolutionEngine` keyword arguments. `export_dir`, when given, receives
    `<candidate_id>.json` (the final `to_payload()`), the product's `build/research/technologies/`.
    A cycle that builds no version rejects the candidate, with the reason in its evidence.
    """
    from tanishi.evolution import EvolutionEngine

    conn = db.open_db()
    try:
        db.migrate(conn)
        rec = l3.get(conn, l3.ResearchCandidate, candidate_id)
        if rec is None:
            raise KeyError(f"no research candidate {candidate_id}")
        if rec.state is not l3.ResearchState.READ:
            raise ValueError(f"candidate {candidate_id} is {rec.state.value}; only a 'read' one can be taken through")
        payload = rec.to_payload()
        engine_kwargs["observer"] = _with_candidate(engine_kwargs["observer"], payload)
        engine = EvolutionEngine(**engine_kwargs)
        cycle = engine.cycle()
        if cycle.version_id is None:
            reason = (cycle.reason or "").strip() or "F23 built no version"
            final = _write(conn, candidate_id, state=l3.ResearchState.REJECTED, evidence={
                "version_id": None, "version_state": None, "cycle_id": cycle.cycle_id, "cycle_status": cycle.status,
                "reason": f"no version was built to try it: {reason}", "decided_by": "F23 cycle"})
            return _export(final, candidate_id, export_dir)
        ver = conn.execute("SELECT state, commit_sha, results FROM evolution_versions WHERE id = ?",
                           (cycle.version_id,)).fetchone()
        if ver is None:
            raise RuntimeError(f"F23 reported version {cycle.version_id} but the archive has no such row")
        _write(conn, candidate_id, state=l3.ResearchState.PROTOTYPED, version_id=cycle.version_id)
        _write(conn, candidate_id, state=l3.ResearchState.COMPARED)
        state = ver[0]
        adopted = state == l3.VersionState.PROMOTED.value
        reason = (cycle.reason or "").strip() or f"F23 left version {cycle.version_id} {state}"
        evidence = {"version_id": cycle.version_id, "version_state": state, "reason": reason,
                    "commit": ver[1], "cycle_id": cycle.cycle_id, "cycle_status": cycle.status,
                    "decided_by": "F23 archive"}
        final = _write(conn, candidate_id,
                       state=l3.ResearchState.ADOPTED if adopted else l3.ResearchState.REJECTED, evidence=evidence)
    finally:
        conn.close()
    return _export(final, candidate_id, export_dir)


def _export(final: l3.ResearchCandidate, candidate_id: str, export_dir: Path | None) -> dict:
    result = final.to_payload()
    if export_dir is not None:
        export_dir = Path(export_dir)
        export_dir.mkdir(parents=True, exist_ok=True)
        tmp = export_dir / f".{candidate_id}.json.tmp"
        tmp.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, export_dir / f"{candidate_id}.json")
    return result
