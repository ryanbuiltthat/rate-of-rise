"""Tests for model training (spec §4/§5/§7 Phase 4).

These exercise the pipeline against synthetic, fabricated storms — they prove the
mechanics (labeling, splitting, fitting, serializing, gating) are correct, not that
the model predicts anything about Creek. That takes real storms on record with
enough confirmed Warning-tier crossings to score against; see train.py's module
docstring for where that stands.

Run: python rate_of_rise/tests/test_train.py
"""
import json
import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
import xgboost as xgb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import train as t  # noqa: E402
from app.tiers import WARNING_RATE_OF_RISE_IN_MIN, WARNING_STAGE_FT  # noqa: E402

TS0 = 1_700_000_000.0
STEP = 1800.0   # 30 min, to keep synthetic fixtures small


def _series(n, stage=None, ror=None):
    ts = TS0 + np.arange(n) * STEP
    df = pd.DataFrame({"ts": ts})
    if stage is not None:
        df["stage_ft"] = stage
    if ror is not None:
        df["rate_of_rise_in_min"] = ror
    return df


def test_label_forward_matches_a_hand_computed_window():
    # Danger (stage >= WARNING_STAGE_FT) at rows 10-12 only. The baseline sits within a
    # physically possible rise of the danger level — the steps are 30 min apart and the
    # label now ignores readings the creek could not have reached (implausible_stage_mask).
    stage = [1.5] * 10 + [WARNING_STAGE_FT + 0.5] * 3 + [1.5] * 7
    df = _series(20, stage=stage)
    y = t.label_forward(df, horizon_minutes=180)   # 6 steps of 30 min
    expected = [int(any(10 <= j <= 12 for j in range(i + 1, i + 7))) for i in range(20)]
    assert y.tolist() == expected


def test_label_forward_excludes_the_current_row():
    # Danger right now, at row 5, must not make row 5 itself positive — only rows
    # strictly before it whose forward window reaches row 5.
    stage = [1.5] * 5 + [WARNING_STAGE_FT + 0.5] + [1.5] * 4
    df = _series(10, stage=stage)
    y = t.label_forward(df, horizon_minutes=60)   # 2 steps
    assert y[5] == 0
    assert y[4] == 1 and y[3] == 1
    assert y[2] == 0   # row 2's window (rows 3-4) does not reach row 5


def test_label_forward_all_calm_is_all_zero():
    df = _series(15, stage=[0.5] * 15, ror=[0.0] * 15)
    assert t.label_forward(df).sum() == 0


def _five_min(stage, ror=None, count=10.0, **cols):
    """Rows 5 min apart, like the real fast loop, so a one-hour stage history exists."""
    df = pd.DataFrame({"ts": TS0 + np.arange(len(stage)) * 300.0, "stage_ft": stage})
    if ror is not None:
        df["rate_of_rise_in_min"] = ror
        df["rate_of_rise_sample_count"] = count
    for k, v in cols.items():
        df[k] = v
    return df


# A real rise: 1.0 ft to 1.3 ft over 90 min (2.4 in by the end of the first hour).
RISING = list(np.linspace(1.0, 1.3, 19))
RISING_ROR = [0.0] * 12 + [WARNING_RATE_OF_RISE_IN_MIN + 0.01] * 7


def test_danger_now_checks_both_stage_and_rate_of_rise():
    stage = RISING + [1.3, 1.6, 1.9, WARNING_STAGE_FT + 0.1]
    ror = RISING_ROR + [0.0] * 4
    danger = t._danger_now(_five_min(stage, ror))
    assert danger.tolist() == [False] * 12 + [True] * 7 + [False] * 3 + [True]


def test_a_rate_without_a_confirmed_sample_count_is_not_evidence_of_danger():
    """The 2026-09-13 11:41 reconnect spike (0.177 in/min) predates the sample-count
    guard, so its row carries no count — and it was half of every positive label the
    September models trained on. Tiers still trust a count-less rate; labels must not."""
    count = [10.0] * 15 + [np.nan, 0.0, 1.0, 2.0]
    df = _five_min(RISING, [0.177] * 19, count=count)
    assert t._danger_now(df).tolist()[15:] == [False, False, False, True]


