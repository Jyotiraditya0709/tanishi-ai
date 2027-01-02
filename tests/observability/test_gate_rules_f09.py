"""F09: focused tests of the documented OBS3 and E2 rules at their exact boundaries.

Each test pins one rule from decision 0011 (OBS3, ``tanishi.observability.attribution``) or decision 0028 (E2,
``tanishi.observability.causal``) at the value where a wrong comparison, a wrong constant or a skipped check would
change the answer. They are small and fast on purpose: the F09 mutation check runs, for each mutant, only the tests
that execute its line, fastest first, within a time budget. Pure functions only: no files, no network, no Warden.
"""
import dataclasses
import inspect
import statistics
import typing

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tanishi.observability import attribution, causal
from tanishi.observability.attribution import (
    FLOOR_TOLERANCE,
    MIN_REAL_GAIN,
    NOISE_MULTIPLE,
    Verdict,
    is_real_gain,
    noise,
)
from tanishi.observability.causal import (
    MIN_SEEDS,
    Attribution,
    attribute,
    organ_scores,
    verify_gain,
)

FIVE = [11, 12, 13, 14, 15]
FLOOR = MIN_REAL_GAIN + FLOOR_TOLERANCE


def constant(scores):
    """run_fn for verify_gain: each version scores the same on every seed."""
    return lambda version, seed: scores[version]


def by_arm(scores):
    """run_fn for attribute: each set of applied changes scores the same on every seed."""
    return lambda applied, seed: scores[applied]


def verdict(effect, threshold, real=False, noise_=0.0):
    return Verdict(real, effect, noise_, threshold, 5, 5, "constructed")


# ---------------------------------------------------------------- OBS3 (decision 0011)


def test_noise_of_two_runs_is_their_sample_stdev():
    """Rule 1 and 3: noise needs 2 runs, not more; it is the ddof-1 standard deviation."""
    assert noise([0.25, 0.75]) == pytest.approx(statistics.stdev([0.25, 0.75]))


def test_a_gain_equal_to_twice_the_noise_is_noise():
    """Rule 7: "larger than" is strict. Both arms have noise 0.25 exactly, so the bar is 0.5; the effect is 0.5."""
    base, cand = [0.0, 0.25, 0.5], [0.5, 0.75, 1.0]
    v = is_real_gain(base, cand)
    assert v.noise == 0.25 and v.effect == NOISE_MULTIPLE * v.noise
    assert not v.real and v.threshold == 0.5


def test_a_gain_equal_to_min_effect_is_not_real():
    """Rule 7: equal to ``min_effect`` (here above the 0.01 floor and with no noise) is not real."""
    v = is_real_gain([0.5] * 3, [0.75] * 3, min_effect=0.25)
    assert v.effect == 0.25 and v.noise == 0.0
    assert not v.real and v.threshold == 0.25
    assert is_real_gain([0.5] * 3, [0.76] * 3, min_effect=0.25).real


def test_a_gain_within_the_floor_tolerance_is_not_real():
    """Decision 0028 rule 15: a gain within 1e-12 of 0.01 is not real, including exactly 0.01 + 1e-12."""
    base, cand = [0.0] * 3, [FLOOR] * 3
    v = is_real_gain(base, cand)
    assert v.effect == FLOOR and v.noise == 0.0
    assert not v.real
    assert is_real_gain([0.0] * 3, [FLOOR + 1e-9] * 3).real


def test_min_effect_zero_is_allowed():
    """``min_effect`` must be finite and >= 0, so 0 itself is a valid bar (and then the 0.01 floor decides)."""
    assert is_real_gain([0.5] * 3, [0.6] * 3, min_effect=0.0).real
    assert not is_real_gain([0.5] * 3, [0.505] * 3, min_effect=0).real


def test_a_loss_is_reported_as_no_gain_not_as_noise():
    """A zero or negative effect is refused as "no gain", even with a quiet baseline: it is not a gain lost in noise."""
    for cand in ([0.5] * 3, [0.2] * 3, [0.45, 0.5, 0.55]):
        v = is_real_gain([0.5] * 3, cand)
        assert not v.real and v.reason.startswith("no gain"), v.reason


def test_a_verdict_is_immutable():
    v = is_real_gain([0.5] * 3, [0.8] * 3)
    with pytest.raises(dataclasses.FrozenInstanceError):
        v.real = False


# ---------------------------------------------------------------- E2 (decision 0028)


