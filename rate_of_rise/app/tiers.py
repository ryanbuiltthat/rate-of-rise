"""Alert-tier evaluation (spec §6).

Lives in the add-on so the tier is published over MQTT (and auto-created via discovery)
instead of living in an HA template.

Tiers 0–3 in the spec table are *escalation* levels; §6 also calls for an explicit
all-clear. This module therefore emits 0–4, where 0 is All-clear and 1–4 are the spec's
Advisory / Watch / Warning / Emergency:

    0 All-clear   nothing elevated
    1 Advisory    forecast risk        — QPF + antecedent wetness      (no gauge needed)
    2 Watch       rain materializing   — upstream/on-site accumulation (no gauge needed)
    3 Warning     creek responding     — stage / rate-of-rise          (needs the gauge)
    4 Emergency   flood imminent       — stage near bank / high P      (needs the gauge)

The Advisory and Watch rules are deliberately gauge-independent: they run off forecast
and rainfall features that are already flowing, so the system issues useful warnings
before the SEN0676 is mounted. Warning/Emergency stay dormant (their inputs are None)
until the creek node reports.

Active NWS flood products additionally impose a *floor* on the tier (§6), so a forecaster
issuing a warning escalates us regardless of what our own instruments show.

Every rule that fires contributes a human-readable reason, published as an attribute so
the dashboard can say *why* rather than just showing a number.

ALL THRESHOLDS BELOW ARE PLACEHOLDERS AND UNCALIBRATED. Stage values depend on the
surveyed datum (open question #5), the soil percentages on WH51 field calibration (open
question #7), and the rainfall values on observed storms (Phase 3). Treat a tier as a
prompt to go look, not as a validated alarm.
"""
from __future__ import annotations

import logging

from .features import FeatureRow
from .sources.ero import RISK_LABELS as ERO_LABELS
from .sources.google_floods import SEVERITY_LABELS as GOOGLE_LABELS

log = logging.getLogger("app.tiers")

TIER_LABELS = {
    0: "All-clear",
    1: "Advisory",
    2: "Watch",
    3: "Warning",
    4: "Emergency",
}

# --- Tier 1 Advisory: forecast risk (spec §6 "QPF >= X in 24 h AND soil >= Y%") ---
ADVISORY_QPF_24H_IN = 1.0
ADVISORY_SOIL_PCT = 70.0
ADVISORY_QPF_6H_IN = 0.75          # heavy short-fuse rain earns an advisory on its own
# ...and so does a big day of it. With the soil probes removed and the rainfall index rarely
# near ADVISORY_API_INDEX_IN, the 24 h route above could not fire: on 2026-11-12 the forecast
# read 1.53 in at 02:07 and the Advisory waited until the 6 h forecast crossed at 09:11.
# In the record to 2026-12-05 a 24 h forecast has reached 1 in on three days, and only the
# 11/12 flood reached this level.
ADVISORY_QPF_24H_ALONE_IN = 1.25
# Basin-wide antecedent wetness, as an alternative to the two buried WH51 probes: the
# probes measure two points, the index summarises weeks of rainfall over the whole basin.
# Either route can raise the advisory, so a failed probe cannot mask a saturated basin.
ADVISORY_API_INDEX_IN = 2.0
# WPC Excessive Rainfall Outlook (0 none · 1 MRGL · 2 SLGT · 3 MDT · 4 HIGH). The ERO
# already folds antecedent conditions and flash-flood guidance into its categories, so
# Moderate+ is an advisory on its own — WPC is saying flash flooding is likely somewhere
# in the risk area. Slight is common enough in summer that alone it would make Advisory
# near-permanent; over ground that is already wet it means today's rain runs off, so it
# advises only in combination.
ADVISORY_ERO_ALONE = 3.0        # Moderate or High
ADVISORY_ERO_WITH_WET_GROUND = 2.0

