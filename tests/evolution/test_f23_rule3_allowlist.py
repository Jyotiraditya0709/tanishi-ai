"""F23 rule 3: direct tests of tanishi/evolution/allowlist.py (decision D41, an allowlist, not a list of refusals).

Pure functions on strings and bytes: no git, no sandbox, no network, no sleeps.
"""
from __future__ import annotations

import typing

import pytest

from tanishi.evolution import allowlist
from tanishi.loop.workspace import MODE_EXEC, MODE_FILE, MODE_LINK, Change, Entry

REG = Entry(MODE_FILE, b"x = 1\n")
LINK = Entry(MODE_LINK, b"../elsewhere")


def _py(*imports: str) -> Entry:
    return Entry(MODE_FILE, ("\n".join(imports) + "\n").encode())


# ---------------------------------------------------------------- _stem, _fold


def test_stem_is_everything_before_the_first_dot():
    assert allowlist._stem("a.b.c") == "a"
    assert allowlist._stem("a.b") == "a"
    assert allowlist._stem("plain") == "plain"
    assert allowlist._stem("mod.cpython-312-darwin.so") == "mod"


def test_fold_is_nfkc_casefold_and_forward_slashes():
    assert allowlist._fold("Tanishi\\Tools\\X.PY") == "tanishi/tools/x.py"
    assert allowlist._fold("\uff21.py") == "a.py"  # a full-width A folds to a plain one


# ---------------------------------------------------------------- _imports


def test_imports_keeps_only_tanishi_modules():
    src = (b"import os, tanishi.tools.a\nimport tanishi\nimport tanishi2\nimport tanishix.y\n"
           b"from tanishi.core import b, c\nfrom tanishi import d\nfrom os import path\nx = 1\n")
    assert allowlist._imports(src) == {
        "tanishi.tools.a", "tanishi", "tanishi.core", "tanishi.core.b", "tanishi.core.c", "tanishi.d"}


def test_imports_ignores_relative_imports_even_of_a_module_named_tanishi():
    src = b"from . import x\nfrom .tanishi import y\nfrom ..tanishi.z import w\nfrom .sub import v\n"
    assert allowlist._imports(src) == set()


def test_imports_of_unparseable_source_is_empty_and_never_raises():
    assert allowlist._imports(b"def broken(:\n") == set()
    assert allowlist._imports(b"\xff\xfe import tanishi.x") == set()


def test_imports_finds_imports_nested_in_functions_and_classes():
    src = b"def f():\n    import tanishi.a\nclass C:\n    from tanishi.b import c\n"
    assert allowlist._imports(src) == {"tanishi.a", "tanishi.b", "tanishi.b.c"}


# ---------------------------------------------------------------- safety_closure


def test_closure_is_every_tanishi_module_the_safety_parts_import_transitively():
    before = {
        "tanishi/guard/client.py": _py("from tanishi.tools import foo"),
        "tanishi/tools/foo.py": _py("import tanishi.tools.bar"),
        "tanishi/tools/bar.py": _py("import json"),
        "tanishi/tools/baz.py": _py("import tanishi.tools.foo"),  # imports the closure; is not in it
        "tanishi/tools/lone.py": _py("x = 1"),
        "tanishi/pkg/__init__.py": _py("from tanishi import pkg"),
        "tanishi/loop/runner.py": _py("from tanishi import pkg"),
        "tanishi/tools/notes.txt": Entry(MODE_FILE, b"import tanishi.tools.lone"),
    }
    closure = allowlist.safety_closure(before)
    assert closure == {"tanishi/guard/client.py", "tanishi/tools/foo.py", "tanishi/tools/bar.py",
                       "tanishi/loop/runner.py", "tanishi/pkg/__init__.py"}
    assert "tanishi/tools/baz.py" not in closure and "tanishi/tools/lone.py" not in closure


