# Recorder Gap-Analysis Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix what the 2026-10-16 audit of the Home Assistant recorder found. A stuck soil probe was holding Advisory on. Model promotion was judged on a single storm. Every model's probability fell during the 10/11 rise. An add-on restart dropped a live Warning. Restore the truncated live dashboard, and correct the docs that the recorder contradicts.

**Architecture:** Add-on 0.29.0, with each finding fixed where its number is made:
- A new `app/soil.py` holds a per-probe plausibility guard, used live by `features.py` and replayed over history for training. It is the soil twin of `implausible_stage_mask`.
- A new `app/monotone.py` gives the rise, crest and flood models one shared set of monotone constraints.
- `RestartTierHold` in `tiers.py` carries the published tier across a restart.
- Promotion readiness in `registry.py` counts distinct held-out storms, not rows.
- On the HA side: a pack-health threshold, a push that asks for storm notes, new dashboard rows, and a restore of the live dashboard copy.

**Tech Stack:** Python 3.12, pandas (CI and add-on run pandas 3.x copy-on-write; this Windows box has 2.2), xgboost 3.4, Home Assistant YAML packages, and Lovelace YAML.

**Spec:** the 2026-10-16 recorder gap analysis. Its findings are summarized in memory `gap-analysis-2026-10-16.md`; the evidence is restated in each task below.

## Before this plan (the user does these; not tasks)

1. **Turn `ml_drives_alerts` off** in the add-on configuration. Nothing in this plan turns it back on.
2. **Check the Zigbee soil probe** (`sensor.outside_soil_moisture_level`). It has read 100 % since 2026-10-10 12:40, after reading 9 % twenty minutes earlier with no rain, and it has not reported since. Then do one of these:
   - **(A) Fixed and staying in service:** leave it in soil slot 0 of the live add-on options. Task 8 adds it to the repo config and the dashboard.
   - **(B) Faulty or retired:** blank slot 0 in the live add-on options (`""`, the same as the retired willow WH51). Task 8 then changes no config.

   Tell the executor which outcome applies before Task 8.

## Global Constraints

