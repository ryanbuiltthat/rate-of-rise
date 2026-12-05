"""Plain-assert tests for tier evaluation. Run: python rate_of_rise/tests/test_tiers.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.features import FeatureRow  # noqa: E402
from app.tiers import (ADVISORY_QPF_24H_ALONE_IN, WARNING_RATE_OF_RISE_MIN_1H_CHANGE_IN,  # noqa: E402
                       WATCH_RADAR_HOLD_MIN, RadarWatchHold, compute_tier)


def row(**kw):
    """A feature row with nothing elevated and no creek gauge, plus overrides."""
    base = dict(
        ts=0.0, stage_ft=None, rate_of_rise_in_min=None,
        soil_moisture_mean_pct=40.0, soil_moisture_near_house_pct=40.0,
        soil_moisture_near_creek_pct=40.0, ponding_flag=False,
    )
    base.update(kw)
    return FeatureRow(**base)


def test_quiet_conditions_are_all_clear():
    tier, label, reasons = compute_tier(row(), 0.0)
    assert (tier, label) == (0, "All-clear")
    assert reasons == []


def test_missing_features_never_fire_a_tier():
    # Every forecast/rain feature is None before its source has polled once.
    tier, _, reasons = compute_tier(row(soil_moisture_mean_pct=None), None)
    assert tier == 0
    assert reasons == []


def test_advisory_needs_both_qpf_and_wet_soil():
    # A moderate forecast onto dry ground is not an advisory...
    assert compute_tier(row(qpf_24h_in=1.1), 0.0)[0] == 0
    # ...nor is wet ground alone...
    assert compute_tier(row(soil_moisture_mean_pct=75.0), 0.0)[0] == 0
    # ...but together they are (spec §6 Tier 0).
    tier, label, reasons = compute_tier(row(qpf_24h_in=1.1, soil_moisture_mean_pct=75.0), 0.0)
    assert (tier, label) == (1, "Advisory")
    assert "forecast" in reasons[0]


def test_a_big_24h_forecast_is_an_advisory_on_its_own():
    """2026-11-12: 1.53 in forecast at 02:07, the soil probes gone and the rainfall index
    at 0.44 in, so neither wet-ground route could fire; the Advisory waited for the 6 h
    forecast at 09:11, six hours before the creek reached Warning stage."""
    r = row(soil_moisture_mean_pct=None, qpf_24h_in=1.53, api_index_in=0.44)
    tier, label, reasons = compute_tier(r, 0.0)
    assert (tier, label) == (1, "Advisory")
    assert "forecast" in reasons[0]


def test_a_moderate_24h_forecast_onto_unknown_ground_is_not_an_advisory():
    r = row(soil_moisture_mean_pct=None, qpf_24h_in=1.1, api_index_in=0.65)
    assert compute_tier(r, 0.0)[0] == 0


def test_the_24h_forecast_alone_fires_from_its_threshold():
    on = row(soil_moisture_mean_pct=None, qpf_24h_in=ADVISORY_QPF_24H_ALONE_IN)
    off = row(soil_moisture_mean_pct=None, qpf_24h_in=ADVISORY_QPF_24H_ALONE_IN - 0.01)
    assert compute_tier(on, 0.0)[0] == 1
    assert compute_tier(off, 0.0)[0] == 0


def test_a_big_forecast_onto_wet_ground_gives_one_reason_not_two():
    _, _, reasons = compute_tier(row(qpf_24h_in=1.5, soil_moisture_mean_pct=75.0), 0.0)
    assert reasons == ['1.50" forecast in 24 h onto 75% soil moisture']


def test_heavy_short_fuse_qpf_is_an_advisory_on_its_own():
    tier, label, _ = compute_tier(row(qpf_6h_in=0.9), 0.0)
    assert (tier, label) == (1, "Advisory")


def test_ponding_is_an_advisory():
    tier, label, reasons = compute_tier(row(ponding_flag=True), 0.0)
    assert (tier, label) == (1, "Advisory")
    assert reasons == ["low-lying ground already ponding"]


def test_upstream_rain_is_a_watch_without_any_gauge():
    tier, label, reasons = compute_tier(row(upstream_rain_3h_in=0.8), 0.0)
    assert (tier, label) == (2, "Watch")
    assert "upstream rain in 3 h" in reasons[0]
    # This is the whole point of the slice: no stage, no rate-of-rise, still a warning.


def test_onsite_rain_is_a_watch():
    assert compute_tier(row(rain_6h_in=1.2), 0.0)[0] == 2


def test_a_moderate_wpc_outlook_is_an_advisory_on_its_own():
    """WPC has already graded the rain against what the ground can absorb, so Moderate+
    needs no corroboration from our own instruments."""
    tier, label, reasons = compute_tier(row(wpc_ero_day1_risk=3.0), 0.0)
    assert (tier, label) == (1, "Advisory")
    assert "Moderate" in reasons[0]


def test_a_slight_wpc_outlook_needs_wet_ground():
    # Slight over dry ground is a summer commonplace -- it must not fire alone, or
    # Advisory becomes the permanent state and stops meaning anything.
    assert compute_tier(row(wpc_ero_day1_risk=2.0), 0.0)[0] == 0
    # ...but the same outlook onto saturated ground is the real setup.
    tier, _, reasons = compute_tier(
        row(wpc_ero_day1_risk=2.0, soil_moisture_mean_pct=75.0), 0.0)
    assert tier == 1
    assert "Slight" in reasons[0] and "wet ground" in reasons[0]
    # The basin-wide index is an equally good route, so a dead probe cannot mask it.
    assert compute_tier(row(wpc_ero_day1_risk=2.0, api_index_in=2.5), 0.0)[0] == 1


def test_a_marginal_outlook_never_fires_and_missing_never_fires():
    assert compute_tier(row(wpc_ero_day1_risk=1.0, soil_moisture_mean_pct=90.0), 0.0)[0] == 0
    assert compute_tier(row(wpc_ero_day1_risk=0.0), 0.0)[0] == 0
    assert compute_tier(row(wpc_ero_day1_risk=None), 0.0)[0] == 0


def test_the_forecast_days_beyond_today_do_not_drive_the_tier():
    """Days 2-3 are model features, not operator alerts -- a High risk two days out is
    not something to act on tonight, and would leave the tier stuck up for 48 h."""
    assert compute_tier(row(wpc_ero_day2_risk=4.0, wpc_ero_day3_risk=4.0), 0.0)[0] == 0


def test_google_above_normal_is_an_advisory_and_flooding_is_a_watch():
    """Google grades a neighbouring river against that river's own thresholds -- the one
    input here that has already asked "is this number bad *for this reach*"."""
    tier, label, reasons = compute_tier(
        row(google_flood_severity=1.0, google_flood_gauge_mi=6.0), 0.0)
    assert (tier, label) == (1, "Advisory")
    assert "above-normal river 6 mi away" in reasons[0]

    tier, label, reasons = compute_tier(
        row(google_flood_severity=2.0, google_flood_gauge_mi=6.0), 0.0)
    assert (tier, label) == (2, "Watch")
    assert "Severe" in reasons[0]
    assert compute_tier(row(google_flood_severity=3.0, google_flood_gauge_mi=6.0), 0.0)[0] == 2


def test_google_flood_status_never_reaches_warning():
    """Warning and Emergency mean *this creek* is responding, and Google does not gauge
    it. An extreme forecast on the next river over is not evidence about ours."""
    tier, _, _ = compute_tier(
        row(google_flood_severity=3.0, google_flood_gauge_mi=1.0), 0.0)
    assert tier == 2


def test_a_google_status_from_too_far_away_never_fires():
    """The source searches 25 mi because that is the right width for a model feature.
    A severe status on a major river at the far edge of it is a regional headline, not a
    reason to go look at the creek."""
    assert compute_tier(row(google_flood_severity=3.0, google_flood_gauge_mi=22.0), 0.0)[0] == 0


def test_a_google_status_with_no_distance_never_fires():
    """Severity without a distance cannot be placed, and an unplaceable number must not
    alarm -- the same rule every other missing feature follows."""
    assert compute_tier(row(google_flood_severity=3.0), 0.0)[0] == 0
    assert compute_tier(row(google_flood_severity=None, google_flood_gauge_mi=2.0), 0.0)[0] == 0


def test_google_forecasting_no_flooding_nearby_is_not_a_tier():
    assert compute_tier(row(google_flood_severity=0.0, google_flood_gauge_mi=2.0), 0.0)[0] == 0


def test_flash_flood_likely_is_an_advisory():
    tier, label, reasons = compute_tier(row(google_flash_flood_likely=1.0), 0.0)
    assert (tier, label) == (1, "Advisory")
    assert "flash flooding likely" in reasons[0]


def test_flash_flood_highly_likely_is_a_watch():
    tier, label, reasons = compute_tier(row(google_flash_flood_highly_likely=1.0), 0.0)
    assert (tier, label) == (2, "Watch")
    assert "highly likely" in reasons[0]


def test_flash_flood_highly_likely_never_reaches_warning():
    """Same reasoning as the gauge severity block: still a Google model forecast about
    the site, not the creek's own instrument."""
    tier, _, _ = compute_tier(row(google_flash_flood_highly_likely=1.0), 0.0)
    assert tier == 2