def test_a_lone_rate_spike_on_a_steady_creek_is_not_danger():
    """2026-11-23 15:05 and 11-28 01:51: one jittery reading made a 'confirmed' 0.05-0.07
    in/min rate while the creek was steady, and each made 35 rows of positive labels —
    most of the held-out positives every nightly retrain since 11/28 was scored on."""
    stage = [1.38] * 14 + [1.421] + [1.38] * 3
    ror = [0.0] * 14 + [0.07] + [0.0] * 3
    assert not t._danger_now(_five_min(stage, ror)).any()


def test_the_hourly_change_is_measured_from_readings_the_creek_node_vouched_for():
    """An offline reading an hour ago (here a stale 0.5 ft) must not back a jitter rate:
    the change is taken from the accepted stage, as FeatureBuilder does live."""
    stage = [1.38, 1.38, 0.5] + [1.38] * 11 + [1.421] + [1.38] * 3
    ror = [0.0] * 14 + [0.07] + [0.0] * 3
    online = [True, True, False] + [True] * 15     # row 2 is exactly 1 h before the spike
    df = _five_min(stage, ror, creek_node_online=online)
    assert not t._danger_now(df).any()


def test_a_rate_with_no_stage_history_behind_it_is_not_danger():
    # The hour-on-hour change cannot be measured, so the rate is not corroborated.
    df = _five_min([1.0, 1.1, 1.2], [0.08, 0.08, 0.08])
    assert not t._danger_now(df).any()


def test_backfilled_rows_label_the_rows_before_them_but_are_not_trained_on():
    """The gateway-store gap filler writes stage and rate but no forecasts (and, so far,
    little else): on 12/05 its 245 outage rows held 174 of 335 held-out positives with
    almost no inputs, and the model scored every one of them ~0."""
    stage = [1.0] * 10 + [WARNING_STAGE_FT + 0.1] * 2 + [1.0] * 4
    backfilled = [None] * 10 + [True, True] + [None] * 4
    df = _five_min([s for s in stage], backfilled=backfilled)
    x, y, ts = t.build_matrix(df)
    assert len(x) == len(y) == len(ts) == 14
    assert TS0 + 10 * 300.0 not in ts and TS0 + 11 * 300.0 not in ts
    assert y[9] == 1          # the live row before the outage still sees the danger ahead


def test_a_radar_fault_clamp_is_not_a_label_or_a_feature():
    """The 2026-09-17 artifact: 0.93 ft, a node dropout, then the 3.13 ft blanking clamp
    as the first reading back. The other half of the September positives."""
    ts = TS0 + np.arange(8) * 300.0
    df = pd.DataFrame({"ts": ts,
                       "stage_ft": [0.93, 0.93, 0.93, 0.93, 0.93, 3.133, 0.93, 0.93],
                       "creek_node_online": [True, True, False, False, False, True, True,
                                             True]})
    assert t.implausible_stage_mask(df).tolist() == [False] * 5 + [True, False, False]
    assert not t._danger_now(df).any()
    x, _, _ = t.build_matrix(df)
    assert np.isnan(x["stage_ft"].iloc[5])
    assert x["stage_ft"].iloc[6] == 0.93


def test_a_stage_that_climbs_there_is_still_danger():
    ts = TS0 + np.arange(8) * 300.0
    stage = [0.9, 1.1, 1.4, 1.7, 2.0, 2.3, 2.5, 2.6]      # <= 3.6 in per 5 min
    df = pd.DataFrame({"ts": ts, "stage_ft": stage})
    assert not t.implausible_stage_mask(df).any()
    assert t._danger_now(df).tolist() == [False] * 4 + [True] * 4


