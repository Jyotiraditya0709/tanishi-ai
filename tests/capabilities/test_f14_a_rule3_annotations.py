"""F14 rule 3: the type annotations of the capability modules are real types.

These modules use `from __future__ import annotations`, so Python never evaluates an annotation while the module runs.
A wrong annotation (for example `str & None` for `str | None`) would therefore go unnoticed. These tests read the
annotations: every function and class is resolved with typing.get_type_hints, and every annotation in the source,
including those of nested functions, may join types only with `|`.
"""
import ast
import inspect
import typing

import pytest

from tanishi.capabilities import builtin, core, schema, store

MODULES = [core, builtin, schema, store]


def _annotations(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = node.args
            for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]:
                if arg is not None and arg.annotation is not None:
                    yield node.name, arg.annotation
            if node.returns is not None:
                yield node.name, node.returns
        elif isinstance(node, ast.AnnAssign):
            yield "<variable>", node.annotation


@pytest.mark.parametrize("mod", MODULES, ids=lambda m: m.__name__)
def test_annotations_only_join_types_with_a_bar(mod):
    tree = ast.parse(inspect.getsource(mod))
    seen = 0
    for where, ann in _annotations(tree):
        seen += 1
        for n in ast.walk(ann):
            if isinstance(n, ast.BinOp):
                assert isinstance(n.op, ast.BitOr), f"{mod.__name__}.{where}: {ast.unparse(ann)}"
    assert seen > 0


@pytest.mark.parametrize("mod", MODULES, ids=lambda m: m.__name__)
def test_every_annotation_resolves(mod):
    typing.get_type_hints(mod)
    for obj in vars(mod).values():
        if getattr(obj, "__module__", None) != mod.__name__:
            continue
        if inspect.isfunction(obj):
            typing.get_type_hints(obj)
        elif inspect.isclass(obj):
            typing.get_type_hints(obj)
            for meth in vars(obj).values():
                if inspect.isfunction(meth):
                    typing.get_type_hints(meth)


def test_keyword_only_markers_are_kept():
    # `*` in a signature: anything after it can only be passed by name
    with pytest.raises(TypeError):
        core._pre_act_refusal("n", 1, "why", "refused", "m", 1, "k", None, None, False)
    assert [p.name for p in inspect.signature(core._pre_act_refusal).parameters.values()
            if p.kind is inspect.Parameter.KEYWORD_ONLY][:3] == ["mission_id", "step_id", "idem_key"]
    assert inspect.signature(core.register_capability).parameters["verify"].kind is inspect.Parameter.KEYWORD_ONLY
    assert inspect.signature(core._attempt).parameters["mission_id"].kind is inspect.Parameter.KEYWORD_ONLY
    assert inspect.signature(core.call).parameters["mission_id"].kind is inspect.Parameter.KEYWORD_ONLY
    assert inspect.signature(core.swap_adapter).parameters["adapter_name"].kind is inspect.Parameter.KEYWORD_ONLY
    assert inspect.signature(builtin._spec).parameters["timeout_s"].kind is inspect.Parameter.KEYWORD_ONLY
    for name in ("name", "version", "why", "kind"):
        assert inspect.signature(core._pre_act_refusal).parameters[name].kind is (
            inspect.Parameter.POSITIONAL_OR_KEYWORD)


def test_the_annotations_of_the_function_nested_in_an_attempt():
    """`row` is defined each time _attempt runs, so this test runs a call and reads the annotations of that def."""
    import asyncio

    from tanishi.core_state import l3
    from tanishi.tools.registry import ToolRegistry

    contract = l3.CapabilityContract(
        name="r3_ann", version=1, tool_name="r3_ann", adapter="fake", description="d",
        args_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        timeout_s=2, permission=l3.Permission.ALONE, cost=l3.CostEstimate(), retry=l3.RetryPolicy(),
        idempotency=l3.Idempotency.PURE, has_lookup=False, verify="v", migrated=l3.MigrationStatus.CONTRACT,
        updated_at=l3.now_iso(), personal=False)
    r = ToolRegistry()
    core.register_capability(r, contract, lambda: "x", persist=False,
                             verify=lambda a, b, res: l3.Verification(ok=True, checked="c"))
    assert asyncio.run(core.call(r, "r3_ann", {})).status == l3.CallStatus.OK
    attempt = next(n for n in ast.walk(ast.parse(inspect.getsource(core)))
                   if isinstance(n, ast.AsyncFunctionDef) and n.name == "_attempt")
    row = next(n for n in ast.walk(attempt) if isinstance(n, ast.FunctionDef) and n.name == "row")
    shown = {a.arg: ast.unparse(a.annotation) for a in row.args.kwonlyargs}
    assert shown == {"s": "l3.CallStatus", "k": "str | None", "out": "Any", "v": "l3.Verification | None"}
    assert ast.unparse(row.returns) == "l3.CallResult"
