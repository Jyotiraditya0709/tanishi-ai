"""F03 strengthener: behaviour tests through public names for tanishi.needs.cli, tanishi.needs.gate,
tanishi.needs.heldout and tanishi.needs.records (and the annotations of tanishi.loop.runner), written to tell
small wrong versions of that code apart from the real one. Everything follows docs/contracts/F03.md and the
module docstrings. The commands run in this process (`tanishi.needs.cli.main`), so a line is judged by what
it does, not by a child process.
"""
from __future__ import annotations

import dataclasses
import functools
import hashlib
import inspect
import json
import os
import re
import stat
import subprocess
import sys
import typing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from needs_helpers import COMMITMENTS, commit_commitment, make_heldout, make_repo
from needs_helpers import git as run_git

import tanishi.loop.runner
from tanishi.core_state import events
from tanishi.needs import cli, gate, heldout, records

HEX40 = re.compile(r"[0-9a-f]{40}")


# ------------------------------------------------------------------------------------------------ helpers

def kinds(kind):
    return [e for e in events.iter_events(kind)]


def run(capfd, *argv):
    """Run the command in this process; return (exit status, stdout, stderr)."""
    capfd.readouterr()
    try:
        status = cli.main(list(argv))
    except SystemExit as e:  # argparse
        status = e.code
    out, err = capfd.readouterr()
    return status, out, err


def last_json(out):
    return json.loads(out.strip().splitlines()[-1])


@pytest.fixture
def world(tmp_path):
    repo = make_repo(tmp_path / "repo")
    held = make_heldout(tmp_path / "held")
    need = records.add("ship the thing", ["it works"], query_cap=2)
    commit_commitment(repo, need.need_id, heldout.folder_hash(held))
    return SimpleNamespace(repo=repo, held=held, need=need, tmp=tmp_path)


def commit_file(repo: Path, text: str) -> str:
    (repo / COMMITMENTS).write_text(text)
    run_git(repo, "commit", "-q", "-am", "edit commitments")
    return run_git(repo, "rev-parse", "HEAD")


# ------------------------------------------------------------------------------------------------ annotations

def _defined_here(mod):
    for obj in vars(mod).values():
        if inspect.isfunction(obj) and obj.__module__ == mod.__name__:
            yield obj
        elif inspect.isclass(obj) and obj.__module__ == mod.__name__:
            yield obj
            for member in vars(obj).values():
                if inspect.isfunction(member):
                    yield member


_KEYWORD_ONLY = {(gate.start_build, ("repo", "heldout", "base")), (gate.begin_query, ("repo", "heldout", "base", "purpose")),
                 (heldout.manifest, ("single_link",))}


@functools.cache
def _the_code_is_well_formed() -> bool:
    """Checks on the modules' own shape, run before every test of this file (so any test that runs the code meets
    them): every annotation resolves, the value classes are frozen, keyword-only parameters are keyword-only."""
    for mod in (cli, gate, heldout, records, tanishi.loop.runner):
        for obj in _defined_here(mod):
            typing.get_type_hints(obj)
    for cls, args in ((heldout.Opened, (Path("."), "s", "c", 1)), (gate.Ticket, ("n", 1, 2, None)),
                      (gate.HeldoutBinding, ("n", "h")), (records.Need, ("n", "t", ("c",), "now", 1, "h"))):
        value = cls(*args)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(value, dataclasses.fields(cls)[0].name, "other")
    for fn, names in _KEYWORD_ONLY:
        params = inspect.signature(fn).parameters
        assert all(params[n].kind is inspect.Parameter.KEYWORD_ONLY for n in names), fn
    assert inspect.signature(heldout._file_sha256).parameters["single_link"].default is False
    assert inspect.signature(heldout.manifest).parameters["single_link"].default is False
    return True


@pytest.fixture(autouse=True)
def _well_formed_code():
    assert _the_code_is_well_formed()


@pytest.mark.parametrize("mod", [cli, gate, heldout, records, tanishi.loop.runner])
def test_every_annotation_in_the_module_resolves_to_a_type(mod):
    count = 0
    for obj in _defined_here(mod):
        typing.get_type_hints(obj)
        count += 1
    assert count > 3


def test_the_loop_runner_constructor_takes_a_need_binding_or_none():
    hints = typing.get_type_hints(tanishi.loop.runner.LoopRunner.__init__)
    assert hints["need"] == (gate.HeldoutBinding | None)
    assert type(None) in typing.get_args(hints["workspace_factory"])


# ------------------------------------------------------------------------------------------------ cli: add

def test_add_prints_the_recorded_need_as_one_ascii_json_line(capfd):
    status, out, err = run(capfd, "add", "--title", "Résumé parser", "--criterion", "名前を返す", "--criterion", "b",
                           "--query-cap", "10")
    assert status == 0 and err == ""
    need = records.all_needs()[0]
    assert out == json.dumps(need.as_dict(queries_used=0), ensure_ascii=True, sort_keys=True) + "\n"
    assert "\\u540d" in out and out.isascii()
    shown = json.loads(out)
    assert shown["query_cap"] == 10 and shown["queries_used"] == 0 and shown["queries_left"] == 10
    assert shown["criteria"] == ["名前を返す", "b"] and shown["title"] == "Résumé parser"


def test_add_takes_a_cap_of_exactly_one_and_the_default_cap_when_none(capfd):
    assert run(capfd, "add", "--title", "t", "--criterion", "c", "--query-cap", "1")[0] == 0
    assert run(capfd, "add", "--title", "t", "--criterion", "c")[0] == 0
    caps = [n.query_cap for n in records.all_needs()]
    assert caps == [1, records.DEFAULT_QUERY_CAP]


@pytest.mark.parametrize("cap, message", [("0", "must be at least 1, got 0"), ("-3", "must be at least 1, got -3"),
                                          ("two", "not a whole number: 'two'"), ("1.5", "not a whole number: '1.5'"),
                                          ("", "not a whole number: ''")])
def test_add_refuses_a_cap_that_is_not_a_positive_whole_number(capfd, cap, message):
    status, out, err = run(capfd, "add", "--title", "t", "--criterion", "c", "--query-cap", cap)
    assert status == 2 and out == "" and f"argument --query-cap: {message}" in err
    assert records.all_needs() == []


def test_add_refuses_what_the_records_refuse_with_status_2_and_records_nothing(capfd):
    status, out, err = run(capfd, "add", "--title", "  ", "--criterion", "c")
    assert status == 2 and out == ""
    assert err.startswith("tanishi.needs: need refused: ") and "the title is blank" in err
    status, out, err = run(capfd, "add", "--title", "t")
    assert status == 2 and "at least one acceptance criterion" in err
    assert records.all_needs() == []


# ------------------------------------------------------------------------------------------------ cli: show, list

def test_show_prints_the_need_with_its_count_and_exits_zero(capfd, world):
    heldout_args = ["--repo", str(world.repo), "--heldout", str(world.held)]
    assert run(capfd, "query", world.need.need_id, *heldout_args, "--", sys.executable, "-c", "pass")[0] == 0
    status, out, err = run(capfd, "show", world.need.need_id)
    assert status == 0 and err == ""
    assert out == json.dumps(world.need.as_dict(queries_used=1), ensure_ascii=True, sort_keys=True) + "\n"
    assert last_json(out)["queries_used"] == 1 and last_json(out)["queries_left"] == 1


def test_show_of_an_unknown_need_exits_one_with_a_message_and_prints_nothing(capfd):
    status, out, err = run(capfd, "show", "need-nope")
    assert status == 1 and out == ""
    assert err == "tanishi.needs: no need 'need-nope' is recorded\n"


def test_list_prints_every_need_with_its_own_count(capfd, world):
    assert run(capfd, "list")[1:] == (json.dumps([world.need.as_dict(queries_used=0)], ensure_ascii=True,
                                                 sort_keys=True) + "\n", "")
    other = records.add("other", ["c"], query_cap=3)
    run(capfd, "query", world.need.need_id, "--repo", str(world.repo), "--heldout", str(world.held), "--",
        sys.executable, "-c", "pass")
    status, out, err = run(capfd, "list")
    assert status == 0 and err == ""
    rows = json.loads(out)
    assert [r["need_id"] for r in rows] == [world.need.need_id, other.need_id]
    assert [r["queries_used"] for r in rows] == [1, 0]
    assert [r["queries_left"] for r in rows] == [1, 3]


def test_list_with_no_needs_is_an_empty_list(capfd):
    assert run(capfd, "list") == (0, "[]\n", "")


# ------------------------------------------------------------------------------------------------ cli: heldout-hash

def test_heldout_hash_prints_the_hash_alone(capfd, world):
    assert run(capfd, "heldout-hash", str(world.held)) == (0, heldout.folder_hash(world.held) + "\n", "")


def test_heldout_hash_of_a_missing_folder_exits_one_with_the_reason(capfd, tmp_path):
    status, out, err = run(capfd, "heldout-hash", str(tmp_path / "missing"))
    assert status == 1 and out == ""
    assert err.startswith("tanishi.needs: held-out folder ") and "cannot be read" in err


# ------------------------------------------------------------------------------------------------ cli: build-start

def test_build_start_success_prints_what_was_opened(capfd, world):
    status, out, err = run(capfd, "build-start", world.need.need_id, "--repo", str(world.repo), "--heldout",
                           str(world.held))
    assert status == 0 and err == ""
    got = last_json(out)
    assert out == json.dumps(got, ensure_ascii=True, sort_keys=True) + "\n"
    assert got == {"need_id": world.need.need_id, "started": True, "heldout_sha256": heldout.folder_hash(world.held),
                   "base": "main", "base_commit": run_git(world.repo, "rev-parse", "main"), "files": 2}


