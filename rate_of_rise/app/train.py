"""Model training (spec §4/§5/§7 Phase 4: "recalibrate/retrain, version model
artifact, log skill metrics").

This is the piece `model.py` has been calling out as a stub since Phase 2
("Phase 4: actually load models/<version>.pkl here"). It was code-complete and
unit-tested against synthetic fixtures — see `tests/test_train.py` — well before
it saw real data, because two things it depends on took time to arrive:

  * `stage_ft` and `rate_of_rise_in_min` were always None until the SEN0676 was
    mounted, and they are the only Warning-tier drivers (`tiers.py`). Both are
    live now, so the label this module builds is real, not permanently False —
    `train()` still correctly refuses to produce a model on a record with too
    few positives (see `MIN_POSITIVE_LABELS` below), but that is a per-retrain
    data question now, not a standing hardware gate.
  * `min_events_for_ml` (spec §5, ~10 captured storms via `storms.count()`) has
    also cleared, so retrain runs and produces real candidates.

Clearing both gates is not the same as having a trustworthy model, though:
with a record this short, a given retrain's held-out test split can still land
single-class (see `_skill_metrics`) or the chronological window can simply miss
every Warning-tier crossing that exists elsewhere in the record. Until a
candidate can be scored — and stays skillful across more than one retrain — the
threshold estimate in `model.py` remains the answer that drives alerts.

--- Label: forward-window Warning exceedance ---------------------------------

Target: "will stage or rate-of-rise reach Warning-tier levels within the next
`HORIZON_MINUTES`". Reuses `tiers.WARNING_STAGE_FT` / `WARNING_RATE_OF_RISE_IN_MIN`
directly rather than duplicating the numbers, so tuning a tier threshold and
retraining stay in sync.

Only one of the three horizons spec §5 asks for (+30 min / +1 h / +3 h) is
built. Three models tripling the untested surface for no validation ability
before real storms exist is the wrong trade; +3 h is kept because it is the
one that gives the most lead time to act, which is the entire point of the
project. The others are future work once real data can actually distinguish
whether a shorter horizon is more useful.

Stage regression — how high and how soon — is not built here. It lives in
`crest.py` (0.25.0), which learns from every rise rather than from Warning
crossings, and so can be scored long before this model can.

--- Where this model stands -------------------------------------------------

This classifier is the long-horizon path: it answers "will it reach Warning?"
directly, and it waits on the record to contain real Warning-level storms to
learn from and be tested against. The day-to-day ML is `rise.py` (will the creek
come up X in) and `crest.py` (how high, how soon), which every rain event trains.

--- Why xgboost -----------------------------------------------------------

Chosen for one concrete, current reason: it handles missing feature values
natively. Most rows in the live dataset have gaps — Google Floods needs a key
and a gauge Google models near the site, WU upstream needs 2 keys configured,
and stage/rate-of-rise are always None pre-hardware — and xgboost trains and
predicts through NaN without imputation,
where a hand-rolled model would need a missing-value strategy invented for
data whose actual missingness pattern is not yet known. `requirements.txt`
already carries it for exactly this (Addendum A.2), and the Dockerfile's
`libgomp1` exists only to support it.

--- Serialization -----------------------------------------------------------

xgboost's native JSON format (`Booster.save_model`), not pickle. Spec Addendum
A.7 names `model-<version>.pkl`; this deviates deliberately. A pickle ties the
artifact to the exact xgboost build that wrote it and executes arbitrary code
on load, neither of which is a trade worth making for a format whose only
consumer is this same codebase. A `.meta.json` sidecar carries the feature
column order, since the booster itself does not.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import xgboost as xgb
from sklearn.metrics import precision_score, recall_score, roc_auc_score

from .config import Config
from .features import stage_history_features
from .tiers import (WARNING_PROBABILITY, WARNING_RATE_OF_RISE_CONFIRM_SAMPLES,
                    WARNING_RATE_OF_RISE_IN_MIN, WARNING_RATE_OF_RISE_MIN_1H_CHANGE_IN,
                    WARNING_STAGE_FT, WATCH_PROBABILITY)

log = logging.getLogger("app.train")

HORIZON_MINUTES = 180          # +3h — see module docstring for why only one horizon

# A purge/embargo window around the chronological train/test split: rows within this
# many seconds of the split point are dropped from both sides. Without it, a storm
# straddling the split boundary would let the test set's label leak information the
# train set's features were built from (or vice versa) — the same row-level split you
# would use on i.i.d. data silently cheats on time series.
SPLIT_EMBARGO_SECONDS = HORIZON_MINUTES * 60
TEST_FRACTION = 0.2            # most recent 20% of the record, by time not row count

# Refuse to train below these. Both are about the label, not the feature count: a
# classifier fit on zero positives has learned "always predict no", which is not a
# threshold estimate with different math, it is a worse one with false confidence.
MIN_POSITIVE_LABELS = 2
MIN_TRAIN_ROWS = 50

# Numeric feature columns. Deliberately explicit rather than "every column in the
# frame": a stray column in the dataset (schema drift, a debugging field) must not
# silently become a model input just by existing.
FEATURE_COLUMNS = (
    "stage_ft", "rate_of_rise_in_min",
    "soil_moisture_mean_pct", "soil_moisture_near_house_pct",
    "soil_moisture_near_creek_pct", "ponding_flag",
    "rain_rate_in_hr", "rain_1h_in", "rain_3h_in", "rain_6h_in",
    "rain_24h_in", "rain_72h_in", "qpf_6h_in", "qpf_24h_in", "api_index_in",
    "upstream_rain_1h_in", "upstream_rain_3h_in", "upstream_rain_6h_in",
    "upstream_rain_24h_in", "upstream_rain_72h_in", "upstream_precip_today_in",
    "nwm_flow_cfs", "nwm_flow_max_cfs",
    "usgs_leggetts_gage_ft", "usgs_leggetts_flow_cfs", "usgs_leggetts_rise_3h_ft",
    "usgs_tunkhannock_gage_ft", "usgs_tunkhannock_flow_cfs",
    "usgs_tunkhannock_rise_3h_ft",
    "nws_flood_watch", "nws_flood_warning", "nws_flash_flood_warning",
    "nws_alert_count",
    "snow_water_equivalent_in", "temp_f", "rain_on_snow_flag",
    # 2g radar cell tracks. These were published and recorded from 0.13.0 but were
    # missing here, so the model could not see them — the one input that leads on the
    # dominant W/NW storm approach was excluded from the thing meant to predict it.
    "radar_cells_tracked", "radar_threat_cells", "radar_threat_eta_min",
    "radar_threat_max_dbz",
    # 2h WPC Excessive Rainfall Outlook. The only input that grades rain against what
    # the ground can absorb, on a day-scale horizon nothing else here reaches.
    "wpc_ero_day1_risk", "wpc_ero_day2_risk", "wpc_ero_day3_risk",
    # 2i Google Flood Forecasting. The only input that has already graded a river
    # against its own warning/danger thresholds rather than leaving that to us.
    # `google_flood_gauges` is deliberately absent: it counts how many gauges answered,
    # which is a property of Google's coverage and this add-on's search radius, not of
    # the weather, and a model given it would learn the day the coverage changed.
    "google_flood_severity", "google_flood_trend", "google_flood_gauge_mi",
    # 2j Google Flash Flood polygons. Unlike google_flood_gauges above, containment is
    # itself a weather signal (the site is or isn't inside a forecast flash-flood area),
    # not a coverage artifact, so all three ride along — same reasoning as severity/
    # trend rather than the gauge count.
    "google_flash_flood_likely", "google_flash_flood_highly_likely",
    "google_flash_flood_events",
    # The creek's own recent movement, as rise.py and crest.py have used since 0.24.0:
    # change over the last hour and height above the 6 h low, in inches. Without them the
    # model read a storm almost entirely through rain and forecast inputs, so when those
    # went quiet it fell to ~0 % while the creek was still climbing: on 2026-12-14 one NWS
    # grid update cut the 6 h forecast 0.33 -> 0.11 in at 19:00 and the probability went
    # 100 % -> 0 in five minutes, with the creek 4.4 in below a crest two hours away.
    # build_matrix recomputes both from accepted stage, so rows from before 0.24.0 count.
    "stage_change_1h_in", "stage_above_6h_low_in",
)
# Cast to 0/1 before handing to xgboost; everything else is already numeric-or-NaN.
BOOL_COLUMNS = ("ponding_flag", "rain_on_snow_flag")


@dataclass
class TrainResult:
    version: str
    metrics: dict
    model_path: Path
    meta_path: Path


def correct_for_class_weight(p: float, weight: float | None):
    """Undo `scale_pos_weight`'s inflation of a predicted probability.

    Weighting positives by w during training is equivalent to having w times as many of
    them, so the booster's odds come out w times too high. That is harmless for ranking
    (AUC) and disastrous for fixed cut-offs: the alert tiers compare the probability with
    20/50/80 %, and at the September 2026 record's w ≈ 34 an honest 3 % reads as 51 %.
    Dividing the odds by w restores them. Works on scalars and numpy arrays alike.
    """
    w = float(weight or 1.0)
    if w == 1.0:
        return p
    return p / (p + w * (1.0 - p))


def _num(df, col):
    return pd.to_numeric(df[col], errors="coerce") if col in df else None


def implausible_stage_mask(df):
    """Rows whose stage is a rise the creek could not have made — the dataset twin of
    FeatureBuilder._plausible_stage, so readings recorded before that guard existed are
    judged by it too. `df` must be sorted by ts.

    The two that matter today: the 2026-09-17 12:57 reading of 3.13 ft (a cold radar's 0,
    clamped to the range ceiling by the gateway, 26 in above the creek) and its 09-18
    sibling. Each made roughly 36 rows of "danger in the next 3 h" labels out of nothing.
    Rows the add-on already flagged (`stage_implausible`) are taken as flagged; offline
    rows neither count nor move the baseline, as in the live check.
    """
    mask = np.zeros(len(df), dtype=bool)
    stage = _num(df, "stage_ft")
    if stage is None:
        return pd.Series(mask, index=df.index)
    flagged = (df["stage_implausible"].astype("boolean").fillna(False).to_numpy(dtype=bool)
               if "stage_implausible" in df else np.zeros(len(df), dtype=bool))
    offline = (df["creek_node_online"].astype("boolean").eq(False).fillna(False)
               .to_numpy(dtype=bool) if "creek_node_online" in df
               else np.zeros(len(df), dtype=bool))
    max_rise = Config.max_stage_rise_in_min
    cap_min = Config.rate_of_rise_max_gap_minutes
    good = None
    for i, (ts, s) in enumerate(zip(df["ts"].to_numpy(dtype=float), stage.to_numpy())):
        if np.isnan(s) or offline[i]:
            continue
        if flagged[i]:
            mask[i] = True
            continue
        if good is not None:
            minutes = min(max((ts - good[0]) / 60.0, 1.0), cap_min)
            if (s - good[1]) * 12.0 > max_rise * minutes:
                mask[i] = True
                continue
        good = (ts, s)
    return pd.Series(mask, index=df.index)


def _stage_ok(df):
    """Rows whose stage reading counts: the creek node was reporting and the reading is
    physically plausible. Shared by the labels and the stage-history features so both see
    the same accepted stage."""
    ok = ~implausible_stage_mask(df)
    if "creek_node_online" in df:
        ok &= ~df["creek_node_online"].astype("boolean").eq(False).fillna(False)
    return ok


def _danger_now(df):
    """Row-wise Warning condition — the un-shifted signal `label_forward` looks ahead
    over. Matches tiers.py's own Warning rule so a tuned threshold and a retrained
    model never quietly disagree about what "dangerous" means.

    Stricter than tiers.py about *evidence*, because a label is permanent. Every positive
    the September 2026 models trained on was an artifact — a rate charged across a 2 h
    radio dropout, and a radar-fault stage reading — so:

      * stage counts only where the creek node was reporting and the reading is physically
        plausible (implausible_stage_mask);
      * rate of rise counts only where the row carries a confirmed gap-free sample count.
        The tiers trust a rate with no count (absence of evidence of a dropout), but rows
        without one predate the dropout guard — which is exactly where the reconnect spike
        lives — so for labels they are not evidence of danger;
      * ...and only where the stage is up WARNING_RATE_OF_RISE_MIN_1H_CHANGE_IN on an hour
        ago. The change is recomputed from the accepted stage (as rise.py does: the stored
        column starts at 0.24.0, and one definition covers old and new rows). The tiers let
        a rate stand when that change is unknown; here unknown is not evidence. One-row
        rate spikes the hour did not back made 229 of the 335 held-out positives on
        2026-12-05.

    Always returns a boolean Series aligned to `df.index`, even if stage_ft and
    rate_of_rise_in_min are both absent (not just all-NaN) — a synthetic fixture or a
    dataset predating one of these columns must get "never dangerous", not a crash.
    """
    danger = pd.Series(False, index=df.index)
    stage = _num(df, "stage_ft")
    rose_on_the_hour = pd.Series(False, index=df.index)
    if stage is not None:
        ok = _stage_ok(df)
        danger = danger | ((stage >= WARNING_STAGE_FT) & ok).fillna(False)
        accepted = stage.where(ok).to_numpy(dtype=float)
        change, _ = stage_history_features(df["ts"].to_numpy(dtype=float), accepted)
        rose_on_the_hour = pd.Series(change >= WARNING_RATE_OF_RISE_MIN_1H_CHANGE_IN,
                                     index=df.index)
    rate = _num(df, "rate_of_rise_in_min")
    if rate is not None:
        count = _num(df, "rate_of_rise_sample_count")
        confirmed = ((count >= WARNING_RATE_OF_RISE_CONFIRM_SAMPLES).fillna(False)
                     if count is not None else pd.Series(False, index=df.index))
        danger = danger | ((rate >= WARNING_RATE_OF_RISE_IN_MIN) & confirmed
                           & rose_on_the_hour).fillna(False)
    return danger.astype(bool)


def _trainable(df) -> np.ndarray:
    """Rows a model may be fitted and scored on. Not the gap filler's (backfill/gaprows):
    they carry stage and rate but no forecasts, and the model's top input is the 6 h
    forecast, so a gap row never looks like a row the live model will see. They still
    count as labels for the live rows before them (label_forward runs on every row)."""
    if "backfilled" not in df:
        return np.ones(len(df), dtype=bool)
    return ~df["backfilled"].astype("boolean").fillna(False).to_numpy(dtype=bool)


def label_forward(df, horizon_minutes: int = HORIZON_MINUTES):
    """1 if the Warning condition holds at any point in (t, t+horizon], else 0.

    Implemented as a reversed rolling max over `danger_now`, rather than an
    explicit nested loop over future rows: for evenly-sampled data the two are
    equivalent, and the rolling form is the one that does not get slower as the
    dataset grows. Requires `df` sorted by `ts` ascending — callers own that,
    since it is also required for the chronological split.
    """
    danger = _danger_now(df)
    window = f"{horizon_minutes}min"
    ts = pd.to_datetime(df["ts"], unit="s")
    # A forward-looking window is a backward window on the time-reversed series.
    reversed_danger = pd.Series(danger.to_numpy()[::-1], index=ts.iloc[::-1].to_numpy())
    # Exclude t itself — this is "will it happen next", not "is it happening now".
    forward_max = reversed_danger.rolling(window, closed="left").max()[::-1]
    return forward_max.fillna(0).astype(int).to_numpy()


def build_matrix(df):
    """(X, y, ts) from a feature-row DataFrame. `df` must be sorted by ts ascending.

    Labels come from every row; X, y and ts keep only the _trainable ones."""
    for col in FEATURE_COLUMNS:
        if col not in df.columns:
            df = df.assign(**{col: np.nan})
    x = df[list(FEATURE_COLUMNS)].copy()
    # Force every column to a numeric dtype before xgboost sees it. Padding above only
    # covers a column that is *absent*; one that is present on every row but has never
    # carried a value — a probe that has not answered (the near-creek WH51), a source
    # still unbuilt — is a column of Python `None`, which pandas reads back from the
    # dataset as dtype `object`, not as float NaN. DMatrix rejects an object column
    # outright instead of treating it as missing, which is what took the dashboard's
    # Retrain button down with "Invalid columns:soil_moisture_near_creek_pct: object".
    # `model._ml_predict` already casts the single-row inference frame for exactly this
    # reason; training is the same frame with more rows and needs the same guard.
    #
    # errors="coerce" rather than a plain astype so one unparseable value (schema drift,
    # a source that once wrote a string) becomes a missing value — which xgboost handles
    # natively, per the module docstring — instead of failing the whole retrain.
    for col in FEATURE_COLUMNS:
        x[col] = pd.to_numeric(x[col], errors="coerce")
    for col in BOOL_COLUMNS:
        x[col] = x[col].astype("boolean").astype("Int8")  # nullable -> xgboost sees NaN
    # A radar-fault reading is no more a feature than it is a label: blank it (and the
    # rate built from it) so the model does not learn "3.13 ft" as a thing the creek does.
    bad = implausible_stage_mask(df).to_numpy()
    x.loc[bad, "stage_ft"] = np.nan
    x.loc[bad, "rate_of_rise_in_min"] = np.nan
    # Stage history from accepted stage, as rise.feature_frame does: the stored columns
    # start at 0.24.0, and one definition covers old and new rows. Live inference reads
    # FeatureBuilder's values, computed by the same stage_history_features on the same
    # accepted readings, so training and inference cannot disagree on what they mean.
    stage = _num(df, "stage_ft")
    if stage is not None:
        accepted = stage.where(_stage_ok(df)).to_numpy(dtype=float)
        change, above = stage_history_features(df["ts"].to_numpy(dtype=float), accepted)
        x["stage_change_1h_in"] = change
        x["stage_above_6h_low_in"] = above
    y = label_forward(df)
    keep = _trainable(df)
    return x[keep].reset_index(drop=True), y[keep], df["ts"].to_numpy()[keep]


def _chronological_split(x, y, ts):
    """Train/test by time, with an embargo around the split (see module docstring).

    Returns (x_train, y_train, x_test, y_test); either half may be empty if the
    embargo consumes it, which callers must treat as "not evaluable" rather than
    erroring — a small dataset failing to produce a usable test split is expected,
    not exceptional.
    """
    order = np.argsort(ts, kind="stable")
    x, y, ts = x.iloc[order].reset_index(drop=True), y[order], ts[order]
    split_ts = np.quantile(ts, 1.0 - TEST_FRACTION)
    train_mask = ts < split_ts - SPLIT_EMBARGO_SECONDS
    test_mask = ts >= split_ts + SPLIT_EMBARGO_SECONDS
    return x[train_mask], y[train_mask], x[test_mask], y[test_mask]


def _cutoff_metrics(y_test, proba, cutoff: float) -> dict:
    """Hit rate and false-alarm rate at one probability cut-off. The false-alarm rate is
    None, not 0.0, when nothing was flagged (see _skill_metrics)."""
    pred = (np.asarray(proba) >= cutoff).astype(int)
    hit = round(float(recall_score(y_test, pred, zero_division=0)), 3)
    fa = (round(float(1 - precision_score(y_test, pred, zero_division=0)), 3)
          if pred.sum() else None)
    return {"hit_rate": hit, "false_alarm_rate": fa}


def _active_on_same_test(data_dir: Path, version: str | None, x_test, y_test,
                         ts_test=None, episodes=None) -> dict | None:
    """The active model scored on the candidate's held-out rows.

    The active model's own metrics came from the test split of the night it was trained,
    so comparing them with a candidate's compares two different sets of rows. This scores
    it on exactly the rows the candidate was scored on, with its own feature columns (an
    older artifact simply reads fewer of them), so the two can be compared directly.
    None when there is nothing to compare: no active model, an unreadable artifact, or a
    single-class test split.
    """
    if not version or len(y_test) == 0 or len(set(y_test)) < 2:
        return None
    booster, meta = load_artifact(data_dir, version)
    if booster is None:
        return None
    columns = meta.get("feature_columns") or list(FEATURE_COLUMNS)
    x = x_test.reindex(columns=columns).astype("float64")
    proba = correct_for_class_weight(booster.predict(xgb.DMatrix(x)),
                                     meta.get("scale_pos_weight", 1.0))
    warning = _cutoff_metrics(y_test, proba, WARNING_PROBABILITY)
    watch = _cutoff_metrics(y_test, proba, WATCH_PROBABILITY)
    out = {"version": version,
           "hit_rate": warning["hit_rate"],
           "false_alarm_rate": warning["false_alarm_rate"],
           "watch_hit_rate": watch["hit_rate"],
           "watch_false_alarm_rate": watch["false_alarm_rate"],
           "roc_auc": round(float(roc_auc_score(y_test, proba)), 3)}
    if ts_test is not None and episodes is not None:
        out.update(_rise_metrics(ts_test, proba, episodes, WARNING_PROBABILITY))
    return out


TOP_INPUTS = 8


def _input_shares(booster) -> list[tuple[str, float]]:
    """(input, share of total split gain), largest first."""
    gain = booster.get_score(importance_type="total_gain")
    total = sum(gain.values())
    if not total:
        return []
    return sorted(((name, value / total) for name, value in gain.items()),
                  key=lambda kv: kv[1], reverse=True)


def _top_inputs(booster, n: int = TOP_INPUTS) -> list[str]:
    """The inputs the booster leans on most, by share of total split gain, as
    "name 34%" strings. Shows what a new input changed: a model that suddenly hangs most
    of its decisions on one column is the first thing to look at when its skill moves."""
    return [f"{name} {share:.0%}" for name, share in _input_shares(booster)[:n]]


# --- Scoring by rise, not by row ------------------------------------------------------
# hit_rate counts 5-minute rows, and most positive rows sit inside one long storm, many of
# them while the creek is already at Warning. On 2026-12-26 a candidate "caught 49 %" of 749
# rows, about two thirds of them from the 12/24-25 storm, and some 14 h of the "misses" were
# the creek falling but still above 2 ft. What an alert is for is the rise: did it speak
# before the creek got there, how early, and how often did it speak for nothing.

# Warning-level rows closer together than this are one rise. The label horizon, so two
# crests of one storm (12/24: 2.66 ft at 07:00, 2.95 ft at 16:00, 1.92 ft between) that the
# label joins are scored as one.
RISE_GAP_SECONDS = HORIZON_MINUTES * 60
# Alarm rows closer together than this are one alarm.
ALARM_GAP_SECONDS = 3600


def danger_episodes(danger_ts, gap_seconds: float = RISE_GAP_SECONDS) -> list[tuple[float, float]]:
    """(onset, end) of each Warning-level rise: runs of `danger_ts` (timestamps of rows
    where the Warning condition held) with no gap longer than `gap_seconds` inside them."""
    ts = np.sort(np.asarray(danger_ts, dtype=float))
    if not len(ts):
        return []
    breaks = np.flatnonzero(np.diff(ts) > gap_seconds)
    starts = np.concatenate(([0], breaks + 1))
    ends = np.concatenate((breaks, [len(ts) - 1]))
    return [(float(ts[s]), float(ts[e])) for s, e in zip(starts, ends)]


def _rise_metrics(ts_test, proba, episodes, cutoff: float,
                  horizon_seconds: float = HORIZON_MINUTES * 60) -> dict:
    """How the model did on each Warning-level rise in the held-out window, at one cut-off.

      rises               rises whose onset falls inside the held-out window
      rises_warned        of those, how many it flagged before the creek reached Warning
                          (any row at or over the cut-off in the horizon before the onset)
      rise_lead_minutes   median minutes between its first such flag and the onset
      false_alarms        separate alarms raised with no rise near them: runs of flagged
                          rows outside every rise's window (horizon before the onset to
                          RISE_GAP_SECONDS after its end), runs split at ALARM_GAP_SECONDS

    A near miss (the creek tops out at 1.99 ft) counts as a false alarm, as the label has it.
    """
    ts_test = np.asarray(ts_test, dtype=float)
    flagged = np.asarray(proba) >= cutoff
    out = {"rises": 0, "rises_warned": 0, "rise_lead_minutes": None, "false_alarms": 0}
    if not len(ts_test):
        return out
    leads = []
    near_a_rise = np.zeros(len(ts_test), dtype=bool)
    for onset, end in episodes:
        near_a_rise |= (ts_test >= onset - horizon_seconds) & (ts_test <= end + RISE_GAP_SECONDS)
        if not ts_test[0] < onset <= ts_test[-1]:
            continue
        out["rises"] += 1
        ahead = flagged & (ts_test >= onset - horizon_seconds) & (ts_test < onset)
        if ahead.any():
            out["rises_warned"] += 1
            leads.append((onset - ts_test[ahead].min()) / 60.0)
    if leads:
        out["rise_lead_minutes"] = round(float(np.median(leads)), 1)
    stray = ts_test[flagged & ~near_a_rise]
    if len(stray):
        out["false_alarms"] = int(1 + (np.diff(stray) > ALARM_GAP_SECONDS).sum())
    return out


def _skill_metrics(booster, x_test, y_test, ts_test, danger_ts,
                   scale_pos_weight: float = 1.0) -> dict:
    """Hit rate, false-alarm rate and lead time on the held-out split, by row and by rise.

    Every metric is None rather than a misleading 0.0 when the test split cannot
    support it — most commonly because it landed single-class, which is the norm
    rather than the exception when positives are as rare as flood events are.

    Scored on class-weight-corrected probabilities (correct_for_class_weight), because
    those are what inference now emits and what the 50 % cut-off below should see.
    `danger_ts` holds the timestamp of every row where the Warning condition held, from
    the whole frame, rows not trained on included: their danger is what the labels saw.
    """
    if len(y_test) == 0:
        return {"note": "test split empty after embargo"}

    proba = correct_for_class_weight(booster.predict(xgb.DMatrix(x_test)), scale_pos_weight)
    pred = (proba >= WARNING_PROBABILITY).astype(int)

    metrics: dict = {"test_rows": int(len(y_test)), "test_positives": int(y_test.sum())}
    if len(set(y_test)) < 2:
        metrics["note"] = "test split is single-class; precision/recall/AUC undefined"
        return metrics

    metrics["hit_rate"] = round(float(recall_score(y_test, pred, zero_division=0)), 3)
    # Undefined, not 0.0, when the model flagged nothing: "no false alarms" from a model
    # that never alarmed read as a clean bill of health on a model that caught 0 of 49.
    if pred.sum():
        metrics["false_alarm_rate"] = round(
            float(1 - precision_score(y_test, pred, zero_division=0)), 3)
    else:
        metrics["false_alarm_rate"] = None
        metrics["note"] = "the model flagged no held-out row; false-alarm rate undefined"
    metrics["roc_auc"] = round(float(roc_auc_score(y_test, proba)), 3)
    # The same two numbers at the Watch cut-off. hit_rate/false_alarm_rate above are at
    # the Warning cut-off, which after the class-weight correction asks the raw booster for
    # ~98 % confidence; a model can rank rows better (higher AUC) and still do worse there,
    # as gbm-20261220T080130Z did. Watch is where an early warning is raised.
    watch = _cutoff_metrics(y_test, proba, WATCH_PROBABILITY)
    metrics["watch_hit_rate"] = watch["hit_rate"]
    metrics["watch_false_alarm_rate"] = watch["false_alarm_rate"]

    danger_ts = np.asarray(danger_ts, dtype=float)
    # The same question rise by rise (see _rise_metrics), at the Warning cut-off.
    metrics.update(_rise_metrics(ts_test, proba, danger_episodes(danger_ts),
                                 WARNING_PROBABILITY))
    # hit_rate again, leaving out rows where the creek is already at Warning: flagging
    # those is not a warning, and missing them (a creek falling through 2 ft with the rain
    # over) is not a miss anyone would feel.
    ahead = (np.asarray(y_test) == 1) & ~np.isin(np.asarray(ts_test, dtype=float), danger_ts)
    metrics["early_hit_rate"] = (round(float((pred[ahead] == 1).mean()), 3)
                                 if ahead.any() else None)

    # Lead time: for each row correctly flagged positive, how far ahead of the actual
    # onset was it? Found by walking forward from the row to the nearest later sample
    # where the raw (un-shifted) condition is true — the same lookup label_forward did,
    # kept separate here because a metric needs the moment danger arrived, not just
    # whether it did.
    leads = []
    for t, is_tp in zip(ts_test, (pred == 1) & (y_test == 1)):
        if not is_tp:
            continue
        future = danger_ts[danger_ts > t]
        if len(future):
            leads.append((future.min() - t) / 60.0)
    metrics["lead_time_minutes"] = round(float(np.mean(leads)), 1) if leads else None
    metrics["true_positives"] = len(leads)
    return metrics


def train(frame, data_dir: Path, active_version: str | None = None) -> TrainResult | None:
    """Fit a candidate model against the dataset. None (with a logged reason) if the
    data cannot support one yet — see MIN_POSITIVE_LABELS/MIN_TRAIN_ROWS.

    Writes `data_dir/models/model-<version>.json` (booster) and a `.meta.json`
    sidecar (feature order + horizon), and returns their paths alongside skill
    metrics — but does not touch the registry. Promoting a version from candidate
    to active is a human decision (the dashboard's Promote button /
    `ModelRegistry.promote`), not something a nightly job should do to itself.

    With `active_version`, the active model is also scored on the candidate's held-out
    rows (metrics["active_same_test"]), so the two can be compared on the same storms.
    """
    frame = frame.sort_values("ts").reset_index(drop=True)
    x, y, ts = build_matrix(frame)
    danger_ts = frame["ts"].to_numpy(dtype=float)[_danger_now(frame).to_numpy(dtype=bool)]

    if len(x) < MIN_TRAIN_ROWS:
        log.info("Skipping training: %d rows < MIN_TRAIN_ROWS=%d", len(x), MIN_TRAIN_ROWS)
        return None
    if int(y.sum()) < MIN_POSITIVE_LABELS:
        log.info("Skipping training: %d positive labels < MIN_POSITIVE_LABELS=%d "
                 "(too few confirmed Warning-tier crossings in the record yet)",
                 int(y.sum()), MIN_POSITIVE_LABELS)
        return None

    x_train, y_train, x_test, y_test = _chronological_split(x, y, ts)
    if len(x_train) < MIN_TRAIN_ROWS or int(y_train.sum()) < 1:
        log.info("Skipping training: post-embargo train split too small or single-class")
        return None

    ts_sorted = np.sort(ts, kind="stable")
    ts_test = ts_sorted[len(x) - len(x_test):] if len(x_test) else ts_sorted[:0]

    # scale_pos_weight rather than resampling: flood events are rare by nature (that is
    # the whole reason storms take months to accumulate), and up-weighting the minority
    # class costs nothing extra to compute or store, unlike synthesizing rows.
    n_pos, n_neg = int(y_train.sum()), int(len(y_train) - y_train.sum())
    weight = (n_neg / n_pos) if n_pos else 1.0
    booster = xgb.train(
        {"objective": "binary:logistic", "eval_metric": "logloss", "max_depth": 4,
         "eta": 0.1, "scale_pos_weight": weight},
        xgb.DMatrix(x_train, label=y_train),
        num_boost_round=100,
    )

    metrics = _skill_metrics(booster, x_test, y_test, ts_test, danger_ts, weight)
    metrics.update({"horizon_minutes": HORIZON_MINUTES,
                    "train_rows": int(len(x_train)), "train_positives": n_pos,
                    "top_inputs": _top_inputs(booster)})
    shares = _input_shares(booster)
    if shares:
        metrics["top_input"], metrics["top_input_share"] = shares[0][0], round(shares[0][1], 3)
    same_test = _active_on_same_test(data_dir, active_version, x_test, y_test,
                                     ts_test, danger_episodes(danger_ts))
    if same_test is not None:
        metrics["active_same_test"] = same_test

    version = datetime.now(timezone.utc).strftime("gbm-%Y%m%dT%H%M%SZ")
    models_dir = data_dir / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    model_path = models_dir / f"model-{version}.json"
    meta_path = models_dir / f"model-{version}.meta.json"
    booster.save_model(str(model_path))
    _write_meta(meta_path, version, weight)

    log.info("Trained candidate %s: %s", version, metrics)
    return TrainResult(version=version, metrics=metrics, model_path=model_path,
                       meta_path=meta_path)


def _write_meta(path: Path, version: str, scale_pos_weight: float = 1.0) -> None:
    path.write_text(json.dumps({
        "version": version, "horizon_minutes": HORIZON_MINUTES,
        "feature_columns": list(FEATURE_COLUMNS),
        # Recorded so inference can undo it (correct_for_class_weight). An artifact without
        # it predates the correction and is read as unweighted.
        "scale_pos_weight": float(scale_pos_weight),
        "trained_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }), encoding="utf-8")


def load_artifact(data_dir: Path, version: str):
    """(booster, meta) for a saved version, or (None, None) if either file is missing
    or unreadable — a corrupt/partial artifact must fail open to the threshold
    estimate, not crash the fast loop that is trying to use it."""
    models_dir = data_dir / "models"
    model_path = models_dir / f"model-{version}.json"
    meta_path = models_dir / f"model-{version}.meta.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        booster = xgb.Booster()
        booster.load_model(str(model_path))
        return booster, meta
    except (FileNotFoundError, ValueError, OSError, xgb.core.XGBoostError) as exc:
        log.warning("could not load model artifact %s: %s", version, exc)
        return None, None