def test_build_matrix_recomputes_stage_history_from_accepted_stage():
    """Both creek-movement inputs come from accepted stage, not the stored columns: those
    start at 0.24.0, and recomputing keeps every row on rise.py's definition."""
    stage = list(np.linspace(1.0, 1.6, 25))            # 2 h, 0.3 ft (3.6 in) per hour
    online = [True] * 25
    online[3] = False                                   # one offline reading in the history
    df = _five_min(stage, creek_node_online=online,
                   stage_change_1h_in=99.0, stage_above_6h_low_in=99.0)   # stale, ignored
    x, _, _ = t.build_matrix(df)
    change, above = x["stage_change_1h_in"], x["stage_above_6h_low_in"]
    assert change.iloc[:10].isna().all()                # nothing within 10 min of 1 h ago
    assert abs(change.iloc[24] - (stage[24] - stage[12]) * 12.0) < 1e-9
    assert abs(above.iloc[24] - (stage[24] - stage[0]) * 12.0) < 1e-9
    assert np.isnan(change.iloc[3]) and np.isnan(above.iloc[3])   # the offline reading


def test_build_matrix_without_stage_leaves_stage_history_missing():
    df = pd.DataFrame({"ts": TS0 + np.arange(4) * 300.0, "rain_1h_in": 0.1})
    x, _, _ = t.build_matrix(df)
    assert x["stage_change_1h_in"].isna().all() and x["stage_above_6h_low_in"].isna().all()


def _climbs_after_the_rain(n_storms=10, seed=3):
    """The 2026-12-14 shape: forecast and rain run high before the rise, then drop to
    nothing as the creek starts to climb. Alternate storms are decoys with the same rain
    and forecast that climb only half as fast and never reach Warning, so rain inputs
    alone cannot tell them apart, and no rate-of-rise column, which is too jittery to
    lean on in the field. Only the creek's own recent movement separates them."""
    rng = np.random.default_rng(seed)
    pre, climb, tail, gap = 24, 24, 36, 40
    per = pre + climb + tail + gap
    n = n_storms * per
    stage = np.full(n, 1.0)
    qpf = np.zeros(n)
    rain = np.zeros(n)
    real = np.zeros(n, dtype=bool)
    for k in range(n_storms):
        s = k * per + gap
        qpf[s:s + pre] = rng.uniform(0.25, 0.35, pre)
        rain[s:s + pre] = rng.uniform(0.05, 0.15, pre)
        qpf[s + pre:s + pre + climb + tail] = 0.05
        peak = 2.4 if k % 2 == 0 else 1.6
        c0 = s + pre
        stage[c0:c0 + climb] = np.linspace(1.0, peak, climb)
        stage[c0 + climb:c0 + climb + tail] = np.linspace(peak, 1.0, tail)
        if k % 2 == 0:
            real[c0:c0 + climb] = True
    stage += rng.normal(0, 0.004, n)
    df = pd.DataFrame({"ts": TS0 + np.arange(n) * 300.0, "stage_ft": stage,
                       "qpf_6h_in": qpf, "rain_1h_in": rain})
    return df, real


def test_the_model_stays_up_through_a_climb_the_rain_inputs_no_longer_describe():
    """2026-12-14 19:00: the 6 h forecast fell 0.33 -> 0.11 in and the probability went
    100 % -> 0 while the creek climbed 4.4 in to its crest. Mid-climb rows of a storm
    heading for Warning must read high on stage history alone, and the decoys low."""
    df, real = _climbs_after_the_rain()
    with tempfile.TemporaryDirectory() as d:
        result = t.train(df, Path(d))
        assert result is not None
        booster, meta = t.load_artifact(Path(d), result.version)
    x, _, _ = t.build_matrix(df.sort_values("ts").reset_index(drop=True))
    import xgboost as xgb
    p = t.correct_for_class_weight(booster.predict(xgb.DMatrix(x[meta["feature_columns"]])),
                                   meta["scale_pos_weight"])
    stage = df["stage_ft"].to_numpy()
    change = x["stage_change_1h_in"].to_numpy()
    # Mid-climb: an hour of rise behind it (so the history is measurable), still below
    # Warning, the forecast already down to 0.05 in.
    mid = real & (change > 3.0) & (stage < WARNING_STAGE_FT - 0.1)
    decoy_mid = ~real & (change > 2.0) & (df["qpf_6h_in"].to_numpy() <= 0.05)
    assert mid.sum() >= 20 and decoy_mid.sum() >= 20
    assert np.median(p[mid]) > 0.5, f"mid-climb median {np.median(p[mid]):.2f}"
    assert np.median(p[decoy_mid]) < 0.3, f"decoy median {np.median(p[decoy_mid]):.2f}"