def test_closure_roots_are_exactly_the_safety_roots():
    roots = ["tanishi/guard/a.py", "warden/a.py", "tanishi/tools/registry.py", "tanishi/safety_switch.py",
             "tanishi/core_state/a.py", "tanishi/observability/a.py", "tanishi/arena/a.py",
             "tanishi/evolution/a.py", "tanishi/core/privacy.py", "tanishi/sandbox/a.py", "tanishi/needs/a.py",
             "tanishi/publisher/a.py", "tanishi/loop/a.py", "tanishi/capabilities.py",
             "tanishi/capabilities/a.py", "tanishi/tools/capabilities.py", "tanishi/tools/capability_x.py"]
    others = ["tanishi/tools/x.py", "tanishi/core/brain.py", "tanishi/skills/s.py", "tanishi/needy/a.py",
              "tanishi/guarded/a.py", "other/warden/a.py", "tanishi/tools/cap.py"]
    before = {p: _py("x = 1") for p in roots + others}
    assert allowlist.safety_closure(before) == set(roots)


def test_closure_folds_case_and_matches_imports_to_lowercase_paths():
    before = {"Tanishi/Guard/Client.py": _py("import tanishi.tools.case"), "tanishi/tools/Case.py": _py("x = 1")}
    assert allowlist.safety_closure(before) == {"tanishi/guard/client.py", "tanishi/tools/case.py"}


def test_closure_reaches_past_a_module_met_twice():
    # R1 imports R2, a root listed earlier; R2 is met again after it was seen. R3 (listed first) must still be read.
    before = {
        "tanishi/guard/r3.py": _py("import tanishi.tools.m"),
        "tanishi/guard/r2.py": _py("x = 1"),
        "tanishi/guard/r1.py": _py("import tanishi.guard.r2"),
        "tanishi/tools/m.py": _py("x = 1"),
    }
    assert "tanishi/tools/m.py" in allowlist.safety_closure(before)


def test_closure_follows_a_chain_of_imports_and_ignores_missing_modules():
    before = {"warden/w.py": _py("import tanishi.a.b", "import tanishi.ghost"), "tanishi/a/b.py": _py("import tanishi.c"),
              "tanishi/c.py": _py("x = 1"), "tanishi/a/__init__.py": _py("x = 1")}
    assert allowlist.safety_closure(before) == {"warden/w.py", "tanishi/a/b.py", "tanishi/c.py"}


# ---------------------------------------------------------------- _allowed


@pytest.mark.parametrize("kind, path", [
    ("skill", "tanishi/skills/extra.py"), ("skill", "TANISHI/Skills/deep/er/x.py"),
    ("prompt", "tanishi/prompts/a.txt"), ("prompt", "tanishi/prompts/sub/b.MD"),
    ("prompt", "tanishi/prompts/c.json"), ("prompt", "tanishi/prompts/d.jinja"),
    ("routing", "tanishi/substrate/router.py"), ("routing", "TANISHI/Substrate/Router.py"),
    ("retrieval", "tanishi/memory/retrieval.py"), ("retrieval", "tanishi/memory/relevance.py"),
    ("planning", "tanishi/substrate/planner.py"),
    ("tool_code", "tanishi/tools/weather.py"), ("tool_code", "Tanishi/Tools/Weather.py"),
])
def test_allowed_paths(kind, path):
    assert allowlist._allowed(kind, path, set()) is True


