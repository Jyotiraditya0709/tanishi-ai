"""F17 rule 3: the pure helpers of tanishi.missions.hands, asserted on what they return and refuse."""
import json
import os
import typing

import pytest

from tanishi.browser import origins as origin_rules
from tanishi.missions import hands
from tanishi.tools.registry import ToolFailure

# ---------------------------------------------------------------- origins_in, workspace


def test_origins_in_lists_each_origin_once_in_order():
    text = ("see http://127.0.0.1:8080/a, and https://Example.COM/x. then http://127.0.0.1:8080/b and "
            "ftp://nope.test/x or file:///etc/passwd")
    assert hands.origins_in(text) == ["http://127.0.0.1:8080", "https://example.com:443"]


@pytest.mark.parametrize("tail", [",", ";", ":", "."])
def test_origins_in_drops_trailing_punctuation(tail):
    assert hands.origins_in(f"go to http://127.0.0.1:5000{tail}") == ["http://127.0.0.1:5000"]


def test_origins_in_stops_at_brackets_and_quotes_and_handles_empty():
    assert hands.origins_in("(http://a.test:81/x) [http://b.test:82/y] \"http://c.test:83\" 'http://d.test:84'") == [
        "http://a.test:81", "http://b.test:82", "http://c.test:83", "http://d.test:84"]
    assert hands.origins_in("") == []
    assert hands.origins_in(None) == []
    assert hands.origins_in("HTTP://UP.test/x") == ["http://up.test:80"]
    assert hands.origins_in("http://x.test:1/a http://x.test:2/a http://x.test:1/b") == ["http://x.test:1", "http://x.test:2"]


def test_origins_in_ignores_a_url_with_credentials():
    assert hands.origins_in("http://user:pw@a.test:81/x http://b.test:82/") == ["http://b.test:82"]


def test_workspace_reads_the_environment(monkeypatch, tmp_path):
    monkeypatch.delenv(hands.ENV_WORKSPACE, raising=False)
    assert hands.workspace() is None
    monkeypatch.setenv(hands.ENV_WORKSPACE, "   ")
    assert hands.workspace() is None
    monkeypatch.setenv(hands.ENV_WORKSPACE, f" {tmp_path}/a/../w ")
    assert hands.workspace() == (tmp_path / "w").resolve()
    monkeypatch.setenv(hands.ENV_WORKSPACE, "~/ws-under-home")
    assert hands.workspace() == (tmp_path.parent.parent / "ws-under-home").resolve() or hands.workspace().name == "ws-under-home"
    assert "~" not in str(hands.workspace())
    assert hands.ENV_WORKSPACE == "TANISHI_WORKSPACE"


# ---------------------------------------------------------------- _inside_workspace


@pytest.fixture
def ws(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setenv(hands.ENV_WORKSPACE, str(root))
    return root.resolve()


def test_inside_workspace_resolves_relative_and_absolute_inside(ws):
    assert hands._inside_workspace("a.txt") == ws / "a.txt"
    assert hands._inside_workspace("  a.txt  ") == ws / "a.txt"
    assert hands._inside_workspace("d/e/../f.json") == ws / "d" / "f.json"
    assert hands._inside_workspace(str(ws / "x" / "y")) == ws / "x" / "y"


def test_inside_workspace_refuses_everything_else(ws, tmp_path, monkeypatch):
    for bad in ("../x", "/etc/passwd", str(tmp_path / "other" / "f"), str(tmp_path / "ws2" / "f"), "~/x", "a/../../x"):
        with pytest.raises(ValueError, match="is outside the workspace") as e:
            hands._inside_workspace(bad)
        assert repr(bad) in str(e.value)
    for bad in (".", str(ws), "d/.."):
        with pytest.raises(ValueError, match="names the workspace itself"):
            hands._inside_workspace(bad)
    for bad in ("", "   ", "a\x00b", None, 5, b"a"):
        with pytest.raises(ValueError, match="path must be a non-empty string"):
            hands._inside_workspace(bad)
    monkeypatch.delenv(hands.ENV_WORKSPACE)
    with pytest.raises(ValueError, match="TANISHI_WORKSPACE is not set"):
        hands._inside_workspace("a")


def test_inside_workspace_refuses_a_symlink_out(ws, tmp_path):
    out = tmp_path / "outside"
    out.mkdir()
    (ws / "link").symlink_to(out)
    with pytest.raises(ValueError, match="outside the workspace"):
        hands._inside_workspace("link/f.txt")


# ---------------------------------------------------------------- _canonical, _allowed


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8080/x", "http://127.0.0.1:8080", "http://example.com/x", "http://example.com:80/x",
    "https://a.test:443/y?q=1", "http://[::1]:8080/x", "http://[::1]/x", "http://127.0.0.1:0/x", "HTTP://example.com/x",
])
def test_canonical_accepts_the_one_spelling(url):
    assert hands._canonical(url) is True


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:08080/x",        # padded port: a parser reads 8080, a rule sees another string
    "http://127.0.0.1:/x",             # empty port
    " http://127.0.0.1:8080/x", "http://127.0.0.1:8080/x ", "http://example.com/x\n",
    "http://EXAMPLE.com/x", "http://Example.com:81/x",
    "http://example.com./x",
    "http://user:pw@example.com/x", "http://user@example.com/x",
    "http://example.com\\@evil.test/x", "http://exämple.com/x", "http://example.com/é",
    "ftp://example.com/x", "file:///etc/passwd", "not a url", "", "data:text/plain,hi",
    "http://[::1]:08080/x", "http://[::1]:/x", "http://[::1]\\/x",
])
def test_canonical_refuses_any_other_spelling(url):
    assert hands._canonical(url) is False