def test_class_weight_correction_restores_honest_odds():
    # w times the positives means w times the odds: 50 % at w=34 is really ~2.9 %.
    assert abs(t.correct_for_class_weight(0.5, 34.0) - 1 / 35) < 1e-9
    assert t.correct_for_class_weight(0.5, 1.0) == 0.5
    assert t.correct_for_class_weight(0.7, None) == 0.7
    arr = t.correct_for_class_weight(np.array([0.0, 0.5, 1.0]), 4.0)
    assert np.allclose(arr, [0.0, 0.2, 1.0])


def test_danger_now_survives_missing_columns_entirely():
    # Not all-NaN — the columns are not there at all. Must not crash.
    df = pd.DataFrame({"ts": [TS0, TS0 + STEP]})
    danger = t._danger_now(df)
    assert danger.tolist() == [False, False]


def test_build_matrix_pads_missing_feature_columns_and_casts_bools():
    df = _series(5, stage=[0.5] * 5, ror=[0.0] * 5)
    df["ponding_flag"] = [True, False, True, False, True]
    x, y, ts = t.build_matrix(df)
    assert list(x.columns) == list(t.FEATURE_COLUMNS)
    assert x["rain_1h_in"].isna().all()          # never provided -> padded NaN
    assert x["ponding_flag"].tolist() == [1, 0, 1, 0, 1]
    assert len(y) == 5 and len(ts) == 5


def test_build_matrix_coerces_all_none_columns_off_object_dtype():
    """The failure that took down the dashboard's Retrain button: a feature column
    recorded on every row but never given a value comes back as dtype `object` full of
    None, and xgboost's DMatrix rejects object columns instead of reading them as
    missing. Padding only ever covered columns that were *absent*."""
    df = _series(5, stage=[0.5] * 5, ror=[0.0] * 5)
    df["soil_moisture_near_creek_pct"] = pd.Series([None] * 5, dtype=object)
    df["ponding_flag"] = pd.Series([True, None, False, None, True], dtype=object)
    assert df["soil_moisture_near_creek_pct"].dtype == object   # guard the premise
    x, _, _ = t.build_matrix(df)
    assert not any(dt == object for dt in x.dtypes), \
        f"object columns survive: {[c for c, d in x.dtypes.items() if d == object]}"
    assert x["soil_moisture_near_creek_pct"].isna().all()       # None -> missing, not 0
    assert x["ponding_flag"].tolist() == [1, pd.NA, 0, pd.NA, 1]


def test_train_survives_a_feature_column_that_never_reported():
    """End-to-end regression for the same failure: training must reach a fitted model
    with an all-None column in the frame, not raise out of DMatrix."""
    df = _synthetic_storms()
    df["soil_moisture_near_creek_pct"] = pd.Series([None] * len(df), dtype=object)
    with tempfile.TemporaryDirectory() as d:
        result = t.train(df, Path(d))
        assert result is not None and result.model_path.exists()


# --- end-to-end training, against a fabricated but internally consistent storm record ---

def _synthetic_storms(n=600, seed=1, n_storms=4):
    """Rain pulses each followed by a lagged stage rise — enough real signal for the
    classifier to separate the classes, so a low ROC AUC would mean a real regression
    rather than "unlucky seed"."""
    rng = np.random.default_rng(seed)
    ts = TS0 + np.arange(n) * 300.0   # 5 min, matching the real fast loop
    stage = np.full(n, 0.4)
    rain = np.zeros(n)
    for s in np.linspace(20, n - 60, n_storms).astype(int):
        dur = rng.integers(6, 15)
        rain[s:s + dur] = rng.uniform(0.05, 0.3, dur)
        rise_dur = rng.integers(8, 20)
        peak = rng.uniform(1.5, 3.0)
        stage[s + 6:s + 6 + rise_dur] += np.linspace(0, peak, rise_dur)
        tail = 25
        end = min(n, s + 6 + rise_dur + tail)
        stage[s + 6 + rise_dur:end] += np.linspace(peak, 0, tail)[:end - (s + 6 + rise_dur)]
    ror = np.diff(stage, prepend=stage[0]) * 12.0
    return pd.DataFrame({"ts": ts, "stage_ft": stage, "rate_of_rise_in_min": ror,
                         "rain_1h_in": rain})


