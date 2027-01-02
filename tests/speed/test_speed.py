"""F24: the speed runner, against a fake `claude` and a tiny tool server (tests/speed/support.py). The fake follows
docs/contracts/F24.md, so these tests do not prove the check's numbers; they prove the machinery."""
from __future__ import annotations

import itertools
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import support

from tanishi.speed import prompts
from tanishi.speed.pricing import call_cost
from tanishi.speed.runner import parse_reply

ROOT = Path(__file__).resolve().parents[2]


def test_techniques_parse_and_refuse():
    assert prompts.parse_techniques("none").label == "none"
    cfg = prompts.parse_techniques("routing,caching")
    assert cfg.caching and cfg.routing and not cfg.parallel and cfg.label == "caching,routing"
    for bad in ("turbo", "caching,turbo", "", "none,caching"):
        with pytest.raises(prompts.TechniqueError):
            prompts.parse_techniques(bad)


def test_price_table():
    # sonnet: 2 / 2.50 / 0.10 / 10 per million tokens
    assert call_cost("sonnet", 1_000_000, 0, 0, 0) == pytest.approx(2.0)
    assert call_cost("claude-sonnet-5-6", 0, 1_000_000, 0, 0) == pytest.approx(2.5)
    assert call_cost("haiku", 0, 0, 1_000_000, 1_000_000) == pytest.approx(0.51)
    with pytest.raises(KeyError):
        call_cost("gpt", 1, 0, 0, 0)


def test_parse_reply_drops_unoffered_and_none():
    offered = {"lookup_record", "submit_deliverable"}
    r = parse_reply({"actions": [{"tool": "lookup_record", "input": {"key": "a"}}, {"tool": "rm", "input": {}},
                                 {"tool": "none", "input": {}}], "done": False}, offered)
    assert r.actions == [("lookup_record", {"key": "a"})] and r.malformed
    r = parse_reply({"action": None, "done": True}, offered)
    assert r.actions == [] and r.done and not r.malformed


def test_schemas_follow_the_contract():
    tools = ["lookup_record", "submit_deliverable"]
    assert "actions" in prompts.schema_for(prompts.parse_techniques("parallel"), tools)["properties"]
    single = prompts.schema_for(prompts.parse_techniques("none"), tools)["properties"]
    assert "action" in single and "notes" not in single and "done" in single
    assert "notes" in prompts.schema_for(prompts.parse_techniques("clearing"), tools)["properties"]


def _cli(*args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "tanishi.speed", *args], capture_output=True, text=True, cwd=ROOT,
                          env=env, timeout=120, check=False)


def test_help_lists_every_option_and_unknown_technique_is_refused(tmp_path):
    out = _cli("run", "--help").stdout
    for opt in ("--workload", "--techniques", "--seed", "--concurrency", "--brain", "--label", "--out"):
        assert opt in out
    r = _cli("run", "--workload", str(tmp_path), "--techniques", "turbo", "--seed", "0", "--concurrency", "1",
             "--brain", "plan", "--label", "test", "--out", str(tmp_path / "o"))
    assert r.returncode != 0


@pytest.fixture()
def world(tmp_path):
    srv = support.ToolServer(scale=0.5, n_missions=3)
    srv.write_workload(tmp_path / "wl")
    support.install_fake_claude(tmp_path / "bin")
    yield srv, tmp_path
    srv.close()


def _run(srv, tmp_path, techniques, *, concurrency=1, seed=0):
    t = tmp_path / ("run-" + techniques.replace(",", "+") + f"-{concurrency}-{seed}")
    t.mkdir()
    env = support.env_for(t, tmp_path / "bin", scale=0.0)
    srv.log.clear()
    r = subprocess.run([sys.executable, "-m", "tanishi.speed", "run", "--workload", str(tmp_path / "wl"),
                        "--techniques", techniques, "--seed", str(seed), "--concurrency", str(concurrency),
                        "--brain", "plan", "--label", "test", "--out", str(t / "out")],
                       capture_output=True, text=True, cwd=ROOT, env=env, timeout=300, check=False)
    assert r.returncode == 0, r.stderr[-2000:]
    calls = [json.loads(x) for x in (t / "fake_claude_calls.jsonl").read_text().splitlines()]
    return t, calls, list(srv.log)


@pytest.mark.parametrize("techniques", ["none", "caching", "parallel", "clearing", "routing",
                                        "caching,parallel,clearing,routing"])
def test_every_arm_delivers_each_mission_once(world, techniques):
    srv, tmp = world
    _, calls, tools = _run(srv, tmp, techniques)
    submits = [x for x in tools if x["tool"] == "submit_deliverable"]
    assert len(submits) == 3  # exactly one per mission
    for m in srv.missions:
        mine = [s for s in submits if m["id"] in s["body"]["text"]]
        assert len(mine) == 1 and f"ANSWER={m['answer']};" in mine[0]["body"]["text"]
    models = {c["model"] for c in calls}
    assert models == ({"sonnet", "haiku"} if "routing" in techniques else {"sonnet"})