def test_exactly_min_seeds_seeds_are_enough():
    """Rule 8: E2 needs 5 seeds; 5 is accepted by both entry points and 4 is refused."""
    assert MIN_SEEDS == 5
    v = verify_gain(constant({"a": 0.5, "b": 0.8}), "a", "b", FIVE)
    assert v.real and v.n_baseline == v.n_candidate == 5
    a = attribute(["g"], by_arm({(): 0.5, ("g",): 0.8}), FIVE)
    assert a.total.real and a.genes["g"].n_baseline == 5
    with pytest.raises(ValueError):
        attribute(["g"], by_arm({(): 0.5, ("g",): 0.8}), FIVE[:4])


@pytest.mark.parametrize("bad", [2.0, "3", True, None])
def test_a_seed_that_is_not_a_plain_int_is_refused(bad):
    """Decision 0011 rule 10, used by E2: a seed is a plain int, checked for every seed (here the last one)."""
    seeds = [1, 2, 3, 4, 5, bad]
    with pytest.raises(ValueError):
        verify_gain(constant({"a": 0.5, "b": 0.8}), "a", "b", seeds)
    with pytest.raises(ValueError):
        attribute(["g"], by_arm({(): 0.5, ("g",): 0.8}), seeds)


def test_min_effect_zero_is_allowed_by_e2():
    assert verify_gain(constant({"a": 0.5, "b": 0.8}), "a", "b", FIVE, min_effect=0).real
    assert attribute(["g"], by_arm({(): 0.5, ("g",): 0.8}), FIVE, min_effect=0.0).total.real


@pytest.mark.parametrize("bad", [-0.5, -1e-9])
def test_a_negative_min_effect_is_refused_before_anything_runs(bad):
    """Every bad input raises ValueError (rule 9), and a bad ``min_effect`` is refused before ``run_fn`` is spent."""
    calls = []

    def run(version, seed):
        calls.append((version, seed))
        return 0.5

    with pytest.raises(ValueError, match="min_effect"):
        verify_gain(run, "a", "b", FIVE, min_effect=bad)
    with pytest.raises(ValueError, match="min_effect"):
        attribute(["g"], run, FIVE, min_effect=bad)
    assert calls == []


@pytest.mark.parametrize("bad", ["", "   ", "\t", 5, None])
def test_every_change_name_must_be_a_non_blank_str(bad):
    """Rule 4: change names are non-blank str; anything else is a ValueError (rule 9), never AttributeError."""
    with pytest.raises(ValueError):
        attribute(["ok", bad], lambda applied, seed: 0.5, FIVE)


@pytest.mark.parametrize("bad", ["", "  ", 7, None])
def test_a_gene_id_must_be_a_non_blank_str(bad):
    """Rule 14: a proposal's optional gene id is a non-blank str; anything else is a ValueError, not AttributeError."""
    with pytest.raises(ValueError):
        organ_scores([{"organ": "o", "gain": 0.2, "real": True, "gene": bad}])
    assert organ_scores([{"organ": "o", "gain": 0.2, "real": True, "gene": "g1"}]) == {"o": 0.2}


def test_unattributed_is_minus_credited_when_the_total_is_not_real():
    """Rule 13: the real total gain counts as 0 when the total is not real."""
    a = attribute(["g"], by_arm({(): 0.5, ("g",): 0.5}), FIVE)
    assert not a.total.real and a.credited == 0.0
    assert a.unattributed == 0.0 and a.as_dict()["unattributed"] == 0.0
    total = verdict(0.005, 0.01)
    gene = verdict(0.25, 0.01, real=True)
    assert Attribution(total, {"g": gene}).unattributed == -0.25


def test_missing_credit_equal_to_the_threshold_is_still_complete():
    """Rule 13: incomplete only when the missing credit is larger than the total's threshold."""
    total = verdict(0.75, 0.25, real=True)
    a = Attribution(total, {"g": verdict(0.5, 0.01, real=True)})
    assert a.unattributed == 0.25 == total.threshold
    assert a.complete and a.as_dict()["complete"] is True
    assert not Attribution(total, {"g": verdict(0.25, 0.01, real=True)}).complete


def test_an_attribution_is_immutable():
    a = attribute(["g"], by_arm({(): 0.5, ("g",): 0.8}), FIVE)
    with pytest.raises(dataclasses.FrozenInstanceError):
        a.total = a.genes["g"]


def test_min_effect_is_keyword_only_and_the_rest_may_be_named():
    """The documented signatures: ``min_effect`` after ``*``; the leading parameters are ordinary ones."""
    run = constant({"a": 0.5, "b": 0.8})
    assert verify_gain(run_fn=run, baseline="a", candidate="b", seeds=FIVE).real
    with pytest.raises(TypeError):
        verify_gain(run, "a", "b", FIVE, 0.1)
    arm_run = by_arm({(): 0.5, ("g",): 0.8})
    assert attribute(changes=["g"], run_fn=arm_run, seeds=FIVE).total.real
    with pytest.raises(TypeError):
        attribute(["g"], arm_run, FIVE, 0.1)