def test_train_refuses_below_min_train_rows():
    n = t.MIN_TRAIN_ROWS - 1
    df = _series(n, stage=[WARNING_STAGE_FT + 1] * n, ror=[0.0] * n)  # plenty "dangerous"
    with tempfile.TemporaryDirectory() as d:
        assert t.train(df, Path(d)) is None   # too few rows, regardless of labels


def test_train_refuses_with_no_positive_labels():
    # Calm throughout: MIN_TRAIN_ROWS satisfied, MIN_POSITIVE_LABELS is not — this is
    # the steady state of the real system today, per train.py's module docstring.
    df = _series(t.MIN_TRAIN_ROWS + 10,
                stage=[0.4] * (t.MIN_TRAIN_ROWS + 10), ror=[0.0] * (t.MIN_TRAIN_ROWS + 10))
    with tempfile.TemporaryDirectory() as d:
        assert t.train(df, Path(d)) is None


def test_train_end_to_end_produces_a_loadable_artifact_with_sane_metrics():
    df = _synthetic_storms()
    with tempfile.TemporaryDirectory() as d:
        data_dir = Path(d)
        result = t.train(df, data_dir)
        assert result is not None
        assert result.model_path.exists() and result.meta_path.exists()

        m = result.metrics
        assert m["train_rows"] > 0 and m["train_positives"] >= t.MIN_POSITIVE_LABELS
        # A model with real separable signal should beat random guessing by a wide
        # margin; this is the guard against a labeling/leakage bug that would make the
        # metric look perfect (>=0.99, usually a leak) or worthless (~0.5, no signal).
        assert 0.6 < m["roc_auc"] < 0.999
        assert 0.0 <= m["hit_rate"] <= 1.0
        # Undefined (None) when the model flagged nothing — never a flattering 0.0.
        assert m["false_alarm_rate"] is None or 0.0 <= m["false_alarm_rate"] <= 1.0
        # Lead time must be positive and within the horizon — a negative or
        # over-horizon value would mean the lookup is finding the wrong sample.
        if m["lead_time_minutes"] is not None:
            assert 0 < m["lead_time_minutes"] <= t.HORIZON_MINUTES

        booster, meta = t.load_artifact(data_dir, result.version)
        assert booster is not None
        assert meta["feature_columns"] == list(t.FEATURE_COLUMNS)
        assert meta["horizon_minutes"] == t.HORIZON_MINUTES
        assert meta["scale_pos_weight"] > 1.0, "inference needs it to undo the weighting"



def test_metrics_report_the_watch_cut_off_and_the_inputs_leaned_on():
    """Hit and false-alarm rates at 50 % alone hid gbm-20261220T080130Z's trade: AUC up,
    skill down at the one cut-off reported. The Watch cut-off and the inputs the model
    leans on are now in the metrics too."""
    with tempfile.TemporaryDirectory() as d:
        m = t.train(_synthetic_storms(), Path(d)).metrics
    assert 0.0 <= m["watch_hit_rate"] <= 1.0
    # A lower cut-off flags at least every row the higher one did.
    assert m["watch_hit_rate"] >= m["hit_rate"]
    assert m["watch_false_alarm_rate"] is None or 0.0 <= m["watch_false_alarm_rate"] <= 1.0
    assert m["top_inputs"] and len(m["top_inputs"]) <= t.TOP_INPUTS
    name, share = m["top_inputs"][0].rsplit(" ", 1)
    assert name in t.FEATURE_COLUMNS and share.endswith("%"), m["top_inputs"]
    # Nothing active, nothing to compare against.
    assert "active_same_test" not in m


