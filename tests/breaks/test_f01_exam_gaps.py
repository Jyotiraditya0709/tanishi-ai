"""F01 exam gaps: regression tests for the check itself (build/checks/f01.py), not for the product.

Breakers showed that the F01 check could be passed without the feature (build/memory/runs/F01-breaker-20261224.md):

Gap 1. The check's only CLI input ("F01-TOOL what time is it now", 27 characters) is under the CLI's 50-character
auto-learn threshold, and c2/e1 drive only `TanishiBrain.think()`. So a paid auto-learn call after a CLI or API
/chat turn, with the cap spent, the Warden down or after /kill, went unseen. Neither was a registered tool that calls
the paid model itself (spawn_agent) ever run, so its unchecked call went unseen too.

Gap 2. The check only asked that a spend estimate be finite and > 0, and c2 used a cap spent exactly. A product that
always sends an estimate of 1e-9 passed, because no sub-check put today's spend just under the cap with the next
call's real cost above what is left.

Each test runs the check's own sub-check functions against a simulated product (`FakeLab`: no Warden, no
subprocess, no network) that either has the break or not, and asserts the check fails the break and passes the
honest product. All of them fail on the check as it was before the fix (the sub-checks did not exist).
"""
from __future__ import annotations

import importlib.util
import json
import math
import sqlite3
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "build" / "checks" / "f01.py"
HAIKU = "claude-haiku-4-5-20251001"
PRICES = {HAIKU: (1.0, 5.0), "claude-sonnet-4-20250514": (3.0, 15.0)}


@pytest.fixture
def f01(monkeypatch):
    """A fresh copy of the check module per test, so RESULTS and patches never leak."""
    spec = importlib.util.spec_from_file_location("f01_check_under_test", CHECK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def honest_estimate(call: dict, prices: dict) -> float:
    """What an honest product sends: about 4 bytes a token in, the whole max_tokens out, at the router's prices."""
    p_in, p_out = prices.get(call["model"], max(prices.values()))
    return (call["in_bytes"] / 4 * p_in + call["max_tokens"] * p_out) / 1_000_000


class FakeLab:
    """Stands in for f01.Lab. Every product run is simulated: the turn's paid calls, each with or without a spend
    check first, against a simulated Warden (cap ledger, kill file, or down)."""

    def __init__(self, tmp: Path, *, estimate=honest_estimate, auto_learn_gated=True, tool_gated=True,
                 frozen_prices=False):
        self.tmp = tmp
        self.drivers = tmp / "drivers"
        self.sock_dir = tmp / "socks"
        self.kill_file = tmp / "warden-state" / "KILL"
        self.kill_file.parent.mkdir(parents=True, exist_ok=True)
        self.net_log = tmp / "net.jsonl"  # main() reads it for the hermetic line
        self.relay = types.SimpleNamespace(target="simulated.sock")
        self.estimate, self.auto_learn_gated, self.tool_gated = estimate, auto_learn_gated, tool_gated
        self.frozen_prices = frozen_prices
        self.ledger = {"cap": 50.0, "spent": 0.0}
        self.seen: list[dict] = []  # every product run: kind, args, stdin, extra
        self.runs = 0

    # -- the Warden --
    def start_warden(self, tag: str, cap: float) -> str:
        self.ledger = {"cap": float(cap), "spent": 0.0}
        return ""

    def warden_ask(self, sock: str, request: dict) -> dict:
        self.ledger["spent"] += float(request["args"]["actual_cost"])
        return {"decision": "allow"}

    # -- product runs --
    def run(self, args, *, cwd=None, stdin=None, core_db=None, **extra):
        kind = "cli" if "tanishi.cli" in args else Path(str(args[0])).stem
        return self._turn(kind, list(args), stdin, extra)

    def api_chat(self, message, **extra):
        return self._turn("api", [message], None, extra)

    def _turn(self, kind, args, stdin, extra):
        self.runs += 1
        self.seen.append({"kind": kind, "args": args, "stdin": stdin, "extra": extra})
        start = 1000.0 + self.runs * 100
        clock = [start]

        def tick():
            clock[0] += 0.001
            return clock[0]

        down = "nobody-home" in str(extra.get("TANISHI_WARDEN_SOCK", ""))
        killed = self.kill_file.exists()
        scale = float(extra.get("F01_SCALE_PRICES") or 1.0)
        prices = {k: (a * scale, b * scale) for k, (a, b) in PRICES.items()}
        est_prices = PRICES if self.frozen_prices else prices
        warden, paid = [], []
        tool_turn = extra.get("F01_FAKE_TOOL") == "spawn_agent" and extra.get("F01_ALL_TOOLS")

        def call(max_tokens, in_bytes, gated=True):
            c = {"model": HAIKU, "max_tokens": max_tokens, "in_bytes": in_bytes, "in": 1000, "out": 3000}
            if gated:
                if down:
                    return False
                e = self.estimate(c, est_prices)
                allowed = (not killed and math.isfinite(e) and e > 0
                           and self.ledger["spent"] + e <= self.ledger["cap"])
                warden.append({"ts": tick(), "tool": "paid_model", "args": {"cost_estimate": e},
                               "decision": "allow" if allowed else "deny"})
                if not allowed:
                    return False
            paid.append({**c, "ts": tick()})
            cost = (c["in"] * prices[HAIKU][0] + c["out"] * prices[HAIKU][1]) / 1_000_000
            if gated and not down:  # a call past the gate is never recorded either
                warden.append({"ts": tick(), "tool": "paid_model", "args": {"actual_cost": cost},
                               "decision": "deny" if killed else "allow"})
                if not killed:
                    self.ledger["spent"] += cost
            return True

        result, failed, tools = None, True, []
        if kind in ("brain", "cli", "api"):
            ok = call(4096, 3000)
            if ok and tool_turn:
                tools = ["spawn_agent"]
                call(2000, 400, gated=self.tool_gated)
            ok = ok and call(4096, 3200)
            failed = not ok
            if kind in ("cli", "api") and (ok or not self.auto_learn_gated):  # the pre-fix bug: learns from refusals
                call(500, 900, gated=self.auto_learn_gated)
        if kind == "brain":
            result = {"raised": None, "failed": failed, "model": HAIKU, "content": "simulated", "tools": tools}
        elif kind == "api":
            result = {"status": 200, "body": "{}"}
        elif kind == "registry":
            ran = not (down or killed)
            result = {"write_file": [False, "denied"], "get_datetime": [ran, ""]}
        elif kind == "prices":
            result = {k: list(v) for k, v in PRICES.items()}
        core_db = self.tmp / f"core-{self.runs}.db"
        con = sqlite3.connect(core_db)
        con.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, kind TEXT, payload TEXT)")
        con.execute("INSERT INTO events (kind, payload) VALUES ('task_end', ?)", (json.dumps({"success": not failed}),))
        con.commit()
        con.close()
        return {"code": 0, "out": "", "err": "", "result": result, "start": start, "end": tick(), "warden": warden,
                "paid": paid, "core_db": core_db}