def test_canonical_refuses_a_non_string():
    assert hands._canonical(None) is False
    assert hands._canonical(5) is False


def test_allowed_needs_the_origin_and_the_canonical_spelling():
    allowed = origin_rules.normalize(["http://127.0.0.1:8080"])
    assert hands._allowed("http://127.0.0.1:8080/x", allowed) is True
    assert hands._allowed("http://127.0.0.1:08080/x", allowed) is False  # same origin to a parser, not canonical
    assert hands._allowed("http://127.0.0.1:8081/x", allowed) is False
    assert hands._allowed("http://localhost:8080/x", allowed) is False
    assert hands._allowed(None, allowed) is False
    assert hands._allowed(["http://127.0.0.1:8080/x"], allowed) is False
    assert hands._allowed("http://127.0.0.1:8080/x", frozenset()) is False


# ---------------------------------------------------------------- _norm, _fit


@pytest.mark.parametrize("value,want", [
    (True, "true"), (False, "false"), (1, "1.0"), (0, "0.0"), (2.5, "2.5"), (" Abc ", "abc"), ("1.50", "1.5"),
    (" 7 ", "7.0"), ("1e2", "100.0"), ("Straße", "strasse"), (None, "none"), ("", ""), ("T1", "t1"),
    ("-3", "-3.0"), (3, "3.0"),
])
def test_norm(value, want):
    assert hands._norm(value) == want


def test_norm_keeps_a_bool_apart_from_a_number():
    assert hands._norm(True) != hands._norm(1)
    assert hands._norm("true") == hands._norm(True)
    assert hands._norm(7) == hands._norm("7.0") == hands._norm(" 7 ")


def test_fit_leaves_a_small_reply_alone_and_sorted():
    out = {"b": 1, "a": "é"}
    assert hands._fit(dict(out)) == '{"a": "é", "b": 1}'
    small = {"text": "x" * 3500}
    text = hands._fit(dict(small))
    assert json.loads(text) == small


def test_fit_exactly_at_the_budget_is_not_clipped():
    base = len(json.dumps({"text": ""}))
    out = {"text": "x" * (hands.OUTPUT_BUDGET - base)}
    assert len(json.dumps(out)) == hands.OUTPUT_BUDGET
    assert json.loads(hands._fit(dict(out))) == out
    out2 = {"text": "x" * (hands.OUTPUT_BUDGET - base + 1)}
    got = json.loads(hands._fit(dict(out2)))
    assert got["clipped"] is True and got["text"].endswith(" ...[clipped]")


def test_fit_clips_the_long_text_first_by_an_exact_amount():
    got = json.loads(hands._fit({"text": "x" * 5000}))
    assert got == {"text": "x" * 3548 + " ...[clipped]", "clipped": True}
    got = json.loads(hands._fit({"body": "y" * 5000, "status": 200}))
    assert got["body"] == "y" * (5000 - (5000 + len(json.dumps({"body": "", "status": 200})) - 3600) - 40) + " ...[clipped]"
    assert got["clipped"] is True and got["status"] == 200