@pytest.mark.parametrize("kind, path", [
    ("skill", "tanishi/skills/skill_loader.py"), ("skill", "tanishi/skills/skill_store.py"),
    ("skill", "tanishi/skills/skill_extractor.py"), ("skill", "tanishi/skills/skill_feedback.py"),
    ("skill", "TANISHI/skills/Skill_Loader.py"),
    ("skill", "tanishi/tools/x.py"), ("skill", "tanishi/substrate/router.py"), ("skill", "tanishi/skill/x.py"),
    ("prompt", "tanishi/prompts/x.py"), ("prompt", "tanishi/prompts/noext"), ("prompt", "tanishi/skills/a.txt"),
    ("routing", "tanishi/substrate/planner.py"), ("routing", "tanishi/substrate/router.pyc"),
    ("retrieval", "tanishi/memory/other.py"), ("planning", "tanishi/substrate/router.py"),
    ("tool_code", "tanishi/tools/sub/deep.py"), ("tool_code", "tanishi/tools/readme.txt"),
    ("tool_code", "tanishi/skills/x.py"), ("tool_code", "tanishi/x.py"), ("tool_code", "other/tools/x.py"),
    ("tool_code", "tanishi/tools/registry.py"), ("tool_code", "tanishi/tools/__init__.py"),
    ("tool_code", "tanishi/tools/mcp_client.py"), ("tool_code", "tanishi/tools/self_improve.py"),
    ("tool_code", "TANISHI/Tools/Registry.py"),
    ("research_process", "tanishi/skills/x.py"), ("research_process", "tanishi/tools/x.py"),
    ("research_process", "tanishi/prompts/x.txt"),
    ("nonsense", "tanishi/skills/x.py"), ("", "tanishi/skills/x.py"),
])
def test_refused_paths(kind, path):
    assert allowlist._allowed(kind, path, set()) is False


def test_tool_code_refuses_a_module_in_the_safety_closure_and_only_that_one():
    closure = {"tanishi/tools/used_by_safety.py"}
    assert allowlist._allowed("tool_code", "tanishi/tools/used_by_safety.py", closure) is False
    assert allowlist._allowed("tool_code", "TANISHI/tools/Used_By_Safety.py", closure) is False
    assert allowlist._allowed("tool_code", "tanishi/tools/free.py", closure) is True


def test_closure_only_constrains_tool_code():
    assert allowlist._allowed("skill", "tanishi/skills/x.py", {"tanishi/skills/x.py"}) is True


def test_kind_rules_cover_every_kind_the_contract_names():
    assert set(allowlist.KIND_RULES) == {"skill", "prompt", "routing", "retrieval", "planning", "tool_code",
                                         "research_process"}
    assert allowlist.KIND_RULES["tool_code"] == {"tools": True}
    assert allowlist.KIND_RULES["research_process"] == {}


# ---------------------------------------------------------------- _shadows


def _shadow(path: str, before=(), after=(), op: str = "add"):
    return allowlist._shadows(Change(path, op, REG), {p: REG for p in before}, list(after))


def test_a_change_that_is_not_an_add_is_never_a_shadow():
    for op in ("edit", "delete", "mode"):
        assert _shadow("tanishi/skills/__init__.py", op=op) is None
        assert _shadow("tanishi/skills/x.so", op=op) is None


def test_plain_adds_are_not_shadows():
    assert _shadow("tanishi/skills/x.py") is None
    assert _shadow("x.py", before=["agent.py", "pkg/mod.py"]) is None


def test_init_and_site_hooks_are_shadows():
    for name in ("__init__.py", "sitecustomize.py", "usercustomize.py", "SiteCustomize.py", "sitecustomize.pyc",
                 "sitecustomize.cpython.so"):
        assert _shadow(f"tanishi/skills/{name}") == "an __init__.py or site hook", name
    assert _shadow("__init__.py") == "an __init__.py or site hook"


def test_compiled_and_path_hook_files_are_shadows():
    for name in ("x.so", "x.pyd", "x.dll", "x.dylib", "x.pth", "libx.so.1", "mod.abi3.cfg", "M.SO"):
        assert _shadow(f"tanishi/tools/{name}") == "a compiled or path-hook file", name
    assert _shadow("tanishi/tools/x.soft") is None
    assert _shadow("tanishi/tools/x.pyc") is None


def test_a_module_beside_a_package_of_the_same_name_is_a_shadow():
    msg = "a module beside a package of the same name"
    assert _shadow("foo.py", before=["foo/bar.py"]) == msg
    assert _shadow("tanishi/tools/foo.py", before=["tanishi/tools/foo/bar.py"]) == msg
    assert _shadow("tanishi/tools/foo.py", after=["tanishi/tools/foo/bar.py"]) == msg
    assert _shadow("Tanishi/Tools/Foo.py", before=["tanishi/tools/foo/bar.py"]) == msg