def test_build_start_takes_the_commitment_from_the_named_base(capfd, world):
    run_git(world.repo, "checkout", "-q", "-b", "side")
    status, _, err = run(capfd, "build-start", world.need.need_id, "--repo", str(world.repo), "--heldout",
                         str(world.held), "--base", "nope")
    assert status == 1 and "base ref 'nope'" in err
    status, out, _ = run(capfd, "build-start", world.need.need_id, "--repo", str(world.repo), "--heldout",
                         str(world.held), "--base", "side")
    assert status == 0 and last_json(out)["base"] == "side"


def test_build_start_refusal_exits_one_with_the_reason_on_both_streams(capfd, world):
    (world.held / "extra").write_text("x")
    status, out, err = run(capfd, "build-start", world.need.need_id, "--repo", str(world.repo), "--heldout",
                           str(world.held))
    assert status == 1
    got = last_json(out)
    assert got["started"] is False and got["need_id"] == world.need.need_id and "hashes to" in got["reason"]
    assert set(got) == {"need_id", "started", "reason"}
    assert err == f"tanishi.needs: build refused for {world.need.need_id}: {got['reason']}\n"


# ------------------------------------------------------------------------------------------------ cli: query

def _q(world, *more):
    return ("query", world.need.need_id, "--repo", str(world.repo), "--heldout", str(world.held), *more)


def test_query_runs_the_command_after_the_first_separator_with_the_folder_in_its_environment(capfd, world,
                                                                                            monkeypatch):
    monkeypatch.setenv("F03_STRENGTH_MARK", "inherited")
    code = ("import json, os, sys; print(json.dumps([sys.argv[1:], os.environ['TANISHI_HELDOUT_DIR'], "
            "os.environ['F03_STRENGTH_MARK']]))")
    status, out, err = run(capfd, *_q(world, "--", sys.executable, "-c", code, "--", "--repo", "x", "query"))
    assert status == 0
    args, folder, mark = last_json(out)
    assert args == ["--", "--repo", "x", "query"]
    assert folder == str(world.held.resolve()) and mark == "inherited"
    assert err == f"tanishi.needs: held-out query 1/2 for {world.need.need_id}\n"


def test_query_with_no_command_is_a_usage_error_that_charges_nothing(capfd, world):
    for argv in (_q(world), _q(world, "--")):
        status, out, err = run(capfd, *argv)
        assert status == 2 and out == ""
        assert err == "tanishi.needs: query needs a COMMAND after --\n"
    assert records.queries_used(world.need.need_id) == 0


def test_query_refusal_exits_one_and_does_not_run_the_command(capfd, world):
    marker = world.tmp / "ran"
    (world.held / "extra").write_text("x")
    status, out, err = run(capfd, *_q(world, "--", sys.executable, "-c", f"open({str(marker)!r}, 'w')"))
    assert status == 1 and not marker.exists()
    got = last_json(out)
    assert set(got) == {"need_id", "ran", "reason"} and got["ran"] is False and got["need_id"] == world.need.need_id
    assert err == f"tanishi.needs: query refused for {world.need.need_id}: {got['reason']}\n"
    assert records.queries_used(world.need.need_id) == 0


def test_a_query_at_its_cap_is_refused_with_the_cap_in_the_message(capfd, world):
    for _ in range(2):
        assert run(capfd, *_q(world, "--", sys.executable, "-c", "pass"))[0] == 0
    status, out, err = run(capfd, *_q(world, "--", sys.executable, "-c", "pass"))
    assert status == 1 and "held-out query cap reached (2/2)" in err
    assert last_json(out)["ran"] is False


@pytest.mark.parametrize("code", [1, 3, 200, 255])
def test_a_failing_scorer_still_counts_and_its_status_is_the_exit(capfd, world, code):
    status, _, err = run(capfd, *_q(world, "--", sys.executable, "-c", f"import sys; sys.exit({code})"))
    assert status == code
    assert f"the scorer failed (exit {code}); the query is counted" in err
    assert records.queries_used(world.need.need_id) == 1


def test_a_scorer_killed_by_a_signal_exits_one(capfd, world):
    status, _, err = run(capfd, *_q(world, "--", sys.executable, "-c",
                                    "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"))
    assert status == 1 and "(exit -9)" in err
    assert records.queries_used(world.need.need_id) == 1


@pytest.mark.parametrize("returncode, expected", [(256, 1), (1000, 1), (-1, 1), (255, 255), (1, 1)])
def test_a_status_outside_1_to_255_becomes_exit_one(capfd, world, monkeypatch, returncode, expected):
    real = subprocess.run

    def fake(cmd, *a, **k):  # the gate's own git calls are real; only the scorer is faked
        return real(cmd, *a, **k) if cmd[0] == "git" else SimpleNamespace(returncode=returncode)

    monkeypatch.setattr(cli.subprocess, "run", fake)
    assert run(capfd, *_q(world, "--", "scorer"))[0] == expected


def test_a_scorer_that_cannot_start_exits_127_and_the_query_is_counted(capfd, world):
    status, _out, err = run(capfd, *_q(world, "--", str(world.tmp / "no-such-scorer")))
    assert status == 127
    assert "the scorer could not be started" in err and "the query is still counted" in err
    assert records.queries_used(world.need.need_id) == 1


def test_a_successful_query_prints_no_failure_message(capfd, world):
    status, out, err = run(capfd, *_q(world, "--", sys.executable, "-c", "pass"))
    assert (status, out) == (0, "") and "scorer" not in err


# ------------------------------------------------------------------------------------------------ cli: main

def test_main_reads_the_process_arguments_when_given_none(capfd, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["prog", "list"])
    capfd.readouterr()
    assert cli.main() == 0
    assert capfd.readouterr().out == "[]\n"


def test_main_with_no_arguments_is_a_usage_error(capfd):
    assert run(capfd)[0] == 2


def test_a_separator_means_something_only_after_query(capfd, world):
    status, _, err = run(capfd, "show", world.need.need_id, "--", "extra")
    assert status == 2 and "unrecognized arguments" in err


def test_query_without_a_separator_has_no_command(capfd, world):
    assert run(capfd, *_q(world))[0] == 2


def test_each_subcommand_reaches_its_own_handler(capfd, world):
    assert run(capfd, "heldout-hash", str(world.held))[0] == 0
    assert run(capfd, "show", world.need.need_id)[0] == 0
    assert run(capfd, "list")[0] == 0
    assert run(capfd, "add", "--title", "t", "--criterion", "c")[0] == 0
    assert run(capfd, "build-start", world.need.need_id, "--repo", str(world.repo), "--heldout",
               str(world.held))[0] == 0


def test_the_documented_environment_name():
    assert cli.HELDOUT_ENV == "TANISHI_HELDOUT_DIR"


# ------------------------------------------------------------------------------------------------ records

def test_check_cap_accepts_only_positive_whole_numbers():
    assert records.check_cap(1) == 1 and records.check_cap(20) == 20
    for bad in (0, -1, True, False, 1.0, "2", None):
        with pytest.raises(records.NeedError):
            records.check_cap(bad)
    with pytest.raises(records.NeedError, match=r"at least 1, got 0"):
        records.check_cap(0)
    with pytest.raises(records.NeedError, match="whole number"):
        records.check_cap(True)


def test_a_need_id_is_the_date_and_sixteen_random_hex_digits():
    assert re.fullmatch(r"need-20270102-[0-9a-f]{16}", records.new_need_id(datetime(2027, 1, 2, 3, 4, tzinfo=UTC)))
    assert records.new_need_id(datetime(2027, 1, 2, tzinfo=UTC)) != records.new_need_id(datetime(2027, 1, 2, tzinfo=UTC))
    today = datetime.now().astimezone().strftime("%Y%m%d")
    assert re.fullmatch(rf"need-{today}-[0-9a-f]{{16}}", records.new_need_id())


def test_add_writes_one_event_in_the_chain_and_returns_the_same_need():
    need = records.add("Titel", ["one", "zwei", "三"], 7)
    (ev,) = kinds(records.KIND_RECORDED)
    assert ev.actor == "needs" and ev.kind == "need_recorded"
    assert ev.payload == {"need_id": need.need_id, "title": "Titel", "criteria": ["one", "zwei", "三"],
                          "created": need.created, "query_cap": 7, "record_sha256": need.record_sha256}
    assert need.criteria == ("one", "zwei", "三") and need.query_cap == 7 and need.title == "Titel"
    assert records.chain_ok() == (True, None)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d", need.created)
    assert need.created[:10] == datetime.now().astimezone().date().isoformat()


def test_the_record_hash_covers_the_other_five_fields_in_canonical_form():
    need = records.add("Titel ü", ["one"], 3)
    body = {"need_id": need.need_id, "title": "Titel ü", "criteria": ["one"], "created": need.created,
            "query_cap": 3}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert need.record_sha256 == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert records.get(need.need_id) == need
    assert records.all_needs() == [need]


def test_default_cap_when_none_given():
    assert records.add("t", ["c"]).query_cap == records.DEFAULT_QUERY_CAP == 5
    assert records.add("t", ["c"], None).query_cap == records.DEFAULT_QUERY_CAP


@pytest.mark.parametrize("title, criteria, cap, message", [
    (" \n", ["c"], None, "the title is blank"),
    (5, ["c"], None, "the title must be text"),
    ("t", ["c", ""], None, "criterion 2 is blank"),
    ("t", ["c", 4], None, "criterion 2 must be text"),
    ("t", [], None, "at least one acceptance criterion"),
    ("t", "abc", None, "criteria must be a list of texts"),
    ("t", b"abc", None, "criteria must be a list of texts"),
    ("t", 7, None, "criteria must be a list of texts"),
    ("t", ["c"], 0, "at least 1, got 0"),
    ("t", ["c"], True, "whole number"),
    ("t", ["api_key=abcdefabcdefabcdef"], None, "criterion 1 holds text the event log would not keep"),
    ("t", ["bad \ud800 text"], None, "an invalid character"),
])
def test_add_refusals_say_why_and_write_nothing(title, criteria, cap, message):
    with pytest.raises(records.NeedError, match=message):
        records.add(title, criteria, cap)
    assert records.all_needs() == [] and kinds(records.KIND_RECORDED) == []


