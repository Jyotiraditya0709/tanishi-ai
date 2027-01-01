"""F03 builder tests: `python -m tanishi.needs`, each call a fresh process sharing only the Core State log."""
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
from needs_helpers import commit_commitment, make_heldout, make_repo

from tanishi.core_state import events
from tanishi.needs import records

ROOT = Path(__file__).resolve().parents[2]


def needs(*args, cwd):
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.run([sys.executable, "-m", "tanishi.needs", *args], cwd=cwd, env=env, capture_output=True,
                          text=True, timeout=120, check=False)
    last = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    return proc, last


def test_add_show_list_round_trip(tmp_path):
    proc, last = needs("add", "--title", "Résumé parser", "--criterion", "reads PDF", "--criterion", "名前を返す",
                       "--query-cap", "4", cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    rec = json.loads(last)
    assert rec["title"] == "Résumé parser" and rec["criteria"] == ["reads PDF", "名前を返す"]
    assert rec["query_cap"] == 4 and rec["created"][:10] == datetime.now().astimezone().date().isoformat()
    payloads = [e.payload for e in events.iter_events(records.KIND_RECORDED)]
    assert [p["need_id"] for p in payloads] == [rec["need_id"]]
    assert payloads[0]["criteria"] == ["reads PDF", "名前を返す"]

    proc, last = needs("show", rec["need_id"], cwd=tmp_path)
    shown = json.loads(last)
    assert proc.returncode == 0 and shown["need_id"] == rec["need_id"] and shown["queries_used"] == 0
    proc, last = needs("list", cwd=tmp_path)
    assert [n["need_id"] for n in json.loads(last)] == [rec["need_id"]]
    proc, _ = needs("show", "need-nope", cwd=tmp_path)
    assert proc.returncode != 0


@pytest.mark.parametrize("args", [
    ["--title", "t"],
    ["--title", "t", "--criterion", "ok", "--criterion", "  "],
    ["--title", " \t", "--criterion", "ok"],
    ["--title", "t", "--criterion", "ok", "--query-cap", "0"],
    ["--title", "t", "--criterion", "ok", "--query-cap", "two"],
    ["--title", "t", "--criterion", "api_key=abcdefabcdefabcdef"],
])
def test_add_refusals_record_nothing(tmp_path, args):
    proc, _ = needs("add", *args, cwd=tmp_path)
    assert proc.returncode != 0
    assert list(events.iter_events(records.KIND_RECORDED)) == []


def test_same_words_get_different_ids_and_default_cap(tmp_path):
    ids = set()
    for _ in range(2):
        _, last = needs("add", "--title", "same", "--criterion", "same", cwd=tmp_path)
        rec = json.loads(last)
        ids.add(rec["need_id"])
        assert rec["query_cap"] == records.DEFAULT_QUERY_CAP
    assert len(ids) == 2
    assert 1 <= records.DEFAULT_QUERY_CAP <= 20


def test_build_start_and_capped_query(tmp_path):
    repo = make_repo(tmp_path / "repo")
    held = make_heldout(tmp_path / "held")
    _, last = needs("add", "--title", "t", "--criterion", "c", "--query-cap", "2", cwd=tmp_path)
    nid = json.loads(last)["need_id"]
    proc, sha = needs("heldout-hash", str(held), cwd=tmp_path)
    assert proc.returncode == 0 and len(sha) == 64

    proc, _ = needs("build-start", nid, "--repo", str(repo), "--heldout", str(held), cwd=tmp_path)
    assert proc.returncode != 0  # not committed yet
    commit_commitment(repo, nid, sha)
    proc, last = needs("build-start", nid, "--repo", str(repo), "--heldout", str(held), cwd=tmp_path)
    assert proc.returncode == 0 and json.loads(last)["heldout_sha256"] == sha

    marker = tmp_path / "ran.txt"
    code = ("import os, sys; open(sys.argv[1], 'a').write(os.environ['TANISHI_HELDOUT_DIR'] + '\\n'); "
            "sys.exit(int(sys.argv[2]))")
    scorer = [sys.executable, "-c", code, str(marker)]
    q = ["query", nid, "--repo", str(repo), "--heldout", str(held), "--"]
    assert needs(*q, *scorer, "3", cwd=tmp_path)[0].returncode == 3  # a failing scorer still counts
    assert needs(*q, *scorer, "0", cwd=tmp_path)[0].returncode == 0
    proc, last = needs(*q, *scorer, "0", cwd=tmp_path)
    assert proc.returncode != 0 and "cap reached (2/2)" in proc.stderr + last
    assert marker.read_text().splitlines() == [str(held.resolve())] * 2
    assert json.loads(needs("show", nid, cwd=tmp_path)[1])["queries_used"] == 2
    ok, _ = records.chain_ok()
    assert ok


def test_query_passes_options_after_the_separator_to_the_scorer(tmp_path):
    repo = make_repo(tmp_path / "repo")
    held = make_heldout(tmp_path / "held")
    nid = json.loads(needs("add", "--title", "t", "--criterion", "c", cwd=tmp_path)[1])["need_id"]
    commit_commitment(repo, nid, needs("heldout-hash", str(held), cwd=tmp_path)[1])
    proc, last = needs("query", nid, "--repo", str(repo), "--heldout", str(held), "--",
                       sys.executable, "-c", "import sys; print(sys.argv[1:])", "--repo", "x", cwd=tmp_path)
    assert proc.returncode == 0 and last == "['--repo', 'x']"
    proc, _ = needs("query", nid, "--repo", str(repo), "--heldout", str(held), cwd=tmp_path)
    assert proc.returncode != 0  # no scorer given
    assert records.queries_used(nid) == 1
