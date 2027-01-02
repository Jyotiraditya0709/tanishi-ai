"""F14 rule 3: the annotations of tanishi.brains.claude_plan are real types (see the capabilities twin of this file)."""
import ast
import inspect
import typing

import pytest

from tanishi.brains import claude_plan


def test_annotations_only_join_types_with_a_bar():
    tree = ast.parse(inspect.getsource(claude_plan))
    seen = 0
    for node in ast.walk(tree):
        anns = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = node.args
            anns = [x.annotation for x in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]
                    if x is not None and x.annotation is not None]
            anns += [node.returns] if node.returns is not None else []
        elif isinstance(node, ast.AnnAssign):
            anns = [node.annotation]
        for ann in anns:
            seen += 1
            for n in ast.walk(ann):
                if isinstance(n, ast.BinOp):
                    assert isinstance(n.op, ast.BitOr), ast.unparse(ann)
    assert seen > 0


def test_every_annotation_resolves_and_keyword_only_markers_stay():
    typing.get_type_hints(claude_plan)
    for obj in vars(claude_plan).values():
        if inspect.isfunction(obj) and obj.__module__ == claude_plan.__name__:
            typing.get_type_hints(obj)
    for fn, names in ((claude_plan.ask_plan, ("model", "timeout", "personal")),
                      (claude_plan.next_action, ("mission_id", "model", "personal"))):
        params = inspect.signature(fn).parameters
        for n in names:
            assert params[n].kind is inspect.Parameter.KEYWORD_ONLY, (fn.__name__, n)
    with pytest.raises(TypeError):
        claude_plan.next_action(None, "o", "m")
