"""F03 rule 3, last survivor: begin_query refuses a need that is exactly at its cap before the folder is checked."""
import pytest
from needs_helpers import commit_commitment, make_heldout, make_repo

from tanishi.core_state import events
from tanishi.needs import gate, heldout, records


def test_a_need_at_its_cap_is_refused_for_the_cap_even_when_the_folder_is_wrong(tmp_path):
    repo = make_repo(tmp_path / "repo")
    held = make_heldout(tmp_path / "held")
    need = records.add("ship the thing", ["it works"], query_cap=1)
    commit_commitment(repo, need.need_id, heldout.folder_hash(held))
    assert gate.begin_query(need.need_id, repo=repo, heldout=held).number == 1  # used == cap - 1 is allowed
    (held / "extra").write_text("x")  # the folder no longer matches its commitment
    with pytest.raises(gate.Refused, match=r"cap reached \(1/1\)"):  # used == cap: the cap answers first
        gate.begin_query(need.need_id, repo=repo, heldout=held)
    refused = [e.payload for e in events.iter_events(records.KIND_QUERY_REFUSED)]
    assert refused[-1]["queries_used"] == 1 and refused[-1]["query_cap"] == 1