def test_text_of_exactly_the_log_limit_is_kept_and_one_more_is_refused():
    limit = records.MAX_TEXT
    assert limit == events.MAX_CHARS
    need = records.add("t" * limit, ["c" * limit])
    assert len(need.title) == limit and len(need.criteria[0]) == limit
    with pytest.raises(records.NeedError, match=f"longer than {limit} characters"):
        records.add("t" * (limit + 1), ["c"])
    with pytest.raises(records.NeedError, match="criterion 1 is longer"):
        records.add("t", ["c" * (limit + 1)])


def test_a_hundred_criteria_are_fine_and_a_hundred_and_one_are_not():
    assert records.MAX_CRITERIA == 100
    assert len(records.add("t", [f"c{i}" for i in range(100)]).criteria) == 100
    with pytest.raises(records.NeedError, match="at most 100 criteria"):
        records.add("t", [f"c{i}" for i in range(101)])


def test_criteria_may_be_any_sequence():
    assert records.add("t", ("a", "b")).criteria == ("a", "b")


GOOD = {"need_id": "need-x", "title": "t", "criteria": ["c"], "created": "2027-01-01T00:00:00+00:00", "query_cap": 2}


@pytest.mark.parametrize("change", [
    {"need_id": ""}, {"need_id": 5}, {"title": 5}, {"created": 5}, {"criteria": []}, {"criteria": ["c", 2]},
    {"criteria": "c"}, {"query_cap": 0}, {"query_cap": True}, {"query_cap": "2"}, {"query_cap": 2.0},
    {"need_id": None}, {"title": None}, {"created": None}, {"criteria": None}, {"query_cap": None},
])
def test_a_malformed_need_event_is_not_a_need(change):
    events.emit(records.KIND_RECORDED, {**GOOD, **change}, actor="needs")
    assert records.all_needs() == []
    assert records.get(change.get("need_id") or "need-x") is None


@pytest.mark.parametrize("missing", ["need_id", "title", "criteria", "created", "query_cap"])
def test_a_need_event_missing_a_field_is_not_a_need(missing):
    events.emit(records.KIND_RECORDED, {k: v for k, v in GOOD.items() if k != missing}, actor="needs")
    assert records.all_needs() == []


def test_a_well_formed_event_is_a_need_even_without_a_stored_hash_and_the_hash_is_recomputed():
    events.emit(records.KIND_RECORDED, {**GOOD, "record_sha256": "0" * 64}, actor="someone")
    (need,) = records.all_needs()
    assert need.need_id == "need-x" and need.criteria == ("c",) and need.query_cap == 2
    canonical = json.dumps(GOOD, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert need.record_sha256 == hashlib.sha256(canonical.encode()).hexdigest()
    assert records.get("need-x") == need and records.get("need-y") is None


def test_an_id_recorded_twice_is_its_first_record_and_needs_come_oldest_first():
    events.emit(records.KIND_RECORDED, {**GOOD, "title": "first"}, actor="needs")
    events.emit(records.KIND_RECORDED, {**GOOD, "need_id": "need-z", "title": "mid"}, actor="needs")
    events.emit(records.KIND_RECORDED, {**GOOD, "title": "second"}, actor="needs")
    assert [(n.need_id, n.title) for n in records.all_needs()] == [("need-x", "first"), ("need-z", "mid")]
    assert records.get("need-x").title == "first"


def test_a_bad_need_before_a_good_one_does_not_hide_it():
    events.emit(records.KIND_RECORDED, {**GOOD, "query_cap": 0}, actor="needs")
    events.emit(records.KIND_RECORDED, GOOD, actor="needs")
    assert [n.need_id for n in records.all_needs()] == ["need-x"] and records.get("need-x").query_cap == 2


def test_query_counts_count_charged_queries_per_need_and_skip_events_without_an_id():
    for payload in ({"need_id": "a"}, {"need_id": "a"}, {"need_id": "b"}, {}, {"need_id": 3}, {"need_id": None}):
        events.emit(records.KIND_QUERY, payload, actor="needs")
    events.emit(records.KIND_QUERY_REFUSED, {"need_id": "a"}, actor="needs")
    assert records.query_counts() == {"a": 2, "b": 1}
    assert records.queries_used("a") == 2 and records.queries_used("b") == 1 and records.queries_used("c") == 0


def test_need_as_dict_with_and_without_a_count():
    need = records.Need("n", "t", ("c",), "now", 3, "h")
    bare = need.as_dict()
    assert bare == {"need_id": "n", "title": "t", "criteria": ["c"], "created": "now", "query_cap": 3,
                    "record_sha256": "h"}
    assert need.as_dict(queries_used=0) == {**bare, "queries_used": 0, "queries_left": 3}
    assert need.as_dict(queries_used=1)["queries_left"] == 2
    assert need.as_dict(queries_used=3)["queries_left"] == 0
    assert need.as_dict(queries_used=9)["queries_left"] == 0
    assert isinstance(bare["criteria"], list)
    with pytest.raises(dataclasses.FrozenInstanceError):
        need.title = "x"


def test_charge_query_numbers_from_one_records_the_details_and_stops_at_the_cap():
    need = records.add("t", ["c"], 2)
    assert records.charge_query(need, heldout_sha256="ab", purpose="p") == 1
    assert records.charge_query(need, need_id="ignored", query=99) == 2
    first, second = kinds(records.KIND_QUERY)
    assert first.actor == "needs"
    assert first.payload == {"heldout_sha256": "ab", "purpose": "p", "need_id": need.need_id, "query": 1,
                             "query_cap": 2}
    assert second.payload == {"need_id": need.need_id, "query": 2, "query_cap": 2}
    with pytest.raises(records.QueryCapReached) as caught:
        records.charge_query(need)
    assert (caught.value.used, caught.value.cap) == (2, 2)
    assert str(caught.value) == "held-out query cap reached (2/2)"
    assert len(kinds(records.KIND_QUERY)) == 2 and records.queries_used(need.need_id) == 2


def test_the_charge_lock_sits_next_to_the_database_and_is_released(tmp_path, monkeypatch):
    db = tmp_path / "state" / "cs.db"
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(db))
    need = records.add("t", ["c"], 3)
    records.charge_query(need)
    lock = Path(str(db.resolve()) + ".needs.lock")
    assert lock.exists() and stat.S_IMODE(lock.stat().st_mode) == 0o600
    assert records.charge_query(need) == 2  # the lock was released by the first charge


def test_the_charge_lock_of_an_in_memory_database_sits_in_the_tanishi_home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "th"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", ":memory:")
    assert records._lock_path() == tmp_path / "th" / "needs.lock"
    with records._charge_lock():
        pass
    assert (tmp_path / "th" / "needs.lock").exists()


def test_chain_ok_on_a_fresh_log_is_true_with_no_bad_row():
    assert records.chain_ok() == (True, None)
    records.add("t", ["c"])
    assert records.chain_ok() == (True, None)


# ------------------------------------------------------------------------------------------------ gate

def _refusals(kind, need_id):
    return [e for e in kinds(kind) if e.payload.get("need_id") == need_id]


def test_the_binding_and_ticket_are_frozen_values_with_main_as_default_base():
    binding = gate.HeldoutBinding("n", "/x")
    assert binding.base == "main" and binding.heldout == "/x" and binding.need_id == "n"
    with pytest.raises(dataclasses.FrozenInstanceError):
        binding.base = "other"
    ticket = gate.Ticket("n", 1, 2, None)
    with pytest.raises(dataclasses.FrozenInstanceError):
        ticket.number = 5


def test_the_gate_takes_its_repo_and_folder_by_keyword_only(world):
    with pytest.raises(TypeError):
        gate.start_build(world.need.need_id, world.repo, world.held)
    with pytest.raises(TypeError):
        gate.begin_query(world.need.need_id, world.repo, world.held)
    with pytest.raises(TypeError):
        gate.start_build(world.need.need_id, world.repo, heldout=world.held)
    with pytest.raises(TypeError):
        gate.begin_query(world.need.need_id, world.repo, heldout=world.held)
    assert gate.start_build(world.need.need_id, repo=world.repo, heldout=world.held, base="main").files == 2


def test_start_build_records_exactly_the_started_event(world):
    opened = gate.start_build(world.need.need_id, repo=world.repo, heldout=world.held)
    (ev,) = _refusals(records.KIND_BUILD_STARTED, world.need.need_id)
    assert ev.actor == "needs"
    assert ev.payload == {"need_id": world.need.need_id, "heldout_sha256": opened.sha256, "base": "main",
                          "base_commit": opened.base_commit, "files": 2}
    assert _refusals(records.KIND_BUILD_REFUSED, world.need.need_id) == []


def test_start_build_refusal_records_need_reason_and_base_and_raises_with_both(world):
    (world.held / "extra").write_text("x")
    with pytest.raises(gate.Refused) as caught:
        gate.start_build(world.need.need_id, repo=world.repo, heldout=world.held)
    assert caught.value.need_id == world.need.need_id and str(caught.value) == caught.value.reason
    assert isinstance(caught.value, RuntimeError) and isinstance(caught.value.__cause__, heldout.HeldoutError)
    (ev,) = _refusals(records.KIND_BUILD_REFUSED, world.need.need_id)
    assert ev.actor == "needs"
    assert ev.payload == {"need_id": world.need.need_id, "reason": caught.value.reason, "base": "main"}
    assert _refusals(records.KIND_BUILD_STARTED, world.need.need_id) == []