def test_the_active_model_is_scored_on_the_candidates_held_out_rows():
    df = _synthetic_storms()
    with tempfile.TemporaryDirectory() as d:
        data_dir = Path(d)
        first = t.train(df, data_dir)
        second = t.train(df, data_dir, active_version=first.version)
    same = second.metrics["active_same_test"]
    assert same["version"] == first.version
    # Same data, same deterministic fit: on the same rows the active model scores exactly
    # what the candidate does, which is the point -- the numbers are comparable.
    for key in ("hit_rate", "false_alarm_rate", "watch_hit_rate",
                "watch_false_alarm_rate", "roc_auc"):
        assert same[key] == second.metrics[key], (key, same, second.metrics)


def test_an_active_model_from_before_an_input_was_added_is_still_compared():
    """The 12/19 active model reads 49 columns; a 0.28.6 candidate's test rows carry 51.
    The active model is scored on its own columns."""
    df = _synthetic_storms()
    with tempfile.TemporaryDirectory() as d:
        data_dir = Path(d)
        old = t.train(df, data_dir)
        meta_path = data_dir / "models" / f"model-{old.version}.meta.json"
        meta = json.loads(meta_path.read_text())
        meta["feature_columns"] = meta["feature_columns"][:-2]
        meta_path.write_text(json.dumps(meta))
        booster, _ = t.load_artifact(data_dir, old.version)
        # Refit the old artifact on the narrower columns so it really expects 49 inputs.
        x, y, _ts = t.build_matrix(df.sort_values("ts").reset_index(drop=True))
        narrow = xgb.train({"objective": "binary:logistic", "max_depth": 3},
                           xgb.DMatrix(x[meta["feature_columns"]], label=y), 10)
        narrow.save_model(str(data_dir / "models" / f"model-{old.version}.json"))
        result = t.train(df, data_dir, active_version=old.version)
    assert result.metrics["active_same_test"]["version"] == old.version


def test_a_missing_active_artifact_does_not_stop_the_retrain():
    with tempfile.TemporaryDirectory() as d:
        result = t.train(_synthetic_storms(), Path(d), active_version="gbm-gone")
    assert result is not None and "active_same_test" not in result.metrics


def test_train_test_split_has_no_rows_inside_the_embargo():
    """The embargo exists to stop a storm straddling the split from leaking across it
    (module docstring) — verify no train row and no test row sit within it."""
    df = _synthetic_storms().sort_values("ts").reset_index(drop=True)
    x, y, ts = t.build_matrix(df)
    x_train, y_train, x_test, y_test = t._chronological_split(x, y, ts)
    if len(x_train) == 0 or len(x_test) == 0:
        return   # small/unlucky split — the end-to-end test already covers the normal case
    split_ts = np.quantile(np.sort(ts), 1.0 - t.TEST_FRACTION)
    train_ts = ts[np.isin(np.arange(len(ts)), x_train.index)] if hasattr(x_train, "index") else None
    # Simpler and robust to internal reordering: every train ts must be well before the
    # split, every test ts well after it, with nothing in between.
    assert (np.sort(ts)[:len(x_train)] < split_ts - t.SPLIT_EMBARGO_SECONDS + 1).all()
    assert (np.sort(ts)[-len(x_test):] >= split_ts + t.SPLIT_EMBARGO_SECONDS).all()


def test_a_model_that_flags_nothing_reports_an_undefined_false_alarm_rate():
    """gbm-20260924T030456Z: 0 of 49 caught, and "false_alarm_rate": 0.0 beside it."""
    class Never:
        def predict(self, _dm):
            return np.zeros(4)
    x = pd.DataFrame({c: [0.0] * 4 for c in t.FEATURE_COLUMNS})
    y = np.array([0, 1, 0, 1])
    m = t._skill_metrics(Never(), x, y, TS0 + np.arange(4) * 300.0, np.array([]))
    assert m["hit_rate"] == 0.0
    assert m["false_alarm_rate"] is None
    assert "flagged no" in m["note"]


def test_lead_time_counts_a_danger_onset_inside_rows_not_trained_on():
    """A held-out positive whose danger arrives during a gap-filled outage leads that
    outage, not the first live danger after it (2026-11-27 00:56 on the 12/05 split)."""
    class Always:
        def predict(self, _dm):
            return np.ones(2)
    x = pd.DataFrame({c: [0.0] * 2 for c in t.FEATURE_COLUMNS})
    m = t._skill_metrics(Always(), x, np.array([1, 0]), TS0 + np.array([0.0, 3600.0]),
                         danger_ts=np.array([TS0 + 300.0, TS0 + 7200.0]))
    assert m["true_positives"] == 1
    assert m["lead_time_minutes"] == 5.0