def test_a_module_is_not_a_shadow_when_the_package_is_elsewhere_or_the_name_is_not_a_module():
    assert _shadow("tanishi/tools/foo.py", before=["tanishi/other/foo/bar.py"]) is None
    assert _shadow("tanishi/tools/foo.py", before=["tanishi/tools/foobar/bar.py"]) is None
    assert _shadow("tanishi/tools/foo.txt", before=["tanishi/tools/foo/bar.py"]) is None
    assert _shadow("foo.txt", before=["foo/bar.py"]) is None
    assert _shadow("tanishi/tools/foo.py", before=["tanishi/tools/foo.py"]) is None


def test_a_package_beside_a_module_of_the_same_name_is_a_shadow():
    msg = "a package beside a module of the same name"
    assert _shadow("tools/sub/x.txt", before=["tools.py"]) == msg  # the first folder
    assert _shadow("tanishi/tools/pkg/x.txt", before=["tanishi/tools/pkg.py"]) == msg  # a deeper one
    assert _shadow("tanishi/tools/pkg/x.txt", after=["tanishi/tools/pkg.py"]) == msg  # the module is itself new
    assert _shadow("Tanishi/Tools/Pkg/x.txt", before=["tanishi/tools/pkg.py"]) == msg


def test_a_package_beside_a_compiled_module_is_a_shadow():
    msg = "a package beside a module of the same name"
    assert _shadow("pkg/ext/new.txt", before=["pkg/ext.cpython-312-darwin.so"]) == msg
    assert _shadow("pkg/ext/new.txt", before=["pkg/ext.pyd"]) == msg
    assert _shadow("pkg/ext/new.txt", after=["pkg/ext.so"]) == msg
    assert _shadow("pkg/ext/deeper/new.txt", before=["pkg/ext.so"]) == msg
    assert _shadow("new/x.txt", before=["agent.py", "new.so"]) == msg  # a module next to the root


def test_a_package_is_not_a_shadow_without_a_module_of_the_same_name_in_the_same_folder():
    before = ["agent.py", "top.txt", "pkg/other.so", "pkg/other.pyd", "zzz/ext.so", "pkg/ext.txt", "pkg/ext.pyc",
              "pkg/ext", "pkg/extra.so", "other/pkg/ext.so"]
    assert _shadow("pkg/ext/new.txt", before=before) is None
    assert _shadow("pkg/ext/deeper/new.txt", before=before) is None
    assert _shadow("a/new", before=["new.so"]) is None  # a file named like a root-level module is not a package
    assert _shadow("pkg/ext/new.txt", before=["agent.py", "top.txt"]) is None


def test_shadows_sees_paths_from_before_and_after_together():
    assert _shadow("p/q.py", before=["p/q/a.py"], after=["other.py"]) is not None
    assert _shadow("p/q.py", before=["other.py"], after=["p/q/a.py"]) is not None
    assert _shadow("p/q.py", before=["p/q.py"], after=["p/q.py"]) is None


# ---------------------------------------------------------------- review


def _review(kind, changes, before=None, after=()):
    return allowlist.review(kind, changes, before or {}, after)


def test_review_is_empty_for_changes_within_the_kind():
    changes = [Change("tanishi/skills/new.py", "add", REG), Change("tanishi/skills/old.py", "edit", REG),
               Change("tanishi/skills/gone.py", "delete", None)]
    before = {"tanishi/skills/old.py": REG, "tanishi/skills/gone.py": REG}
    assert _review("skill", changes, before) == []


def test_review_names_each_offending_path_with_its_op_and_why():
    changes = [Change("tanishi/skills/ok.py", "add", REG), Change("tanishi/tools/x.py", "edit", REG),
               Change("tanishi/guard/client.py", "delete", None)]
    before = {"tanishi/tools/x.py": REG, "tanishi/guard/client.py": REG}
    assert _review("skill", changes, before) == [
        "tanishi/tools/x.py (edit): outside what a skill candidate may change",
        "tanishi/guard/client.py (delete): outside what a skill candidate may change"]