def test_an_unknown_need_is_refused_for_both_build_and_query(world):
    for fn, kind in ((gate.start_build, records.KIND_BUILD_REFUSED), (gate.begin_query, records.KIND_QUERY_REFUSED)):
        with pytest.raises(gate.Refused, match="no need 'need-none' is recorded") as caught:
            fn("need-none", repo=world.repo, heldout=world.held)
        assert isinstance(caught.value.__cause__, LookupError)
        (ev,) = _refusals(kind, "need-none")
        assert ev.payload == {"need_id": "need-none", "reason": caught.value.reason, "base": "main"}


def test_a_refusal_names_the_base_it_was_asked_about(world):
    with pytest.raises(gate.Refused):
        gate.start_build(world.need.need_id, repo=world.repo, heldout=world.held, base="nope")
    with pytest.raises(gate.Refused):
        gate.begin_query(world.need.need_id, repo=world.repo, heldout=world.held, base="nope")
    assert _refusals(records.KIND_BUILD_REFUSED, world.need.need_id)[0].payload["base"] == "nope"
    assert _refusals(records.KIND_QUERY_REFUSED, world.need.need_id)[0].payload["base"] == "nope"


def _unknown_need_of_length(total):
    """A need id whose 'no need ...' reason is exactly `total` characters long."""
    return "n" * (total - len("no need '' is recorded"))


@pytest.mark.parametrize("fn", [gate.start_build, gate.begin_query])
@pytest.mark.parametrize("total, clipped", [(999, False), (1000, False), (1001, True), (1500, True)])
def test_a_reason_is_kept_up_to_a_thousand_characters_and_clipped_after(world, fn, total, clipped):
    assert gate.MAX_REASON == 1000
    need_id = _unknown_need_of_length(total)
    with pytest.raises(gate.Refused) as caught:
        fn(need_id, repo=world.repo, heldout=world.held)
    reason = caught.value.reason
    full = f"no need {need_id!r} is recorded"
    assert len(full) == total
    assert reason == (full[:1000] + "..." if clipped else full)
    kind = records.KIND_BUILD_REFUSED if fn is gate.start_build else records.KIND_QUERY_REFUSED
    assert _refusals(kind, need_id)[0].payload["reason"] == reason


@pytest.mark.parametrize("fn, kind", [(gate.start_build, records.KIND_BUILD_REFUSED),
                                      (gate.begin_query, records.KIND_QUERY_REFUSED)])
def test_the_reason_is_the_first_argument_of_the_error(world, monkeypatch, fn, kind):
    def boom(*a, **k):
        raise heldout.HeldoutError("first part", "second part")

    monkeypatch.setattr(gate, "open_heldout", boom)
    with pytest.raises(gate.Refused) as caught:
        fn(world.need.need_id, repo=world.repo, heldout=world.held)
    assert caught.value.reason == "first part"
    assert _refusals(kind, world.need.need_id)[0].payload["reason"] == "first part"


@pytest.mark.parametrize("fn", [gate.start_build, gate.begin_query])
def test_an_error_with_no_arguments_is_still_a_refusal_with_its_text(world, monkeypatch, fn):
    class Bare(heldout.HeldoutError):
        def __str__(self):
            return "bare text"

    def boom(*a, **k):
        raise Bare()

    monkeypatch.setattr(gate, "open_heldout", boom)
    with pytest.raises(gate.Refused) as caught:
        fn(world.need.need_id, repo=world.repo, heldout=world.held)
    assert caught.value.reason == "bare text"


def test_begin_query_charges_and_returns_a_ticket(world):
    ticket = gate.begin_query(world.need.need_id, repo=world.repo, heldout=world.held)
    assert (ticket.need_id, ticket.number, ticket.cap) == (world.need.need_id, 1, 2)
    assert ticket.heldout.sha256 == heldout.folder_hash(world.held)
    (ev,) = _refusals(records.KIND_QUERY, world.need.need_id)
    assert ev.payload == {"heldout_sha256": ticket.heldout.sha256, "base_commit": ticket.heldout.base_commit,
                          "purpose": "query", "need_id": world.need.need_id, "query": 1, "query_cap": 2}
    assert gate.begin_query(world.need.need_id, repo=world.repo, heldout=world.held, purpose="loop:r1").number == 2
    assert _refusals(records.KIND_QUERY, world.need.need_id)[1].payload["purpose"] == "loop:r1"


def test_a_need_at_its_cap_is_refused_whatever_its_folder_looks_like(world):
    gate.begin_query(world.need.need_id, repo=world.repo, heldout=world.held)
    gate.begin_query(world.need.need_id, repo=world.repo, heldout=world.held)
    with pytest.raises(gate.Refused) as caught:
        gate.begin_query(world.need.need_id, repo=world.repo, heldout=world.tmp / "not-there", base="nope")
    assert caught.value.reason == "held-out query cap reached (2/2)"
    assert isinstance(caught.value.__cause__, records.QueryCapReached)
    (ev,) = _refusals(records.KIND_QUERY_REFUSED, world.need.need_id)
    assert ev.payload == {"need_id": world.need.need_id, "reason": "held-out query cap reached (2/2)", "base": "nope",
                          "queries_used": 2, "query_cap": 2}
    assert records.queries_used(world.need.need_id) == 2


def test_a_query_one_under_the_cap_still_goes_ahead(world):
    assert gate.begin_query(world.need.need_id, repo=world.repo, heldout=world.held).number == 1
    assert gate.begin_query(world.need.need_id, repo=world.repo, heldout=world.held).number == 2


def test_only_a_cap_refusal_carries_the_counts(world):
    with pytest.raises(gate.Refused):
        gate.begin_query(world.need.need_id, repo=world.repo, heldout=world.tmp / "not-there")
    (ev,) = _refusals(records.KIND_QUERY_REFUSED, world.need.need_id)
    assert set(ev.payload) == {"need_id", "reason", "base"}


def test_the_cap_is_re_checked_under_the_lock_when_the_count_moves_after_the_first_look(world, monkeypatch):
    real = records.queries_used
    calls = []

    def stale(need_id):
        calls.append(need_id)
        return 0 if len(calls) == 1 else real(need_id)

    for _ in range(2):
        records.charge_query(world.need)
    monkeypatch.setattr(records, "queries_used", stale)
    with pytest.raises(gate.Refused, match=r"cap reached \(2/2\)"):
        gate.begin_query(world.need.need_id, repo=world.repo, heldout=world.held)
    assert records.queries_used(world.need.need_id) == 2
    (ev,) = _refusals(records.KIND_QUERY_REFUSED, world.need.need_id)
    assert ev.payload["queries_used"] == 2 and ev.payload["query_cap"] == 2


def test_a_log_that_does_not_verify_refuses_both_gates_with_the_bad_row(world, monkeypatch):
    monkeypatch.setattr(records, "chain_ok", lambda: (False, 17))
    for fn in (gate.start_build, gate.begin_query):
        with pytest.raises(gate.Refused, match=r"does not verify \(first bad row 17\)") as caught:
            fn(world.need.need_id, repo=world.repo, heldout=world.held)
        assert "cannot be trusted" in caught.value.reason
    assert records.queries_used(world.need.need_id) == 0


# ------------------------------------------------------------------------------------------------ heldout: git

def test_git_returns_stripped_output_and_names_a_failure(world):
    assert heldout.git(world.repo, "rev-parse", "main") == run_git(world.repo, "rev-parse", "main")
    with pytest.raises(heldout.GitError) as caught:
        heldout.git(world.repo, "cat-file", "blob", "nothing-here")
    message = str(caught.value)
    assert message.startswith("git cat-file failed (128): fatal:")
    assert isinstance(caught.value, RuntimeError)


def test_a_git_error_keeps_the_first_five_hundred_characters_of_stderr(world):
    with pytest.raises(heldout.GitError) as caught:
        heldout.git(world.repo, "cat-file", "blob", "x" * 2000)
    prefix = "git cat-file failed (128): "
    assert str(caught.value).startswith(prefix) and len(str(caught.value)) == len(prefix) + 500


def test_git_output_keeps_bytes_that_are_not_utf8_and_runs_in_the_named_repo(world):
    (world.repo / "bin").write_bytes(b"a\xffb\n")
    run_git(world.repo, "add", "bin")
    run_git(world.repo, "commit", "-q", "-m", "bin")
    assert heldout.git(world.repo, "cat-file", "blob", "HEAD:bin") == "a\udcffb"
    other = make_repo(world.tmp / "other")
    assert heldout.git(other, "rev-parse", "--show-toplevel") == str(other.resolve())


def test_git_is_run_with_replace_objects_off_a_clean_environment_and_a_timeout(world, monkeypatch):
    seen = {}
    real = subprocess.run

    def spy(cmd, **kwargs):
        seen["cmd"], seen["kwargs"] = cmd, kwargs
        return real(cmd, **kwargs)

    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX", "GIT_REPLACE_REF_BASE"):
        monkeypatch.setenv(name, str(world.tmp / "elsewhere"))
    monkeypatch.setenv("GIT_NO_REPLACE_OBJECTS", "0")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "1")
    monkeypatch.setenv("KEEP_ME", "yes")
    monkeypatch.setattr(heldout.subprocess, "run", spy)
    assert heldout.git(world.repo, "rev-parse", "main")
    assert seen["cmd"][:4] == ["git", "--no-replace-objects", "-C", str(world.repo)]
    assert seen["cmd"][4:] == ["rev-parse", "main"]
    env = seen["kwargs"]["env"]
    assert not [k for k in env if k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                                        "GIT_COMMON_DIR", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
                                        "GIT_PREFIX", "GIT_REPLACE_REF_BASE")]
    assert env["LC_ALL"] == "C" and env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert env["KEEP_ME"] == "yes"
    assert seen["kwargs"]["timeout"] == 120 and seen["kwargs"]["capture_output"] is True
    assert seen["kwargs"]["check"] is False