# --- Google Flood Forecasting status (spec Addendum C 2i) ---
# Google's model grading a *neighbouring* gauge against that gauge's own warning/danger
# thresholds. Above-normal on a river a few miles away says this rain is already moving
# more water than that system normally carries; severe or extreme says it is flooding
# there. Neither is a statement about this creek, which Google does not gauge, so these
# top out at Watch: Warning and Emergency belong to the creek's own instrument.
ADVISORY_GOOGLE_SEVERITY = 1.0     # ABOVE_NORMAL
WATCH_GOOGLE_SEVERITY = 2.0        # SEVERE or EXTREME
# ...and only from a gauge close enough to be answering our weather. The source already
# searches a 25 mi box, which is the right width for a model feature but too wide for an
# operator-facing tier — a severe status on a major river at the far edge of it is a
# regional headline, not a reason to go look at the creek.
GOOGLE_TIER_RADIUS_MI = 15.0

# --- Google Flash Flood polygons (spec Addendum C 2j) ---
# A direct containment test of the site itself, not a nearby proxy -- no distance
# gating needed here the way the gauge severity block needs GOOGLE_TIER_RADIUS_MI.
# Still a Google model forecast rather than the creek's own instrument, so it tops out
# at Watch, same ceiling and same reasoning as the gauge severity block above. The two
# features are already 0/1 flags, so the rule below tests them directly -- no threshold
# constant to name, unlike the severity ladder above it.

# --- Rain-on-snow: rain actually falling (rather than forecast) onto a pack ---
ROS_WATCH_RAIN_1H_IN = 0.05

# --- Tier 2 Watch: rain materializing upstream, creek not yet responding ---
WATCH_UPSTREAM_3H_IN = 0.75
WATCH_UPSTREAM_6H_IN = 1.00
WATCH_ONSITE_6H_IN = 1.00
WATCH_PROBABILITY = 0.20
# An intense radar cell on an intercept course is the same meaning as "upstream rain,
# nothing at the gauge yet" — just earlier, and it works for the dominant W/NW approach
# where the upstream gauges are geometrically behind the house (sources/radar_cells.py).
# The source already filters to >= 40 dBZ inbound cells; this only gates on how soon.
WATCH_RADAR_ETA_MIN = 45.0
# A cell this intense, or this close, alerts on the first qualifying scan — waiting on
# confirmation costs lead time on exactly the storms that matter most (see
# sources/radar_cells.py's module docstring on the W/NW approach gap).
WATCH_RADAR_SEVERE_DBZ = 50.0
WATCH_RADAR_IMMINENT_ETA_MIN = 20.0
# A marginal cell (below WATCH_RADAR_SEVERE_DBZ, further out than the imminent horizon)
# needs this many consecutive confirming scans before it counts — kills the flapping a
# single noisy SCIT vector estimate causes on a cell that isn't urgent enough to act on
# immediately anyway.
WATCH_RADAR_CONFIRM_SCANS = 2.0
# A radar Watch outlives the scan that earned it by this long (RadarWatchHold). A cell
# leaves the threat list the moment it arrives overhead (ETA 0), dips below 40 dBZ for one
# scan, or its track wobbles, and each time the tier dropped straight back to All-clear:
# on 2026-09-26/27 that was nine Watch episodes in 30 h, four of them 5-10 min long, while
# the creek's rises came 1-3 h after the cells. The rain a cell brings arrives after it
# does, so the Watch stays up after it too.
WATCH_RADAR_HOLD_MIN = 30.0