def test_flash_flood_zero_flags_fire_nothing():
    assert compute_tier(
        row(google_flash_flood_likely=0.0, google_flash_flood_highly_likely=0.0),
        0.0)[0] == 0


def test_flash_flood_both_flags_set_only_reports_the_watch_reason():
    """Mirrors compute_tier's existing "only the reached tier's reasons" contract."""
    tier, label, reasons = compute_tier(
        row(google_flash_flood_likely=1.0, google_flash_flood_highly_likely=1.0), 0.0)
    assert (tier, label) == (2, "Watch")
    assert len(reasons) == 1


def test_an_inbound_radar_cell_is_a_watch_before_any_gauge_sees_rain():
    """The 2g slice's whole purpose: on the dominant W/NW approach the upstream gauges
    are geometrically behind the house, so the radar track is the only leading signal."""
    tier, label, reasons = compute_tier(
        row(radar_threat_eta_min=25.0, radar_threat_cells=2.0, radar_threat_max_dbz=52.0), 0.0)
    assert (tier, label) == (2, "Watch")
    assert "radar" in reasons[0] and "25 min" in reasons[0]


def test_a_distant_or_absent_radar_cell_never_fires():
    # Beyond the gate: inbound but 80 min out is not yet a watch...
    assert compute_tier(row(radar_threat_eta_min=80.0, radar_threat_cells=1.0), 0.0)[0] == 0
    # ...and None (no inbound cell, or the source never polled) must never fire.
    assert compute_tier(row(radar_threat_eta_min=None), 0.0)[0] == 0