def test_the_gate_annotations_resolve():
    """Annotations are strings (``from __future__ import annotations``); tools that evaluate them must not break."""
    verify_gain(constant({"a": 0.5, "b": 0.8}), "a", "b", FIVE, min_effect=0.1)
    for module in (attribution, causal):
        for name, fn in vars(module).items():
            if inspect.isfunction(fn) and fn.__module__ == module.__name__:
                hints = typing.get_type_hints(fn)
                if "min_effect" in hints:
                    assert hints["min_effect"] == (float | None), name
    assert typing.get_type_hints(is_real_gain)["min_effect"] == (float | None)


# ---------------------------------------------------------------- E2 rule 14: real harm, by the same OBS3 rules


def harm_of(full, without, min_effect=None):
    """The one gene's proposal when the score with it is ``full`` and without it ``without``."""
    a = attribute(["g"], by_arm({(): without, ("g",): full}), FIVE, min_effect=min_effect)
    (p,) = a.proposals({"g": "o"})
    return a.genes["g"], p


def test_harm_of_a_float_noisy_one_hundredth_is_not_real():
    """0.71 - 0.70 is a hair above 0.01 in floats; the 1e-12 tolerance (rule 15) makes it not real either way."""
    gene, p = harm_of(0.70, 0.71)
    assert -gene.effect > MIN_REAL_GAIN and -gene.effect <= FLOOR and gene.threshold == MIN_REAL_GAIN
    assert p["real"] is False and not is_real_gain([0.70] * 5, [0.71] * 5).real


def test_harm_equal_to_the_floor_plus_tolerance_is_not_real():
    gene, p = harm_of(0.0, FLOOR)
    assert -gene.effect == FLOOR
    assert p["real"] is False
    gene, p = harm_of(0.0, FLOOR + 1e-9)
    assert p["real"] is True and p["gain"] < 0


def test_harm_equal_to_min_effect_is_not_real():
    gene, p = harm_of(0.5, 0.75, min_effect=0.25)
    assert -gene.effect == 0.25 == gene.threshold
    assert p["real"] is False
    assert harm_of(0.5, 0.76, min_effect=0.25)[1]["real"] is True


def test_harm_inside_the_noise_is_not_real():
    """Noise 0.25 per arm makes the bar 0.5; a 0.25 harm is above the 0.01 floor but inside the noise."""
    gene = verdict(-0.25, 0.5, noise_=0.25)
    (p,) = Attribution(verdict(0.0, 0.5), {"g": gene}).proposals({"g": "o"})
    assert p["real"] is False


# ---------------------------------------------------------------- properties (pinned: same examples every run)

GRID = st.sampled_from([k / 100 for k in range(101)])
ARM = st.lists(GRID, min_size=5, max_size=5)
MIN_EFFECT = st.one_of(st.none(), st.sampled_from([0.0, 0.01, 0.05, 0.1, 0.25]))


@settings(derandomize=True, max_examples=150, deadline=None, database=None)
@given(full=ARM, without=ARM, min_effect=MIN_EFFECT)
def test_property_harm_is_real_exactly_when_removing_the_gene_is_a_real_gain(full, without, min_effect):
    """Rule 14: a gene's ``real`` in its proposal is its own verdict, or the OBS3 verdict of removing it."""
    scores = {(): dict(zip(FIVE, without)), ("g",): dict(zip(FIVE, full))}
    a = attribute(["g"], lambda applied, seed: scores[applied][seed], FIVE, min_effect=min_effect)
    gene = a.genes["g"]
    (p,) = a.proposals({"g": "o"})
    removal = is_real_gain(full, without, min_effect)
    assert gene == is_real_gain(without, full, min_effect)
    assert p["real"] == (gene.real or removal.real)
    assert not (gene.real and removal.real)


@settings(derandomize=True, max_examples=200, deadline=None, database=None)
@given(base=ARM, cand=ARM, min_effect=MIN_EFFECT)
def test_property_a_gain_is_real_only_when_larger_than_every_bar(base, cand, min_effect):
    """Rule 7 against an independent restatement of it."""
    v = is_real_gain(base, cand, min_effect)
    effect = statistics.fmean(cand) - statistics.fmean(base)
    bar = NOISE_MULTIPLE * max(statistics.stdev(base), statistics.stdev(cand))
    expected = effect > bar and (min_effect is None or effect > min_effect) and effect > FLOOR
    assert v.real is expected
    assert v.threshold == max(bar, min_effect or 0.0, MIN_REAL_GAIN)