# --- Tier 3 Warning: creek responding (gauge required) ---
WARNING_STAGE_FT = 2.0             # bank top is +3 ft (spec §2)
WARNING_RATE_OF_RISE_IN_MIN = 0.05
WARNING_PROBABILITY = 0.50
# Rate of rise is a *difference* between two stage samples, so unlike stage it can be
# manufactured by the radio link rather than by the creek: the first reading after the node
# reconnects differs from the last one before it went quiet by however much the water moved
# in between. features.py already refuses to compute a rate across such a gap; this is the
# second half of the same guard — after any dropout the rate must survive this many
# consecutive gap-free samples before it alone earns a Warning. The counter saturates
# (features.RATE_OF_RISE_SAMPLE_CAP), so on a link that has been up this costs nothing:
# it only delays the first minutes after a reconnect, which is exactly when the number is
# least trustworthy. Stage is not gated — an absolute depth needs no history to be true.
WARNING_RATE_OF_RISE_CONFIRM_SAMPLES = 2
# The confirm count saturates within minutes and stays there, so it says nothing about
# jitter on a link that has been up all along. Node readings jitter by +/-0.03-0.06 ft
# during post-storm recessions, and a single high or low reading turns a 10-minute rate
# into 0.05-0.09 in/min. Of the 11 one-row rate Warnings the tiers raised to 2026-12-05,
# 8 had the stage up less than 1 in on the hour (6 jitter, 2 small real rises), and every
# such row also made 35 rows of positive training labels. A rising creek shows on the hour
# (features.stage_history_features); jitter does not. So a rate earns a Warning only when
# the stage is up at least this much on an hour ago. When that change cannot be measured
# (the first hour after a restart or a dropout) the rate stands on its own as before.
WARNING_RATE_OF_RISE_MIN_1H_CHANGE_IN = 1.0

# --- Tier 4 Emergency: overbank imminent (gauge required) ---
EMERGENCY_STAGE_FT = 2.5           # bank top (3.69 ft, surveyed 2026-09-14) minus ~14 in margin
EMERGENCY_PROBABILITY = 0.80
# A probability alone does not make an Emergency. It is a model output, and an unproven one
# has read 82-99 % on ordinary 1 ft rises, so at EMERGENCY_PROBABILITY it needs the creek
# itself to agree: a stage at least this high now, or a trustworthy predicted crest that
# reaches EMERGENCY_STAGE_FT. Without that it is held at Warning and says why.
EMERGENCY_PROBABILITY_MIN_STAGE_FT = 2.0
# The bank top itself (44.25 in above the creekbed, surveyed 2026-09-14). No tier keys on
# it — Emergency is meant to fire before it — but crest.py reports a predicted crest
# against it, since "will it leave the channel?" is the question that crest answers.
BANK_TOP_FT = 44.25 / 12

# --- NWS product force-promotion floors (spec §6) ---
# §6 states only "NWS Flood Warning for the county force-promotes to >= Tier 1", which in
# that section's original 0-3 numbering is Watch — level 2 here. The Watch and Flash Flood
# floors are extensions beyond the letter of the spec: a Flood Watch is by definition the
# forecast-risk situation Advisory describes, and a Flash Flood Warning in a basin this
# flashy (§1: rainfall-to-crest measured in tens of minutes) is materially more urgent
# than an areal flood warning, so it floors at Warning.
NWS_WATCH_FLOOR = 1                # Advisory
NWS_WARNING_FLOOR = 2              # Watch — the rule §6 mandates
NWS_FLASH_WARNING_FLOOR = 3        # Warning


class RadarWatchHold:
    """Keeps a radar Watch up for WATCH_RADAR_HOLD_MIN after the last scan that raised it.

    compute_tier sees one row and remembers nothing, so the memory lives here, owned by
    the service loop. A restart forgets it — at worst one early drop, which the
    notification automation's own 15-minute hold on drops still absorbs.
    """

    def __init__(self, hold_min: float = WATCH_RADAR_HOLD_MIN):
        self._hold_s = hold_min * 60.0
        self._last_ts: float | None = None
        self._last_reason: str | None = None

    def apply(self, ts: float, reason: str | None) -> str | None:
        """The radar reason for this row. A fresh one is recorded and returned; without
        one, the last stands (saying how old it is) until the hold runs out."""
        if reason is not None:
            self._last_ts, self._last_reason = ts, reason
            return reason
        if self._last_ts is None:
            return None
        age_s = ts - self._last_ts
        if not 0 <= age_s <= self._hold_s:
            self._last_ts = self._last_reason = None
            return None
        remaining = (self._hold_s - age_s) / 60.0
        return (f"{self._last_reason} — seen {age_s / 60.0:.0f} min ago, "
                f"Watch held {remaining:.0f} min more")