def test_fit_clips_text_before_body_and_leaves_a_short_field_alone():
    got = json.loads(hands._fit({"text": "t" * 4000, "body": "b" * 100}))
    assert got["body"] == "b" * 100 and got["text"].endswith(" ...[clipped]")
    got = json.loads(hands._fit({"text": "t" * 4000, "body": "b" * 1000}))
    assert got["body"] == "b" * 1000 and got["text"].endswith(" ...[clipped]")
    got = json.loads(hands._fit({"text": "t" * 150, "body": "b" * 4000}))
    assert got["text"] == "t" * 150 and got["body"].endswith(" ...[clipped]")
    got = json.loads(hands._fit({"text": "t" * 200, "body": "b" * 4000}))  # 200 is not long: body is clipped
    assert got["text"] == "t" * 200 and got["body"].endswith(" ...[clipped]")


def test_fit_never_cuts_a_text_below_200_characters():
    text = hands._fit({"text": "t" * 1000, "other": "o" * 3700})
    assert len(text) == 3600
    assert text.startswith('{"clipped": true, "other": "ooo')
    text = hands._fit({"text": "t" * 1000, "other": "o" * 2700})  # room for more than 200
    got = json.loads(text)
    assert got["text"].startswith("t" * 200) and got["text"].endswith(" ...[clipped]") and got["clipped"] is True
    assert len(got["text"]) == 1000 - (1000 + 2700 + len('{"other": "", "text": ""}') - 3600) - 40 + 13


def test_fit_halves_a_list_when_no_text_can_be_cut():
    out = {"links": [["a", "http://x/" + str(i)] for i in range(300)]}
    got = json.loads(hands._fit(dict(out)))
    assert got["clipped"] is True
    assert got["links"] == out["links"][:len(got["links"])]
    assert len(got["links"]) in (150, 75)
    assert len(json.dumps(got, ensure_ascii=False, sort_keys=True)) <= 3600


def test_fit_halves_the_first_long_list_only_one_at_a_time():
    a = [{"i": i, "pad": "p" * 40} for i in range(80)]
    b = [{"i": i} for i in range(10)]
    got = json.loads(hands._fit({"links": a, "forms": b}))
    assert got["forms"] == b
    assert len(got["links"]) == 40


def test_fit_keeps_one_element_of_a_list_of_two_and_leaves_a_single_one():
    big = {"k": "z" * 2000}
    got = json.loads(hands._fit({"records": [big, big, big]}))
    assert len(got["records"]) == 1
    one = hands._fit({"links": [{"k": "z" * 5000}]})
    assert len(one) == 3600
    two = json.loads(hands._fit({"links": [{"k": "a" * 1900}, {"k": "b" * 1900}]}))
    assert two["links"] == [{"k": "a" * 1900}] and two["clipped"] is True
    five = json.loads(hands._fit({"forms": [{"k": "q" * 1000} for _ in range(5)]}))
    assert len(five["forms"]) == 2


def test_fit_turns_a_big_json_value_into_clipped_text():
    got = json.loads(hands._fit({"json": {"a": "x" * 5000}, "status": 200}))
    assert got["json"] == json.dumps({"a": "x" * 5000})[:1500] + " ...[clipped]"
    assert got["status"] == 200
    lst = json.loads(hands._fit({"json": [{"k": "x" * 6000}]}))  # one-element list: cannot be halved
    assert lst["json"].endswith(" ...[clipped]") and len(lst["json"]) == 1500 + 13


def test_fit_halves_a_json_list_before_turning_it_into_text():
    got = json.loads(hands._fit({"json": [{"k": "x" * 800} for _ in range(8)]}))
    assert isinstance(got["json"], list) and 1 <= len(got["json"]) < 8 and got["clipped"] is True


def test_fit_cuts_what_it_cannot_shrink_at_the_budget():
    text = hands._fit({"other": "x" * 5000})
    assert len(text) == 3600
    assert text.startswith('{"other": "xxx')
    assert len(hands._fit({"n": ["x" * 5000]})) == 3600


def _is_json(text):
    try:
        json.loads(text)
        return True
    except ValueError:
        return False


def test_fit_halves_a_list_twelve_times_and_no_more():
    # 4M short items fit after exactly twelve halvings; 5M are still too long then and are cut hard
    fits = hands._fit({"records": [0] * 4_000_000})
    assert _is_json(fits) and len(fits) <= 3600
    assert json.loads(fits)["clipped"] is True and len(json.loads(fits)["records"]) == 976
    cut = hands._fit({"records": [0] * 5_000_000})
    assert len(cut) == 3600 and not _is_json(cut)