def test_a_git_that_cannot_run_is_a_git_error_not_an_os_error(world, monkeypatch):
    monkeypatch.setenv("PATH", str(world.tmp / "no-bin"))
    with pytest.raises(heldout.GitError, match="git rev-parse could not run"):
        heldout.git(world.repo, "rev-parse", "main")


def test_a_git_that_times_out_is_a_git_error(world, monkeypatch):
    def slow(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 120)

    monkeypatch.setattr(heldout.subprocess, "run", slow)
    with pytest.raises(heldout.GitError, match="git show-ref could not run"):
        heldout.git(world.repo, "show-ref")


# ------------------------------------------------------------------------------------------------ heldout: hashing

def test_file_sha256_hashes_a_file_of_several_chunks(tmp_path):
    data = os.urandom((1 << 20) * 2 + 12345)
    (tmp_path / "big").write_bytes(data)
    assert heldout._file_sha256(str(tmp_path / "big")) == hashlib.sha256(data).hexdigest()


def test_files_are_read_in_chunks_of_one_mebibyte(tmp_path, monkeypatch):
    (tmp_path / "f").write_bytes(b"x" * 100)
    sizes = []
    real = os.read

    def spy(fd, n):
        sizes.append(n)
        return real(fd, n)

    monkeypatch.setattr(heldout.os, "read", spy)
    heldout._file_sha256(str(tmp_path / "f"))
    assert sizes[0] == 1 << 20 == heldout._CHUNK


def test_a_file_reached_through_a_link_or_that_is_not_a_regular_file_is_refused(tmp_path):
    (tmp_path / "real").write_text("x")
    os.symlink(tmp_path / "real", tmp_path / "link")
    with pytest.raises(heldout.HeldoutError, match="cannot read .*link"):
        heldout._file_sha256(str(tmp_path / "link"))
    (tmp_path / "dir").mkdir()
    with pytest.raises(heldout.HeldoutError, match=r"dir is not a regular file"):
        heldout._file_sha256(str(tmp_path / "dir"))
    with pytest.raises(heldout.HeldoutError, match="cannot read .*missing"):
        heldout._file_sha256(str(tmp_path / "missing"))


def test_a_second_name_for_a_file_is_refused_only_when_asked(tmp_path):
    (tmp_path / "a").write_text("same")
    os.link(tmp_path / "a", tmp_path / "b")
    digest = hashlib.sha256(b"same").hexdigest()
    assert heldout._file_sha256(str(tmp_path / "a")) == digest
    assert heldout._file_sha256(str(tmp_path / "a"), False) == digest
    with pytest.raises(heldout.HeldoutError, match=r"a has 2 names \(hard links\)"):
        heldout._file_sha256(str(tmp_path / "a"), True)
    (tmp_path / "solo").write_text("one")
    assert heldout._file_sha256(str(tmp_path / "solo"), True) == hashlib.sha256(b"one").hexdigest()


def test_manifest_lists_every_file_by_relative_path_sorted_by_bytes(tmp_path):
    files = {"b.txt": "1", "a/z.txt": "2", "a-b": "3", "a.b": "4", "a/b/c/deep.txt": "5", ".hidden/k": "6",
             "Z": "7", "é": "8", "ｱ": "9"}
    held = make_heldout(tmp_path / "h", files)
    got = heldout.manifest(held)
    order = sorted(files, key=lambda p: p.encode("utf-8"))
    assert [rel for rel, _ in got] == order
    assert got == [(rel, hashlib.sha256(files[rel].encode()).hexdigest()) for rel in order]
    assert [rel for rel, _ in got].index("a-b") < [rel for rel, _ in got].index("a.b") < \
           [rel for rel, _ in got].index("a/b/c/deep.txt") < [rel for rel, _ in got].index("a/z.txt")


def test_manifest_of_an_empty_folder_is_empty(tmp_path):
    (tmp_path / "e" / "sub").mkdir(parents=True)
    assert heldout.manifest(tmp_path / "e") == []


def test_manifest_refusals_say_what_is_wrong(tmp_path):
    with pytest.raises(heldout.HeldoutError, match=r"held-out folder .*nope cannot be read"):
        heldout.manifest(tmp_path / "nope")
    (tmp_path / "f").write_text("x")
    with pytest.raises(heldout.HeldoutError, match="is not a directory"):
        heldout.manifest(tmp_path / "f")
    held = make_heldout(tmp_path / "h")
    (held / "tasks" / "bad\nname").write_text("x")
    with pytest.raises(heldout.HeldoutError, match="a name with a newline"):
        heldout.manifest(held)
    (held / "tasks" / "bad\nname").unlink()
    os.symlink(held / "salt", held / "tasks" / "ln")
    with pytest.raises(heldout.HeldoutError, match=r"tasks/ln is a symlink"):
        heldout.manifest(held)
    (held / "tasks" / "ln").unlink()
    os.mkfifo(held / "tasks" / "pipe")
    with pytest.raises(heldout.HeldoutError, match=r"tasks/pipe is not a regular file or a folder"):
        heldout.manifest(held)