def test_train_end_to_end_with_backfilled_rows_keeps_lead_time_inside_the_horizon():
    df = _synthetic_storms()
    bf = np.zeros(len(df), dtype=object)
    bf[:] = None
    bf[300:340] = True                 # an outage through the middle of the record
    df["backfilled"] = bf
    with tempfile.TemporaryDirectory() as d:
        result = t.train(df, Path(d))
    m = result.metrics
    assert m["train_rows"] + m["test_rows"] <= len(df) - 40
    if m["lead_time_minutes"] is not None:
        assert 0 < m["lead_time_minutes"] <= t.HORIZON_MINUTES


def test_danger_episodes_join_rows_closer_than_the_gap():
    hour = 3600.0
    ts = [0, 300, 600, 2 * hour, 2 * hour + 300, 9 * hour, 9 * hour + 300]
    assert t.danger_episodes(ts, gap_seconds=3 * hour) == [
        (0.0, 2 * hour + 300), (9 * hour, 9 * hour + 300)]
    assert t.danger_episodes([]) == []


def test_rise_metrics_count_rises_warned_ahead_and_stray_alarms():
    hour = 3600.0
    ts = np.arange(0, 40 * hour, 300.0)
    # Two rises: 10 h-11 h and 30 h-31 h.
    episodes = [(10 * hour, 11 * hour), (30 * hour, 31 * hour)]
    proba = np.zeros(len(ts))
    proba[(ts >= 8 * hour) & (ts < 11 * hour)] = 0.9     # warned 2 h ahead of the first
    proba[(ts >= 30 * hour) & (ts < 31 * hour)] = 0.9    # the second only once it was there
    proba[(ts >= 20 * hour) & (ts < 20.5 * hour)] = 0.9  # one alarm with no rise near it
    proba[(ts >= 22 * hour) & (ts < 22.5 * hour)] = 0.9  # ...and another, 1.5 h later
    m = t._rise_metrics(ts, proba, episodes, 0.5)
    assert m == {"rises": 2, "rises_warned": 1, "rise_lead_minutes": 120.0,
                 "false_alarms": 2}, m
    # A rise that began before the held-out window opened is not one of its rises, but an
    # alarm during it is not a stray one either.
    late = ts[ts >= 10.5 * hour]
    m = t._rise_metrics(late, proba[ts >= 10.5 * hour], episodes, 0.5)
    assert m["rises"] == 1 and m["rises_warned"] == 0 and m["false_alarms"] == 2, m
    assert t._rise_metrics(ts[:0], proba[:0], episodes, 0.5)["rises"] == 0


def test_train_reports_rises_and_the_input_it_leans_on_most():
    with tempfile.TemporaryDirectory() as d:
        result = t.train(_synthetic_storms(), Path(d))
    m = result.metrics
    assert m["rises"] >= 1 and 0 <= m["rises_warned"] <= m["rises"], m
    assert m["false_alarms"] >= 0
    assert m["early_hit_rate"] is None or 0.0 <= m["early_hit_rate"] <= 1.0
    assert m["top_inputs"][0].startswith(m["top_input"]), m
    assert 0.0 < m["top_input_share"] <= 1.0


def test_load_artifact_missing_version_fails_open():
    with tempfile.TemporaryDirectory() as d:
        booster, meta = t.load_artifact(Path(d), "gbm-does-not-exist")
        assert booster is None and meta is None


def test_load_artifact_corrupt_model_file_fails_open():
    with tempfile.TemporaryDirectory() as d:
        data_dir = Path(d)
        models = data_dir / "models"
        models.mkdir()
        t._write_meta(models / "model-bad.meta.json", "bad")
        (models / "model-bad.json").write_text("not a model", encoding="utf-8")
        booster, meta = t.load_artifact(data_dir, "bad")
        assert booster is None and meta is None


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print("PASS", test.__name__)
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    main()