def _ge(value: float | None, threshold: float) -> bool:
    """True only when we actually have a reading — a missing feature never fires a tier."""
    return value is not None and value >= threshold


def compute_tier(
    row: FeatureRow,
    flood_probability: float | None,
    ror_confirm_samples: int | None = None,
    radar_hold: RadarWatchHold | None = None,
    predicted_crest_ft: float | None = None,
) -> tuple[int, str, list[str]]:
    """Highest tier whose conditions are met, with the reasons that got it there.

    `radar_hold`, when given, keeps a radar Watch up after its cell has passed — see
    RadarWatchHold. The service passes one; without it every row is judged alone.

    `predicted_crest_ft` is the crest model's answer, passed only when that model is
    trustworthy (None otherwise). It lets a high probability reach Emergency before the
    stage has — see EMERGENCY_PROBABILITY_MIN_STAGE_FT."""
    p = flood_probability or 0.0
    if ror_confirm_samples is None:
        ror_confirm_samples = WARNING_RATE_OF_RISE_CONFIRM_SAMPLES
    reasons: list[tuple[int, str]] = []

    # --- Tier 1 Advisory (forecast only; no gauge needed) ---
    if _ge(row.qpf_24h_in, ADVISORY_QPF_24H_IN) and _ge(row.soil_moisture_mean_pct, ADVISORY_SOIL_PCT):
        reasons.append((1, f"{row.qpf_24h_in:.2f}\" forecast in 24 h onto "
                           f"{row.soil_moisture_mean_pct:.0f}% soil moisture"))
    if _ge(row.qpf_24h_in, ADVISORY_QPF_24H_IN) and _ge(row.api_index_in, ADVISORY_API_INDEX_IN):
        reasons.append((1, f"{row.qpf_24h_in:.2f}\" forecast in 24 h onto a wet basin "
                           f"(API {row.api_index_in:.2f}\")"))
    if _ge(row.qpf_24h_in, ADVISORY_QPF_24H_ALONE_IN) and not any(t == 1 for t, _ in reasons):
        reasons.append((1, f"{row.qpf_24h_in:.2f}\" forecast in 24 h"))
    if _ge(row.qpf_6h_in, ADVISORY_QPF_6H_IN):
        reasons.append((1, f"{row.qpf_6h_in:.2f}\" forecast in the next 6 h"))
    if row.ponding_flag:
        reasons.append((1, "low-lying ground already ponding"))

    # --- WPC Excessive Rainfall Outlook (spec Addendum C 2h) ---
    # The only input that grades rainfall against what the ground can absorb, and the
    # only one that exists before anything is on radar. Day 1 only: days 2-3 are carried
    # as features for the model but are too far out to justify an operator-facing tier.
    ero = row.wpc_ero_day1_risk
    if _ge(ero, ADVISORY_ERO_ALONE):
        reasons.append((1, f"WPC {ERO_LABELS.get(ero, ero)} risk of excessive rainfall today"))
    elif _ge(ero, ADVISORY_ERO_WITH_WET_GROUND) and (
        _ge(row.soil_moisture_mean_pct, ADVISORY_SOIL_PCT)
        or _ge(row.api_index_in, ADVISORY_API_INDEX_IN)
    ):
        reasons.append((1, f"WPC {ERO_LABELS.get(ero, ero)} risk of excessive rainfall "
                           f"onto already-wet ground"))

    # --- Google Flood Forecasting status (spec Addendum C 2i) ---
    # The distance is part of the reading, not decoration: without it a severity number
    # cannot be placed, so an unknown distance fires nothing at all.
    gsev, gmi = row.google_flood_severity, row.google_flood_gauge_mi
    if gsev is not None and gmi is not None and gmi <= GOOGLE_TIER_RADIUS_MI:
        where = f"{gmi:.0f} mi away"
        if gsev >= WATCH_GOOGLE_SEVERITY:
            reasons.append((2, f"Google forecasts {GOOGLE_LABELS.get(gsev, gsev)} "
                               f"flooding at a gauge {where}"))
        elif gsev >= ADVISORY_GOOGLE_SEVERITY:
            reasons.append((1, f"Google forecasts an above-normal river {where}"))

    # --- Google Flash Flood polygons (spec Addendum C 2j) ---
    if row.google_flash_flood_highly_likely:
        reasons.append((2, "Google forecasts flash flooding highly likely at this location"))
    elif row.google_flash_flood_likely:
        reasons.append((1, "Google forecasts flash flooding likely at this location"))

    # --- Rain-on-snow (spec §1: a major regional flood driver) ---
    # The pack contributes meltwater on top of the rain, so the same QPF produces more
    # runoff. Escalates a step: advisory on its own, watch once the rain is falling.
    if row.rain_on_snow_flag:
        swe = row.snow_water_equivalent_in or 0.0
        if _ge(row.rain_1h_in, ROS_WATCH_RAIN_1H_IN):
            reasons.append((2, f"rain on {swe:.2f}\" snowpack — melt adds to runoff"))
        else:
            reasons.append((1, f"rain forecast onto {swe:.2f}\" snowpack"))

    # --- Tier 2 Watch (rain on the ground upstream; still no gauge needed) ---
    if _ge(row.upstream_rain_3h_in, WATCH_UPSTREAM_3H_IN):
        reasons.append((2, f"{row.upstream_rain_3h_in:.2f}\" upstream rain in 3 h"))
    if _ge(row.upstream_rain_6h_in, WATCH_UPSTREAM_6H_IN):
        reasons.append((2, f"{row.upstream_rain_6h_in:.2f}\" upstream rain in 6 h"))
    if _ge(row.rain_6h_in, WATCH_ONSITE_6H_IN):
        reasons.append((2, f"{row.rain_6h_in:.2f}\" on-site rain in 6 h"))
    # Note the inverted comparison: a *smaller* ETA is the worse condition, so _ge does
    # not apply — and a missing ETA (None = no inbound cell) must still never fire.
    radar_reason = None
    if row.radar_threat_eta_min is not None and row.radar_threat_eta_min <= WATCH_RADAR_ETA_MIN:
        severe = _ge(row.radar_threat_max_dbz, WATCH_RADAR_SEVERE_DBZ)
        imminent = row.radar_threat_eta_min <= WATCH_RADAR_IMMINENT_ETA_MIN
        confirmed = _ge(row.radar_threat_scan_count, WATCH_RADAR_CONFIRM_SCANS)
        primed = (_ge(row.soil_moisture_mean_pct, ADVISORY_SOIL_PCT)
                  or _ge(row.api_index_in, ADVISORY_API_INDEX_IN))
        if severe or imminent or (confirmed and primed):
            count = int(row.radar_threat_cells or 1)
            dbz = f" ({row.radar_threat_max_dbz:.0f} dBZ)" if row.radar_threat_max_dbz else ""
            radar_reason = (f"{count} radar cell(s) inbound{dbz}, "
                            f"~{row.radar_threat_eta_min:.0f} min out")
    if radar_hold is not None:
        radar_reason = radar_hold.apply(row.ts, radar_reason)
    if radar_reason:
        reasons.append((2, radar_reason))
    if p >= WATCH_PROBABILITY:
        reasons.append((2, f"model probability {p * 100:.0f}%"))

    # --- Tier 3 Warning (needs the creek node) ---
    # A held stage is the last reading from before the node went silent (FeatureBuilder,
    # "held for the tiers"): it keeps the tier up, and the reason says it is not current.
    held = " (last reading, node offline)" if getattr(row, "stage_held", None) else ""
    if _ge(row.stage_ft, WARNING_STAGE_FT):
        reasons.append((3, f"stage {row.stage_ft:.2f} ft{held}"))
    if _ge(row.rate_of_rise_in_min, WARNING_RATE_OF_RISE_IN_MIN):
        # A None count means the row predates the guard (an old dataset row, or a caller
        # that builds a row by hand) — no information is not evidence of a dropout, so it
        # is trusted, exactly as it was before.
        count = row.rate_of_rise_sample_count
        change = row.stage_change_1h_in
        if change is not None and change < WARNING_RATE_OF_RISE_MIN_1H_CHANGE_IN:
            log.info(
                "rate of rise %.3f in/min held below Warning: the stage is up only %.2f in "
                "on an hour ago (need %g in), so it reads as jitter",
                row.rate_of_rise_in_min, change, WARNING_RATE_OF_RISE_MIN_1H_CHANGE_IN,
            )
        elif count is None or count >= ror_confirm_samples:
            reasons.append((3, f"rising {row.rate_of_rise_in_min:.3f} in/min"))
        else:
            log.info(
                "rate of rise %.3f in/min held below Warning: only %d gap-free sample(s) "
                "since the creek node last reconnected (need %d)",
                row.rate_of_rise_in_min, int(count), ror_confirm_samples,
            )
    # At EMERGENCY_PROBABILITY the Emergency block below speaks for the probability, either
    # promoting it or holding it at Warning with the reason — not both.
    if WARNING_PROBABILITY <= p < EMERGENCY_PROBABILITY:
        reasons.append((3, f"model probability {p * 100:.0f}%"))

    # --- Tier 4 Emergency (needs the creek node) ---
    if _ge(row.stage_ft, EMERGENCY_STAGE_FT):
        reasons.append((4, f"stage {row.stage_ft:.2f} ft — near bank top{held}"))
    if p >= EMERGENCY_PROBABILITY:
        stage_agrees = _ge(row.stage_ft, EMERGENCY_PROBABILITY_MIN_STAGE_FT)
        crest_agrees = _ge(predicted_crest_ft, EMERGENCY_STAGE_FT)
        if stage_agrees or crest_agrees:
            reasons.append((4, f"model probability {p * 100:.0f}%"))
        else:
            stage_txt = ("no stage reading" if row.stage_ft is None
                         else f"stage {row.stage_ft:.2f} ft")
            crest_txt = ("no trusted crest" if predicted_crest_ft is None
                         else f"predicted crest {predicted_crest_ft:.2f} ft")
            reasons.append((3, f"model probability {p * 100:.0f}% held at Warning: "
                               f"{stage_txt} and {crest_txt} do not corroborate "
                               f"(need stage >= {EMERGENCY_PROBABILITY_MIN_STAGE_FT:g} ft or "
                               f"a crest >= {EMERGENCY_STAGE_FT:g} ft)"))

    # --- NWS force-promotion (spec §6) ---
    # These are floors, not additions: a forecaster issuing a product knows things our
    # instruments do not, so an active warning sets a minimum tier no matter how quiet
    # our own features look. They never *lower* a tier our sensors have already earned.
    for active, floor, text in (
        (row.nws_flood_watch, NWS_WATCH_FLOOR, "NWS Flood Watch in effect"),
        (row.nws_flood_warning, NWS_WARNING_FLOOR, "NWS Flood Warning in effect"),
        (row.nws_flash_flood_warning, NWS_FLASH_WARNING_FLOOR,
         "NWS Flash Flood Warning in effect"),
    ):
        if active:
            reasons.append((floor, text))

    if not reasons:
        return 0, TIER_LABELS[0], []

    tier = max(t for t, _ in reasons)
    # Only explain the tier that was actually reached; lower-tier noise is not useful.
    return tier, TIER_LABELS[tier], [text for t, text in reasons if t == tier]