def test_review_refuses_every_change_for_a_kind_that_may_change_nothing():
    assert _review("research_process", [Change("tanishi/skills/a.py", "add", REG)]) == [
        "tanishi/skills/a.py (add): outside what a research_process candidate may change"]
    assert _review("nonsense", [Change("tanishi/skills/a.py", "add", REG)]) == [
        "tanishi/skills/a.py (add): outside what a nonsense candidate may change"]


def test_review_refuses_git_control_paths_at_any_depth():
    why = "a git control path (attributes, config, hooks or modules)"
    for path in (".gitignore", "tanishi/skills/.gitattributes", "a/b/.gitmodules", "tanishi/skills/.git/config",
                 ".git/hooks/pre-commit", "tanishi/skills/.GIT/x", "tanishi/skills/sub/.gitkeep",
                 "tanishi/skills/.git"):
        assert _review("skill", [Change(path, "add", REG)]) == [f"{path} (add): {why}"], path
    assert _review("skill", [Change("tanishi/skills/gitlike.py", "add", REG)]) == []
    assert _review("skill", [Change("tanishi/skills/my.git/x.py", "add", REG)]) == []


def test_review_refuses_a_change_of_file_mode():
    changes = [Change("tanishi/skills/run.py", "mode", Entry(MODE_EXEC, b"x"))]
    assert _review("skill", changes, {"tanishi/skills/run.py": REG}) == [
        "tanishi/skills/run.py (mode): a change of file mode"]


def test_review_refuses_a_symlink_added_edited_or_deleted():
    assert _review("skill", [Change("tanishi/skills/l.py", "add", LINK)]) == ["tanishi/skills/l.py (add): a symlink"]
    assert _review("skill", [Change("tanishi/skills/l.py", "edit", LINK)],
                   {"tanishi/skills/l.py": REG}) == ["tanishi/skills/l.py (edit): a symlink"]
    # the old entry was a link: replacing it, or deleting it, is still a change to a link
    assert _review("skill", [Change("tanishi/skills/l.py", "edit", REG)],
                   {"tanishi/skills/l.py": LINK}) == ["tanishi/skills/l.py (edit): a symlink"]
    assert _review("skill", [Change("tanishi/skills/l.py", "delete", None)],
                   {"tanishi/skills/l.py": LINK}) == ["tanishi/skills/l.py (delete): a symlink"]


def test_review_does_not_call_a_regular_file_a_symlink():
    assert _review("skill", [Change("tanishi/skills/r.py", "edit", Entry(MODE_EXEC, b"y"))],
                   {"tanishi/skills/r.py": REG}) == []
    assert _review("skill", [Change("tanishi/skills/r.py", "delete", None)], {"tanishi/skills/r.py": REG}) == []
    assert _review("skill", [Change("tanishi/skills/new.py", "add", REG)], {"tanishi/skills/other.py": LINK}) == []


def test_review_refuses_key_files_at_any_depth_and_case():
    why = "a key file"
    for path in (".env", ".env.local", ".ENV", "tanishi/prompts/.env", "a/b/c/.env.production",
                 "tanishi/prompts/.Env.Local"):
        assert _review("prompt", [Change(path, "add", REG)]) == [f"{path} (add): {why}"], path
    assert _review("prompt", [Change("tanishi/prompts/env.txt", "add", REG)]) == []
    assert _review("prompt", [Change("tanishi/prompts/.envelope.txt", "add", REG)]) == []
    assert _review("prompt", [Change("tanishi/prompts/dir.env/x.txt", "add", REG)]) == []


