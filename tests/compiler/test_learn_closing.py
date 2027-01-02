"""F21 builder tests closing gaps the breaker found: judge refusals are recorded; an error reply in use is a failure."""
from __future__ import annotations

import shutil

import pytest

from tests.breaks.test_f21_breaks import (  # noqa: F401
    compile_one,
    ctx,
    learn,
    rows,
    state,
    use_task,
)
from tests.compiler import learn_helpers as H


def test_a_judge_refusal_after_its_attempt_event_leaves_a_recorded_attempt(ctx):  # noqa: F811
    ctx.env["TANISHI_JUDGE_MAX_PER_CANDIDATE"] = "1"
    ctx.model.deaf = True
    ho = H.write_tasks(ctx.tmp / "ho", "h", "furlong", 7)
    first = compile_one(ctx, "m1", ["wrong: 1 furlong = 7 pints"])
    second = compile_one(ctx, "m2", ["wrong: 1 furlong = 7 pints"])
    fr = H.write_tasks(ctx.tmp / "fr", "f", "furlong", 7, qs=(8, 9))
    assert learn(ctx, "promote", "--candidate", first, "--heldout", ho, "--fresh", fr).returncode == 0
    p = learn(ctx, "promote", "--candidate", second, "--heldout", ho, "--fresh", fr)
    assert p.returncode == 3
    res = rows(ctx, "select result, passed from skill_attempts where skill_id = ?", second)
    assert len(res) == 1 and '"refused"' in res[0][0] and res[0][1] == 0
    assert state(ctx, second) == "candidate"  # a refusal is not a rejection
    assert rows(ctx, "select count(*) from events where kind='skill_attempt'")[0][0] == 2


@pytest.mark.skipif(shutil.which("sandbox-exec") is None, reason="the Arena needs sandbox-exec")
def test_an_error_reply_in_use_is_a_failure_and_revokes(ctx):  # noqa: F811
    sid = compile_one(ctx, "m1", ["wrong: 1 furlong = 7 pints"])
    ho = H.write_tasks(ctx.tmp / "ho", "h", "furlong", 7)
    fr = H.write_tasks(ctx.tmp / "fr", "f", "furlong", 7, qs=(8, 9))
    assert learn(ctx, "promote", "--candidate", sid, "--heldout", ho, "--fresh", fr).returncode == 0
    ctx.model.error_reply = True
    p = learn(ctx, "use", "--task", use_task(ctx, "u", "u1-14"), "--baseline", ctx.base)
    assert p.returncode == 0, p.stderr
    assert state(ctx, sid) == "revoked"
    assert rows(ctx, "select passed from skill_attempts where phase='use'") == [(0,)]