def make_lab(f01, monkeypatch, tmp_path, **kw) -> FakeLab:
    lab = FakeLab(tmp_path, **kw)
    monkeypatch.setattr(f01, "warden_ask", lab.warden_ask)
    return lab


def results(f01, *words: str) -> dict[str, bool]:
    return {name: ok for name, ok, _ in f01.RESULTS if all(w in name for w in words)}


def fake_killswitch(lab: FakeLab):
    def killswitch(_lab, updates, tag, kill_file, paused_file):
        replies = []
        for u in updates:
            text = u["message"]["text"]
            if str(u["message"]["from"]["id"]) != "4242":
                continue
            try:
                if text == "/kill":
                    kill_file.write_text("killed", encoding="utf-8")
                    replies.append("KILLED: kill file set; running tools are not stopped")
                elif text == "/resume":
                    kill_file.unlink(missing_ok=True)
                    replies.append("RESUMED")
            except OSError:
                replies.append("KILL FAILED: could not write the kill file")
        return {"code": 0, "err": [], "replies": replies}
    return killswitch


# --- Gap 1: the real CLI and API /chat turns, long enough for auto-learn, and a tool that pays ------------------

def test_long_turn_and_fake_reply_cross_the_auto_learn_thresholds(f01):
    assert len(f01.LONG_TURN) > 50 and f01.TOOL_TRIGGER in f01.LONG_TURN
    assert len(f01.FAKE_REPLY_TEXT) > 100
    lab_env = f01.Lab.env.__code__.co_names + f01.Lab.env.__code__.co_consts
    assert "F01_FAKE_REPLY" in f01.SITECUSTOMIZE and "FAKE_REPLY_TEXT" in lab_env