- Version: add-on `0.29.0` in `rate_of_rise/config.yaml` (`version:`), one `## 0.29.0` section in `rate_of_rise/CHANGELOG.md`. Task 2 creates both. Every later add-on task appends one bullet to that section.
- Tests are plain-assert scripts: CI runs each file as `python rate_of_rise/tests/test_<name>.py`, and each file's `main()` collects `test_*` functions. Add new tests to existing files. A new test file needs the same `main()` footer. Never rely on pytest fixtures.
- pandas 3: before the final push, run the whole suite under pandas ≥ 3 (Task 10). When mutating an array taken from a Series, use `to_numpy(copy=True)`.
- New add-on entities register under the current device name, so their IDs are `*.rate_of_rise_creek_*`. Never give a new entity the `outside_` area prefix; `_AREA_PREFIXED` is frozen history.
- Live HA copies (`\\192.168.20.3\config\ha-packages\`, `\dashboards\`) are hand-copied. Run `diff -u --strip-trailing-cr` first, back up the live file, and copy only with the user's go-ahead.
- Site details (coordinates, creek or place names, station IDs) never go in the repo.
- Every threshold added here is a placeholder and its comment says so, like `tiers.py`'s.
- No push, PR or merge without the user's go-ahead.
- Branch: `gap-analysis-fixes` off `main`.

## Review Focus

These are the inputs most likely to bite that no task's happy path covers. Each has a test in the task that owns it.

1. **A probe goes `unknown`/`unavailable` while it is being withheld.** Expected: it stays flagged implausible and is not silently re-admitted on its next reading. (Task 2, `test_unavailable_while_withheld_stays_flagged`.)
2. **On-site rain gauge dead (`rain_3h_in` None) but upstream rain falling.** Expected: upstream rain still counts as evidence for a soil rise. (Task 2, `test_upstream_rain_alone_explains_a_soil_rise`.)
3. **The add-on restarts twice inside one hold window.** Expected: the hold runs from the last time the tier was *earned*, not from each restart, so repeated restarts cannot hold a tier forever. (Task 5, `test_repeated_restarts_do_not_extend_the_hold`.)
4. **A registry written before 0.29.0 has candidate metrics with no `test_episodes`.** Expected: not ready, with a reason that says to retrain, and no crash. (Task 3, `test_metrics_from_before_storm_counting_are_not_ready`.)
5. **First start of 0.29.0 while the Zigbee probe is still stuck at 100.** Expected: the guard is seeded from the dataset's history, so the 9 → 100 jump is withheld instead of becoming the baseline. (Task 2, `test_seeding_from_history_withholds_a_probe_already_stuck`.)

---

### Task 1: Restore the truncated live dashboard

The live `H:\dashboards\creek_flood_watch.yaml` (20,121 bytes, 2026-10-05) matches the repo's first 420 lines and then stops mid-card. The rest of the gauge-health card and the whole **Watchdogs** card are missing. It has no live-only edits, so the repo copy is safe to restore now. Task 10 copies it again after Task 8's additions.

**Files:**
- Modify (live share, with go-ahead): `\\192.168.20.3\config\dashboards\creek_flood_watch.yaml`

- [ ] **Step 1: Confirm the live file still has no live-only changes**

Run (Git Bash, repo root):
```bash
diff -u --strip-trailing-cr dashboards/creek_flood_watch.yaml /h/dashboards/creek_flood_watch.yaml | grep '^+' | grep -v '^+++' | grep -v '^+\s*$'
```
Expected: no output. Every live-side line is blank or absent. If anything prints, stop and show the user the hunk.

- [ ] **Step 2: Back up and copy (ask the user first)**

```bash
cp /h/dashboards/creek_flood_watch.yaml "/h/dashboards/creek_flood_watch.yaml.bak-2026-10-16"
cp dashboards/creek_flood_watch.yaml /h/dashboards/creek_flood_watch.yaml
diff -u --strip-trailing-cr dashboards/creek_flood_watch.yaml /h/dashboards/creek_flood_watch.yaml && echo IDENTICAL
```
Expected: `IDENTICAL`.

- [ ] **Step 3: Ask the user to reload and look**

A YAML-mode dashboard reloads on browser refresh. The user should see the **Watchdogs** card and the full gauge-health card (Telemetry stale, Radar fault, Last node reset, Battery pack). No commit: the repo is unchanged.

---

### Task 2: Soil-probe plausibility guard (add-on 0.29.0)

**Evidence:** on 2026-10-10 the Zigbee probe went from 9 % at 12:21 to 100 % at 12:40, with zero rain on-site or upstream, then went silent. HA kept serving 100. The soil mean read (75 + 100) / 2 = 87.5 %, and "low-lying ground already ponding" held Advisory for about 129 of the next 185 hours. `soil_moisture_stale` stayed off, because a value was always present. The same 100 % was recorded in the dataset as `soil_moisture_near_house_pct` and fed both the 10/11 training rows and the 10/16 false Warning.

**Rule (placeholders):** a rise of more than 15 points over the probe's last accepted reading is believed only if ≥ 0.02 in of rain (on-site or upstream, 3 h) explains it. Falls are always believed. A withheld probe comes back when it reads within 15 points of its baseline again. It also comes back after 24 h withheld if it has changed value at least 3 times, because a moved or replaced probe is alive and moving and a stuck one is not. Rain while a probe is withheld does not re-admit it: the stuck probe sat through the 1.66 in storm of 10/11.

**Files:**
- Create: `rate_of_rise/app/soil.py`
- Modify: `rate_of_rise/app/features.py` (FeatureRow fields, `DERIVED_KEYS`, `FeatureBuilder.__init__`, `build`, new `_apply_soil`, new `seed_soil`)
- Modify: `rate_of_rise/app/health.py` (new watchdog key)
- Modify: `rate_of_rise/app/discovery.py` (watchdog binary sensor list)
- Modify: `rate_of_rise/app/__main__.py` (soil state path, seeding, `withheld` in the soil payload)
- Modify: `rate_of_rise/app/train.py` (`build_matrix` cleans soil)
- Modify: `rate_of_rise/app/rise.py` (`feature_frame` cleans soil)
- Modify: `ha-packages/creek_node_health.yaml` (data-problem push and cleared automations)
- Modify: `rate_of_rise/config.yaml` (`version: "0.29.0"`), `rate_of_rise/CHANGELOG.md`
- Test: `rate_of_rise/tests/test_soil.py`, `rate_of_rise/tests/test_health.py`, `rate_of_rise/tests/test_discovery.py`

**Interfaces:**
- Produces: `soil.SoilGuard(state_path: Path | None = None)` with `.judge(key: str, value: float | None, rain_in: float | None, ts: float) -> tuple[float | None, bool]` (accepted value or None, implausible), `.replay(df: pd.DataFrame, keys: dict[str, str]) -> dict[str, np.ndarray]`, `.save() -> None`, `.empty -> bool`
- Produces: `soil.slot_key(column: str, entity: str) -> str`, `soil.clean_soil(df: pd.DataFrame, ponding_pct: float | None = None) -> pd.DataFrame`, `soil.SLOT_COLUMNS = ("soil_moisture_near_house_pct", "soil_moisture_near_creek_pct")`
- Produces: `FeatureRow.soil_moisture_implausible: bool | None`, `FeatureRow.soil_moisture_withheld: str | None` (comma-joined entity IDs), `FeatureBuilder.seed_soil(frame: pd.DataFrame) -> None`, health key `"soil_moisture_implausible"`, entity `binary_sensor.rate_of_rise_creek_soil_moisture_implausible`

- [ ] **Step 1: Write the failing guard tests**

Append to `rate_of_rise/tests/test_soil.py`, above `def main():`. Add `import json`, `import tempfile`, `import pandas as pd` beside the existing imports, and `from app.soil import SoilGuard, clean_soil, slot_key  # noqa: E402` beside the other `app.` imports.

```python
# --- the plausibility guard (soil.py) ---------------------------------------------------
# 2026-10-10: the Zigbee probe went 9 % -> 100 % in 19 min with no rain anywhere, then
# went silent; HA served the 100 and Advisory "ponding" held for six days.

K = "soil_moisture_near_house_pct|sensor.outside_soil_moisture_level"
T0 = 1_790_000_000.0


def test_a_dry_jump_is_withheld():
    g = SoilGuard()
    assert g.judge(K, 9.0, 0.0, T0) == (9.0, False)
    assert g.judge(K, 100.0, 0.0, T0 + 1200) == (None, True)


def test_rain_explains_a_rise():
    # 10/11: the field probe went 59 -> 92 over the storm; every step had rain behind it.
    g = SoilGuard()
    g.judge(K, 59.0, 0.0, T0)
    assert g.judge(K, 92.0, 0.5, T0 + 300) == (92.0, False)


def test_falls_are_always_believed():
    g = SoilGuard()
    g.judge(K, 80.0, 0.0, T0)
    assert g.judge(K, 30.0, 0.0, T0 + 300) == (30.0, False)


def test_a_stuck_probe_is_never_readmitted_even_through_a_storm():
    g = SoilGuard()
    g.judge(K, 9.0, 0.0, T0)
    g.judge(K, 100.0, 0.0, T0 + 1200)
    for hour in range(1, 72):
        rain = 1.66 if 20 <= hour <= 30 else 0.0
        assert g.judge(K, 100.0, rain, T0 + hour * 3600) == (None, True)


def test_a_glitch_that_comes_back_down_is_readmitted():
    # 10/08 13:50: the same probe read 100 for one report, then 8.
    g = SoilGuard()
    g.judge(K, 8.0, 0.0, T0)
    assert g.judge(K, 100.0, 0.0, T0 + 120) == (None, True)
    assert g.judge(K, 8.0, 0.0, T0 + 240) == (8.0, False)


def test_a_moved_probe_that_keeps_moving_is_believed_after_a_day():
    g = SoilGuard()
    g.judge(K, 9.0, 0.0, T0)
    assert g.judge(K, 40.0, 0.0, T0 + 60)[1] is True
    for k, v in enumerate((41.0, 42.0, 43.0)):
        assert g.judge(K, v, 0.0, T0 + 3600 * (k + 1))[1] is True     # alive, too soon
    assert g.judge(K, 44.0, 0.0, T0 + 25 * 3600) == (44.0, False)


def test_unavailable_while_withheld_stays_flagged():
    g = SoilGuard()
    g.judge(K, 9.0, 0.0, T0)
    g.judge(K, 100.0, 0.0, T0 + 60)
    assert g.judge(K, None, 0.0, T0 + 120) == (None, True)
    assert g.judge(K, 100.0, 0.0, T0 + 180) == (None, True)


def test_unavailable_on_a_healthy_probe_is_not_a_fault():
    g = SoilGuard()
    g.judge(K, 60.0, 0.0, T0)
    assert g.judge(K, None, 0.0, T0 + 60) == (None, False)


def test_withholding_survives_a_restart():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "soil_guard.json"
        g = SoilGuard(path)
        g.judge(K, 9.0, 0.0, T0)
        g.judge(K, 100.0, 0.0, T0 + 60)
        g.save()
        assert SoilGuard(path).judge(K, 100.0, 0.0, T0 + 600) == (None, True)


def test_a_corrupt_state_file_starts_fresh():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "soil_guard.json"
        path.write_text("{not json", encoding="utf-8")
        g = SoilGuard(path)
        assert g.empty
        assert g.judge(K, 50.0, 0.0, T0) == (50.0, False)


def test_clean_soil_recomputes_mean_and_ponding_from_believable_probes():
    df = pd.DataFrame({
        "ts": [T0 + 300 * i for i in range(6)],
        "soil_moisture_near_house_pct": [9.0, 9.0, 100.0, 100.0, 100.0, 100.0],
        "soil_moisture_near_creek_pct": [60.0] * 6,
        "soil_moisture_mean_pct": [34.5, 34.5, 80.0, 80.0, 80.0, 80.0],
        "ponding_flag": [False, False, True, True, True, True],
        "rain_3h_in": [0.0] * 6,
    })
    out = clean_soil(df, ponding_pct=78.0)
    assert out["soil_moisture_mean_pct"].tolist() == [34.5, 34.5, 60.0, 60.0, 60.0, 60.0]
    assert not out["ponding_flag"].astype(bool).any()
    assert df["soil_moisture_mean_pct"].iloc[2] == 80.0       # the input is not mutated


def test_clean_soil_leaves_rows_without_probe_columns_alone():
    df = pd.DataFrame({"ts": [T0, T0 + 300], "soil_moisture_mean_pct": [70.0, 71.0]})
    assert clean_soil(df)["soil_moisture_mean_pct"].tolist() == [70.0, 71.0]
```

Then add the FeatureBuilder-level tests after them, still above `def main():`. They use the file's existing `FakeHA` and `Config`:

```python
ZIGBEE = "sensor.outside_soil_moisture_level"


class FakeSources:
    def __init__(self, feats):
        self.feats = feats

    def features(self):
        return dict(self.feats)


def builder(soils, entities, rain=None, **overrides):
    cfg = Config(soil_moisture_entities=entities, onsite_temp_entity=None, **overrides)
    sources = FakeSources(rain or {})
    return FeatureBuilder(cfg, FakeHA(soils), sources, now_fn=lambda: 1_790_000_000.0)


def test_a_withheld_probe_leaves_the_mean_and_ponding():
    soils = {ZIGBEE: 9.0, FIELD: 75.0}
    b = builder(soils, [ZIGBEE, FIELD], rain={"rain_3h_in": 0.0})
    b.build()
    soils[ZIGBEE] = 100.0
    row = b.build()
    assert row.soil_moisture_near_house_pct is None
    assert row.soil_moisture_mean_pct == 75.0
    assert row.ponding_flag is False                    # 75 < 78: the Advisory goes away
    assert row.soil_moisture_implausible is True
    assert row.soil_moisture_withheld == ZIGBEE


def test_upstream_rain_alone_explains_a_soil_rise():
    soils = {FIELD: 59.0}
    b = builder(soils, ["", FIELD], rain={"rain_3h_in": None, "upstream_rain_3h_in": 0.4})
    b.build()
    soils[FIELD] = 92.0
    row = b.build()
    assert row.soil_moisture_near_creek_pct == 92.0
    assert row.soil_moisture_implausible is False


def test_seeding_from_history_withholds_a_probe_already_stuck():
    # 0.29.0's first start with the probe still at 100: without seeding, 100 would be the
    # first reading the guard ever saw and so the baseline.
    history = pd.DataFrame({
        "ts": [1_789_990_000.0 + 300 * i for i in range(4)],
        "soil_moisture_near_house_pct": [9.0, 9.0, 100.0, 100.0],
        "soil_moisture_near_creek_pct": [75.0] * 4,
        "rain_3h_in": [0.0] * 4,
    })
    b = builder({ZIGBEE: 100.0, FIELD: 75.0}, [ZIGBEE, FIELD], rain={"rain_3h_in": 0.0})
    b.seed_soil(history)
    row = b.build()
    assert row.soil_moisture_near_house_pct is None
    assert row.soil_moisture_implausible is True


def test_a_new_entity_in_a_slot_starts_its_own_baseline():
    assert slot_key("soil_moisture_near_house_pct", ZIGBEE) != \
        slot_key("soil_moisture_near_house_pct", "sensor.some_new_probe")
```

- [ ] **Step 2: Run them to verify they fail**

Run: `python rate_of_rise/tests/test_soil.py`
Expected: `ModuleNotFoundError: No module named 'app.soil'`.

- [ ] **Step 3: Write `rate_of_rise/app/soil.py`**

```python
"""Soil-probe plausibility: a reading the ground could not have reached is withheld.

The failure this exists for, from the field. On 2026-10-10 at 12:40 the Zigbee probe
(sensor.outside_soil_moisture_level) went from 9 % to 100 % between two reports with no
rain on-site or upstream, then stopped reporting. Home Assistant kept serving the 100, the
mean read 87.5 %, and "low-lying ground already ponding" held Advisory for six days, while
`soil_moisture_stale` stayed off because a value was always there. The same 100 went into
the dataset and into every model trained on the 10/11 storm.

The rule, judged per probe against its last accepted reading (PLACEHOLDERS, like tiers.py):
  * a rise of more than SOIL_MAX_DRY_RISE_PCT is believed only when rain (on-site or
    upstream, last 3 h) of at least SOIL_RAIN_EVIDENCE_IN could explain it;
  * a fall is always believed: ground dries, and a glitch must be able to come back down;
  * a withheld probe is re-admitted when it reads within budget of its baseline again, or
    once it has stayed implausible SOIL_ACCEPT_AFTER_S while changing value at least
    SOIL_ACCEPT_MIN_CHANGES times. A probe that was moved or replaced is alive and moving.
    A stuck one is not.
  * rain while withheld does NOT re-admit: the stuck probe sat through the 1.66 in storm of
    10/11 reading 100, and "it rained, so 100 is fine now" would have let it back in.

`clean_soil` replays the same rule over dataset history, the soil twin of
train.implausible_stage_mask, so rows recorded before this guard are judged by it too.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import numpy as np
import pandas as pd

log = logging.getLogger("app.soil")

SOIL_MAX_DRY_RISE_PCT = 15.0       # PLACEHOLDER: points a probe may rise with no rain
SOIL_RAIN_EVIDENCE_IN = 0.02       # PLACEHOLDER: 3 h rain that can explain a rise
SOIL_ACCEPT_AFTER_S = 24 * 3600.0
SOIL_ACCEPT_MIN_CHANGES = 3

# The recorded per-probe columns, in config slot order (features.FeatureRow).
SLOT_COLUMNS = ("soil_moisture_near_house_pct", "soil_moisture_near_creek_pct")
RAIN_EVIDENCE_COLUMNS = ("rain_3h_in", "upstream_rain_3h_in")


def slot_key(column: str, entity: str) -> str:
    """Guard key for one probe in one slot. The entity is part of it, so putting a
    different probe in a slot starts a fresh baseline instead of judging it by the old one."""
    return f"{column}|{entity}"


class SoilGuard:
    def __init__(self, state_path: Path | None = None):
        self._path = state_path
        self._probes: dict[str, dict] = self._load()
        self._dirty = False

    @property
    def empty(self) -> bool:
        return not self._probes

    def judge(self, key: str, value: float | None, rain_in: float | None,
              ts: float) -> tuple[float | None, bool]:
        """(the value if believable else None, whether the probe is being withheld)."""
        p = self._probes.get(key)
        if value is None:
            return None, bool(p and p.get("rejected_since") is not None)
        if p is None:
            self._probes[key] = {"baseline": value, "rejected_since": None,
                                 "last_raw": value, "changes": 0}
            self._dirty = True
            return value, False
        rise = value - p["baseline"]
        if p["rejected_since"] is None:
            explained = rain_in is not None and rain_in >= SOIL_RAIN_EVIDENCE_IN
            if rise > SOIL_MAX_DRY_RISE_PCT and not explained:
                p.update(rejected_since=ts, last_raw=value, changes=0)
                self._dirty = True
                log.warning("soil probe %s withheld: %.0f %% after %.0f %% with no rain",
                            key, value, p["baseline"])
                return None, True
            if value != p["baseline"]:
                p["baseline"] = value
                self._dirty = True
            return value, False
        if rise <= SOIL_MAX_DRY_RISE_PCT:
            self._admit(key, p, value, "back within reach of its last believable reading")
            return value, False
        if value != p["last_raw"]:
            p["changes"] += 1
            p["last_raw"] = value
            self._dirty = True
        if (ts - p["rejected_since"] >= SOIL_ACCEPT_AFTER_S
                and p["changes"] >= SOIL_ACCEPT_MIN_CHANGES):
            self._admit(key, p, value, "alive and moving for a day")
            return value, False
        return None, True

    def replay(self, df: pd.DataFrame, keys: dict[str, str]) -> dict[str, np.ndarray]:
        """Judge every row of `df` (any order; replayed by ts) for each column in `keys`
        ({column: guard key}). Returns {column: believable values, NaN where withheld},
        aligned to `df`'s row order."""
        order = np.argsort(pd.to_numeric(df["ts"], errors="coerce").to_numpy(dtype=float),
                           kind="stable")
        ts = pd.to_numeric(df["ts"], errors="coerce").to_numpy(dtype=float)
        rain = _rain_evidence(df)
        out = {}
        for column, key in keys.items():
            if column not in df:
                continue
            vals = pd.to_numeric(df[column], errors="coerce").to_numpy(dtype=float, copy=True)
            for i in order:
                v = vals[i]
                r = None if np.isnan(rain[i]) else float(rain[i])
                accepted, _ = self.judge(key, None if np.isnan(v) else float(v), r,
                                         float(ts[i]))
                if accepted is None:
                    vals[i] = np.nan
            out[column] = vals
        return out

    def save(self) -> None:
        if self._path is None or not self._dirty:
            return
        tmp = self._path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self._probes), encoding="utf-8")
            tmp.replace(self._path)
            self._dirty = False
        except OSError as exc:
            log.warning("could not persist soil guard state: %s", exc)

    def _admit(self, key: str, p: dict, value: float, why: str) -> None:
        p.update(baseline=value, rejected_since=None, last_raw=value, changes=0)
        self._dirty = True
        log.info("soil probe %s believed again at %.0f %%: %s", key, value, why)

    def _load(self) -> dict[str, dict]:
        if self._path is None or not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError) as exc:
            log.warning("soil guard state %s unreadable (%s); starting fresh", self._path, exc)
            return {}


def _rain_evidence(df: pd.DataFrame) -> np.ndarray:
    cols = [pd.to_numeric(df[c], errors="coerce") for c in RAIN_EVIDENCE_COLUMNS if c in df]
    if not cols:
        return np.full(len(df), np.nan)
    return pd.concat(cols, axis=1).max(axis=1, skipna=True).to_numpy(dtype=float, copy=True)


def clean_soil(df: pd.DataFrame, ponding_pct: float | None = None) -> pd.DataFrame:
    """A copy of `df` with withheld probe readings blanked and the mean and ponding flag
    recomputed from what is left. Rows that recorded no per-probe column keep their mean."""
    cols = [c for c in SLOT_COLUMNS if c in df]
    if not cols:
        return df
    if ponding_pct is None:
        from .config import Config
        ponding_pct = Config.ponding_saturation_pct
    out = df.copy()
    cleaned = SoilGuard().replay(out, {c: c for c in cols})
    for c, vals in cleaned.items():
        out[c] = vals
    original = df[cols].apply(pd.to_numeric, errors="coerce")
    had_probe = original.notna().any(axis=1)
    probes = out[cols].apply(pd.to_numeric, errors="coerce")
    mean = probes.mean(axis=1, skipna=True)
    if "soil_moisture_mean_pct" in out:
        out["soil_moisture_mean_pct"] = pd.to_numeric(out["soil_moisture_mean_pct"],
                                                      errors="coerce").where(~had_probe, mean)
    else:
        out["soil_moisture_mean_pct"] = mean.where(had_probe)
    ponding = (probes >= ponding_pct).any(axis=1)
    if "ponding_flag" in out:
        out["ponding_flag"] = out["ponding_flag"].astype("boolean").where(~had_probe, ponding)
    return out
```

- [ ] **Step 4: Wire the guard into `features.py`**

At the top add `from .soil import SLOT_COLUMNS, SoilGuard, slot_key`.

In `FeatureRow`, after the `stage_held` field, add:
```python
    # A soil probe the guard withheld (soil.py): left out of the three soil fields above and
    # out of ponding_flag. Like stage_held, recorded but never a model input.
    soil_moisture_implausible: bool | None = None
    soil_moisture_withheld: str | None = None   # comma-joined entity IDs
```

Add `"soil_moisture_implausible"` to the end of the `DERIVED_KEYS` tuple.

In `FeatureBuilder.__init__`, add a keyword parameter `soil_state_path: Path | None = None` after `state_path`, and in the body:
```python
        self._soil_guard = SoilGuard(soil_state_path)
```

In `build()`, replace the existing soil block (the 9 lines from `# A blank entry holds its probe's slot` to `ponding = any(...)`) with:
```python
        # Read now; judged after the sources fill in rain, which is what can explain a rise.
        raw_soils = [self._ha.get_float(e) if e else None
                     for e in self._cfg.soil_moisture_entities]
```
In the `FeatureRow(...)` constructor call, set `soil_moisture_mean_pct=None`, `soil_moisture_near_house_pct=None`, `soil_moisture_near_creek_pct=None`, `ponding_flag=False`. After `row.rain_on_snow_flag = self._rain_on_snow(row)`, add `self._apply_soil(row, raw_soils)`.

Add these methods to `FeatureBuilder`:
```python
    def _soil_key(self, i: int, entity: str) -> str:
        column = SLOT_COLUMNS[i] if i < len(SLOT_COLUMNS) else f"soil_slot_{i}"
        return slot_key(column, entity)

    def _apply_soil(self, row: FeatureRow, raw: list) -> None:
        """The soil fields, once the rain features exist (soil.SoilGuard). A blank entry
        holds its probe's slot while the probe is out of service, so the one still in the
        ground keeps its near-house / near-creek label."""
        rain = [v for v in (row.rain_3h_in, row.upstream_rain_3h_in) if v is not None]
        rain_in = max(rain) if rain else None
        soils, withheld = [], []
        for i, (entity, value) in enumerate(zip(self._cfg.soil_moisture_entities, raw)):
            if not entity:
                soils.append(None)
                continue
            accepted, implausible = self._soil_guard.judge(self._soil_key(i, entity),
                                                           value, rain_in, row.ts)
            soils.append(accepted)
            if implausible:
                withheld.append(entity)
        row.soil_moisture_near_house_pct = soils[0] if len(soils) >= 1 else None
        row.soil_moisture_near_creek_pct = soils[1] if len(soils) >= 2 else None
        present = [s for s in soils if s is not None]
        row.soil_moisture_mean_pct = sum(present) / len(present) if present else None
        row.ponding_flag = any(s >= self._cfg.ponding_saturation_pct for s in present)
        row.soil_moisture_implausible = bool(withheld)
        row.soil_moisture_withheld = ",".join(withheld) or None
        self._soil_guard.save()

    def seed_soil(self, frame) -> None:
        """On a first start with no saved guard state, replay the dataset's history so a
        probe that is already stuck is judged against what it read before, rather than
        taken as its own baseline. Does nothing once the guard has state."""
        if not self._soil_guard.empty or frame is None or not len(frame):
            return
        keys = {SLOT_COLUMNS[i]: self._soil_key(i, e)
                for i, e in enumerate(self._cfg.soil_moisture_entities[:len(SLOT_COLUMNS)])
                if e}
        self._soil_guard.replay(frame, keys)
        self._soil_guard.save()
```

- [ ] **Step 5: Run the soil tests**

Run: `python rate_of_rise/tests/test_soil.py`
Expected: every test passes, including the five original ones. If `test_both_probes_still_work` or the others fail because `FakeHA`-based builds now need sources, check that `_apply_soil` treats `row.rain_3h_in` None as "no evidence". First readings are always accepted, so those tests need no rain.

- [ ] **Step 6: Write the failing health and discovery tests**

Append to `rate_of_rise/tests/test_health.py` above `def main():`:
```python
def test_a_withheld_soil_probe_is_its_own_watchdog():
    h = HealthTracker(now_fn=Clock())
    flags = h.evaluate(row(soil_moisture_implausible=True), healthy_sources(), ALL_SOURCES)
    assert flags["soil_moisture_implausible"] is True
    flags = h.evaluate(row(), healthy_sources(), ALL_SOURCES)
    assert flags["soil_moisture_implausible"] is False
```
Append to `rate_of_rise/tests/test_discovery.py` above `def main():`, using the same publisher construction the file's other tests use (copy the first lines of `test_every_entity_pins_its_entity_id`):
```python
def test_soil_probe_implausible_watchdog_is_published_under_the_current_prefix():
    ids = DiscoveryPublisher(lambda *a: None, "creek").entity_ids()
    assert ids["creek_soil_moisture_implausible"] == \
        "binary_sensor.rate_of_rise_creek_soil_moisture_implausible"
```
Run: `python rate_of_rise/tests/test_health.py; python rate_of_rise/tests/test_discovery.py`
Expected: both new tests FAIL (KeyError).

- [ ] **Step 7: Add the watchdog**

In `rate_of_rise/app/health.py`, after `GAUGE_WATCHDOGS = (...)`:
```python
# Input faults a value's mere presence cannot show (soil.SoilGuard): a probe that jumped
# with no rain to explain it, withheld from the mean and the ponding flag.
INPUT_WATCHDOGS = ("soil_moisture_implausible",)
```
Change `WATCHDOG_KEYS` to end with `+ GAUGE_WATCHDOGS + INPUT_WATCHDOGS`. In `evaluate`, after the `stage_implausible` line:
```python
        flags["soil_moisture_implausible"] = bool(getattr(row, "soil_moisture_implausible", None))
```
In `rate_of_rise/app/discovery.py`'s watchdog tuple list, after the `("stage_implausible", ...)` entry:
```python
                    ("soil_moisture_implausible", "Soil Moisture Implausible",
                     "mdi:water-alert-outline"),
```
Run: `python rate_of_rise/tests/test_health.py; python rate_of_rise/tests/test_discovery.py`
Expected: PASS, except possibly `test_topics_and_counts`, whose binary-sensor count rises by exactly one. Update that one expected number and re-run.

- [ ] **Step 8: Wire `__main__.py`**

Where `FeatureBuilder` is constructed (`__main__.py:328`), add `soil_state_path=data_dir / "soil_guard.json"`. After `dataset = DatasetWriter(data_dir)` (line ~334), add:
```python
    # A probe already stuck when this version first starts must not become its own
    # baseline (soil.SoilGuard); history is the only memory of what it read before.
    features.seed_soil(dataset.frame())
```
In `_run_inference_once`'s `mqtt.publish("soil", {...})`, add `"withheld": row.soil_moisture_withheld,`.

- [ ] **Step 9: Clean soil in training**

In `rate_of_rise/app/train.py`, add `from .soil import clean_soil`. Make the first line of `build_matrix`'s body `df = clean_soil(df)`, before the `for col in FEATURE_COLUMNS:` padding loop.

In `rate_of_rise/app/rise.py`, add `from .soil import clean_soil`. Make the first line of `feature_frame`'s body `df = clean_soil(df)`. A one-row live frame has no per-probe columns, so it passes through unchanged.

Append to `rate_of_rise/tests/test_train.py` above `def main():`:
```python
def test_a_stuck_soil_probe_is_not_a_feature():
    df = _series(8)
    df["soil_moisture_near_house_pct"] = [9.0, 9.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0]
    df["soil_moisture_near_creek_pct"] = 60.0
    df["soil_moisture_mean_pct"] = [34.5, 34.5] + [80.0] * 6
    df["rain_3h_in"] = 0.0
    x, _, _ = build_matrix(df)
    assert x["soil_moisture_mean_pct"].iloc[3] == 60.0
    assert np.isnan(x["soil_moisture_near_house_pct"].iloc[3])
```
(`_series` is the file's existing helper. Check its signature at `test_train.py:27` and import `build_matrix` and `np` if the file does not already.)
Run: `python rate_of_rise/tests/test_train.py; python rate_of_rise/tests/test_rise.py; python rate_of_rise/tests/test_crest.py`
Expected: all PASS.

- [ ] **Step 10: Push the watchdog to the phones**

In `ha-packages/creek_node_health.yaml`, in automation `creek_data_watchdog_push`'s `triggers:`, after the pack trigger:
```yaml
      # A soil probe withheld for jumping with no rain to explain it (soil.py). Not
      # blinding, never critical: the other probe and the rain inputs still report.
      - trigger: state
        entity_id: binary_sensor.rate_of_rise_creek_soil_moisture_implausible
        to: "on"
        id: soil
```
Add to its `advice:` map:
```yaml
        binary_sensor.rate_of_rise_creek_soil_moisture_implausible: >-
          A soil probe jumped with no rain to explain it, so it is left out of the soil
          mean and the ponding flag. If it was moved or replaced it comes back on its own
          once it keeps moving for a day; if it is stuck, check it or blank its slot in the
          add-on configuration.
```
In automation `creek_data_watchdog_cleared` (it starts at `creek_node_health.yaml:414`), add `- binary_sensor.rate_of_rise_creek_soil_moisture_implausible` to the end of its trigger `entity_id:` list.

Run: `python rate_of_rise/tests/test_dashboard_entities.py`
Expected: PASS. That test also checks that package entity IDs exist in discovery.

- [ ] **Step 11: Version and changelog**

`rate_of_rise/config.yaml`: `version: "0.29.0"`. In `rate_of_rise/CHANGELOG.md`, add this above `## 0.28.1`:
```markdown
## 0.29.0

- **A soil probe that jumps with no rain is withheld.** On 2026-10-10 the Zigbee probe went
  from 9 % to 100 % in 19 minutes with no rain anywhere and then went silent; Home
  Assistant kept serving the 100, and "low-lying ground already ponding" held Advisory for
  six days. A rise of more than 15 points is now believed only when rain explains it; a
  withheld probe is left out of the mean and the ponding flag, is named in the new
  *Creek Soil Moisture Implausible* watchdog (pushed to the phones), and comes back when it
  reads believably again. Training replays the same rule over history, so the stuck 100
  is no longer a model input either.
```

- [ ] **Step 12: Run the whole suite, then commit**

```bash
for t in rate_of_rise/tests/test_*.py; do python "$t" > /dev/null || echo "FAIL $t"; done
```
Expected: no `FAIL` lines, except that `test_storms` may show the known Windows-only WinError 32 failure in `test_share_dir_is_preferred_…`, which passes on CI.
```bash
git add rate_of_rise/app/soil.py rate_of_rise/app/features.py rate_of_rise/app/health.py rate_of_rise/app/discovery.py rate_of_rise/app/__main__.py rate_of_rise/app/train.py rate_of_rise/app/rise.py rate_of_rise/tests/test_soil.py rate_of_rise/tests/test_health.py rate_of_rise/tests/test_discovery.py rate_of_rise/tests/test_train.py ha-packages/creek_node_health.yaml rate_of_rise/config.yaml rate_of_rise/CHANGELOG.md
git commit -m "soil: withhold a probe that jumps with no rain to explain it (0.29.0)"
```

---

### Task 3: Promotion readiness counts storms, not rows

**Evidence:** the active flood model was promoted on "caught 57 % of 111 held-out positives, 0 % false alarms, AUC 0.99". The chronological split's test set is the newest 20 % of the record, so all 111 positives came from the single 10/11 storm, and the test week had no non-event rain. The first such rain, on 10/16, drew a 73 % critical Warning. `READY_MIN_TEST_POSITIVES = 3` counts 5-minute rows, which one storm clears easily.

**Files:**
- Modify: `rate_of_rise/app/train.py` (new `episodes`, `test_episodes` metric)
- Modify: `rate_of_rise/app/rise.py` (`_episodes` delegates to `train.episodes`)
- Modify: `rate_of_rise/app/registry.py` (`READY_MIN_TEST_EPISODES`, `promotion_readiness`)
- Modify: `rate_of_rise/CHANGELOG.md`
- Test: `rate_of_rise/tests/test_train.py`, `rate_of_rise/tests/test_registry.py`

**Interfaces:**
- Produces: `train.episodes(ts: np.ndarray, y: np.ndarray, gap_s: float = EPISODE_GAP_S) -> list[tuple[float, float]]`, `train.EPISODE_GAP_S = 3 * 3600.0`, metric key `"test_episodes": int`
- Produces: `registry.READY_MIN_TEST_EPISODES = 2`

- [ ] **Step 1: Write the failing tests**

Append to `rate_of_rise/tests/test_train.py` above `def main():` (import `episodes` from `app.train`):
```python
def test_episodes_split_runs_of_positives_by_a_three_hour_gap():
    ts = np.array([0, 300, 600, 20_000, 20_300, 60_000], dtype=float)
    y = np.array([1, 1, 0, 1, 1, 0])
    assert len(episodes(ts, y)) == 2
    assert episodes(ts, np.zeros(6)) == []
```
Append to `rate_of_rise/tests/test_registry.py` above `def main():` (import `promotion_readiness`):
```python
GOOD = {"roc_auc": 0.99, "hit_rate": 0.57, "false_alarm_rate": 0.0, "test_positives": 111}


def test_one_storm_of_positives_is_not_enough_to_promote():
    ready, why = promotion_readiness({**GOOD, "test_episodes": 1})
    assert ready is False
    assert "1 storm" in why, why


def test_two_storms_of_positives_can_promote():
    assert promotion_readiness({**GOOD, "test_episodes": 2})[0] is True


def test_metrics_from_before_storm_counting_are_not_ready():
    ready, why = promotion_readiness(dict(GOOD))
    assert ready is False
    assert "retrain" in why, why
```
Run: `python rate_of_rise/tests/test_train.py; python rate_of_rise/tests/test_registry.py`
Expected: FAIL (ImportError for `episodes`; the readiness assertions).

- [ ] **Step 2: Implement**

In `rate_of_rise/app/train.py`, after `MIN_TRAIN_ROWS = 50`:
```python
# Positive rows further apart than this belong to different storms. A 5-minute series has
# ~100 positive rows per storm, so "111 held-out positives" can be one storm; readiness
# (registry.promotion_readiness) counts these instead.
EPISODE_GAP_S = 3 * 3600.0


def episodes(ts, y, gap_s: float = EPISODE_GAP_S) -> list[tuple[float, float]]:
    """(first, last) timestamp of each run of positive rows."""
    ts = np.asarray(ts, dtype=float)
    pos = np.sort(ts[np.asarray(y) == 1])
    if not len(pos):
        return []
    breaks = np.flatnonzero(np.diff(pos) > gap_s)
    return list(zip(np.r_[pos[0], pos[breaks + 1]], np.r_[pos[breaks], pos[-1]]))
```
In `_skill_metrics`, change the `metrics: dict = {...}` line to:
```python
    metrics: dict = {"test_rows": int(len(y_test)), "test_positives": int(y_test.sum()),
                     "test_episodes": len(episodes(ts_test, y_test))}
```
In `rate_of_rise/app/rise.py`, change the import to `from .train import episodes as _train_episodes, implausible_stage_mask`, and replace `_episodes`'s body with:
```python
    return _train_episodes(ts, y, EPISODE_GAP_S)
```
In `rate_of_rise/app/registry.py`, after `READY_MIN_TEST_POSITIVES = 3`:
```python
# ...and from at least this many separate storms. One storm's rows are one example: the
# 2026-10-15 model's 111 held-out positives were all 2026-10-11, and its first non-event
# rain (10/16) drew a 73 % critical Warning.
READY_MIN_TEST_EPISODES = 2
```
In `promotion_readiness`, after the `positives < READY_MIN_TEST_POSITIVES` check:
```python
    if m.get("test_episodes") is None:
        return False, "scored before held-out storms were counted; retrain to re-score"
    storms = int(m["test_episodes"])
    if storms < READY_MIN_TEST_EPISODES:
        return False, (f"held-out positives come from {storms} storm(s); "
                       f"need {READY_MIN_TEST_EPISODES}")
```
Change the final `return True, (...)` message to begin `f"caught {hit:.0%} of {positives} held-out positives across {storms} storms, "`.

- [ ] **Step 3: Run tests**

Run: `python rate_of_rise/tests/test_train.py; python rate_of_rise/tests/test_registry.py; python rate_of_rise/tests/test_rise.py; python rate_of_rise/tests/test_crest.py; python rate_of_rise/tests/test_model.py`
Expected: PASS. If an existing registry or model test builds "ready" metrics without `test_episodes`, add `"test_episodes": 2` to that fixture. Don't weaken the check.

- [ ] **Step 4: Changelog and commit**

Append under `## 0.29.0`:
```markdown
- **A candidate needs held-out positives from two storms before it reads "ready".** The
  2026-10-15 model was promoted on 111 held-out positives that were all one storm
  (2026-10-11), and pushed a false critical Warning on the next rain. Readiness now counts
  storms (`test_episodes` in the metrics); a candidate scored by an older version reads
  "retrain to re-score".
```
```bash
git add rate_of_rise/app/train.py rate_of_rise/app/rise.py rate_of_rise/app/registry.py rate_of_rise/tests/test_train.py rate_of_rise/tests/test_registry.py rate_of_rise/CHANGELOG.md
git commit -m "registry: promotion readiness counts held-out storms, not rows"
```

---

### Task 4: Monotone constraints on every model

**Evidence:** during the 10/11 rise, with the creek climbing 3–6 in/h (rate 0.05–0.105 in/min), the 1 h rise probability read 17–36 % and the 3 h read 16 %. The flood probability read 15–26 % the whole time stage sat above 2.0 ft. Tree models are flat beyond their training range, and these ones had learned "already up a couple of inches, so it's done" from storms that all crested at 1–3 in. A monotone constraint makes "more rain / faster rise / higher stage → lower probability" impossible to learn. It doesn't force a high number, but it rules out the inversion.

**Files:**
- Create: `rate_of_rise/app/monotone.py`
- Modify: `rate_of_rise/app/rise.py:213-214` (`_fit`), `rate_of_rise/app/crest.py:126-127` (`_fit_rise` only, not `_fit_time`), `rate_of_rise/app/train.py:407-412` (`xgb.train` params)
- Modify: `rate_of_rise/CHANGELOG.md`
- Test: `rate_of_rise/tests/test_rise.py`, `rate_of_rise/tests/test_crest.py`, `rate_of_rise/tests/test_train.py`

**Interfaces:**
- Produces: `monotone.INCREASING: frozenset[str]`, `monotone.constraints(columns) -> str` (xgboost tuple string, one entry per column, in order)

- [ ] **Step 1: Write the failing tests**

These were checked on xgboost 3.4.1 while writing the plan: unconstrained, the logistic fit reads 0.99 at a rate of 0.35 and 0.006 at 0.9; constrained, it reads 0.36 at both.

Append to `rate_of_rise/tests/test_rise.py` above `def main():` (import `numpy as np`, `pandas as pd`, `xgboost as xgb` if absent, and `from app.rise import FEATURES, _fit`):
```python
def test_a_faster_rise_never_lowers_the_rise_probability():
    # The 2026-10-11 failure in miniature: positives only at moderate rates, so an
    # unconstrained model learns "a fast rise means it is over" (0.99 -> 0.006).
    rng = np.random.default_rng(0)
    x = pd.DataFrame({c: rng.random(1200) for c in FEATURES})
    r = x["rate_of_rise_in_min"]
    y = ((r > 0.2) & (r < 0.5)).astype(int).to_numpy()
    grid = pd.DataFrame({c: np.full(2, 0.5) for c in FEATURES})
    grid["rate_of_rise_in_min"] = [0.35, 0.9]
    p = _fit(x, y).predict(xgb.DMatrix(grid))
    assert p[1] >= p[0] - 1e-6, p
```
Append to `rate_of_rise/tests/test_crest.py` (import `_fit_rise`, `QUANTILES` from `app.crest`, `FEATURES` from `app.rise`):
```python
def test_a_faster_rise_never_lowers_the_predicted_crest():
    rng = np.random.default_rng(0)
    x = pd.DataFrame({c: rng.random(1200) for c in FEATURES})
    r = x["rate_of_rise_in_min"].to_numpy()
    y = np.where((r > 0.2) & (r < 0.5), 6.0, 0.5) + rng.normal(0, 0.2, 1200)
    grid = pd.DataFrame({c: np.full(2, 0.5) for c in FEATURES})
    grid["rate_of_rise_in_min"] = [0.35, 0.9]
    q = _fit_rise(x, y).predict(xgb.DMatrix(grid))       # shape (2, len(QUANTILES))
    assert (q[1] >= q[0] - 1e-6).all(), q
```
Append to `rate_of_rise/tests/test_train.py`:
```python
def test_a_higher_stage_never_lowers_the_flood_probability():
    # 10/11: 15-26 % while the creek sat above the Warning stage it had never seen.
    from app.monotone import constraints
    rng = np.random.default_rng(0)
    x = pd.DataFrame({c: rng.random(1500) for c in FEATURE_COLUMNS})
    s = x["stage_ft"]
    y = ((s > 0.2) & (s < 0.5)).astype(int).to_numpy()
    params = {"objective": "binary:logistic", "max_depth": 4, "eta": 0.1,
              "monotone_constraints": constraints(x.columns)}
    b = xgb.train(params, xgb.DMatrix(x, label=y), num_boost_round=100)
    grid = pd.DataFrame({c: np.full(2, 0.5) for c in FEATURE_COLUMNS})
    grid["stage_ft"] = [0.35, 0.9]
    p = b.predict(xgb.DMatrix(grid))
    assert p[1] >= p[0] - 1e-6, p


def test_constraints_cover_every_flood_feature_in_order():
    from app.monotone import constraints
    c = constraints(FEATURE_COLUMNS)
    assert c.count(",") == len(FEATURE_COLUMNS) - 1
    assert c[1:-1].split(",")[FEATURE_COLUMNS.index("stage_ft")] == "1"
    assert c[1:-1].split(",")[FEATURE_COLUMNS.index("temp_f")] == "0"
```
Run: `python rate_of_rise/tests/test_rise.py; python rate_of_rise/tests/test_crest.py; python rate_of_rise/tests/test_train.py`
Expected: the rise and crest tests FAIL their assertion; the train tests FAIL with `ModuleNotFoundError: app.monotone`.

- [ ] **Step 2: Write `rate_of_rise/app/monotone.py`**

```python
"""Which inputs may only ever push a prediction one way.

On 2026-10-11 the creek rose 3-6 in/h for two hours while the rise models read 16-36 % and
the flood model 15-26 %. Every storm before it crested 1-3 in above its low, so the trees
had learned "already up a couple of inches, and rising, means it is over", and beyond the
highest stage they had seen they were flat. A monotone constraint forbids exactly that
inversion: holding everything else fixed, more rain, a faster rise or a higher stage can
never lower the answer. It does not make the answer high; the data still has to do that.

Deliberately NOT constrained: stage_above_6h_low_in (it is what separates "raining, not
answered yet" from "answered", and may legitimately pull down), radar_threat_eta_min
(missing when nothing is inbound), temperature and every source that is context rather
than cause.
"""
from __future__ import annotations

INCREASING = frozenset({
    "stage_ft", "rate_of_rise_in_min", "stage_change_1h_in",
    "rain_rate_in_hr", "rain_1h_in", "rain_3h_in", "rain_6h_in", "rain_24h_in",
    "rain_72h_in", "qpf_6h_in", "qpf_24h_in", "api_index_in",
    "upstream_rain_1h_in", "upstream_rain_3h_in", "upstream_rain_6h_in",
    "upstream_rain_24h_in", "upstream_rain_72h_in", "upstream_precip_today_in",
    "soil_moisture_mean_pct", "soil_moisture_near_house_pct",
    "soil_moisture_near_creek_pct", "ponding_flag",
    "nws_flood_watch", "nws_flood_warning", "nws_flash_flood_warning",
})


def constraints(columns) -> str:
    """xgboost's `monotone_constraints` for these columns, in their order."""
    return "(" + ",".join("1" if c in INCREASING else "0" for c in columns) + ")"
```

- [ ] **Step 3: Apply it to the three fits**

`rate_of_rise/app/rise.py`: add `from .monotone import constraints`, and change `_fit` to:
```python
def _fit(x: pd.DataFrame, y: np.ndarray):
    params = {**XGB_PARAMS, "monotone_constraints": constraints(x.columns)}
    return xgb.train(params, xgb.DMatrix(x, label=y), num_boost_round=ROUNDS)
```
`rate_of_rise/app/crest.py`: add `from .monotone import constraints`, and change `_fit_rise` only:
```python
def _fit_rise(x, y):
    params = {**RISE_PARAMS, "monotone_constraints": constraints(x.columns)}
    return xgb.train(params, xgb.DMatrix(x, label=y), num_boost_round=ROUNDS)
```
(`_fit_time` stays unconstrained: a faster rise can mean a sooner crest.)

`rate_of_rise/app/train.py`: add `from .monotone import constraints`, and add `"monotone_constraints": constraints(x_train.columns)` to the `xgb.train` params dict in `train()`.

- [ ] **Step 4: Run tests**

Run: `python rate_of_rise/tests/test_rise.py; python rate_of_rise/tests/test_crest.py; python rate_of_rise/tests/test_train.py; python rate_of_rise/tests/test_model.py`
Expected: all PASS. If an existing skill-threshold test in `test_rise.py`/`test_crest.py` (e.g. `test_trains_scores_and_saves_on_repeated_storms`) drops below its bar, report the numbers before touching the test. That would mean the synthetic storms depend on an inversion.

- [ ] **Step 5: Changelog and commit**

Append under `## 0.29.0`:
```markdown
- **Faster rise, more rain or higher stage can no longer lower a prediction.** On
  2026-10-11 the rise probability read 16-36 % and the flood probability 15-26 % while
  the creek climbed 3-6 in/h past the Warning stage: every earlier storm had crested
  1-3 in up, so the models had learned "up and rising means over". The rise, crest and
  flood models are now fitted with monotone constraints on rain, upstream rain, forecast,
  soil, stage and rate of rise (`app/monotone.py`).
```
```bash
git add rate_of_rise/app/monotone.py rate_of_rise/app/rise.py rate_of_rise/app/crest.py rate_of_rise/app/train.py rate_of_rise/tests/test_rise.py rate_of_rise/tests/test_crest.py rate_of_rise/tests/test_train.py rate_of_rise/CHANGELOG.md
git commit -m "models: monotone constraints so a faster rise never lowers a prediction"
```

---

### Task 5: Hold the tier across an add-on restart

**Evidence:** on 2026-10-11 the add-on was updated to 0.27.2 at 12:54 and restarted at 14:07, during the rise. After 14:08 the tier read Advisory: the rate-of-rise confirmation count and the radar hold start empty after a restart. It climbed back to Warning at 14:28. The notified-tier record went 4 → 1 → 2 → 3 between 14:23 and 14:28, so the automation's 15-minute hold on drops wasn't long enough.

**Files:**
- Modify: `rate_of_rise/app/tiers.py` (new `RESTART_HOLD_MIN`, `RestartTierHold`; also fix the `WARNING_STAGE_FT` comment)
- Modify: `rate_of_rise/app/__main__.py` (construct, pass to both `_run_inference_once` call sites, apply after `compute_tier`)
- Modify: `rate_of_rise/CHANGELOG.md`
- Test: `rate_of_rise/tests/test_tiers.py`

**Interfaces:**
- Produces: `tiers.RestartTierHold(state_path: Path | None, hold_min: float = RESTART_HOLD_MIN)` with `.apply(ts: float, tier: int, label: str, reasons: list[str]) -> tuple[int, str, list[str]]`
- `_run_inference_once(..., tier_hold: RestartTierHold = None)`: new last keyword argument

- [ ] **Step 1: Write the failing tests**

Append to `rate_of_rise/tests/test_tiers.py` above `def main():` (add `import json`, `import tempfile`, and `RestartTierHold` to the `app.tiers` import):
```python
# --- RestartTierHold: 2026-10-11 14:07 restart dropped a live Warning to Advisory ---------

def _hold_at(d, tier=3, ts=1_000_000.0):
    path = Path(d) / "last_tier.json"
    path.write_text(json.dumps({"tier": tier, "label": "Warning", "reasons":
                                ["rising 0.051 in/min"], "ts": ts}), encoding="utf-8")
    return path


def test_a_restart_holds_the_last_tier():
    with tempfile.TemporaryDirectory() as d:
        h = RestartTierHold(_hold_at(d))
        tier, label, reasons = h.apply(1_000_060.0, 1, "Advisory", ["ponding"])
        assert (tier, label) == (3, "Warning")
        assert "restart" in reasons[0] and "rising 0.051" in reasons[0], reasons


def test_the_hold_lets_go_once_the_creek_earns_the_tier():
    with tempfile.TemporaryDirectory() as d:
        h = RestartTierHold(_hold_at(d))
        assert h.apply(1_001_200.0, 3, "Warning", ["rising 0.06 in/min"])[2] == \
            ["rising 0.06 in/min"]
        assert h.apply(1_001_500.0, 1, "Advisory", ["x"])[0] == 1   # no hold mid-run


def test_the_hold_expires():
    with tempfile.TemporaryDirectory() as d:
        h = RestartTierHold(_hold_at(d))
        assert h.apply(1_000_000.0 + 31 * 60, 1, "Advisory", ["x"])[0] == 1


def test_a_days_old_record_is_not_held():
    with tempfile.TemporaryDirectory() as d:
        h = RestartTierHold(_hold_at(d, ts=1_000_000.0 - 3 * 86400))
        assert h.apply(1_000_000.0, 0, "All-clear", [])[0] == 0


def test_repeated_restarts_do_not_extend_the_hold():
    with tempfile.TemporaryDirectory() as d:
        path = _hold_at(d)
        assert RestartTierHold(path).apply(1_000_000.0 + 20 * 60, 1, "Advisory", [])[0] == 3
        assert RestartTierHold(path).apply(1_000_000.0 + 31 * 60, 1, "Advisory", [])[0] == 1


def test_no_record_and_a_corrupt_record_pass_through():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "last_tier.json"
        assert RestartTierHold(path).apply(1.0, 2, "Watch", ["r"]) == (2, "Watch", ["r"])
        assert path.exists()                                # it records for next time
        path.write_text("{oops", encoding="utf-8")
        assert RestartTierHold(path).apply(2.0, 0, "All-clear", []) == (0, "All-clear", [])
```
Run: `python rate_of_rise/tests/test_tiers.py`
Expected: FAIL (ImportError `RestartTierHold`).

- [ ] **Step 2: Implement in `tiers.py`**

Add `import json`, `import logging` and `from pathlib import Path` at the top if absent, plus `log = logging.getLogger("app.tiers")`. Fix the comment on `WARNING_STAGE_FT` to `# bank top is 3.69 ft (44.25 in, surveyed 2026-09-14)`. After the `RadarWatchHold` class add:
```python
# How long a tier survives an add-on restart while the rules rebuild their memory (the rate
# confirmation count, the radar hold). PLACEHOLDER: 2026-10-11's restart needed 20 min.
RESTART_HOLD_MIN = 30.0


class RestartTierHold:
    """Carries the published tier across an add-on restart.

    compute_tier's helpers start empty after a restart: the rate of rise needs two fresh
    gap-free samples before it can earn a Warning, and the radar hold is gone. On 2026-10-11
    an update mid-rise dropped a live Warning to Advisory for 20 minutes, longer than the
    notification automation's 15-minute hold on drops, so a downgrade reached the phones
    while the creek climbed. This remembers the last published tier on disk and, after a
    restart, keeps it for up to RESTART_HOLD_MIN unless the creek earns it (or more) sooner.
    The clock runs from when the tier was last earned, so restarts cannot chain a hold.
    """

    def __init__(self, state_path: Path | None, hold_min: float = RESTART_HOLD_MIN):
        self._path = state_path
        self._hold_s = hold_min * 60.0
        self._held = self._load()

    def apply(self, ts: float, tier: int, label: str, reasons: list[str]):
        held = self._held
        holding = False
        if held is not None:
            age_s = ts - float(held["ts"])
            if tier >= int(held["tier"]) or not 0 <= age_s <= self._hold_s:
                self._held = None
            else:
                holding = True
                remaining = (self._hold_s - age_s) / 60.0
                was = "; ".join(held.get("reasons") or []) or held["label"]
                tier, label = int(held["tier"]), held["label"]
                reasons = [f"held at {label} after an add-on restart, up to "
                           f"{remaining:.0f} min more unless the creek earns it sooner "
                           f"(was: {was})"]
        self._save({"tier": tier, "label": label,
                    "reasons": held.get("reasons") if holding else reasons,
                    "ts": float(held["ts"]) if holding else ts})
        return tier, label, reasons

    def _load(self):
        if self._path is None or not self._path.exists():
            return None
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return data if {"tier", "label", "ts"} <= set(data) else None
        except (OSError, ValueError, TypeError) as exc:
            log.warning("last tier %s unreadable (%s); no restart hold", self._path, exc)
            return None

    def _save(self, record: dict) -> None:
        if self._path is None:
            return
        tmp = self._path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(record), encoding="utf-8")
            tmp.replace(self._path)
        except OSError as exc:
            log.warning("could not persist last tier: %s", exc)
```

- [ ] **Step 3: Wire `__main__.py`**

Import `RestartTierHold` beside `RadarWatchHold`. After `radar_hold = RadarWatchHold()` add:
```python
    tier_hold = RestartTierHold(data_dir / "last_tier.json")   # survives restarts: on disk
```
Add parameter `tier_hold: RestartTierHold = None` as the last keyword of `_run_inference_once`. Directly after the `compute_tier(...)` call add:
```python
    if tier_hold is not None:
        tier, label, reasons = tier_hold.apply(row.ts, tier, label, reasons)
```
Pass `tier_hold=tier_hold` at both call sites (`__main__.py:370` and `:415`).

- [ ] **Step 4: Run tests**

Run: `python rate_of_rise/tests/test_tiers.py; python rate_of_rise/tests/test_model.py; python rate_of_rise/tests/test_commands.py`
Expected: PASS.

- [ ] **Step 5: Changelog and commit**

Append under `## 0.29.0`:
```markdown
- **A restart no longer drops a live alert.** On 2026-10-11 an add-on update mid-rise sent
  a live Warning to Advisory for 20 minutes while the rate-of-rise rule rebuilt its
  two-sample confirmation, and a downgrade reached the phones. The published tier is now
  kept on disk and held for up to 30 minutes after a restart unless the creek earns it
  sooner; the reason says so.
```
```bash
git add rate_of_rise/app/tiers.py rate_of_rise/app/__main__.py rate_of_rise/tests/test_tiers.py rate_of_rise/CHANGELOG.md
git commit -m "tiers: hold the published tier across an add-on restart"
```

---

### Task 6: The lag estimate ignores a sub-inch "storm"

**Evidence:** *Creek Lag Estimate* (255 min) is the median of six storms. One of them is 2026-10-16, credited with a 0.6 in "rise" from 0.13 in of rain, which was day-scale drift plus the radar's ±5 mm. It contributes a 318-min crest lag.

**Files:**
- Modify: `rate_of_rise/app/lag.py:80` (`STORM_MIN_RISE_IN`)
- Modify: `rate_of_rise/CHANGELOG.md`
- Test: `rate_of_rise/tests/test_lag.py`

- [ ] **Step 1: Write the failing test**

Append to `rate_of_rise/tests/test_lag.py` above `def main():`:
```python
def test_storm_lags_ignore_drift_under_an_inch():
    # 2026-10-16: 0.13 in of rain and a 0.6 in drift counted as a storm the creek answered.
    out = storm_lags(storm(360, 600, 900, rise_in=0.6), [WINDOW])
    assert out["lag_minutes"] is None
    assert "1 in" in out["reason"], out["reason"]
```
Run: `python rate_of_rise/tests/test_lag.py`
Expected: FAIL (lag_minutes is a number).

- [ ] **Step 2: Implement**

In `rate_of_rise/app/lag.py`, replace line 80 with:
```python
# Smaller than this is not a storm the creek answered. Was 0.5 in (crest.MIN_RISE_IN), but
# the radar's +/-5 mm and day-scale drift reach that on a still creek: 2026-10-16 counted a
# 0.6 in drift on 0.13 in of rain and added a 318 min "crest lag" to the median. PLACEHOLDER.
STORM_MIN_RISE_IN = 1.0
```
Run: `python rate_of_rise/tests/test_lag.py`
Expected: PASS, including the existing `test_storm_lags_ignore_a_rise_below_half_an_inch` (0.3 is still ignored).

- [ ] **Step 3: Changelog and commit**

Append under `## 0.29.0`:
```markdown
- **The lag estimate needs a 1 in rise to count a storm** (was 0.5 in). 2026-10-16's 0.6 in
  drift on 0.13 in of rain was being read as a response.
```
```bash
git add rate_of_rise/app/lag.py rate_of_rise/tests/test_lag.py rate_of_rise/CHANGELOG.md
git commit -m "lag: a storm needs a 1 in rise to count"
```

---

### Task 7: Pack health can see the charger again

**Evidence:** *Creek Node Battery Max 24h* peaked at 4.193–4.213 V on every day from 10/06 to 10/16, and never above 4.25 V. Since the 2026-10-04 rewire, the Moteino reads the pack through the shared cable, about 0.1–0.2 V under the charger's 4.3 V output. So `charged` has been false every day, `not_refilling` cannot fire, and the "no charge input" branch has been judging a pack that did have input. Pre-dawn readings sat at 3.94–3.98 V all ten days, against 4.13–4.19 V in September. Once the test works, that plateau is exactly what `not_refilling` exists to judge. Only the charge-input test changes; the `> 4.25` *overcharge* test stays.

**Files:**
- Modify: `ha-packages/creek_node_health.yaml` (line 141 `charged`, comments at lines 49 and 254)
- Test: `rate_of_rise/tests/test_pack_health.py`

- [ ] **Step 1: Write the failing test**

Append to `rate_of_rise/tests/test_pack_health.py` above `def main():`:
```python
def test_charge_input_is_seen_through_the_post_rework_cable_drop():
    """Since the 2026-10-04 rewire the node reads ~0.1-0.2 V under the charger's 4.3 V: the
    day's top reading was 4.193-4.213 V every day 10/06-10/16, never the old 4.25."""
    state, attrs = evaluate(**{MAX_24H: "4.193", PREDAWN: "3.80"})
    assert state == "unhealthy", attrs
    assert "refill" in attrs["reason"], attrs["reason"]
```
Run: `python rate_of_rise/tests/test_pack_health.py`
Expected: FAIL. It reads `healthy` (cold-cutoff branch), because 4.193 is not above 4.25.

- [ ] **Step 2: Implement**

`ha-packages/creek_node_health.yaml:141`:
```yaml
      # Charger input, seen through the cable: since the 2026-10-04 rewire the node reads
      # ~0.1-0.2 V under the charger's 4.3 V (daily top 4.193-4.213 V, 10/06-10/16), and a
      # pack that rests overnight near 3.95 V cannot reach this on its own. PLACEHOLDER.
      charged: "{{ states('sensor.creek_node_battery_max_24h') | float(0) > 4.18 }}"
```
Update the comment at line 49 to "the day's highest reading above 4.18 V can only be the charger's OUT rail (seen ~0.1–0.2 V low through the cable since the 10/04 rewire)". Update the comment at line 254 to "Above 4.18 V is the charger's OUT rail (see `charged` below)". Leave the `overcharged` line (`> 4.25`) unchanged.

- [ ] **Step 3: Run tests**

Run: `python rate_of_rise/tests/test_pack_health.py`
Expected: PASS, including `test_the_cold_cutoff_holding_off_charge_is_not_a_pack_fault` (MAX 4.18 is not > 4.18) and `test_an_overcharged_pack_is_replace_now`.

- [ ] **Step 4: Commit**

```bash
git add ha-packages/creek_node_health.yaml rate_of_rise/tests/test_pack_health.py
git commit -m "pack health: see charger input through the post-rework cable drop (4.18 V)"
```

---

### Task 8: Ask for storm notes by push, and the dashboard rows

**Evidence:** storms #17–22 in the storm log have no notes. That includes #21 (2026-10-11, 2.28 ft), the first Warning-level storm on record, whose ground truth (how far over the culvert, ponding where) is what calibrates the Warning and Emergency levels. The runbook asks for notes, but nothing prompts for them. Separately, the repo dashboard shows neither rise probability nor the Zigbee probe that the live config reads. That's part of why the stuck probe went unnoticed for six days.

**Files:**
- Modify: `ha-packages/creek_warning.yaml` (two new automations at the end of `automation:`)
- Modify: `dashboards/creek_flood_watch.yaml` ("Now" card, gauge-health card, Watchdogs card)
- Modify (outcome A only): `rate_of_rise/config.yaml` `soil_moisture_entities`
- Test: `rate_of_rise/tests/test_alert_notifications.py`, `rate_of_rise/tests/test_dashboard_entities.py`

- [ ] **Step 1: Write the failing notification test**

Append to `rate_of_rise/tests/test_alert_notifications.py` above `def main():`. Use the file's existing loader for `creek_warning.yaml` (search the file for `yaml.safe_load` and reuse that helper):
```python
def _automation(auto_id):
    doc = yaml.safe_load((ROOT / "ha-packages" / "creek_warning.yaml").read_text(encoding="utf-8"))
    for a in doc["automation"]:
        if a.get("id") == auto_id:
            return a
    raise AssertionError(f"no automation {auto_id}")


def test_a_closed_storm_worth_noting_asks_for_notes_with_a_reply_box():
    a = _automation("creek_storm_notes_ask")
    assert a["triggers"][0]["entity_id"] == "sensor.rate_of_rise_creek_storm_to_annotate"
    push = [s for s in a["actions"] if s.get("type") == "notify"]
    assert push, "no phone push"
    action = push[0]["data"]["actions"][0]
    assert action["action"] == "CREEK_STORM_NOTES" and action["behavior"] == "textInput"


def test_the_reply_is_saved_to_the_storm_log():
    a = _automation("creek_storm_notes_save")
    assert a["triggers"][0]["event_type"] == "mobile_app_notification_action"
    assert a["triggers"][0]["event_data"]["action"] == "CREEK_STORM_NOTES"
    step = a["actions"][0]
    assert step["action"] == "text.set_value"
    assert step["target"]["entity_id"] == "text.rate_of_rise_creek_annotate_latest_storm"
    assert "[:255]" in step["data"]["value"]          # the MQTT text platform's ceiling
```
(Define `ROOT` and import `yaml` if the file lacks them: `ROOT = Path(__file__).resolve().parents[2]`.)
Run: `python rate_of_rise/tests/test_alert_notifications.py`
Expected: FAIL ("no automation creek_storm_notes_ask").

- [ ] **Step 2: Add the two automations**

Append to the `automation:` list in `ha-packages/creek_warning.yaml`:
```yaml
  # Ground truth is the calibration (open questions #8, #18), and storms #17-22 went
  # unannotated, #21 (2026-10-11, the first Warning-level storm) among them. A storm closes
  # 6 h after the rain stops, often overnight, so this waits for daytime, asks once, and
  # takes the answer from the notification itself. The annotate entity targets the latest
  # CLOSED storm, so the reply lands on the storm that was asked about unless another one
  # closes in between.
  - id: creek_storm_notes_ask
    alias: "Creek: ask for storm notes"
    initial_state: true
    mode: restart
    triggers:
      - trigger: state
        entity_id: sensor.rate_of_rise_creek_storm_to_annotate
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.from_state is not none
             and trigger.from_state.state not in ['unknown', 'unavailable']
             and trigger.to_state.state.startswith('Storm #')
             and trigger.to_state.state != trigger.from_state.state }}
      - condition: template
        value_template: >-
          {% set s = state_attr('sensor.rate_of_rise_creek_storm_to_annotate',
                                'latest_closed') or {} %}
          {{ not s.get('notes') and (s.get('peak_alert_tier') or 0) >= 2 }}
    actions:
      - wait_template: "{{ now().hour >= 8 and now().hour < 21 }}"
        timeout: "14:00:00"
        continue_on_timeout: false
      - variables:
          s: "{{ state_attr('sensor.rate_of_rise_creek_storm_to_annotate', 'latest_closed') or {} }}"
      - device_id: efa8fde8c961dd7d5c23feda71661457   # primary phone
        domain: mobile_app
        type: notify
        title: "{{ states('sensor.rate_of_rise_creek_storm_to_annotate') }}: what did the creek do?"
        message: >-
          Peaked at {{ s.get('peak_stage_ft') }} ft (alert level {{ s.get('peak_alert_tier') | int(0) }})
          after {{ s.get('max_24h_rain_in') }} in of rain. One line on what you saw: over the
          culvert? ponding where? or "didn't move".
        data:
          tag: creek_storm_notes
          actions:
            - action: CREEK_STORM_NOTES
              title: Add notes
              behavior: textInput
              textInputButtonTitle: Save

  - id: creek_storm_notes_save
    alias: "Creek: save storm notes from the phone"
    initial_state: true
    mode: queued
    triggers:
      - trigger: event
        event_type: mobile_app_notification_action
        event_data:
          action: CREEK_STORM_NOTES
    conditions:
      - condition: template
        value_template: "{{ (trigger.event.data.reply_text or '') | trim != '' }}"
    actions:
      - action: text.set_value
        target:
          entity_id: text.rate_of_rise_creek_annotate_latest_storm
        data:
          value: "{{ (trigger.event.data.reply_text | trim)[:255] }}"
```
Run: `python rate_of_rise/tests/test_alert_notifications.py`
Expected: PASS.

- [ ] **Step 3: Dashboard rows**

In `dashboards/creek_flood_watch.yaml`'s "Now" card, after the `crest_outlook` row (line ~105):
```yaml
          # Chance the creek comes up 0.5 in within 1 h / 1 in within 3 h (rise.py).
          # Informational, never a tier: read it next to the stage, not instead of it.
          - entity: sensor.rate_of_rise_creek_rise_probability_1h
            name: Rise chance (0.5 in, 1 h)
          - entity: sensor.rate_of_rise_creek_rise_probability_3h
            name: Rise chance (1 in, 3 h)
```
In the Watchdogs card, after the `soil_moisture_stale` row (line ~531):
```yaml
          # A probe that jumped with no rain to explain it, left out of the mean and the
          # ponding flag (soil.py; the Zigbee probe stuck at 100 % from 2026-10-10).
          - entity: binary_sensor.rate_of_rise_creek_soil_moisture_implausible
            name: Soil probe implausible
            card_mod: *ok_or_x
```
**Outcome A only** (the Zigbee probe stays in service): in the gauge-health card, replace the three commented willow lines above the field-probe row (line ~499) with:
```yaml
          - entity: sensor.outside_soil_moisture_level
            name: Soil — near house (Zigbee)
            secondary_info: last-changed
```
In `rate_of_rise/config.yaml`, replace the blank first entry of `soil_moisture_entities` and its willow comment with:
```yaml
    # Slot 0, near the house: the Zigbee probe that replaced the willow WH51 (out of service
    # since 2026-09-28). It read a stuck 100 % from 2026-10-10 until it was serviced;
    # soil.py now withholds a jump like that.
    - sensor.outside_soil_moisture_level
```
**Outcome B:** leave both as they are.

- [ ] **Step 4: Run tests**

Run: `python rate_of_rise/tests/test_dashboard_entities.py; python rate_of_rise/tests/test_config.py`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add ha-packages/creek_warning.yaml dashboards/creek_flood_watch.yaml rate_of_rise/tests/test_alert_notifications.py rate_of_rise/config.yaml
git commit -m "ask for storm notes by push; dashboard: rise chance, soil probe watchdog"
```

---

### Task 9: Bring the docs in line with the recorder

Every edit below corrects a statement the recorder contradicts, or records evidence from 2026-10-06 to 10-16. Keep the house style: plain sentences, dated, with the evidence in numbers. Strike through and annotate resolved items in `open-questions.md` rather than deleting them.

**Files:**
- Modify: `README.md`, `docs/modeling.md`, `docs/open-questions.md`, `docs/node-hardware.md`, `docs/storm-runbook.md`, `docs/project-knowledge.md`, `rate_of_rise/DOCS.md`

- [ ] **Step 1: `README.md`**
  - "How it predicts", the **Flood** bullet: add "An add-on option (`ml_drives_alerts`) can hand it the alert levels. It stays off until a candidate has been scored on at least two storms."
  - "Where it stands": add a paragraph. On 2026-10-11 the creek reached Warning for the first time: 1.66 in of rain, a 2.28 ft crest at 18:02, about 17 in below the bank. No NWS, WPC or Google product fired, and the rate-of-rise rule gave 2 h 23 min of warning before the stage reached 2 ft.

- [ ] **Step 2: `docs/modeling.md`**
  - Sources table, row 3: add "Each probe is plausibility-checked: a jump with no rain to explain it is withheld (`soil.py`)."
  - "Three models and a rule set": after the table, add a paragraph on monotone constraints, using the 10/11 numbers from Task 4.
  - "How models are scored": readiness now needs held-out positives from ≥ 2 storms (`test_episodes`). Explain why with the 10/15 model and 10/16.
  - "From predictions to alerts": add bullets for the restart hold (30 min, Task 5) and the soil guard's effect on Advisory.
  - New section **"What the first Warning storm showed (2026-10-11)"**, with this table of first-crossing times: rise p3h ≥ 50 % at 08:10; flood ≥ 50 % at 12:22; rate ≥ 0.05 at 13:55; upstream 3 h ≥ 0.75 in at 14:38; stage 2.0 ft at 16:18; crest 2.28 ft at 18:02. Follow it with one sentence each on:
    - the Watch rain thresholds crossing after the creek was already answering;
    - QPF separating 10/11 (24 h 0.97 in) from 10/16 (0.30–0.40 in) while NWM did not (forecast peak 475 cfs vs 853 cfs);
    - the adjacent USGS gauge cresting 52 min before the creek.

- [ ] **Step 3: `docs/open-questions.md`**
  - **#16:** move it out of *Closed* into *Field calibration*. Strike the "COMPLETED. Pole raised." line and note: "Not raised as of 2026-10-16 (user). The mount is still 1105 mm, so the blind zone starts at 37.6 in of depth, 6.65 in below the bank top. The 10/11 crest (27.4 in) came within 10 in of it."
  - **#8:** add a dated **UPDATE 2026-10-16** paragraph with the 10/11 evidence: the Watch rain thresholds crossed 40–50 min after the creek was rising at Warning rate, and the Warning stage was reached with the crest 17 in below the bank. Add the 10/16 false Warning, and that tuning should start from storms #20 and #21.
  - **#9:** five storms with stage data now exist (#17–21). The fitting tool is still the gap.
  - **#18:** record the 10/11 crest. The 80 % band stayed under the eventual crest from 13:00 to 15:20. Time to crest read ~45 min when the crest was 3.5 h away. `beyond_training` fired correctly at 14:08.
  - New **#19 (closed by 0.29.0):** the stuck Zigbee probe, the six days of false Advisory, and the soil guard.
  - New **#20 (open):** pre-dawn pack readings held at 3.94–3.98 V from 10/06 to 10/16, against 4.13–4.19 V in September. Is the pack refilling? Task 7's threshold now lets `not_refilling` judge it.
  - New **#21 (open):** the night-hang class isn't closed. On 10/13 the node went silent at 05:21 and returned at 05:46 with reset cause `watchdog`, with the dewpoint within 0.5 °F of the air temperature. That's the first watchdog rescue seen on hardware, but a 25-minute gap is longer than a WDT timeout explains. Link the 9/27–10/1 history in `node-hardware.md`.

- [ ] **Step 4: `docs/node-hardware.md`**
  - Line ~53: change "A short pole extension to raise the install height is planned this week" to "is planned; not done as of 2026-10-16".
  - Lines ~332 and ~530: change the charge-input threshold from 4.25 V to 4.18 V, giving the post-rework reason (Task 7). Keep the 4.25 V overcharge row at line ~536.
  - Add the 10/13 watchdog-reset event to the outage history, with the same numbers as #21.

- [ ] **Step 5: `docs/storm-runbook.md`**
  - "After — next day": say the phone now asks for notes by itself (`creek_storm_notes_ask`), and the reply is saved to the storm log. The manual steps stay as the fallback.
  - "Retrain / Promote / Rollback": readiness needs held-out positives from two storms. Add the 10/15 → 10/16 example, and say to leave `ml_drives_alerts` off until then.

- [ ] **Step 6: `docs/project-knowledge.md` and `rate_of_rise/DOCS.md`**
  - `project-knowledge.md` §2 module list: add `soil.py` (per-probe plausibility guard; its training twin is `clean_soil`) and `monotone.py` (shared monotone constraints) beside `features.py`. In §4, mention `RestartTierHold` beside `RadarWatchHold`.
  - `DOCS.md` line 148 (`ml_drives_alerts` row): add "Leave off until the candidate's readiness reason names at least two held-out storms."

- [ ] **Step 7: Check and commit**

```bash
grep -n "Pole raised\|COMPLETED" docs/open-questions.md   # expect only the struck-through line
grep -rn "4\.25 V" docs/node-hardware.md                   # expect only the overcharge mentions
git add README.md docs/modeling.md docs/open-questions.md docs/node-hardware.md docs/storm-runbook.md docs/project-knowledge.md rate_of_rise/DOCS.md
git commit -m "docs: what the recorder showed 10/06-10/16 (first Warning storm, pole not raised, soil, pack, node hang)"
```

---

### Task 10: Verify, ship and deploy

**Files:**
- Live share (with go-ahead): `\\192.168.20.3\config\ha-packages\creek_warning.yaml`, `creek_node_health.yaml`, `\\192.168.20.3\config\dashboards\creek_flood_watch.yaml`

- [ ] **Step 1: Full suite under the local pandas, then pandas 3**

```bash
for t in rate_of_rise/tests/test_*.py; do python "$t" > /dev/null || echo "FAIL $t"; done
SCR="$(python -c 'import tempfile;print(tempfile.gettempdir())')/ror-pd3"
python -m venv --system-site-packages "$SCR" && "$SCR/Scripts/python" -m pip install -q "pandas>=3"
for t in rate_of_rise/tests/test_*.py; do "$SCR/Scripts/python" "$t" > /dev/null || echo "FAIL(pd3) $t"; done
```
Expected: no FAIL lines, except the known Windows-only `test_storms` WinError 32.

- [ ] **Step 2: Whole-branch review**

Use superpowers:requesting-code-review on `main..gap-analysis-fixes`.

- [ ] **Step 3: Push and open the PR (ask the user first)**

Use commit-commands:commit-push-pr. Title: "Recorder gap-analysis fixes (0.29.0)". The body lists Tasks 2–9 with their one-line evidence.

- [ ] **Step 4: After merge, update the add-on**

The user presses **Update** on the Rate of Rise add-on in HA. Do this when no storm is open (`binary_sensor.rate_of_rise_creek_storm_in_progress` off). Task 5's hold covers the restart either way.

- [ ] **Step 5: Copy the HA files (diff, back up, ask)**

For each of `ha-packages/creek_warning.yaml`, `ha-packages/creek_node_health.yaml`, `dashboards/creek_flood_watch.yaml`:
```bash
diff -u --strip-trailing-cr <repo file> <live file>
```
If every hunk is a repo-side addition: back up the live file as `<name>.bak-2026-10-16`, copy, and re-diff to confirm IDENTICAL. Otherwise, merge by hand. Then the user runs **Developer tools → YAML → Reload: Automations, Template entities**.

- [ ] **Step 6: Verify on the live system**

Check from the recorder, read-only (`file:/H:/home-assistant_v2.db?immutable=1&mode=ro`), or from the HA UI:
- `binary_sensor.rate_of_rise_creek_soil_moisture_implausible` exists. With outcome A and the probe still stuck, it is `on`, and `sensor.rate_of_rise_creek_tier_reason` no longer says "ponding" unless the field probe reads ≥ 78 %.
- `sensor.rate_of_rise_creek_active_model` → `candidate_ready_reason` names storms (or says "retrain to re-score" until the 03:00 retrain).
- `sensor.rate_of_rise_creek_lag_estimate` → `storm_detail` no longer lists 2026-10-16 after the next nightly run.
- The dashboard shows Rise chance rows, the Watchdogs card, and "Soil probe implausible".
- `sensor.creek_node_pack_health` at 04:30 tomorrow: `charged` evaluates true on a day with sun.

Report each check's result to the user as observed, including any that didn't hold.