def test_a_severe_cell_fires_even_unconfirmed_and_dry():
    tier, _, reasons = compute_tier(
        row(radar_threat_eta_min=30.0, radar_threat_cells=1.0,
            radar_threat_max_dbz=55.0, radar_threat_scan_count=1.0,
            soil_moisture_mean_pct=20.0, api_index_in=0.0), 0.0)
    assert tier == 2
    assert "radar" in reasons[0]


def test_an_imminent_cell_fires_even_unconfirmed_and_dry():
    tier, _, reasons = compute_tier(
        row(radar_threat_eta_min=15.0, radar_threat_cells=1.0,
            radar_threat_max_dbz=42.0, radar_threat_scan_count=1.0,
            soil_moisture_mean_pct=20.0, api_index_in=0.0), 0.0)
    assert tier == 2
    assert "radar" in reasons[0]


def test_a_marginal_unconfirmed_cell_never_fires_even_on_wet_ground():
    tier, _, _ = compute_tier(
        row(radar_threat_eta_min=30.0, radar_threat_cells=1.0,
            radar_threat_max_dbz=42.0, radar_threat_scan_count=1.0,
            soil_moisture_mean_pct=90.0), 0.0)
    assert tier == 0


def test_a_marginal_confirmed_cell_never_fires_on_dry_ground():
    tier, _, _ = compute_tier(
        row(radar_threat_eta_min=30.0, radar_threat_cells=1.0,
            radar_threat_max_dbz=42.0, radar_threat_scan_count=2.0,
            soil_moisture_mean_pct=20.0, api_index_in=0.0), 0.0)
    assert tier == 0


def test_a_marginal_confirmed_cell_fires_on_primed_ground():
    tier, _, reasons = compute_tier(
        row(radar_threat_eta_min=30.0, radar_threat_cells=1.0,
            radar_threat_max_dbz=42.0, radar_threat_scan_count=2.0,
            soil_moisture_mean_pct=90.0), 0.0)
    assert tier == 2
    assert "radar" in reasons[0]