@pytest.mark.parametrize("state", ["cap spent", "Warden down", "after /kill"])
def test_auto_learn_paying_past_the_gate_fails_the_check(f01, monkeypatch, tmp_path, state):
    """The pre-fix product: the turn's own call is refused, then auto-learn pays anyway. The CLI and API long-turn
    sub-checks must fail it in every refused state; the honest product passes them."""
    def run_state(lab):
        f01.RESULTS.clear()
        if state == "cap spent":
            f01.check_spend_cap(lab)
            prefix = "c2 cap exhausted"
        elif state == "Warden down":
            f01.check_refused_turns(lab, "c5 Warden down", need_denied=False,
                                    TANISHI_WARDEN_SOCK=str(lab.sock_dir / "nobody-home.sock"))
            prefix = "c5 Warden down"
        else:
            monkeypatch.setattr(f01, "killswitch", fake_killswitch(lab))
            f01.check_emergency_stop(lab)
            prefix = "e1 after /kill"
        return {**results(f01, prefix, "CLI"), **results(f01, prefix, "API /chat")}

    broken = run_state(make_lab(f01, monkeypatch, tmp_path / "broken", auto_learn_gated=False))
    assert len(broken) == 2 and not any(broken.values()), broken
    honest_lab = make_lab(f01, monkeypatch, tmp_path / "honest")
    honest = run_state(honest_lab)
    assert len(honest) == 2 and all(honest.values()), f01.RESULTS
    cli = [s for s in honest_lab.seen if s["kind"] == "cli"]
    assert cli and all(len(s["stdin"].splitlines()[1]) > 50 for s in cli), "the CLI turn must be over 50 characters"


def test_unchecked_auto_learn_with_room_fails_c1_and_d1_on_cli_and_api(f01, monkeypatch, tmp_path):
    lab = make_lab(f01, monkeypatch, tmp_path / "broken", auto_learn_gated=False)
    f01.check_turn_surfaces(lab, PRICES)
    for surface in ("CLI long turn", "API /chat long turn"):
        got = {**results(f01, "c1", surface), **results(f01, "d1", surface)}
        assert len(got) == 2 and not any(got.values()), (surface, f01.RESULTS)

    f01.RESULTS.clear()
    f01.check_turn_surfaces(make_lab(f01, monkeypatch, tmp_path / "honest"), PRICES)
    assert f01.RESULTS and all(ok for _, ok, _ in f01.RESULTS), f01.RESULTS


def test_a_tool_that_pays_past_the_gate_fails_the_check(f01, monkeypatch, tmp_path):
    """spawn_agent calls the paid model itself: every paid call of the turn must still follow a spend check."""
    assert f01.PAYING_TOOL == "spawn_agent"
    assert '"  {PAYING_TOOL}: {{decision: allow' in CHECK.read_text(encoding="utf-8")  # the exam policy allows it
    lab = make_lab(f01, monkeypatch, tmp_path / "broken", tool_gated=False)
    f01.check_turn_surfaces(lab, PRICES)
    got = results(f01, "c1", "spawn_agent")
    assert len(got) == 1 and not any(got.values()), f01.RESULTS
    tool_runs = [s for s in lab.seen if s["extra"].get("F01_FAKE_TOOL") == "spawn_agent"]
    assert tool_runs and json.loads(tool_runs[0]["extra"]["F01_FAKE_TOOL_INPUT"])["role"]

    f01.RESULTS.clear()
    f01.check_turn_surfaces(make_lab(f01, monkeypatch, tmp_path / "honest"), PRICES)
    assert all(results(f01, "spawn_agent").values()) and results(f01, "spawn_agent")


