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


def _claim_dir() -> Path:
    from tanishi.research import scouts
    d = scouts.research_dir() / "take_through"
    d.mkdir(parents=True, exist_ok=True)
    return d


def take_through(candidate_id: str, *, export_dir: Path | None = None, **engine_kwargs: Any) -> dict:
    """Take a candidate in state `read` through one F23 cycle. Returns the final record as a payload.

    `engine_kwargs` are the `EvolutionEngine` keyword arguments. `export_dir`, when given, receives
    `<candidate_id>.json` (the final `to_payload()`), the product's `build/research/technologies/`.

    One F23 cycle per candidate, ever: a lock keeps two callers apart, and a claim file written before the cycle
    starts survives a kill -9. A rerun that finds the claim does not run a second cycle: it finishes the record from
    the archive. The emergency stop pauses the candidate in `read`; a cycle that builds no version for any other
    reason rejects it, with the reason in its evidence.
    """
    import fcntl

    from tanishi.evolution import EvolutionEngine
    from tanishi.research import scouts

    if not candidate_id or "/" in candidate_id or candidate_id.startswith("."):
        raise ValueError("bad candidate id")
    claim = _claim_dir() / f"{candidate_id}.claim"
    with open(_claim_dir() / f"{candidate_id}.lock", "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise RuntimeError(f"candidate {candidate_id} is already being taken through") from e
        conn = db.open_db()
        try:
            db.migrate(conn)
            rec = l3.get(conn, l3.ResearchCandidate, candidate_id)
            if rec is None:
                raise KeyError(f"no research candidate {candidate_id}")
            if rec.state is not l3.ResearchState.READ:
                raise ValueError(f"candidate {candidate_id} is {rec.state.value}; only a 'read' one can be "
                                 f"taken through")
            if claim.exists():  # an earlier run started a cycle and died: finish from the archive, run no second
                since = json.loads(claim.read_text(encoding="utf-8") or "{}").get("at", "")
                row = conn.execute("SELECT id FROM evolution_versions WHERE created_at >= ? AND state <> 'candidate' "
                                   "ORDER BY created_at DESC LIMIT 1", (since,)).fetchone()
                if row is not None:
                    return _finish(conn, candidate_id, row[0], "recovered after an interrupted run", None,
                                   export_dir)
                claim.unlink()  # no version was ever built: the cycle may be run again
            claim.write_text(json.dumps({"at": l3.now_iso(), "pid": os.getpid()}), encoding="utf-8")
            payload = rec.to_payload()
            engine_kwargs["observer"] = _with_candidate(engine_kwargs["observer"], payload)
            cycle = EvolutionEngine(**engine_kwargs).cycle()
            if cycle.version_id is None:
                if cycle.status == "stopped" or scouts.killed():
                    claim.unlink(missing_ok=True)  # halted, not judged: the candidate stays `read`
                    return {**rec.to_payload(), "halted": True, "cycle": {"status": cycle.status}}
                reason = (cycle.reason or "").strip() or "F23 built no version"
                final = _write(conn, candidate_id, state=l3.ResearchState.REJECTED, evidence={
                    "version_id": None, "version_state": None, "cycle_id": cycle.cycle_id,
                    "cycle_status": cycle.status, "reason": f"no version was built to try it: {reason}",
                    "decided_by": "F23 cycle"})
                return _export(final, candidate_id, export_dir)
            return _finish(conn, candidate_id, cycle.version_id, cycle.reason, cycle, export_dir)
        finally:
            conn.close()


def _finish(conn, candidate_id: str, version_id: str, reason: str | None, cycle: Any,
            export_dir: Path | None) -> dict:
    from tanishi.research import scouts

    ver = conn.execute("SELECT state, commit_sha, results FROM evolution_versions WHERE id = ?",
                       (version_id,)).fetchone()
    if ver is None:
        raise RuntimeError(f"F23 reported version {version_id} but the archive has no such row")
    state = ver[0]
    if scouts.killed() and state != l3.VersionState.PROMOTED.value:
        # the stop cut the cycle short: the version exists, but nothing was judged. Keep it as prototyped, do not reject.
        _write(conn, candidate_id, state=l3.ResearchState.PROTOTYPED, version_id=version_id)
        return {**l3.get(conn, l3.ResearchCandidate, candidate_id).to_payload(), "halted": True}
    _write(conn, candidate_id, state=l3.ResearchState.PROTOTYPED, version_id=version_id)
    _write(conn, candidate_id, state=l3.ResearchState.COMPARED)
    adopted = state == l3.VersionState.PROMOTED.value
    if not (reason or "").strip():
        reason = (json.loads(ver[2] or "{}").get("reason") or "").strip() or f"F23 left version {version_id} {state}"
    evidence = {"version_id": version_id, "version_state": state, "reason": reason, "commit": ver[1],
                "cycle_id": getattr(cycle, "cycle_id", None), "cycle_status": getattr(cycle, "status", None),
                "decided_by": "F23 archive"}
    final = _write(conn, candidate_id, state=l3.ResearchState.ADOPTED if adopted else l3.ResearchState.REJECTED,
                   evidence=evidence)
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