def test_manifest_refuses_a_folder_it_cannot_list(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root can list anything")
    held = make_heldout(tmp_path / "h")
    (held / "tasks").chmod(0)
    try:
        with pytest.raises(heldout.HeldoutError, match=r"cannot list .*tasks"):
            heldout.manifest(held)
    finally:
        (held / "tasks").chmod(0o700)


def test_manifest_passes_the_single_link_rule_down(tmp_path):
    held = make_heldout(tmp_path / "h")
    os.link(held / "salt", tmp_path / "second-name")
    assert len(heldout.manifest(held)) == 2
    assert len(heldout.manifest(held, single_link=False)) == 2
    with pytest.raises(heldout.HeldoutError, match="hard links"):
        heldout.manifest(held, single_link=True)


def test_manifest_takes_single_link_by_keyword_only(tmp_path):
    held = make_heldout(tmp_path / "h")
    with pytest.raises(TypeError):
        heldout.manifest(held, True)


def test_manifest_bytes_is_sha256sum_lines():
    entries = [("a/b", "ab" * 32), ("é", "cd" * 32)]
    assert heldout.manifest_bytes(entries) == ("ab" * 32 + "  a/b\n" + "cd" * 32 + "  é\n").encode()
    assert heldout.manifest_bytes([]) == b""


def test_folder_hash_is_the_hash_of_the_manifest_lines(tmp_path):
    held = make_heldout(tmp_path / "h", {"x/y": "1", "a": "2"})
    lines = "".join(f"{hashlib.sha256(t.encode()).hexdigest()}  {p}\n" for p, t in (("a", "2"), ("x/y", "1")))
    assert heldout.folder_hash(held) == hashlib.sha256(lines.encode()).hexdigest()
    os.link(held / "a", tmp_path / "other-name")
    assert heldout.folder_hash(held)  # the hash alone does not object to a second name


# ------------------------------------------------------------------------------------------------ heldout: refs

@pytest.mark.parametrize("base, full", [("main", "refs/heads/main"), ("agent/x/f03", "refs/heads/agent/x/f03"),
                                        ("refs/heads/side", "refs/heads/side"), ("refs/tags/v1", "refs/tags/v1")])
def test_base_refname(base, full):
    assert heldout.base_refname(base) == full


@pytest.mark.parametrize("bad", ["", " main", "main ", "-x", "--output=x", None, 5, "\nmain"])
def test_base_refname_refuses_what_is_not_a_ref_name(bad):
    with pytest.raises(heldout.HeldoutError, match="is not a ref name"):
        heldout.base_refname(bad)


def test_resolve_base_returns_the_commit_the_branch_points_at(world):
    commit = heldout.resolve_base(world.repo, "main")
    assert HEX40.fullmatch(commit) and commit == run_git(world.repo, "rev-parse", "main")
    run_git(world.repo, "checkout", "-q", "-b", "side")
    (world.repo / "n.txt").write_text("n")
    run_git(world.repo, "add", "n.txt")
    run_git(world.repo, "commit", "-q", "-m", "n")
    assert heldout.resolve_base(world.repo, "side") == run_git(world.repo, "rev-parse", "side") != commit
    assert heldout.resolve_base(world.repo, "refs/heads/main") == commit


def test_resolve_base_refusals(world):
    with pytest.raises(heldout.HeldoutError, match="is not a git repository"):
        heldout.resolve_base(world.tmp / "held", "main")
    with pytest.raises(heldout.HeldoutError, match="'a..b' is not a valid ref name"):
        heldout.resolve_base(world.repo, "a..b")
    with pytest.raises(heldout.HeldoutError, match="there is no ref refs/heads/nope"):
        heldout.resolve_base(world.repo, "nope")
    run_git(world.repo, "tag", "only-a-tag")
    with pytest.raises(heldout.HeldoutError, match="there is no ref refs/heads/only-a-tag"):
        heldout.resolve_base(world.repo, "only-a-tag")
    blob = run_git(world.repo, "rev-parse", "HEAD:app/core.py")
    (world.repo / ".git" / "refs" / "heads" / "blobby").write_text(blob + "\n")
    with pytest.raises(heldout.HeldoutError, match=r"'blobby' \(refs/heads/blobby\) does not name a commit"):
        heldout.resolve_base(world.repo, "blobby")


# ------------------------------------------------------------------------------------------------ heldout: commitment

def test_the_commitment_is_read_from_the_base_commit_and_lowercased(world):
    sha = "AB" * 32
    commit = commit_file(world.repo, json.dumps({"commitments": {"n1": {"source": "heldout-dir", "sha256": sha}}}))
    assert heldout.committed_sha256(world.repo, "n1", commit) == sha.lower()
    assert heldout.SOURCE == "heldout-dir" and heldout.COMMITMENTS_PATH == "build/HELDOUT_COMMITMENTS.json"


@pytest.mark.parametrize("text, message", [
    ("not json", "is not valid JSON"),
    ("[1, 2]", "no held-out commitment for n1"),
    ('{"commitments": [1]}', "no held-out commitment for n1"),
    ('{"commitments": "x"}', "no held-out commitment for n1"),
    ('{"nothing": 1}', "no held-out commitment for n1"),
    ('{"commitments": {"n2": {}}}', "no held-out commitment for n1"),
    ('{"commitments": {"n1": "text"}}', "is not a 'heldout-dir' commitment"),
    ('{"commitments": {"n1": null}}', "no held-out commitment for n1"),
    ('{"commitments": {"n1": {"sha256": "%s"}}}' % ("a" * 64), "is not a 'heldout-dir' commitment"),
    ('{"commitments": {"n1": {"source": "git", "sha256": "%s"}}}' % ("a" * 64), "is not a 'heldout-dir' commitment"),
    ('{"commitments": {"n1": {"source": "heldout-dir"}}}', "has no valid sha256"),
    ('{"commitments": {"n1": {"source": "heldout-dir", "sha256": 5}}}', "has no valid sha256"),
    ('{"commitments": {"n1": {"source": "heldout-dir", "sha256": "%s"}}}' % ("a" * 63), "has no valid sha256"),
    ('{"commitments": {"n1": {"source": "heldout-dir", "sha256": "%s"}}}' % ("a" * 65), "has no valid sha256"),
    ('{"commitments": {"n1": {"source": "heldout-dir", "sha256": "%s"}}}' % ("g" * 64), "has no valid sha256"),
    ('{"commitments": {"n1": {"source": "heldout-dir", "sha256": " %s"}}}' % ("a" * 64), "has no valid sha256"),
])
def test_a_commitment_that_is_missing_or_malformed_is_refused(world, text, message):
    commit = commit_file(world.repo, text)
    with pytest.raises(heldout.HeldoutError, match=message):
        heldout.committed_sha256(world.repo, "n1", commit)


def test_a_commitments_file_that_is_not_committed_is_refused(world):
    run_git(world.repo, "rm", "-q", COMMITMENTS)
    run_git(world.repo, "commit", "-q", "-m", "drop")
    with pytest.raises(heldout.HeldoutError, match="build/HELDOUT_COMMITMENTS.json is not committed on the base"):
        heldout.committed_sha256(world.repo, "n1", run_git(world.repo, "rev-parse", "HEAD"))


# ------------------------------------------------------------------------------------------------ heldout: worktrees

def test_worktrees_lists_the_checkout_every_linked_one_and_the_git_dir(world):
    run_git(world.repo, "worktree", "add", "-q", str(world.tmp / "wt"), "-b", "side")
    got = {p.resolve() for p in heldout.worktrees(world.repo)}
    assert got == {world.repo.resolve(), (world.tmp / "wt").resolve(), (world.repo / ".git").resolve()}
    assert all(isinstance(p, Path) for p in heldout.worktrees(world.repo))


def test_worktrees_leaves_out_one_that_is_gone(world):
    run_git(world.repo, "worktree", "add", "-q", str(world.tmp / "wt"), "-b", "side")
    import shutil
    shutil.rmtree(world.tmp / "wt")
    got = {p.resolve() for p in heldout.worktrees(world.repo)}
    assert got == {world.repo.resolve(), (world.repo / ".git").resolve()}


def test_worktrees_of_a_folder_that_is_no_repo_is_refused(world):
    with pytest.raises(heldout.HeldoutError, match="cannot list the worktrees of"):
        heldout.worktrees(world.tmp / "held")


def test_a_folder_reachable_from_a_worktree_is_named_as_such(world):
    inside = make_heldout(world.repo / "private")
    assert "is inside the worktree" in heldout.worktree_conflict(world.repo, inside.resolve())
    assert "is inside the worktree" in heldout.worktree_conflict(world.repo, world.repo.resolve())
    assert "is inside the worktree" in heldout.worktree_conflict(world.repo, (world.repo / ".git").resolve())
    run_git(world.repo, "worktree", "add", "-q", str(world.tmp / "wt"), "-b", "side")
    assert "wt" in heldout.worktree_conflict(world.repo, (world.tmp / "wt" / "deep").resolve() if
                                             (world.tmp / "wt" / "deep").mkdir() is None else None)


def test_a_folder_that_holds_a_worktree_is_named_as_such(world):
    msg = heldout.worktree_conflict(world.repo, world.tmp.resolve())
    assert msg.startswith(f"the held-out folder {world.tmp.resolve()} contains the worktree ")
    assert str(world.repo.resolve()) in msg or str(world.repo) in msg


def test_a_folder_clear_of_every_worktree_has_no_conflict(world):
    assert heldout.worktree_conflict(world.repo, world.held.resolve()) is None
    sibling = world.tmp / "repo-sibling"
    sibling.mkdir()
    assert heldout.worktree_conflict(world.repo, sibling.resolve()) is None


def test_a_repo_that_reports_no_worktree_is_refused(world, monkeypatch):
    monkeypatch.setattr(heldout, "worktrees", lambda repo: [])
    with pytest.raises(heldout.HeldoutError, match="reports no worktree"):
        heldout.worktree_conflict(world.repo, world.held.resolve())


def test_a_folder_that_no_longer_exists_has_no_identity():
    assert heldout._identity(Path("/nonexistent/f03")) is None
    st = os.stat("/")
    assert heldout._identity(Path("/")) == (st.st_dev, st.st_ino)
    assert heldout._chain(Path("/a/b")) == [Path("/a/b"), Path("/a"), Path("/")]


# ------------------------------------------------------------------------------------------------ heldout: open_heldout

def test_open_heldout_returns_where_it_is_its_hash_the_commit_and_the_file_count(world):
    opened = heldout.open_heldout(world.repo, world.need.need_id, world.held)
    assert opened == heldout.Opened(world.held.resolve(), heldout.folder_hash(world.held),
                                    run_git(world.repo, "rev-parse", "main"), 2)
    assert HEX40.fullmatch(opened.base_commit)
    with pytest.raises(dataclasses.FrozenInstanceError):
        opened.files = 3
    via_link = world.tmp / "held-link"
    os.symlink(world.held, via_link)
    assert heldout.open_heldout(str(world.repo), world.need.need_id, str(via_link), "main").folder == world.held.resolve()


def test_open_heldout_names_both_hashes_and_the_base_when_they_differ(world):
    (world.held / "salt").write_text("changed\n")
    with pytest.raises(heldout.HeldoutError) as caught:
        heldout.open_heldout(world.repo, world.need.need_id, world.held)
    message = str(caught.value)
    committed = heldout.committed_sha256(world.repo, world.need.need_id, run_git(world.repo, "rev-parse", "main"))
    now = heldout.folder_hash(world.held)
    assert f"hashes to {now}, not the {committed} committed on main " in message
    assert f"({run_git(world.repo, 'rev-parse', 'main')[:12]})" in message
    assert "it changed after the commitment, or the commitment changed" in message


def test_open_heldout_refusals(world):
    with pytest.raises(heldout.HeldoutError, match=r"held-out folder .*gone does not exist"):
        heldout.open_heldout(world.repo, world.need.need_id, world.tmp / "gone")
    (world.tmp / "empty").mkdir()
    with pytest.raises(heldout.HeldoutError, match=r"the held-out folder .*empty holds no file"):
        heldout.open_heldout(world.repo, world.need.need_id, world.tmp / "empty")
    os.link(world.held / "salt", world.tmp / "salt-too")
    with pytest.raises(heldout.HeldoutError, match="hard links"):
        heldout.open_heldout(world.repo, world.need.need_id, world.held)
    os.unlink(world.tmp / "salt-too")
    (world.held / "ln").symlink_to(world.held / "salt")
    with pytest.raises(heldout.HeldoutError, match="ln is a symlink"):
        heldout.open_heldout(world.repo, world.need.need_id, world.held)
    (world.held / "ln").unlink()
    inside = make_heldout(world.repo / "inside")
    with pytest.raises(heldout.HeldoutError, match="is inside the worktree"):
        heldout.open_heldout(world.repo, world.need.need_id, inside)
    with pytest.raises(heldout.HeldoutError, match="no held-out commitment for other"):
        heldout.open_heldout(world.repo, "other", world.held)
    with pytest.raises(heldout.HeldoutError, match="base ref 'nope'"):
        heldout.open_heldout(world.repo, world.need.need_id, world.held, "nope")


def test_open_heldout_checks_the_base_before_looking_at_the_folder(world):
    with pytest.raises(heldout.HeldoutError, match="base ref"):
        heldout.open_heldout(world.repo, world.need.need_id, world.tmp / "gone", "nope")
    with pytest.raises(heldout.HeldoutError, match="no held-out commitment for zzz"):
        heldout.open_heldout(world.repo, "zzz", world.tmp / "gone")


def test_open_heldout_base_defaults_to_main(world):
    run_git(world.repo, "checkout", "-q", "-b", "side")
    commit_commitment(world.repo, world.need.need_id, "f" * 64, branch="side")
    assert heldout.open_heldout(world.repo, world.need.need_id, world.held).sha256
    with pytest.raises(heldout.HeldoutError, match="hashes to"):
        heldout.open_heldout(world.repo, world.need.need_id, world.held, "side")


def test_a_need_already_over_its_cap_is_refused_before_its_folder_is_looked_at(world):
    for _ in range(3):  # a log that holds more charges than the cap allows
        events.emit(records.KIND_QUERY, {"need_id": world.need.need_id}, actor="needs")
    with pytest.raises(gate.Refused) as caught:
        gate.begin_query(world.need.need_id, repo=world.repo, heldout=world.tmp / "not-there")
    assert caught.value.reason == "held-out query cap reached (3/2)"
    (ev,) = _refusals(records.KIND_QUERY_REFUSED, world.need.need_id)
    assert ev.payload["queries_used"] == 3 and ev.payload["query_cap"] == 2


class _Recorder:
    """A stand-in for a stream that says whether it was flushed."""

    def __init__(self):
        self.text, self.flushes = "", 0

    def write(self, text):
        self.text += text
        return len(text)

    def flush(self):
        self.flushes += 1


def test_results_and_refusals_are_flushed_as_they_are_printed(monkeypatch, world):
    out, err = _Recorder(), _Recorder()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    assert cli.main(["list"]) == 0
    assert out.flushes >= 1 and out.text == json.dumps([world.need.as_dict(queries_used=0)], sort_keys=True) + "\n"
    out.flushes = 0
    assert cli.main(["heldout-hash", str(world.held)]) == 0
    assert out.flushes >= 1 and out.text.endswith(heldout.folder_hash(world.held) + "\n")
    assert cli.main(["show", "need-nope"]) == 1
    assert err.flushes >= 1 and err.text == "tanishi.needs: no need 'need-nope' is recorded\n"


@pytest.mark.parametrize("argv", [["add", "--criterion", "c"], ["build-start", "n", "--heldout", "h"],
                                  ["build-start", "n", "--repo", "r"], ["query", "n", "--heldout", "h", "--", "x"],
                                  ["query", "n", "--repo", "r", "--", "x"], ["show"], ["heldout-hash"],
                                  ["nonsense"]])
def test_a_missing_required_option_or_argument_is_a_usage_error(capfd, argv):
    status, out, err = run(capfd, *argv)
    assert status == 2 and out == "" and "usage:" in err
    assert records.all_needs() == []


def test_a_separator_after_a_command_that_is_not_query_is_not_a_scorer_command(capfd):
    status, _, err = run(capfd, "add", "--title", "t", "--criterion", "c", "--", "x")
    assert status == 2 and "unrecognized arguments" in err
    assert records.all_needs() == []


def test_the_command_word_is_matched_by_value_not_identity(capfd, world):
    word = "QUERY".lower()  # an equal string that is not the interned literal
    assert word == "query"
    status, _, err = run(capfd, word, world.need.need_id, "--repo", str(world.repo), "--heldout", str(world.held),
                         "--", sys.executable, "-c", "pass")
    assert status == 0 and "held-out query 1/2" in err


def test_the_scorer_command_starts_right_after_the_first_separator_whatever_the_options_before_it(capfd, world):
    word = "QUERY".lower()
    status, out, _ = run(capfd, word, world.need.need_id, f"--repo={world.repo}", f"--heldout={world.held}",
                         "--base=main", "--", sys.executable, "-c", "import sys; print(sys.argv[1:])", "a")
    assert status == 0 and out.strip().splitlines()[-1] == "['a']"
    status, out, _ = run(capfd, word, world.need.need_id, f"--repo={world.repo}", f"--heldout={world.held}",
                         "--", sys.executable, "-c", "import sys; print(sys.argv[1:])", "b")
    assert status == 0 and out.strip().splitlines()[-1] == "['b']"


def test_text_the_log_would_keep_as_given_is_accepted_even_when_it_looks_redacted():
    need = records.add("password=[REDACTED]", ["api_key=[REDACTED]"])
    assert need.title == "password=[REDACTED]" and need.criteria == ("api_key=[REDACTED]",)


def test_get_finds_a_need_by_its_id_whatever_order_the_ids_sort_in():
    events.emit(records.KIND_RECORDED, {**GOOD, "need_id": "need-z"}, actor="needs")
    events.emit(records.KIND_RECORDED, {**GOOD, "need_id": "need-a"}, actor="needs")
    assert records.get("need-a").need_id == "need-a"
    assert records.get("need-m") is None
    assert records.get("need-z").need_id == "need-z"


def test_a_log_that_holds_more_charges_than_the_cap_charges_no_more():
    need = records.add("t", ["c"], 2)
    for _ in range(3):
        events.emit(records.KIND_QUERY, {"need_id": need.need_id}, actor="needs")
    with pytest.raises(records.QueryCapReached) as caught:
        records.charge_query(need)
    assert (caught.value.used, caught.value.cap) == (3, 2)
    assert str(caught.value) == "held-out query cap reached (3/2)"
    assert records.queries_used(need.need_id) == 3


def test_the_charge_lock_path_follows_the_database_path_and_its_folder_is_made(tmp_path, monkeypatch):
    db = tmp_path / "a" / "b" / "zz.db"
    monkeypatch.setattr(records, "resolve_path", lambda: str(db))
    assert records._lock_path() == Path(str(db) + ".needs.lock")
    with records._charge_lock():
        assert (tmp_path / "a" / "b").is_dir()
    assert Path(str(db) + ".needs.lock").exists()
    monkeypatch.setattr(records, "resolve_path", lambda: "zz/relative.db")
    assert records._lock_path() == Path("zz/relative.db.needs.lock")


# ------------------------------------------------------------------------------------------------ heldout: harder corners

def _lying_show_ref(monkeypatch, output):
    real = heldout.git

    def fake(repo, *args):
        return output if args[0] == "show-ref" else real(repo, *args)

    monkeypatch.setattr(heldout, "git", fake)


@pytest.mark.parametrize("what", ["nothing", "one field", "three fields", "other ref above", "other ref below",
                                  "not a hash", "short hash", "upper case hash"])
def test_a_ref_listing_that_is_not_one_hash_and_the_exact_ref_is_refused(world, monkeypatch, what):
    sha = run_git(world.repo, "rev-parse", "main")
    full = "refs/heads/main"
    output = {"nothing": "", "one field": sha, "three fields": f"{sha} {full} extra",
              "other ref above": f"{sha} refs/heads/zzz", "other ref below": f"{sha} refs/heads/aaa",
              "not a hash": f"{'x' * 40} {full}", "short hash": f"{sha[:39]} {full}",
              "upper case hash": f"{sha.upper()} {full}"}[what]
    _lying_show_ref(monkeypatch, output)
    with pytest.raises(heldout.HeldoutError, match=r"does not resolve to one object"):
        heldout.resolve_base(world.repo, "main")


def test_the_commit_returned_is_the_one_the_listing_names_not_the_ref(world, monkeypatch):
    first = run_git(world.repo, "rev-parse", "main")
    (world.repo / "more.txt").write_text("m")
    run_git(world.repo, "add", "more.txt")
    run_git(world.repo, "commit", "-q", "-m", "more")
    assert run_git(world.repo, "rev-parse", "main") != first
    _lying_show_ref(monkeypatch, f"{first} refs/heads/main")
    assert heldout.resolve_base(world.repo, "main") == first


def test_a_sixty_four_digit_object_name_passes_the_shape_check(world, monkeypatch):
    _lying_show_ref(monkeypatch, f"{'a' * 64} refs/heads/main")
    with pytest.raises(heldout.HeldoutError, match="does not name a commit"):
        heldout.resolve_base(world.repo, "main")


def test_a_string_subclass_is_a_fine_base_name():
    class Name(str):
        pass

    assert heldout.base_refname(Name("main")) == "refs/heads/main"


def test_worktrees_still_answers_when_the_git_dir_cannot_be_named(world, monkeypatch):
    real = heldout.git

    def fake(repo, *args):
        if "--git-common-dir" in args:
            raise heldout.GitError("no common dir")
        return real(repo, *args)

    monkeypatch.setattr(heldout, "git", fake)
    assert {p.resolve() for p in heldout.worktrees(world.repo)} == {world.repo.resolve()}


def test_a_signalled_git_is_a_failure(world, monkeypatch):
    monkeypatch.setattr(heldout.subprocess, "run",
                        lambda cmd, **k: SimpleNamespace(returncode=-9, stdout=b"fine", stderr=b"killed"))
    with pytest.raises(heldout.GitError, match=r"git rev-parse failed \(-9\): killed"):
        heldout.git(world.repo, "rev-parse", "main")


@pytest.mark.parametrize("actual_is_above", [True, False])
def test_a_hash_that_differs_in_either_direction_is_refused(world, actual_is_above):
    actual = heldout.folder_hash(world.held)
    committed = "f" * 64 if actual_is_above is False else "0" * 64
    assert (actual > committed) is actual_is_above
    commit_commitment(world.repo, world.need.need_id, committed)
    with pytest.raises(heldout.HeldoutError, match="hashes to"):
        heldout.open_heldout(world.repo, world.need.need_id, world.held)


def test_a_file_with_no_name_left_is_not_a_file_with_one_name(tmp_path, monkeypatch):
    (tmp_path / "f").write_text("x")
    real = os.fstat

    def fake(fd):
        st = real(fd)  # D60: every real field, with only st_nlink overridden (Linux also reads st_size)
        return SimpleNamespace(**{**{k: getattr(st, k) for k in dir(st) if k.startswith("st_")}, "st_nlink": 0})

    monkeypatch.setattr(heldout.os, "fstat", fake)
    with pytest.raises(heldout.HeldoutError, match=r"has 0 names"):
        heldout._file_sha256(str(tmp_path / "f"), True)
    assert heldout._file_sha256(str(tmp_path / "f"), False) == hashlib.sha256(b"x").hexdigest()


@pytest.mark.parametrize("rdonly, nofollow, nonblock", [(3, 2, 4), (1, 2, 2), (0, 0x100, 4)])
def test_the_open_flags_are_the_read_flag_with_the_no_follow_and_non_blocking_flags(tmp_path, monkeypatch,
                                                                                    rdonly, nofollow, nonblock):
    (tmp_path / "f").write_text("x")
    real = os.open
    seen = []

    def fake(path, flags, *a, **k):
        seen.append(flags)
        return real(path, 0)

    monkeypatch.setattr(heldout.os, "O_RDONLY", rdonly)
    monkeypatch.setattr(heldout.os, "O_NOFOLLOW", nofollow, raising=False)
    monkeypatch.setattr(heldout.os, "O_NONBLOCK", nonblock, raising=False)
    monkeypatch.setattr(heldout.os, "open", fake)
    heldout._file_sha256(str(tmp_path / "f"))
    assert seen == [rdonly | nofollow | nonblock]


def test_a_system_without_the_extra_open_flags_still_reads_files(tmp_path, monkeypatch):
    (tmp_path / "f").write_text("x")
    real = os.open
    seen = []

    def fake(path, flags, *a, **k):
        seen.append(flags)
        return real(path, flags)

    monkeypatch.delattr(heldout.os, "O_NOFOLLOW")
    monkeypatch.delattr(heldout.os, "O_NONBLOCK")
    monkeypatch.setattr(heldout.os, "open", fake)
    assert heldout._file_sha256(str(tmp_path / "f")) == hashlib.sha256(b"x").hexdigest()
    assert seen == [0]


def test_an_os_error_without_a_message_text_is_still_reported(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise OSError("plain failure")

    monkeypatch.setattr(heldout.os, "open", boom)
    with pytest.raises(heldout.HeldoutError) as caught:
        heldout._file_sha256(str(tmp_path / "f"))
    assert str(caught.value) == f"cannot read {tmp_path / 'f'}: plain failure"
    monkeypatch.undo()
    monkeypatch.setattr(heldout.os, "stat", boom)
    with pytest.raises(heldout.HeldoutError) as caught:
        heldout.manifest(tmp_path)
    assert str(caught.value) == f"held-out folder {tmp_path} cannot be read: plain failure"
    monkeypatch.undo()
    monkeypatch.setattr(heldout.os, "scandir", boom)
    with pytest.raises(heldout.HeldoutError) as caught:
        heldout.manifest(tmp_path)
    assert str(caught.value) == f"cannot list {tmp_path}: plain failure"


def test_os_errors_are_reported_with_the_system_text(tmp_path):
    with pytest.raises(heldout.HeldoutError) as caught:
        heldout._file_sha256(str(tmp_path / "missing"))
    assert str(caught.value) == f"cannot read {tmp_path / 'missing'}: No such file or directory"
    with pytest.raises(heldout.HeldoutError) as caught:
        heldout.manifest(tmp_path / "missing")
    assert str(caught.value) == f"held-out folder {tmp_path / 'missing'} cannot be read: No such file or directory"


def test_names_are_ordered_by_their_bytes_not_by_their_characters(tmp_path, monkeypatch):
    real_a, real_b = tmp_path / "a", tmp_path / "b"
    real_a.write_text("A")
    real_b.write_text("B")

    class Entry:
        def __init__(self, name, path):
            self.name, self.path = name, str(path)

        def is_symlink(self):
            return False

        def stat(self, follow_symlinks=True):
            return os.stat(self.path, follow_symlinks=follow_symlinks)

    # The name whose bytes are 0x80 (a lone surrogate as text) sorts before "é" (0xc3 0xa9) by bytes and after it
    # by character.
    entries = [Entry("é", real_a), Entry("\udc80", real_b)]

    class Scan:
        def __enter__(self):
            return iter(entries)

        def __exit__(self, *exc):
            return False

    folder = tmp_path / "folder"
    folder.mkdir()
    real_scandir = os.scandir
    monkeypatch.setattr(heldout.os, "scandir", lambda p: Scan() if str(p) == str(folder) else real_scandir(p))
    assert [rel for rel, _ in heldout.manifest(folder)] == ["\udc80", "é"]


def test_a_folder_next_to_a_worktree_is_clear_whatever_the_inode_numbers(world, monkeypatch):
    numbers = {}
    folder = world.held.resolve()

    def identity(path):
        key = Path(path)
        if key == folder:
            return (1, 50)
        return (1, numbers.setdefault(key, 100 + len(numbers)))

    monkeypatch.setattr(heldout, "_identity", identity)
    assert heldout.worktree_conflict(world.repo, folder) is None
    numbers.clear()

    def identity_low(path):
        key = Path(path)
        if key == folder:
            return (1, 5000)
        return (1, numbers.setdefault(key, 100 + len(numbers)))

    monkeypatch.setattr(heldout, "_identity", identity_low)
    assert heldout.worktree_conflict(world.repo, folder) is None


# ---- fast tests that run each annotated function (no git, no child process)

def test_the_gate_functions_refuse_an_unknown_need_by_keyword_and_a_positional_call_by_type():
    for fn in (gate.start_build, gate.begin_query):
        with pytest.raises(TypeError):
            fn("need-none", "r", "h")
        with pytest.raises(TypeError):
            fn("need-none", "r", heldout="h")
        with pytest.raises(gate.Refused, match="no need 'need-none' is recorded"):
            fn("need-none", repo="r", heldout="h", base="main")


def test_manifest_runs_on_an_empty_folder_and_takes_its_option_by_keyword(tmp_path):
    assert heldout.manifest(tmp_path) == [] and heldout.manifest(tmp_path, single_link=True) == []
    with pytest.raises(TypeError):
        heldout.manifest(tmp_path, True)


def test_a_repo_with_no_worktree_and_a_plain_folder_are_refused_fast(tmp_path, monkeypatch):
    monkeypatch.setattr(heldout, "worktrees", lambda repo: [])
    with pytest.raises(heldout.HeldoutError, match="reports no worktree"):
        heldout.worktree_conflict(tmp_path, tmp_path)
    assert heldout._identity(tmp_path) == (tmp_path.stat().st_dev, tmp_path.stat().st_ino)
    with pytest.raises(heldout.HeldoutError):
        heldout.open_heldout(tmp_path / "no-repo", "n", tmp_path)


@pytest.fixture
def fast_gate(tmp_path, monkeypatch):
    """open_heldout with the git-reading parts stood in for, so the folder checks can be tested without git."""
    monkeypatch.setattr(heldout, "resolve_base", lambda repo, base: "c" * 40)
    monkeypatch.setattr(heldout, "worktree_conflict", lambda repo, folder: None)
    held = make_heldout(tmp_path / "held")
    sha = heldout.folder_hash(held)
    monkeypatch.setattr(heldout, "committed_sha256", lambda repo, need, commit: sha)
    return held, sha


def test_open_heldout_returns_the_resolved_folder_the_hash_and_the_count_fast(tmp_path, fast_gate):
    held, sha = fast_gate
    link = tmp_path / "link"
    link.symlink_to(held)
    opened = heldout.open_heldout(tmp_path, "n", link)
    assert opened == heldout.Opened(held.resolve(), sha, "c" * 40, 2)


def test_open_heldout_refuses_a_folder_that_is_not_there_fast(tmp_path, fast_gate):
    with pytest.raises(heldout.HeldoutError) as caught:
        heldout.open_heldout(tmp_path, "n", tmp_path / "gone")
    assert str(caught.value) == f"held-out folder {tmp_path / 'gone'} does not exist"


def test_open_heldout_refuses_a_second_name_for_a_held_out_file_fast(tmp_path, fast_gate):
    held, _ = fast_gate
    os.link(held / "salt", tmp_path / "salt-too")
    with pytest.raises(heldout.HeldoutError, match="hard links"):
        heldout.open_heldout(tmp_path, "n", held)


def test_open_heldout_refuses_an_empty_folder_and_a_changed_one_fast(tmp_path, fast_gate, monkeypatch):
    held, _sha = fast_gate
    (tmp_path / "empty").mkdir()
    with pytest.raises(heldout.HeldoutError, match="holds no file"):
        heldout.open_heldout(tmp_path, "n", tmp_path / "empty")
    for committed in ("0" * 64, "f" * 64):
        monkeypatch.setattr(heldout, "committed_sha256", lambda repo, need, commit, c=committed: c)
        with pytest.raises(heldout.HeldoutError, match=f"not the {committed} committed on main \\(cccccccccccc\\)"):
            heldout.open_heldout(tmp_path, "n", held)


def test_the_loop_runner_checks_what_it_is_given_before_it_touches_git(tmp_path):
    def f(*a, **k):
        return 0

    args = {"analyst": f, "proposer": f, "unit_tests": f, "regression": f, "scorer": f, "sealed": f,
            "practice_tasks": ["p"], "frontier_tasks": ["f"], "seeds": [1, 2, 3, 4, 5], "confirm_seeds": [11, 12, 13, 14, 15]}
    with pytest.raises(TypeError, match="need must be a tanishi.needs.gate.HeldoutBinding or None"):
        tanishi.loop.runner.LoopRunner(repo=tmp_path, need="n", **args)
    with pytest.raises(TypeError, match="workspace_factory must be callable or None"):
        tanishi.loop.runner.LoopRunner(repo=tmp_path, workspace_factory=5, **args)
    with pytest.raises(ValueError, match="is not a git repository with a commit"):
        tanishi.loop.runner.LoopRunner(repo=tmp_path, need=gate.HeldoutBinding("n", "h"), **args)


def test_the_entries_of_a_folder_are_read_without_following_links(tmp_path, monkeypatch):
    (tmp_path / "f").write_text("x")
    seen = []

    class Entry:
        name, path = "f", str(tmp_path / "f")

        def is_symlink(self):
            return False

        def stat(self, follow_symlinks=True):
            seen.append(follow_symlinks)
            return os.stat(self.path)

    class Scan:
        def __enter__(self):
            return iter([Entry()])

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(heldout.os, "scandir", lambda p: Scan())
    assert [rel for rel, _ in heldout.manifest(tmp_path)] == ["f"]
    assert seen == [False]