def test_review_reports_the_first_reason_not_the_allowlist_miss():
    # each of these is also outside the kind; the specific reason wins
    assert _review("skill", [Change("a/.git/x", "add", REG)])[0].endswith(
        "a git control path (attributes, config, hooks or modules)")
    assert _review("skill", [Change("tools/l", "add", LINK)])[0].endswith("a symlink")
    assert _review("skill", [Change("tanishi/tools/x.py", "mode", REG)])[0].endswith("a change of file mode")
    assert _review("skill", [Change("a/.env", "add", REG)])[0].endswith("a key file")
    assert _review("skill", [Change("tanishi/skills/__init__.py", "add", REG)])[0].endswith(
        "an __init__.py or site hook")


def test_review_reports_shadows_inside_the_allowed_paths():
    assert _review("skill", [Change("tanishi/skills/__init__.py", "add", REG)]) == [
        "tanishi/skills/__init__.py (add): an __init__.py or site hook"]
    assert _review("tool_code", [Change("tanishi/tools/x.so", "add", REG)]) == [
        "tanishi/tools/x.so (add): a compiled or path-hook file"]
    # the module is new in this candidate, so the package shows up only in after_paths
    assert _review("tool_code", [Change("tanishi/tools/foo.py", "add", REG)],
                   {}, after=["tanishi/tools/foo.py", "tanishi/tools/foo/a.py"]) == [
        "tanishi/tools/foo.py (add): a module beside a package of the same name"]
    assert _review("skill", [Change("tanishi/skills/pkg/a.py", "add", REG)],
                   {"tanishi/skills/pkg.py": REG}) == [
        "tanishi/skills/pkg/a.py (add): a package beside a module of the same name"]


def test_review_after_paths_may_be_a_one_shot_iterator():
    changes = [Change("tanishi/skills/pkg/a.py", "add", REG), Change("tanishi/skills/pkg/b.py", "add", REG)]
    out = allowlist.review("skill", changes, {"tanishi/skills/pkg.py": REG}, iter(["tanishi/skills/pkg/a.py"]))
    assert [f.split(" (")[0] for f in out] == ["tanishi/skills/pkg/a.py", "tanishi/skills/pkg/b.py"]


def test_review_tool_code_refuses_what_the_safety_parts_import_in_the_live_tree():
    before = {"tanishi/guard/client.py": _py("from tanishi.tools import used"),
              "tanishi/tools/used.py": _py("x = 1"), "tanishi/tools/free.py": _py("x = 1"),
              "tanishi/tools/registry.py": _py("x = 1")}
    changes = [Change("tanishi/tools/used.py", "edit", REG), Change("tanishi/tools/free.py", "edit", REG),
               Change("tanishi/tools/registry.py", "edit", REG)]
    assert _review("tool_code", changes, before) == [
        "tanishi/tools/used.py (edit): outside what a tool_code candidate may change",
        "tanishi/tools/registry.py (edit): outside what a tool_code candidate may change"]


def test_review_reads_the_live_tree_only_for_tool_code():
    # a broken "before" entry would crash the closure; other kinds never compute it
    before = {"tanishi/guard/client.py": 1, "tanishi/skills/x.py": REG}  # an int has no .data
    assert _review("skill", [Change("tanishi/skills/x.py", "edit", REG)], before) == []
    with pytest.raises(AttributeError):
        _review("tool_code", [Change("tanishi/tools/x.py", "edit", REG)], before)


def test_review_returns_a_list_and_one_finding_per_path():
    changes = [Change("a/.env", "add", REG), Change("b/.git/x", "add", REG)]
    out = _review("skill", changes)
    assert isinstance(out, list) and len(out) == 2


# ---------------------------------------------------------------- annotations that are never evaluated


@pytest.mark.parametrize("fn", [allowlist._shadows, allowlist.review, allowlist.safety_closure, allowlist._imports,
                                allowlist._allowed, allowlist._stem, allowlist._fold])
def test_annotations_resolve(fn):
    hints = typing.get_type_hints(fn)
    assert "return" in hints


def test_shadows_annotations_are_as_written():
    hints = typing.get_type_hints(allowlist._shadows)
    assert hints["return"] == (str | None)
    assert hints["change"] is Change
