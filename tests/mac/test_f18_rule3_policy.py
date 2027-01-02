"""Rule-3 strengthening for tanishi.mac.policy: what the Mac hands refuse, checked directly with fakes.

No real process, no launchctl, no PyObjC: `_run` and `_tool` are replaced where a command would run.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

from tanishi.mac import AxDenied, AxError, policy
from tanishi.mac.policy import Refused


class BE:
    """A backend whose elements are dicts of attribute -> value (an Exception value is raised)."""

    def __init__(self):
        self.reads = []

    def get(self, el, attr):
        self.reads.append(attr)
        v = el.get(attr)
        if isinstance(v, Exception):
            raise v
        return v


# ---------------------------------------------------------------- the owner's list


def test_home_falls_back_to_dot_tanishi_under_home(tmp_path, monkeypatch):
    monkeypatch.delenv("TANISHI_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert policy._home() == tmp_path / ".tanishi"
    (tmp_path / ".tanishi").mkdir()
    (tmp_path / ".tanishi" / policy.APPS_FILE).write_text(json.dumps({"apps": ["Com.A.B"]}))
    assert policy.listed_apps() == {"com.a.b"}


def test_listed_apps_lowercases_and_keeps_only_nonempty_strings(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    (tmp_path / policy.APPS_FILE).write_text(json.dumps({"apps": ["Com.X", "", 5, None, "b.c"]}))
    assert policy.listed_apps() == {"com.x", "b.c"}


def test_listed_apps_missing_file_is_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    assert policy.listed_apps() == set()


def test_listed_apps_malformed_json_is_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    (tmp_path / policy.APPS_FILE).write_text("{not json")
    assert policy.listed_apps() == set()


def test_listed_apps_wrong_shapes_are_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    for text in ('["com.x"]', '{"apps": "com.x"}', '{"other": ["com.x"]}'):
        (tmp_path / policy.APPS_FILE).write_text(text)
        assert policy.listed_apps() == set()


# ---------------------------------------------------------------- settings and bundle ids


def test_squash_keeps_exactly_ascii_letters_and_digits():
    assert policy._squash("a`z{0/9:") == "az09"
    assert policy._squash("Touch-ID_Settings é") == "touchidsettings"
    assert policy._squash("AZ") == "az"


def test_check_bundle_refuses_non_strings_and_empty_with_invalid_args():
    for bad in (5, None, "", b"com.x", ["com.x"]):
        with pytest.raises(Refused) as e:
            policy.check_bundle(bad)
        assert e.value.kind == "invalid_args"
        assert str(e.value) == "app must be a bundle id"


def test_check_bundle_refuses_a_malformed_string_as_invalid_args():
    for bad in ("bad id!", "-lead", "com.x;rm", "a" * 202):
        with pytest.raises(Refused) as e:
            policy.check_bundle(bad)
        assert e.value.kind == "invalid_args"


def test_check_bundle_order_settings_then_list(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    (tmp_path / policy.APPS_FILE).write_text(json.dumps({"apps": ["com.apple.systempreferences", "com.ok.app"]}))
    with pytest.raises(Refused, match="System Settings"):
        policy.check_bundle("com.apple.systempreferences")
    with pytest.raises(Refused, match="not in the owner's list") as e:
        policy.check_bundle("com.other.app")
    assert e.value.kind == "denied"
    assert policy.check_bundle("COM.OK.APP") == "COM.OK.APP"


# ---------------------------------------------------------------- finding tools and running them


def test_tool_prefers_the_fixed_directories_in_order(monkeypatch):
    seen = []

    def exists(p):
        seen.append(p)
        return p in ("/usr/bin/zz", "/sbin/zz")
    monkeypatch.setattr(policy.os.path, "exists", exists)
    monkeypatch.setattr(policy.shutil, "which", lambda n: "WHICH")
    assert policy._tool("zz") == "/usr/bin/zz"
    assert seen == ["/bin/zz", "/usr/bin/zz"]
    monkeypatch.setattr(policy.os.path, "exists", lambda p: p == "/sbin/zz")
    assert policy._tool("zz") == "/sbin/zz"
    monkeypatch.setattr(policy.os.path, "exists", lambda p: False)
    assert policy._tool("zz") == "WHICH"


def test_tool_checks_usr_sbin(monkeypatch):
    monkeypatch.setattr(policy.os.path, "exists", lambda p: p == "/usr/sbin/q")
    monkeypatch.setattr(policy.shutil, "which", lambda n: None)
    assert policy._tool("q") == "/usr/sbin/q"


class Done:
    def __init__(self, rc, out):
        self.returncode, self.stdout = rc, out


def test_run_passes_the_read_only_settings_and_returns_stdout(monkeypatch):
    calls = []

    def fake(argv, **kw):
        calls.append((argv, kw))
        return Done(0, "OUT")
    monkeypatch.setattr(policy.subprocess, "run", fake)
    assert policy._run(["/bin/x", "a"]) == "OUT"
    argv, kw = calls[0]
    assert argv == ["/bin/x", "a"]
    assert kw == {"capture_output": True, "text": True, "timeout": 5, "check": False, "stdin": subprocess.DEVNULL,
                  "env": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C"}}


def test_run_nonzero_exit_is_empty(monkeypatch):
    monkeypatch.setattr(policy.subprocess, "run", lambda argv, **kw: Done(1, "OUT"))
    assert policy._run(["x"]) == ""


def test_run_swallows_os_errors_and_subprocess_errors(monkeypatch):
    def boom_os(argv, **kw):
        raise FileNotFoundError("x")

    def boom_sp(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 5)
    monkeypatch.setattr(policy.subprocess, "run", boom_os)
    assert policy._run(["x"]) == ""
    monkeypatch.setattr(policy.subprocess, "run", boom_sp)
    assert policy._run(["x"]) == ""


def test_command_line_reads_ps_for_a_valid_pid(monkeypatch):
    got = []
    monkeypatch.setattr(policy, "_tool", lambda n: "/bin/ps")
    monkeypatch.setattr(policy, "_run", lambda argv: got.append(argv) or "python  -m  warden\n")
    assert policy.command_line(1) == ["python", "-m", "warden"]
    assert got == [["/bin/ps", "-ww", "-o", "command=", "-p", "1"]]
    monkeypatch.setattr(policy, "_run", lambda argv: "")
    assert policy.command_line(7) is None


def test_command_line_refuses_bad_pids_without_running_anything(monkeypatch):
    got = []
    monkeypatch.setattr(policy, "_tool", lambda n: "/bin/ps")
    monkeypatch.setattr(policy, "_run", lambda argv: got.append(argv) or "x")
    for bad in (0, -1, -5, True, False, "1", 1.5, None):
        assert policy.command_line(bad) is None
    assert got == []


def test_command_line_without_ps_is_none_even_for_a_good_pid(monkeypatch):
    got = []
    monkeypatch.setattr(policy, "_tool", lambda n: None)
    monkeypatch.setattr(policy, "_run", lambda argv: got.append(argv) or "x")
    assert policy.command_line(5) is None
    assert got == []


@pytest.mark.parametrize("argv,expected", [
    (["python", "-m", "warden"], True),
    (["python", "-mwarden"], True),
    (["python", "-Bm", "warden"], True),
    (["python", "-Bmwarden"], True),
    (["python", "-m", "warden.run"], True),
    (["python", "-m", '"warden"'], True),
    (["python", "-X", "dev", "-m", "warden"], True),
    (["python", "-m", "wardenx"], False),
    (["python", "-m", "other"], False),
    (["python", "-m"], False),
    (["python", "-Bm"], False),
    (["python", "warden"], False),
    (["python", "xm", "warden"], False),
    (["python", "--mwarden"], False),
    (["python", "--m", "warden"], False),
    (["python", "-mxm", "warden"], False),
    (["python", "-cm", "warden"], False),
    (["python", "-c", "warden"], False),
    (["python", "-W", "warden"], False),
    ([], False),
])
def test_runs_warden_module(argv, expected):
    assert policy.runs_warden_module(argv) is expected


def test_launchd_pids_empty_without_launchctl(monkeypatch):
    monkeypatch.setattr(policy, "_tool", lambda n: None)
    monkeypatch.setattr(policy, "_run", lambda argv: '"PID" = 99;')
    assert policy.launchd_pids() == set()


def test_launchd_pids_asks_every_label_three_ways_and_reads_both_formats(monkeypatch):
    asked = []
    uid = os.getuid()

    def fake_run(argv):
        asked.append(argv)
        if argv[1:] == ["list", "com.tanishi.warden"]:
            return '{\n\t"PID" = 111;\n\t"Label" = "x";\n}'
        if argv[1:] == ["print", f"gui/{uid}/com.tanishi.killswitch"]:
            return "state = running\n\tpid = 222\n"
        if argv[1:] == ["print", "system/com.tanishi.killswitch"]:
            return 'noise "PID" = 333; and pid = 444'
        return "no pid here"
    monkeypatch.setattr(policy, "_tool", lambda n: "/lc")
    monkeypatch.setattr(policy, "_run", fake_run)
    assert policy.launchd_pids() == {111, 222, 333, 444}
    assert asked == [
        ["/lc", "list", "com.tanishi.warden"], ["/lc", "print", f"gui/{uid}/com.tanishi.warden"],
        ["/lc", "print", "system/com.tanishi.warden"], ["/lc", "list", "com.tanishi.killswitch"],
        ["/lc", "print", f"gui/{uid}/com.tanishi.killswitch"], ["/lc", "print", "system/com.tanishi.killswitch"]]
    assert policy.WARDEN_LABELS == ("com.tanishi.warden", "com.tanishi.killswitch")


def test_is_warden_pid_fails_closed_and_recognises_launchd(monkeypatch):
    monkeypatch.setattr(policy, "command_line", lambda pid: None)
    assert policy.is_warden_pid(5) is True
    monkeypatch.setattr(policy, "command_line", lambda pid: ["python", "-m", "warden"])
    assert policy.is_warden_pid(5) is True
    monkeypatch.setattr(policy, "command_line", lambda pid: ["/usr/bin/vim", "f"])
    monkeypatch.setattr(policy, "launchd_pids", lambda: {9})
    assert policy.is_warden_pid(9) is True
    assert policy.is_warden_pid(10) is False


# ---------------------------------------------------------------- password fields


def test_texts_flag_names_in_many_languages_and_ignores_the_innocent():
    assert policy._texts_flag("Enter your Password") is True
    assert policy._texts_flag("Pass word") is True
    assert policy._texts_flag("Pass-word") is True  # squashed
    assert policy._texts_flag("Mot de passe") is True
    assert policy._texts_flag("Contraseña") is True
    assert policy._texts_flag("Name", None, "Title") is False
    assert policy._texts_flag(None) is False
    assert policy._texts_flag() is False


def test_texts_flag_accepts_non_strings_by_their_text():
    class Odd:
        def __str__(self):
            return "the PASSWORD"
    assert policy._texts_flag(12345) is False
    assert policy._texts_flag(Odd()) is True
    assert policy._texts_flag(None, 7, Odd()) is True


def test_texts_flag_finds_a_term_only_after_stripping_accents():
    assert policy._texts_flag("Contraseńa") is True
    assert policy._texts_flag("Kontraseńa") is False


def test_texts_flag_pin_pwd_mdp_only_as_words():
    for yes in ("PIN", "Enter PIN", "my_pin", "userPIN", "pin code", "Pwd", "MDP", "pin1", "1pin"):
        assert policy._texts_flag(yes) is True, yes
    for no in ("Pinterest", "Spinner", "opinion", "shipping", "Map"):
        assert policy._texts_flag(no) is False, no


def test_texts_flag_ignores_zero_width_characters_inside_a_term():
    assert policy._texts_flag("pass\u200bword") is True
    assert policy._texts_flag("ｐａｓｓｗｏｒｄ") is True


def test_name_looks_secret_is_texts_flag_of_the_name():
    assert policy.name_looks_secret("Password") is True
    assert policy.name_looks_secret("Save") is False


def test_safe_get_swallows_ax_errors_but_not_denied():
    be = BE()
    assert policy._safe_get(be, {"AXTitle": AxError("x")}, "AXTitle") is None
    assert policy._safe_get(be, {"AXTitle": "t"}, "AXTitle") == "t"
    with pytest.raises(AxDenied):
        policy._safe_get(be, {"AXTitle": AxDenied("x")}, "AXTitle")


def test_flags_without_values_role_and_subrole():
    be = BE()
    assert policy._flags_without_values(be, {"AXRole": "AXSecureTextField"}) is True
    assert policy._flags_without_values(be, {"AXRole": "AXTextField", "AXSubrole": "AXSecureTextField"}) is True
    assert policy._flags_without_values(be, {"AXRole": "AXTextField", "AXSubrole": None, "AXTitle": "Name"}) is False


def test_flags_without_values_checks_every_text_attribute_and_never_reads_the_value():
    for attr in ("AXTitle", "AXDescription", "AXPlaceholderValue", "AXHelp", "AXIdentifier"):
        be = BE()
        el = {"AXRole": "AXTextField", attr: "the Password", "AXValue": "secret"}
        assert policy._flags_without_values(be, el) is True, attr
    be = BE()
    policy._flags_without_values(be, {"AXRole": "AXTextField", "AXValue": "s"})
    assert "AXValue" not in be.reads


def test_flags_without_values_fails_closed_on_unreadable_role_or_subrole_and_propagates_denied():
    be = BE()
    assert policy._flags_without_values(be, {"AXRole": AxError("x")}) is True
    assert policy._flags_without_values(be, {"AXRole": "AXTextField", "AXSubrole": AxError("x")}) is True
    with pytest.raises(AxDenied):
        policy._flags_without_values(be, {"AXRole": AxDenied("x")})
    with pytest.raises(AxDenied):
        policy._flags_without_values(be, {"AXRole": "AXTextField", "AXSubrole": AxDenied("x")})


def test_flags_without_values_ignores_an_unreadable_text_attribute():
    be = BE()
    assert policy._flags_without_values(be, {"AXRole": "AXTextField", "AXTitle": AxError("x")}) is False
    with pytest.raises(AxDenied):
        policy._flags_without_values(be, {"AXRole": "AXTextField", "AXTitle": AxDenied("x")})


def test_is_password_label_caption_is_read_only_after_the_label_is_classified():
    be = BE()
    field = {"AXRole": "AXTextField", "AXTitle": "x", "AXTitleUIElement": {"AXRole": "AXStaticText", "AXValue": "Password:"}}
    assert policy.is_password(be, field) is True
    be = BE()
    field = {"AXRole": "AXTextField", "AXTitle": "x", "AXTitleUIElement": {"AXRole": "AXStaticText", "AXValue": "Name:"}}
    assert policy.is_password(be, field) is False
    assert "AXValue" in be.reads  # the label's caption, not the field's own value


def test_is_password_label_flagged_by_its_own_attributes_without_reading_its_value():
    be = BE()
    label = {"AXRole": "AXSecureTextField", "AXValue": "v"}
    field = {"AXRole": "AXTextField", "AXTitleUIElement": label}
    assert policy.is_password(be, field) is True
    assert "AXValue" not in be.reads


def test_is_password_never_reads_the_controls_own_value():
    be = BE()
    assert policy.is_password(be, {"AXRole": "AXTextField", "AXTitle": "Name", "AXValue": "x"}) is False
    assert "AXValue" not in be.reads


def test_is_password_scalar_title_ui_element_is_not_a_label():
    be = BE()
    assert policy.is_password(be, {"AXRole": "AXTextField", "AXTitleUIElement": "Password"}) is False
    assert policy.is_password(be, {"AXRole": "AXTextField", "AXTitleUIElement": 5}) is False


def test_is_password_denied_propagates():
    with pytest.raises(AxDenied):
        policy.is_password(BE(), {"AXRole": AxDenied("no")})


def test_path_type_used_for_home():
    assert isinstance(policy._home(), Path)


def test_annotations_of_tool_and_command_line_resolve():
    import typing
    assert typing.get_type_hints(policy._tool)["return"] == typing.Optional[str]  # noqa: UP045
    assert typing.get_type_hints(policy.command_line)["return"] == typing.Optional[list[str]]  # noqa: UP045