def _cell(ts, eta=12.0):
    """A cell that qualifies on its own (severe), `eta` minutes out, at time `ts`."""
    return row(ts=ts, radar_threat_eta_min=eta, radar_threat_cells=1.0,
               radar_threat_max_dbz=52.0, radar_threat_scan_count=1.0)


def test_a_radar_watch_is_held_after_the_cell_passes():
    """2026-09-26/27: nine Watch episodes in 30 h, four of them 5-10 min long — each cell
    dropped out of the threat list as it arrived, and the tier fell straight back to
    All-clear while the rain it brought was still on its way to the creek."""
    hold = RadarWatchHold()
    assert compute_tier(_cell(0.0), 0.0, radar_hold=hold)[0] == 2
    tier, _, reasons = compute_tier(row(ts=10 * 60.0), 0.0, radar_hold=hold)
    assert tier == 2
    assert "seen 10 min ago" in reasons[0] and "held 20 min more" in reasons[0]
    assert compute_tier(row(ts=WATCH_RADAR_HOLD_MIN * 60.0), 0.0, radar_hold=hold)[0] == 2
    assert compute_tier(row(ts=(WATCH_RADAR_HOLD_MIN + 1) * 60.0), 0.0,
                        radar_hold=hold)[0] == 0


def test_a_new_scan_restarts_the_hold():
    hold = RadarWatchHold()
    compute_tier(_cell(0.0), 0.0, radar_hold=hold)
    compute_tier(row(ts=20 * 60.0), 0.0, radar_hold=hold)
    compute_tier(_cell(25 * 60.0), 0.0, radar_hold=hold)          # the next cell
    assert compute_tier(row(ts=50 * 60.0), 0.0, radar_hold=hold)[0] == 2
    assert compute_tier(row(ts=56 * 60.0), 0.0, radar_hold=hold)[0] == 0


def test_the_hold_never_raises_a_tier_by_itself():
    hold = RadarWatchHold()
    assert compute_tier(row(ts=0.0), 0.0, radar_hold=hold)[0] == 0      # nothing to hold
    compute_tier(_cell(0.0), 0.0, radar_hold=hold)
    # A higher tier still wins and is the only thing explained.
    tier, _, reasons = compute_tier(row(ts=60.0, stage_ft=2.1), 0.0, radar_hold=hold)
    assert tier == 3 and all("radar" not in r for r in reasons)
    # A clock that steps backwards ends the hold rather than extending it.
    assert compute_tier(row(ts=-600.0), 0.0, radar_hold=hold)[0] == 0


def test_without_a_hold_every_row_stands_alone():
    compute_tier(_cell(0.0), 0.0)
    assert compute_tier(row(ts=60.0), 0.0)[0] == 0


def test_stage_drives_warning_and_emergency():
    assert compute_tier(row(stage_ft=2.1), 0.0)[:2] == (3, "Warning")
    assert compute_tier(row(stage_ft=2.9), 0.0)[:2] == (4, "Emergency")


def test_rate_of_rise_drives_warning():
    tier, _, reasons = compute_tier(row(rate_of_rise_in_min=0.06), 0.0)
    assert tier == 3
    assert "rising" in reasons[0]


def test_a_rate_the_last_hour_does_not_back_is_jitter_not_a_warning():
    """2026-11-28 01:51: one reading of 1.421 ft among ~1.38 made 0.070 in/min, with the
    creek up only a third of an inch on the hour — a Warning from node jitter."""
    r = row(stage_ft=1.42, rate_of_rise_in_min=0.07, rate_of_rise_sample_count=10.0,
            stage_change_1h_in=0.315)
    assert compute_tier(r, 0.0)[0] == 0


def test_a_rate_backed_by_a_real_hourly_rise_is_a_warning():
    r = row(stage_ft=1.42, rate_of_rise_in_min=0.07, rate_of_rise_sample_count=10.0,
            stage_change_1h_in=1.5)
    tier, _, reasons = compute_tier(r, 0.0)
    assert tier == 3
    assert "rising" in reasons[0]