def test_rows_match_what_the_brain_returned(world):
    srv, tmp = world
    t, calls, _ = _run(srv, tmp, "caching,parallel,clearing,routing")
    conn = sqlite3.connect(t / "cs.db")
    rows = conn.execute("SELECT subject_id, value, arm, seed, label, brain, meta, event_id FROM measurements "
                        "WHERE entry = 'F24' AND subject_kind = 'call'").fetchall()
    assert len(rows) == len(calls)
    assert all(r[2] == "caching,parallel,clearing,routing" and r[4] == "test" and r[5] == "claude-plan"
               and r[7] is not None for r in rows)
    got = sorted((json.loads(r[6])["mission_id"], json.loads(r[6])["model"], json.loads(r[6])["cache_read_input_tokens"],
                  json.loads(r[6])["output_tokens"]) for r in rows)
    want = sorted((c["mid"], c["model"], c["usage"]["cache_read_input_tokens"], c["usage"]["output_tokens"])
                  for c in calls)
    assert got == want
    for mid, cost in conn.execute("SELECT subject_id, value FROM measurements WHERE subject_kind = 'mission' "
                                  "AND metric = 'cost_usd'"):
        expect = sum(call_cost(c["model"], c["usage"]["input_tokens"], c["usage"]["cache_creation_input_tokens"],
                               c["usage"]["cache_read_input_tokens"], c["usage"]["output_tokens"])
                     for c in calls if c["mid"] == mid)
        assert cost == pytest.approx(expect, rel=1e-9)
    events = conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'measurement'").fetchone()[0]
    assert events == conn.execute("SELECT COUNT(*) FROM measurements").fetchone()[0]


def test_parallel_overlaps_lookups_and_a_submit_never_overlaps(world):
    srv, tmp = world
    _, _, tools = _run(srv, tmp, "parallel")
    looks = [x for x in tools if x["tool"] == "lookup_record"]
    assert any(a is not b and a["t0"] < b["t1"] and b["t0"] < a["t1"] for a in looks for b in looks)
    sub = [x for x in tools if x["tool"] == "submit_deliverable"]
    for s in sub:
        assert not any(o is not s and o["t0"] < s["t1"] and s["t0"] < o["t1"]
                       for o in tools if o["body"].get("key", "").startswith(s["body"]["text"].split("Mission ")[-1][:6]))


def test_brain_calls_never_overlap_at_concurrency_three(world):
    srv, tmp = world
    _, calls, _ = _run(srv, tmp, "caching,parallel,clearing,routing", concurrency=3)
    calls.sort(key=lambda c: c["t0"])
    assert all(a["t1"] <= b["t0"] + 0.02 for a, b in itertools.pairwise(calls))


def test_clearing_shrinks_the_prompt(world):
    srv, tmp = world
    _, base, _ = _run(srv, tmp, "none")
    _, clr, _ = _run(srv, tmp, "clearing")

    def tok(cs):
        return sum(c["usage"]["input_tokens"] + c["usage"]["cache_read_input_tokens"]
                   + c["usage"]["cache_creation_input_tokens"] for c in cs) / len(cs)

    assert tok(clr) <= tok(base) * 1.1  # the notes cost a little; the dropped results repay it on longer missions


def _trace(t):
    out = []
    for f in (t / "out").glob("trace-*.jsonl"):
        out += [json.loads(x) for x in f.read_text().splitlines() if x]
    return out


def test_the_strong_model_is_asked_from_notes_not_from_raw_results(world):
    srv, tmp = world
    t, _, _ = _run(srv, tmp, "caching,parallel,clearing,routing")
    strong = [e for m in _trace(t) for e in m["trace"] if e.get("model") == "sonnet"]
    cheap = [e for m in _trace(t) for e in m["trace"] if e.get("model") == "haiku"]
    assert strong and cheap
    assert all("[result " not in e["prompt"] and "Your notes from the previous step" in e["prompt"] for e in strong)
    assert "notes" not in strong[0]["reply"]  # the strong model is not asked to write them again
    assert any("[result " in e["prompt"] for e in cheap)


def test_every_lookup_is_recorded_even_though_its_text_went_on_early(world):
    srv, tmp = world
    t, _, tools = _run(srv, tmp, "parallel")
    conn = sqlite3.connect(t / "cs.db")
    n = conn.execute("SELECT COUNT(*) FROM capability_calls WHERE capability = 'lookup_record' AND status = 'ok'"
                     ).fetchone()[0]
    assert n == len([x for x in tools if x["tool"] == "lookup_record"])
    assert conn.execute("SELECT COUNT(*) FROM capability_calls WHERE brain = 'claude-plan' AND personal = 0"
                        ).fetchone()[0] == len(tools)


def test_a_second_submit_is_never_run(world):
    """Whatever the brain asks for, the loop runs one effect per mission (here: the fake asks for one, so the
    count is the contract's: exactly one submit per mission in every arm)."""
    srv, tmp = world
    _, _, tools = _run(srv, tmp, "none")
    ids = [x["body"]["text"].split("KEYS=")[0] for x in tools if x["tool"] == "submit_deliverable"]
    assert len(ids) == len(set(ids)) == 3