# ---------------------------------------------------------------- the memo


def test_safe_names():
    assert hands._safe("abc-DEF_123") == "abc-DEF_123"
    assert hands._safe("a/b c.d") == "a_b_c_d"
    assert hands._safe("") == "none"
    assert hands._safe(None) == "None"
    assert hands._safe("x" * 100) == "x" * 80
    assert hands._safe("é") == "_"
    assert hands._safe("\n") == "_"


def test_memo_round_trip_is_private_and_durable(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    assert hands._memo_get("k1") is None
    hands._memo_put("k1", {"before": 2, "text": "é"})
    d = tmp_path / "home" / "missions" / "hands"
    assert hands._memo_dir() == d
    assert (d.stat().st_mode & 0o777) == 0o700
    f = d / "k1.json"
    assert (f.stat().st_mode & 0o777) == 0o600
    assert json.loads(f.read_text(encoding="utf-8")) == {"before": 2, "text": "é"}
    assert hands._memo_get("k1") == {"before": 2, "text": "é"}
    assert not list(d.glob("*.tmp"))
    hands._memo_put("k1", {"before": 3})
    assert hands._memo_get("k1") == {"before": 3}
    assert hands._memo_get("k/1") is None
    hands._memo_put("k/1", {"x": 1})
    assert (d / "k_1.json").exists() and hands._memo_get("k/1") == {"x": 1}


def test_memo_get_treats_a_broken_file_as_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    hands._memo_put("k", {"a": 1})
    (hands._memo_dir() / "k.json").write_text("{not json", encoding="utf-8")
    assert hands._memo_get("k") is None
    (hands._memo_dir() / "bad.json").write_bytes(b"\xff\xfe")
    assert hands._memo_get("bad") is None


def test_memo_put_is_fsynced(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    synced = []
    real = os.fsync
    monkeypatch.setattr(hands.os, "fsync", lambda fd: (synced.append(fd), real(fd))[1])
    hands._memo_put("k", {"a": 1})
    assert len(synced) == 2  # the file, then its directory


# ---------------------------------------------------------------- records, matches, lookup queries


def test_records_from_a_list_or_the_lists_in_an_object():
    assert hands._records([{"a": 1}, 3, "x", {"b": 2}, None]) == [{"a": 1}, {"b": 2}]
    assert hands._records({"orders": [{"a": 1}, 5], "n": 2}) == [{"a": 1}]
    assert hands._records({"a": [{"x": 1}], "b": [{"y": 2}, 3], "c": {"z": 1}}) == [{"x": 1}, {"y": 2}]
    assert hands._records({"a": 1, "b": {"c": [{"k": 1}]}}) == []
    assert hands._records({"a": [1, 2]}) == []
    assert hands._records({}) == []
    assert hands._records("text") == []
    assert hands._records(5) == []
    assert hands._records(None) == []
    assert hands._records([]) == []


def test_matches_compares_every_shared_field_normalised():
    rec = {"a": 1, "b": "X", "extra": "e"}
    assert hands._matches(rec, {"a": "1.0", "b": "x"}) is True
    assert hands._matches(rec, {"a": 1, "b": "x", "c": 9}) is True  # a field the record lacks is not compared
    assert hands._matches(rec, {"a": 2, "b": "x"}) is False
    assert hands._matches(rec, {"a": 1, "b": "y"}) is False
    assert hands._matches(rec, {"c": 9}) is False  # nothing compared
    assert hands._matches(rec, {}) is False
    assert hands._matches({}, {"a": 1}) is False
    assert hands._matches({"a": 1}, {"a": 1}) is True


def test_matches_reads_fields_one_level_down_without_overriding():
    assert hands._matches({"order": {"ref": "R1", "n": 2}}, {"ref": "R1", "n": 2}) is True
    assert hands._matches({"order": {"ref": "R1"}}, {"ref": "R2"}) is False
    rec = {"ref": "A", "order": {"ref": "B", "n": 1}}
    assert hands._matches(rec, {"ref": "A"}) is True
    assert hands._matches(rec, {"ref": "B"}) is False
    assert hands._matches(rec, {"n": 1}) is True
    assert hands._matches({"o": {"p": {"q": 1}}}, {"q": 1}) is False
    assert hands._matches({"o": 5, "a": 1}, {"a": 1}) is True


def test_matches_compares_lists_and_objects_structurally():
    assert hands._matches({"items": [1, 2]}, {"items": [1, 2]}) is True
    assert hands._matches({"items": [1, 2]}, {"items": [2, 1]}) is False
    assert hands._matches({"items": "x"}, {"items": ["x"]}) is False
    assert hands._matches({"d": {"b": 1, "a": 2}}, {"d": {"a": 2, "b": 1}}) is True
    assert hands._matches({"d": {"a": 2}}, {"d": {"a": 3}}) is False
    assert hands._matches({"d": {"a": 2}, "n": 1}, {"d": {"a": 2}, "n": 2}) is False
    assert hands._matches({"n": 1, "d": {"a": 2}}, {"n": 1, "d": {"a": 3}}) is False


def test_lookup_queries_use_the_given_one_first_and_only():
    assert hands._lookup_queries("http://h:1/v1/orders?x=1", {"a": "b"}, {"client_ref": "A B", "n": 5}) == [
        "http://h:1/v1/orders?client_ref=A+B&n=5"]
    assert hands._lookup_queries("http://h:1/v1/orders", {"a": "b"}, {"k": 1}) == ["http://h:1/v1/orders?k=1"]


def test_lookup_queries_order_and_cap_the_body_fields():
    body = {"item": "tea", "qty": 3, "client_ref": "R1", "flag": True, "obj": {"a": 1}, "price": 2.5, "note": "n",
            "lst": [1]}
    assert hands._lookup_queries("http://h:1/o?old=1", body, None) == [
        "http://h:1/o?client_ref=R1", "http://h:1/o?item=tea", "http://h:1/o?note=n", "http://h:1/o?qty=3"]
    assert hands._lookup_queries("http://h:1/o", body, {}) == hands._lookup_queries("http://h:1/o", body, None)
    assert hands._lookup_queries("http://h:1/o", {"a": 1.5, "b": 2, "c": "s"}, None) == [
        "http://h:1/o?c=s", "http://h:1/o?a=1.5", "http://h:1/o?b=2"]
    for key in ("ref", "Reference", "externalId", "ClientName", "my_ref_no"):
        assert hands._lookup_queries("http://h/o", {"zzz": "x", key: "y"}, None)[0] == f"http://h/o?{key}=y"
    assert hands._lookup_queries("http://h/o", {"zzz": "x", "name": "y"}, None)[0] == "http://h/o?zzz=x"
    assert hands._lookup_queries("http://h/o", {"flag": True, "o": None, "l": []}, None) == []
    assert hands._lookup_queries("http://h/o", {}, None) == []


# ---------------------------------------------------------------- counting by the service's lookup


def _script(monkeypatch, replies):
    """_http answers from `replies` (a list of (status, ctype, text) or an Exception) and records each call."""
    calls = []
    queue = list(replies)

    def fake(method, url, body=None, headers=None):
        calls.append((method, url, body, headers))
        r = queue.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(hands, "_http", fake)
    return calls


def test_count_q_counts_the_matching_records_and_names_the_address(monkeypatch):
    calls = _script(monkeypatch, [(200, "application/json", json.dumps([{"client_ref": "R1"}, {"client_ref": "R2"},
                                                                       {"client_ref": "r1"}]))])
    n, found, q = hands._count_q("http://h:1/o", {"client_ref": "R1", "qty": 1}, None)
    assert (n, found, q) == (2, [{"client_ref": "R1"}, {"client_ref": "r1"}], "http://h:1/o?client_ref=R1")
    assert calls == [("GET", "http://h:1/o?client_ref=R1", None, None)]


def test_count_q_falls_through_a_failing_address(monkeypatch):
    calls = _script(monkeypatch, [OSError("down"), (500, "", "x"), (200, "", "not json"), (200, "", "[]")])
    body = {"a": "1", "b": "2", "c": "3", "d": "4", "e": "5"}
    assert hands._count_q("http://h/o", body, None) == (0, [], "http://h/o?d=4")
    assert [c[1] for c in calls] == ["http://h/o?a=1", "http://h/o?b=2", "http://h/o?c=3", "http://h/o?d=4"]


def test_count_q_gives_up_when_nothing_answers(monkeypatch):
    _script(monkeypatch, [OSError("x"), (503, "", "[]"), (200, "", "oops"), (200, "", '"str"')])
    assert hands._count_q("http://h/o", {"a": "1", "b": "2", "c": "3", "d": "4"}, None) == (None, [], None)


def test_count_q_an_empty_list_or_object_is_a_count_of_zero(monkeypatch):
    _script(monkeypatch, [(200, "", "[]")])
    assert hands._count_q("http://h/o", {"a": "1"}, None) == (0, [], "http://h/o?a=1")
    _script(monkeypatch, [(200, "", "{}")])
    assert hands._count_q("http://h/o", {"a": "1"}, None) == (0, [], "http://h/o?a=1")
    _script(monkeypatch, [(200, "", '{"orders": []}')])
    assert hands._count_q("http://h/o", {"a": "1"}, None) == (0, [], "http://h/o?a=1")
    _script(monkeypatch, [(200, "", "null")])
    assert hands._count_q("http://h/o", {"a": "1"}, None) == (None, [], None)


def test_count_q_only_reads_the_one_address_asked_for(monkeypatch):
    calls = _script(monkeypatch, [(200, "", json.dumps([{"a": "1"}]))])
    assert hands._count_q("http://h/o", {"a": "1", "b": "2"}, None, "http://h/o?b=2") == (1, [{"a": "1"}], "http://h/o?b=2")
    assert [c[1] for c in calls] == ["http://h/o?b=2"]
    calls = _script(monkeypatch, [OSError("x")])
    assert hands._count_q("http://h/o", {"a": "1", "b": "2"}, None, "http://h/o?b=2") == (None, [], None)
    assert len(calls) == 1
    calls = _script(monkeypatch, [(200, "", "[]")])
    hands._count_q("http://h/o", {"a": "1"}, {"given": "x"}, None)
    assert calls[0][1] == "http://h/o?given=x"


def test_count_q_keeps_five_records_but_counts_all(monkeypatch):
    recs = [{"a": "1", "i": i} for i in range(7)]
    _script(monkeypatch, [(200, "", json.dumps(recs))])
    n, found, _q = hands._count_q("http://h/o", {"a": "1"}, None)
    assert n == 7 and found == recs[:5]


def test_count_effects_drops_the_address(monkeypatch):
    calls = _script(monkeypatch, [(200, "", json.dumps([{"a": "1"}]))])
    assert hands._count_effects("http://h/o", {"a": "1"}, None, "http://h/o?a=1") == (1, [{"a": "1"}])
    assert calls[0][1] == "http://h/o?a=1"
    _script(monkeypatch, [OSError("x")])
    assert hands._count_effects("http://h/o", {"a": "1"}, None) == (None, [])


def test_baseline_query():
    assert hands._baseline_query(None) is None
    assert hands._baseline_query({}) is None
    assert hands._baseline_query({"query": ""}) is None
    assert hands._baseline_query({"query": 5}) is None
    assert hands._baseline_query({"query": "http://h/o?a=1"}) == "http://h/o?a=1"


# ---------------------------------------------------------------- listing text


def test_entry_lines_need_every_word_and_read_percent_encoding():
    text = "Order of Sencha for Ann\n  order: sencha%20tea for ann  \nnothing\n\nSENCHA only"
    assert hands._entry_lines(text, ["sencha", "ann"]) == ["Order of Sencha for Ann", "order: sencha%20tea for ann"]
    assert hands._entry_lines("a+b c", ["a b"]) == ["a+b c"]
    assert hands._entry_lines("x%41y", ["xay"]) == ["x%41y"]
    assert hands._entry_lines(text, ["  SENCHA ", ""]) == ["Order of Sencha for Ann", "order: sencha%20tea for ann", "SENCHA only"]
    assert hands._entry_lines(text, []) == []
    assert hands._entry_lines(text, ["", "  "]) == []
    assert hands._entry_lines(None, ["a"]) == []
    assert hands._entry_lines("Straße x", ["STRASSE"]) == ["Straße x"]
    assert hands._entry_lines("x" * 400, ["x"]) == ["x" * 300]
    assert hands._entry_lines(" " * 5 + "abc" + " " * 5, ["abc"]) == ["abc"]
    assert hands._entry_lines("abc", [7]) == []
    assert hands._entry_lines("a 7 b", [7]) == ["a 7 b"]


def test_entry_lines_any_need_one_word():
    text = "Order of Sencha for Ann\nfor Bob: assam\nnothing\norder: sencha%20tea"
    assert hands._entry_lines_any(text, ["sencha", "bob"]) == ["Order of Sencha for Ann", "for Bob: assam", "order: sencha%20tea"]
    assert hands._entry_lines_any(text, ["  ANN "]) == ["Order of Sencha for Ann"]
    assert hands._entry_lines_any(text, ["sencha tea"]) == ["order: sencha%20tea"]
    assert hands._entry_lines_any(text, []) == []
    assert hands._entry_lines_any(text, ["", " "]) == []
    assert hands._entry_lines_any(None, ["a"]) == []
    assert hands._entry_lines_any("  hello  \n" + "h" * 400, ["h"]) == ["hello", "h" * 300]
    assert hands._entry_lines_any("x y", [7]) == []
    assert hands._entry_lines_any("a 7", [7]) == ["a 7"]
    assert hands._entry_lines_any("Straße", ["STRASSE"]) == ["Straße"]


def test_new_lines_counts_repeats():
    assert hands._new_lines("a\nb\nb\n", "a\nb\nb\nb\nc\n") == ["b", "c"]
    assert hands._new_lines("a\nb", "b\na") == []
    assert hands._new_lines("", "x\n \ny") == ["x", "y"]
    assert hands._new_lines(None, "x") == ["x"]
    assert hands._new_lines("x", None) == []
    assert hands._new_lines("  a  \n\n", "a\n  a\n") == ["a"]
    assert hands._new_lines("a\na\na", "a") == []
    assert hands._new_lines("a", "a\na\na") == ["a", "a"]


def test_baseline_uses_the_memo_count_only_for_this_match():
    memo = {"match": ["x"], "before": 2, "before_any": 5, "text": "x\nx\ny"}
    assert hands._baseline(memo, ["x"]) == (2, 5)
    assert hands._baseline({"match": ["x"], "before": 2}, ["x"]) == (2, 0)
    assert hands._baseline({"match": ["x"], "before": 0, "before_any": None}, ["x"]) == (0, 0)
    # another match: counted again from the page text the memo kept
    assert hands._baseline(memo, ["y"]) == (1, 1)
    assert hands._baseline(memo, ["x", "y"]) == (0, 3)
    assert hands._baseline({"match": ["x"], "before": 2, "text": "x\ny"}, ["y"]) == (1, 1)
    assert hands._baseline({"text": "a b\nb"}, ["b"]) == (2, 2)
    assert hands._baseline({"text": "a b\nb", "truncated": True}, ["b"]) is None
    assert hands._baseline({"text": "a b\nb", "truncated": False}, ["a", "b"]) == (1, 2)
    assert hands._baseline({"match": ["x"], "before": "2", "text": "x"}, ["x"]) == (1, 1)
    assert hands._baseline({"match": ["x"], "before": True}, ["x"]) == (True, 0)
    assert hands._baseline({"before": 1}, ["x"]) is None
    assert hands._baseline({"text": 5}, ["x"]) is None
    assert hands._baseline(None, ["x"]) is None
    assert hands._baseline("memo", ["x"]) is None
    assert hands._baseline({}, ["x"]) is None


def test_form_match_prefers_the_given_match_then_the_field_values():
    assert hands._form_match({"match": ["a", 2], "fields": {"x": "y"}}) == ["a", "2"]
    assert hands._form_match({"match": [], "fields": {"x": "y", "n": 3, "f": 1.5, "b": True, "e": "  ", "l": [1], "z": None}}) == [
        "y", "3", "1.5", "True"]
    assert hands._form_match({"match": "abc", "fields": {"x": "y"}}) == ["y"]
    assert hands._form_match({"fields": {"x": " y "}}) == [" y "]
    assert hands._form_match({}) == []
    assert hands._form_match({"fields": None}) == []


def test_content_of_prefers_json():
    assert hands._content_of({"json": {"b": "é", "a": [1]}, "content": "no"}) == (json.dumps({"b": "é", "a": [1]}, ensure_ascii=False, indent=2) + "\n").encode()
    assert hands._content_of({"json": [], "content": "no"}) == b"[]\n"
    assert hands._content_of({"json": None, "content": "text é"}) == "text é".encode()
    assert hands._content_of({"content": 5}) == b"5"
    assert hands._content_of({}) == b""
    assert hands._content_of({"json": {}}) == b"{}\n"
    assert hands._content_of({"json": 0}) == b"0\n"


def test_pid_alive(monkeypatch):
    assert hands._pid_alive(os.getpid()) is True
    monkeypatch.setattr(hands.os, "kill", lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError()))
    assert hands._pid_alive(99999) is False
    monkeypatch.setattr(hands.os, "kill", lambda pid, sig: (_ for _ in ()).throw(PermissionError()))
    assert hands._pid_alive(1) is True
    seen = []
    monkeypatch.setattr(hands.os, "kill", lambda pid, sig: seen.append((pid, sig)))
    assert hands._pid_alive(42) is True
    assert seen == [(42, 0)]


def test_verification_carries_its_evidence():
    v = hands._verification(True, "checked it", a=1, b="x")
    assert v.ok is True and v.checked == "checked it" and v.evidence == {"a": 1, "b": "x"} and v.at
    assert hands._verification(False, "no").ok is False
    assert hands._verification(False, "no").evidence == {}


def test_every_signature_annotation_evaluates():
    # the module defers annotations: a broken one would only show when something reads them
    seen = 0
    for name, obj in list(vars(hands).items()):
        if callable(obj) and getattr(obj, "__module__", None) == hands.__name__:
            targets = [obj]
            if isinstance(obj, type):
                targets = [v for v in vars(obj).values() if callable(v) or isinstance(v, (staticmethod, classmethod))]
            for t in targets:
                t = getattr(t, "__func__", t)
                if callable(t):
                    typing.get_type_hints(t, vars(hands))
                    seen += 1
    assert seen > 30


def test_tool_failure_is_the_registry_failure():
    assert hands.ToolFailure is ToolFailure


def test_fit_text_of_201_is_clipped_to_200_and_a_suffix_when_nothing_else_helps():
    for n, clipped in ((200, False), (201, True)):
        text = hands._fit({"text": "t" * n, "zpad": "p" * 3700})
        assert len(text) == 3600
        if clipped:
            assert text.startswith('{"clipped": true, "text": "' + "t" * 200 + ' ...[clipped]", "zpad": "pppp')
        else:
            assert text.startswith('{"text": "' + "t" * 200 + '", "zpad": "pppp')


def test_fit_keeps_non_ascii_characters_unescaped():
    got = hands._fit({"text": "é" * 5000})
    assert got == json.dumps({"clipped": True, "text": "é" * 3548 + " ...[clipped]"}, ensure_ascii=False, sort_keys=True)
    assert "\\u00e9" not in got
    got = hands._fit({"json": {"a": "é" * 5000}})
    assert json.loads(got)["json"] == json.dumps({"a": "é" * 5000}, ensure_ascii=False)[:1500] + " ...[clipped]"
    assert hands._fit({"x": "é"}) == '{"x": "é"}'


def test_memo_file_is_written_with_sorted_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    hands._memo_put("k", {"b": 1, "a": {"z": 1, "y": 2}})
    assert (hands._memo_dir() / "k.json").read_text() == '{"a": {"y": 2, "z": 1}, "b": 1}'


def test_count_q_each_kind_of_failed_address_moves_on_to_the_next(monkeypatch):
    body = {"a": "1", "b": "2"}
    for first in (OSError("x"), (500, "", "[]"), (200, "", "not json"), (200, "", "7"), (200, "", "null"), (200, "", '"s"')):
        calls = _script(monkeypatch, [first, (200, "", json.dumps([{"b": "2"}]))])
        assert hands._count_q("http://h/o", body, None) == (1, [{"b": "2"}], "http://h/o?b=2")
        assert len(calls) == 2


def test_matches_sorts_the_keys_of_both_sides():
    assert hands._matches({"d": {"a": 2, "b": 1}}, {"d": {"b": 1, "a": 2}}) is True
    assert hands._matches({"d": {"b": 1, "a": 2}}, {"d": {"a": 2, "b": 1}}) is True


def test_canonical_is_false_when_the_url_cannot_be_split(monkeypatch):
    url = "http://127.0.0.1:8080/x"
    assert hands._canonical(url) is True

    def refuse(*a, **k):
        raise ValueError("Invalid IPv6 URL")

    monkeypatch.setattr(hands.urllib.parse, "urlsplit", refuse)  # origin_of holds its own reference: it still parses the url
    assert hands._canonical(url) is False