def test_an_unknown_hourly_change_does_not_veto_a_rate():
    # The first hour after a restart or a dropout has no hour-ago reading; on 2026-10-11
    # that hour fell in the middle of a real rise. No information is not evidence of jitter.
    r = row(stage_ft=1.3, rate_of_rise_in_min=0.07, rate_of_rise_sample_count=10.0,
            stage_change_1h_in=None)
    assert compute_tier(r, 0.0)[0] == 3


def test_an_unknown_hourly_change_still_waits_for_the_confirm_count():
    # The first hour after a reconnect is when both are missing: the change, and the
    # gap-free samples the reconnect spike cannot survive.
    r = row(stage_ft=1.3, rate_of_rise_in_min=0.12, rate_of_rise_sample_count=1.0,
            stage_change_1h_in=None)
    assert compute_tier(r, 0.0)[0] == 0


def test_the_hourly_change_backs_a_rate_from_its_threshold():
    def tier(change):
        return compute_tier(row(stage_ft=1.3, rate_of_rise_in_min=0.07,
                                rate_of_rise_sample_count=10.0,
                                stage_change_1h_in=change), 0.0)[0]
    assert tier(WARNING_RATE_OF_RISE_MIN_1H_CHANGE_IN) == 3
    assert tier(WARNING_RATE_OF_RISE_MIN_1H_CHANGE_IN - 0.01) == 0


def test_probability_still_escalates():
    assert compute_tier(row(), 0.25)[0] == 2
    assert compute_tier(row(), 0.60)[0] == 3
    # 80 %+ reaches Emergency only with the creek agreeing -- see the gate tests below.
    assert compute_tier(row(stage_ft=2.0), 0.85)[0] == 4


def test_high_probability_alone_is_held_at_warning():
    # The 98 % on a ~1 ft rise: no gauge, a low stage, or a low crest all cap at Warning.
    for r, crest in ((row(), None), (row(stage_ft=1.0), None), (row(stage_ft=1.0), 1.13)):
        tier, label, reasons = compute_tier(r, 0.98, predicted_crest_ft=crest)
        assert (tier, label) == (3, "Warning")
        assert "held at Warning" in reasons[0] and "98%" in reasons[0]


def test_high_probability_reaches_emergency_when_stage_agrees():
    assert compute_tier(row(stage_ft=1.99), 0.98)[0] == 3
    tier, _, reasons = compute_tier(row(stage_ft=2.0), 0.98)
    assert tier == 4 and reasons == ["model probability 98%"]


def test_high_probability_reaches_emergency_when_trusted_crest_reaches_it():
    assert compute_tier(row(stage_ft=1.0), 0.98, predicted_crest_ft=2.5)[0] == 4
    assert compute_tier(row(stage_ft=1.0), 0.98, predicted_crest_ft=2.49)[0] == 3


def test_stage_emergency_does_not_need_probability_or_crest():
    assert compute_tier(row(stage_ft=2.6), 0.0, predicted_crest_ft=1.0)[0] == 4


def test_highest_tier_wins_and_only_its_reasons_are_returned():
    tier, label, reasons = compute_tier(
        row(ponding_flag=True, upstream_rain_3h_in=1.0, stage_ft=2.2), 0.0
    )
    assert (tier, label) == (3, "Warning")
    assert reasons == ["stage 2.20 ft"]          # no advisory/watch noise


def test_nws_products_force_promote_the_tier():
    # Quiet instruments, but a forecaster has issued a product: escalate anyway (spec §6).
    assert compute_tier(row(nws_flood_watch=1.0), 0.0)[:2] == (1, "Advisory")
    assert compute_tier(row(nws_flood_warning=1.0), 0.0)[:2] == (2, "Watch")
    assert compute_tier(row(nws_flash_flood_warning=1.0), 0.0)[:2] == (3, "Warning")
    _, _, reasons = compute_tier(row(nws_flood_warning=1.0), 0.0)
    assert reasons == ["NWS Flood Warning in effect"]


def test_nws_floor_never_lowers_an_earned_tier():
    # Stage already says Emergency; a mere Flood Watch must not pull it down.
    tier, label, _ = compute_tier(row(stage_ft=2.9, nws_flood_watch=1.0), 0.0)
    assert (tier, label) == (4, "Emergency")


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("PASS", t.__name__)
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    main()
