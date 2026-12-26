"""Plain-assert tests for ModelRegistry (no pytest dependency).

Run: python rate_of_rise/tests/test_registry.py
Exercises the promote/rollback pointer logic against a temp registry.json.
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.registry import (  # noqa: E402
    READY_MAX_FALSE_ALARM_RATE, READY_MIN_HIT_RATE, READY_MIN_ROC_AUC,
    READY_MIN_TEST_POSITIVES, READY_MIN_TEST_RISES, THRESHOLD_LABEL, ModelRegistry,
    RegistryError, plain_checks, promotion_readiness, readiness_checks)

# Stands in for a candidate a held-out split could actually score — and that caught some
# of it — so the pointer tests below promote without tripping the unvalidated warning.
VALIDATED = {"roc_auc": 0.8, "hit_rate": 0.6}


def fresh_registry():
    tmp = Path(tempfile.mkdtemp())
    return ModelRegistry(tmp), tmp


def test_empty_defaults():
    reg, _ = fresh_registry()
    snap = reg.snapshot()
    assert snap["active_version"] is None
    assert snap["candidate_version"] is None
    assert snap["history"] == []
    assert snap["event_count"] == 0


def test_promote_sets_active_and_clears_candidate():
    reg, _ = fresh_registry()
    reg.set_candidate("v1", {"roc_auc": 0.8})
    assert reg.snapshot()["candidate_version"] == "v1"
    assert reg.promote() == "v1"
    snap = reg.snapshot()
    assert snap["active_version"] == "v1"
    assert snap["candidate_version"] is None
    assert snap["active_metrics"] == {"roc_auc": 0.8}


def test_promote_pushes_previous_active_to_history():
    reg, _ = fresh_registry()
    reg.set_candidate("v1", VALIDATED)
    reg.promote()
    reg.set_candidate("v2", VALIDATED)
    reg.promote()
    snap = reg.snapshot()
    assert snap["active_version"] == "v2"
    # The threshold entry behind v1 is the state the first promotion came from, and is
    # what makes that first promotion undoable.
    assert snap["history"] == ["v1", THRESHOLD_LABEL]


def test_rollback_restores_previous_and_keeps_demoted_as_candidate():
    reg, _ = fresh_registry()
    reg.set_candidate("v1", VALIDATED)
    reg.promote()
    reg.set_candidate("v2", VALIDATED)
    reg.promote()  # active=v2, history=[v1]
    assert reg.rollback() == "v1"
    snap = reg.snapshot()
    assert snap["active_version"] == "v1"
    assert snap["candidate_version"] == "v2"  # demoted, not lost
    assert snap["history"] == [THRESHOLD_LABEL]


def test_promote_without_candidate_raises():
    reg, _ = fresh_registry()
    try:
        reg.promote()
    except RegistryError:
        pass
    else:
        raise AssertionError("expected RegistryError")


def test_rollback_with_nothing_active_raises():
    reg, _ = fresh_registry()
    try:
        reg.rollback()
    except RegistryError:
        pass
    else:
        raise AssertionError("expected RegistryError")


def test_first_promotion_can_be_rolled_back_to_the_threshold_estimate():
    """The reported failure: promoting the first model ever produced was a one-way
    door, because promote() recorded nothing when there was no outgoing active."""
    reg, _ = fresh_registry()
    reg.set_candidate("v1", VALIDATED)
    reg.promote()
    assert reg.rollback() is None          # None = no ML model, threshold estimate
    snap = reg.snapshot()
    assert snap["active_version"] is None
    assert snap["candidate_version"] == "v1"   # demoted, still re-promotable
    assert snap["history"] == []


def test_rollback_recovers_a_registry_written_before_the_history_fix():
    """A registry left by the old promote(): a model is active with empty history.
    Rollback must reach the threshold estimate rather than stranding the operator."""
    reg, tmp = fresh_registry()
    reg.set_candidate("v1", VALIDATED)
    reg.promote()
    reg._data["history"] = []      # what the old code left on disk
    reg._save()

    stuck = ModelRegistry(tmp)
    assert stuck.active_version == "v1" and stuck.snapshot()["history"] == []
    assert stuck.rollback() is None
    assert stuck.active_version is None
    assert ModelRegistry(tmp).active_version is None    # and it persisted


def test_promote_warns_but_still_activates_an_unvalidated_candidate():
    """The metrics from the field: a test split with no positives in it, so nothing
    scored the model — yet promoting it put it in charge of Tier 3. The operator keeps
    the call; what they must not get is silence."""
    reg, _ = fresh_registry()
    reg.set_candidate("gbm-unscored", {
        "test_rows": 19, "test_positives": 0,
        "note": "test split is single-class; precision/recall/AUC undefined",
        "train_rows": 181, "train_positives": 36})
    assert reg.promote() == "gbm-unscored"     # allowed
    assert reg.active_version == "gbm-unscored"

    caveat = reg.warning()
    assert caveat is not None
    assert "never validated" in caveat
    assert "single-class" in caveat            # says *why*, not just "unvalidated"
    assert "Tier 3/4" in caveat                # and what it costs
    assert reg.snapshot()["active_validated"] is False


def test_a_scored_candidate_promotes_without_a_warning():
    reg, _ = fresh_registry()
    reg.set_candidate("gbm-scored", {"roc_auc": 0.82, "hit_rate": 0.7})
    assert reg.promote() == "gbm-scored"
    assert reg.warning() is None
    assert reg.snapshot()["active_validated"] is True


def test_the_warning_clears_when_the_model_is_rolled_back_out():
    reg, _ = fresh_registry()
    reg.set_candidate("gbm-unscored", {"note": "test split empty after embargo"})
    reg.promote()
    assert reg.warning() is not None
    assert reg.rollback() is None              # back to the threshold estimate
    # The threshold estimate makes no claim a held-out split could check, so it is not
    # "unvalidated" — it is a different kind of answer, and flagging it would be noise.
    assert reg.warning() is None
    assert reg.snapshot()["active_validated"] is True


def test_an_unvalidated_promotion_is_still_undoable():
    reg, _ = fresh_registry()
    reg.set_candidate("gbm-unscored", {"note": "test split empty after embargo"})
    reg.promote()
    assert reg.rollback() is None
    assert reg.snapshot()["candidate_version"] == "gbm-unscored"   # not lost


def test_persistence_round_trip():
    reg, tmp = fresh_registry()
    reg.set_candidate("v1", dict(VALIDATED, a=1))
    reg.promote()
    reg.set_event_count(7)
    reloaded = ModelRegistry(tmp)
    assert reloaded.active_version == "v1"
    assert reloaded.event_count == 7


def test_an_auc_that_caught_nothing_is_not_validated():
    """gbm-20260924T030456Z, from the field: AUC 0.608, hit rate 0.0 — it missed all 49
    held-out positives — and `active_validated: true` on the dashboard, because the old
    check only asked whether an AUC existed."""
    reg, _ = fresh_registry()
    reg.set_candidate("gbm-20260924T030456Z", {
        "test_rows": 595, "test_positives": 49, "hit_rate": 0.0,
        "false_alarm_rate": None, "roc_auc": 0.608, "true_positives": 0})
    reg.promote()
    caveat = reg.warning()
    assert caveat is not None and "none of the 49" in caveat, caveat
    assert reg.snapshot()["active_validated"] is False


def test_candidate_version_is_readable():
    reg, _ = fresh_registry()
    assert reg.candidate_version is None
    reg.set_candidate("v1", VALIDATED)
    assert reg.candidate_version == "v1"


# Clears every READY_* bar with a little room, so each test below breaks exactly one.
READY = {"roc_auc": 0.85, "hit_rate": 0.4, "false_alarm_rate": 0.2, "test_positives": 10}


def test_no_candidate_is_not_ready():
    snap = fresh_registry()[0].snapshot()
    assert snap["candidate_ready"] is False
    assert snap["candidate_ready_reason"] == "no candidate"


def test_a_candidate_clearing_every_bar_is_ready():
    reg, _ = fresh_registry()
    reg.set_candidate("gbm-good", READY)
    snap = reg.snapshot()
    assert snap["candidate_ready"] is True, snap
    assert "40%" in snap["candidate_ready_reason"]


def test_the_field_candidate_with_a_single_class_split_is_not_ready():
    """gbm-20260921T215321Z: 469 test rows, 0 positives — the case that prompted this."""
    ready, reason = promotion_readiness({
        "test_rows": 469, "test_positives": 0,
        "note": "test split is single-class; precision/recall/AUC undefined"})
    assert not ready
    assert "single-class" in reason


def test_each_ready_bar_is_enforced():
    for key, bad, needle in (
        ("test_positives", READY_MIN_TEST_POSITIVES - 1, "held-out positive"),
        ("roc_auc", READY_MIN_ROC_AUC - 0.01, "AUC"),
        ("hit_rate", READY_MIN_HIT_RATE - 0.01, "caught"),
        ("false_alarm_rate", READY_MAX_FALSE_ALARM_RATE + 0.01, "false-alarm"),
        ("false_alarm_rate", None, "undefined"),
    ):
        ready, reason = promotion_readiness(dict(READY, **{key: bad}))
        assert not ready, (key, bad)
        assert needle in reason, (key, reason)


def test_the_bars_are_inclusive():
    ready, _ = promotion_readiness({
        "roc_auc": READY_MIN_ROC_AUC, "hit_rate": READY_MIN_HIT_RATE,
        "false_alarm_rate": READY_MAX_FALSE_ALARM_RATE,
        "test_positives": READY_MIN_TEST_POSITIVES})
    assert ready


def test_the_2026_09_24_zero_hit_model_is_not_ready():
    ready, _ = promotion_readiness(
        {"roc_auc": 0.608, "hit_rate": 0.0, "false_alarm_rate": None, "test_positives": 49})
    assert not ready



# gbm-20261220T080130Z and the active gbm-20261219T080408Z on the same held-out rows.
# (The candidate's hit rate is nudged over the 0.28.8 bar so this still tests the
# comparison and not the bar.)
BEHIND_ACTIVE = dict(READY, hit_rate=0.36, false_alarm_rate=0.271,
                     watch_hit_rate=0.4, watch_false_alarm_rate=0.35,
                     active_same_test={"version": "gbm-20261219T080408Z",
                                       "hit_rate": 0.553, "false_alarm_rate": 0.097,
                                       "watch_hit_rate": 0.62, "watch_false_alarm_rate": 0.2,
                                       "roc_auc": 0.893})


def test_a_candidate_worse_than_active_on_the_same_rows_is_not_ready():
    ready, reason = promotion_readiness(BEHIND_ACTIVE)
    assert not ready
    assert "worse than active gbm-20261219T080408Z" in reason, reason
    assert "55%" in reason and "10%" in reason, reason


def test_a_trade_between_hits_and_false_alarms_is_left_to_the_operator():
    # Catches more at Watch, even though it is behind at Warning.
    trade = dict(BEHIND_ACTIVE, watch_hit_rate=0.7)
    assert promotion_readiness(trade)[0]
    # Catches less but alarms less too.
    quieter = dict(BEHIND_ACTIVE, false_alarm_rate=0.05)
    assert promotion_readiness(quieter)[0]


def test_metrics_without_a_comparison_are_judged_as_before():
    assert promotion_readiness(READY)[0]
    missing_watch = dict(BEHIND_ACTIVE, watch_hit_rate=None)
    assert promotion_readiness(missing_watch)[0]


# gbm-20261226T080431Z as the live registry held it (trained by 0.28.7, so no rise counts),
# the candidate that read "ready" on two row counts and prompted the 0.28.8 bars.
FIELD_20261226 = {
    "test_rows": 5789, "test_positives": 749, "hit_rate": 0.489, "false_alarm_rate": 0.037,
    "roc_auc": 0.906, "watch_hit_rate": 0.57, "watch_false_alarm_rate": 0.127,
    "top_inputs": ["qpf_6h_in 88%", "upstream_rain_24h_in 4%"],
    "active_same_test": {"version": "gbm-20261219T080408Z", "hit_rate": 0.363,
                         "false_alarm_rate": 0.049, "watch_hit_rate": 0.497,
                         "watch_false_alarm_rate": 0.114, "roc_auc": 0.922}}
# The same candidate scored rise by rise on the same held-out window.
BY_RISE = dict(FIELD_20261226, rises=7, rises_warned=5, rise_lead_minutes=149.0,
               false_alarms=1, top_input="qpf_6h_in", top_input_share=0.88)


def test_the_starting_bars_no_longer_pass():
    """What cleared 0.24.1's bars with room to spare (AUC 0.7, 40 % caught, 60 % false
    alarms) is not ready now."""
    ready, reason = promotion_readiness(
        {"roc_auc": 0.7, "hit_rate": 0.4, "false_alarm_rate": 0.6, "test_positives": 10})
    assert not ready
    assert "false-alarm" in reason, reason


def test_rises_are_counted_when_the_metrics_carry_them():
    ready, reason = promotion_readiness(BY_RISE)
    assert ready, reason
    assert "warned ahead of 5 of 7 rises" in reason, reason
    # Under half the rises warned ahead of: not ready, whatever the row counts say.
    ready, reason = promotion_readiness(dict(BY_RISE, rises_warned=3))
    assert not ready
    assert "warned ahead of 3 of 7" in reason, reason
    # One storm in the test window is not enough to judge on.
    ready, reason = promotion_readiness(
        dict(BY_RISE, rises=READY_MIN_TEST_RISES - 1, rises_warned=1))
    assert not ready
    assert "rise(s) in the held-out window" in reason, reason


def test_leaning_on_one_input_is_a_caution_not_a_bar():
    assert promotion_readiness(BY_RISE)[0]
    cautions = [c for c in readiness_checks(BY_RISE) if c["ok"] is None]
    assert len(cautions) == 1 and "88%" in cautions[0]["plain"], cautions
    assert "the 6-hour rain forecast" in cautions[0]["plain"]
    # Parsed from the "name 88%" strings on a candidate trained before 0.28.8.
    legacy = [c for c in readiness_checks(FIELD_20261226) if c["ok"] is None]
    assert len(legacy) == 1 and "88%" in legacy[0]["plain"], legacy
    spread = dict(BY_RISE, top_input_share=0.4)
    assert not [c for c in readiness_checks(spread) if c["ok"] is None]


def test_every_check_has_a_plain_line_and_the_snapshot_carries_them():
    lines = plain_checks(BY_RISE)
    assert all(line[0] in "✅❌⚠" for line in lines), lines
    assert any("5 of those 7 rises, typically 2 h 29 min ahead" in line for line in lines), lines
    assert any("right 96% of the time" in line and "1 separate alarm" in line
               for line in lines), lines
    for jargon in ("AUC", "held-out", "hit rate", "positives"):
        assert not any(jargon in line for line in lines), (jargon, lines)
    unscored = plain_checks({"test_rows": 469, "test_positives": 0,
                             "note": "test split is single-class"})
    assert len(unscored) == 1 and unscored[0].startswith("❌"), unscored
    reg, _ = fresh_registry()
    assert reg.snapshot()["candidate_checks"] == []
    reg.set_candidate("gbm-by-rise", BY_RISE)
    assert reg.snapshot()["candidate_checks"] == lines


def test_promoting_clears_readiness():
    reg, _ = fresh_registry()
    reg.set_candidate("gbm-good", READY)
    reg.promote()
    assert reg.snapshot()["candidate_ready"] is False


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("PASS", t.__name__)
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    main()