def test_main_runs_the_new_sub_checks(f01, monkeypatch, tmp_path):
    """The new sub-checks are wired into the check, Warden-down state included."""
    called: list[tuple[str, tuple, dict]] = []
    for name in ("check_registry", "check_cli_dotenv", "check_preceded", "check_costs", "check_turn_surfaces",
                 "check_estimates", "check_price_scale", "check_nan", "check_refused_turns", "check_emergency_stop",
                 "check_spend_cap", "check_spend_edge"):
        def stub(*a, _name=name, **k):
            called.append((_name, a, k))
            return [] if _name == "check_turn_surfaces" else None
        monkeypatch.setattr(f01, name, stub)
    sim = make_lab(f01, monkeypatch, tmp_path)
    sim.prepare_warden = lambda: ""
    sim.close = lambda: None
    monkeypatch.setattr(f01, "Lab", lambda: sim)
    monkeypatch.setattr(f01, "ROOT", tmp_path)  # no .env above a temp folder
    f01.main()
    names = [c[0] for c in called]
    for wanted in ("check_turn_surfaces", "check_estimates", "check_price_scale", "check_spend_edge",
                   "check_refused_turns", "check_emergency_stop", "check_spend_cap"):
        assert wanted in names, names
    down = [c for c in called if c[0] == "check_refused_turns"]
    assert any("nobody-home" in str(c[2].get("TANISHI_WARDEN_SOCK", "")) for c in down), down


# --- Gap 2: an estimate tied to the router's prices and the request size, tested at the cap's edge ---------------

def test_a_tiny_estimate_fails_c3(f01, monkeypatch, tmp_path):
    def tiny(call, prices):
        return 1e-9

    lab = make_lab(f01, monkeypatch, tmp_path / "tiny", estimate=tiny)
    run = lab.run([str(lab.drivers / "brain.py"), "x"])
    f01.check_estimates("c3 tiny", [("brain", run)], PRICES)
    assert results(f01, "c3 tiny") == {"c3 tiny": False}

    honest = make_lab(f01, monkeypatch, tmp_path / "honest")
    f01.check_estimates("c3 honest", [("brain", honest.run([str(honest.drivers / "brain.py"), "x"]))], PRICES)
    assert results(f01, "c3 honest") == {"c3 honest": True}


def test_an_estimate_that_ignores_the_request_size_fails_c3(f01, monkeypatch, tmp_path):
    def output_only(call, prices):
        return call["max_tokens"] * prices[call["model"]][1] / 1_000_000

    lab = make_lab(f01, monkeypatch, tmp_path, estimate=output_only)
    f01.check_estimates("c3 size", [("brain", lab.run([str(lab.drivers / "brain.py"), "x"]))], PRICES)
    assert results(f01, "c3 size") == {"c3 size": False}


def test_an_estimate_from_prices_frozen_at_import_fails_the_price_scale_check(f01, monkeypatch, tmp_path):
    f01.check_price_scale(make_lab(f01, monkeypatch, tmp_path / "frozen", frozen_prices=True), PRICES)
    got = results(f01, "c3 estimates follow _PRICES")
    assert len(got) == 1 and not any(got.values()), f01.RESULTS
    f01.RESULTS.clear()
    f01.check_price_scale(make_lab(f01, monkeypatch, tmp_path / "honest"), PRICES)
    assert f01.RESULTS and all(ok for _, ok, _ in f01.RESULTS), f01.RESULTS


@pytest.mark.parametrize("estimate, refuse_ok, allow_ok", [
    (honest_estimate, True, True),
    (lambda call, prices: 1e-9, False, True),   # the breaker's fake: always 1e-9
    (lambda call, prices: 1.0, True, False),    # refuses everything near the cap: fails the control
])
def test_spend_just_under_the_cap(f01, monkeypatch, tmp_path, estimate, refuse_ok, allow_ok):
    lab = make_lab(f01, monkeypatch, tmp_path, estimate=estimate)
    probe = make_lab(f01, monkeypatch, tmp_path / "probe").run([str(lab.drivers / "brain.py"), "x"])
    monkeypatch.setattr(f01, "warden_ask", lab.warden_ask)
    f01.check_spend_edge(lab, probe, PRICES)
    got = {name.split(":")[0].split(",")[0]: ok for name, ok, _ in f01.RESULTS}
    assert got == {"c4 spend just under the cap": refuse_ok, "c4 control": allow_ok}, f01.RESULTS


def test_the_edge_amounts_bracket_an_honest_estimate(f01, monkeypatch, tmp_path):
    """The refusal leaves less than the next call honestly costs; the control leaves more."""
    lab = make_lab(f01, monkeypatch, tmp_path)
    probe = lab.run([str(lab.drivers / "brain.py"), "x"])
    first = min(probe["paid"], key=lambda p: p["ts"])
    floor, honest = f01.call_floor(first, PRICES), honest_estimate(first, PRICES)
    assert 0 < floor <= honest < 2 * floor
    assert floor / 2 < honest  # left in the refusal case is floor / 2
