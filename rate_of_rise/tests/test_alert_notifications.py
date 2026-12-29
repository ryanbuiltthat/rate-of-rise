"""The tier-change alert automation in the HA package.

This automation is the one piece of the system that only ever runs unattended, at the
worst possible moment, on a phone that is face-down in a dark room. Nothing exercises it
in normal use, so the parts that would silently render it useless -- no targets, a
critical floor set above any tier that can actually fire, a push that does not route
through the alarm stream -- are pinned here instead.

Two rounds got this wrong before landing on the current shape, both worth remembering:

  0.14.1 called `action: "{{ repeat.item }}"` against a list of `notify.<name>` strings,
  assuming companion-app phones have a fixed, guessable notify *service* name. They do
  not -- it failed with "unknown action: notify.ryanphone".

  0.14.2 switched to a device action (device_id / domain: mobile_app / type: notify) but
  kept the repeat/for_each loop, templating device_id as `"{{ repeat.item }}"`. That also
  failed, for a structural reason rather than a naming one: Home Assistant resolves a
  device action's device_id when the automation is *set up*, before any per-iteration
  template rendering happens, so the literal string was never evaluated as a template at
  all -- "Unknown device '{{ repeat.item }}'".

0.14.3 uses one explicit, non-templated action per phone (device_id is a literal value,
never a template), sharing content via a YAML anchor rather than a runtime loop. Every
test below that references "the repeat step" from earlier versions was rewritten to walk
the actual list of per-phone device actions instead.

Run: python rate_of_rise/tests/test_alert_notifications.py
"""
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "ha-packages" / "creek_warning.yaml"

# Home Assistant device ids are a 32-character lowercase hex string.
DEVICE_ID = re.compile(r"^[0-9a-f]{32}$")

# Highest tier app/tiers.py can emit.
MAX_TIER = 4


def automation():
    doc = yaml.safe_load(PACKAGE.read_text(encoding="utf-8"))
    for entry in doc["automation"]:
        if entry.get("id") == "creek_tier_change":
            return entry
    raise AssertionError("creek_tier_change automation is missing from the package")


def script():
    doc = yaml.safe_load(PACKAGE.read_text(encoding="utf-8"))
    entry = (doc.get("script") or {}).get("creek_alert_test")
    if entry is None:
        raise AssertionError("creek_alert_test dry-run script is missing from the package")
    return entry


def script_steps():
    """The dry-run script's per-phone device actions."""
    steps = [s for s in script()["sequence"] if isinstance(s, dict) and "device_id" in s]
    if not steps:
        raise AssertionError("the dry-run script sends no push")
    return steps


def render_variables(to_state=None, live=None, from_state="0", last_notified=None,
                     removed=False, running=0):
    """Render the automation's `variables:` block the way Home Assistant does -- in
    order, each template able to see the ones defined before it.

    `to_state=None` simulates a MANUAL run (Developer tools -> Actions ->
    automation.trigger): Home Assistant provides no `trigger` variable at all, so any
    template that reaches for `trigger.to_state` raises UndefinedError and the automation
    dies before its first action. That is not a hypothetical -- it shipped in
    0.14.1-0.14.3. `live` is what the entity reads back as, for the fallback path.

    Raises jinja2.UndefinedError if the variables cannot be built, which is the failure
    being guarded against.
    """
    live = live or {"state": "0", "label": "All-clear", "why": "nothing elevated"}
    if last_notified is None:
        last_notified = live["state"]
    env = jinja2.Environment()
    ctx = {
        "states": lambda e: (str(last_notified) if e == "input_number.creek_last_notified_tier"
                             else live["state"]),
        "state_attr": lambda _e, attr: live.get(attr),
        # The automation's own state as it triggers; `current` counts runs in progress.
        "this": SimpleNamespace(attributes={"current": running}),
    }
    if removed:
        # The entity was deleted: HA fires the trigger with to_state None.
        ctx["trigger"] = SimpleNamespace(
            to_state=None, from_state=SimpleNamespace(state="0", attributes={}))
    elif to_state is not None:
        ctx["trigger"] = SimpleNamespace(
            to_state=SimpleNamespace(state=str(to_state["state"]), attributes=to_state),
            from_state=SimpleNamespace(state=from_state, attributes={}),
        )

    for key, raw in automation()["variables"].items():
        if not isinstance(raw, str) or "{{" not in raw:
            ctx[key] = raw
            continue
        out = env.from_string(raw).render(**ctx)
        # Home Assistant parses native types back out of a rendered template.
        if out in ("True", "False"):
            ctx[key] = out == "True"
        else:
            try:
                ctx[key] = int(out)
            except ValueError:
                ctx[key] = out
    return ctx


def push_steps():
    """Every per-phone companion-app action -- anything with a device_id key. Not a
    repeat block: see the module docstring for why that shape does not work here."""
    steps = [a for a in automation()["actions"] if isinstance(a, dict) and "device_id" in a]
    if not steps:
        raise AssertionError("no per-phone device-action push step in the automation")
    return steps


def test_there_is_at_least_one_notify_target():
    assert len(push_steps()) >= 1


def test_targets_are_device_ids_not_notify_service_names():
    """The regression this guards: `notify.<name>` is not a real, callable service for a
    companion-app phone -- there is no fixed name to template against, and 0.14.1 shipped
    exactly that assumption and broke ("unknown action: notify.ryanphone")."""
    for step in push_steps():
        t = str(step["device_id"])
        assert DEVICE_ID.match(t), f"{t} does not look like a device id"
        assert not t.startswith("notify."), f"{t} is a notify-service name, not a device id"


def test_device_id_is_never_templated():
    """The 0.14.2 regression: Home Assistant resolves a device action's device_id when
    the automation is set up, before any per-iteration Jinja rendering, so a templated
    value like "{{ repeat.item }}" is never evaluated -- it errors as a literal, invalid
    device id and the whole automation fails to load."""
    for step in push_steps():
        assert "{{" not in str(step["device_id"]), step["device_id"]


def test_there_is_no_repeat_loop_over_the_targets():
    """Structural guard for the same 0.14.2 regression: device actions cannot be driven
    by repeat/for_each at all, so if one reappears here it is broken again regardless of
    what device_id inside it looks like."""
    def walk(node):
        if isinstance(node, dict):
            assert "repeat" not in node, "a repeat step cannot drive per-phone device actions"
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(automation()["actions"])


def test_every_target_is_notified_not_just_the_first():
    """Two phones are configured; both must have their own action, not just one."""
    ids = {step["device_id"] for step in push_steps()}
    assert len(ids) == len(push_steps()), "duplicate device_id -- one phone shadows another"
    assert len(ids) >= 2, "fewer push actions than configured phones"


def test_the_push_is_a_device_action_not_a_templated_service_call():
    """The fix itself: target each phone by device id through the mobile_app/notify
    device action, not by templating a notify.<name> service string that may not exist."""
    for step in push_steps():
        assert step["domain"] == "mobile_app"
        assert step["type"] == "notify"
        assert "action" not in step, "reverted to calling a templated service name"


def test_one_dead_target_does_not_silence_the_rest():
    """An unavailable or misconfigured device raises. Without continue_on_error on every
    block, the automation aborts there and every action after it is never run."""
    for step in push_steps():
        assert step["continue_on_error"] is True


def test_the_critical_floor_is_a_tier_that_can_fire():
    """A floor above the highest tier would mean no critical alert can ever fire -- the
    feature would look wired up and never make a sound. Tiers 3-4 need the creek gauge,
    which has reported since 2026-09-12 and raised a real Warning on 2026-09-27, so the
    default of 3 (Warning) is reachable; 5 is the documented way to turn criticals off and
    is the one value above MAX_TIER allowed."""
    floor = automation()["variables"]["critical_from_tier"]
    assert 0 <= floor <= MAX_TIER or floor == MAX_TIER + 1, floor


def test_watch_is_an_ordinary_push_and_warning_is_critical():
    """0.24.0 moved the floor from 2 to 3. Watch comes from radar cells and upstream rain,
    which on 2026-09-26/27 came and went nine times in 30 h; the creek's own Warning is
    what is worth sounding through Do Not Disturb."""
    assert automation()["variables"]["critical_from_tier"] == 3
    watch = render_variables(to_state={"state": "2", "label": "Watch", "why": "radar"},
                             live={"state": "2", "label": "Watch", "why": "radar"})
    warning = render_variables(to_state={"state": "3", "label": "Warning", "why": "rising"},
                               live={"state": "3", "label": "Warning", "why": "rising"})
    assert watch["is_critical"] is False
    assert warning["is_critical"] is True


def test_a_critical_push_routes_through_the_alarm_stream():
    """`alarm_stream` is what carries the sound through silent, vibrate and Do Not
    Disturb. Any other channel and a Warning at 3 a.m. is a silent notification."""
    for step in push_steps():
        data = step["data"]
        assert "alarm_stream" in data["channel"], data["channel"]
        assert "is_critical" in data["channel"], "the channel must depend on the tier"
        assert data["ttl"] == 0            # past Doze batching
        assert data["priority"] == "high"


def test_the_push_replaces_rather_than_stacks():
    """A storm walks the tier up and back down repeatedly; without a constant tag each
    step leaves its own notification and the phone fills with stale alarms."""
    for step in push_steps():
        assert step["data"]["tag"] == "{{ push_tag }}"
    assert automation()["variables"]["push_tag"] == "creek_alert_tier"


def test_the_dry_run_script_exists_and_is_genuinely_critical():
    """§8 requires this be testable without waiting for a storm. The previous procedure
    -- temporarily set critical_from_tier to 0, reload, test, set it back -- put four
    steps around the thing being tested, and skipping the first silently downgrades the
    test to a non-critical all-clear that proves nothing while looking like a failure."""
    seq = script()["sequence"]
    v = seq[0]["variables"]
    assert v["is_critical"] is True
    assert v["tier"] >= 1, "a tier-0 test would send a quiet all-clear, not an alarm"


def test_the_dry_run_reaches_exactly_the_same_phones_as_a_real_alert():
    """A test that notifies a different set of phones than the alert does is not a test
    of the alert."""
    assert {s["device_id"] for s in script_steps()} == \
           {s["device_id"] for s in push_steps()}


def test_the_dry_run_sends_the_same_payload_as_a_real_alert():
    """The whole point of sharing the YAML anchor: what the test sends must be, by
    construction, what a real alert sends. Anything that drifted here would validate a
    notification nobody will ever receive."""
    real = [{k: v for k, v in s.items() if k != "device_id"} for s in push_steps()]
    test = [{k: v for k, v in s.items() if k != "device_id"} for s in script_steps()]
    assert test and real and test[0] == real[0], "dry run has drifted from the real alert"


def test_the_dry_run_does_not_clobber_a_live_alert():
    """Same tag would mean firing the test replaces a real, unacknowledged flood alert
    on the phone with a message saying no flooding is occurring."""
    assert script()["sequence"][0]["variables"]["push_tag"] != \
           automation()["variables"]["push_tag"]


def test_title_and_message_are_present_on_the_device_action():
    """Device actions carry title/message as top-level keys, not nested under `data:`
    the way a plain notify service call does -- a leftover nested `data.title` would
    silently produce a blank notification."""
    for step in push_steps():
        assert "{{ push_title }}" in step["title"]
        assert "{{ why }}" in step["message"]


def test_every_phone_gets_identical_content():
    """The anchor/merge-key sharing is a source-file convenience -- confirm it actually
    produces the same notification for every phone rather than only the first."""
    steps = push_steps()
    shared = [{k: v for k, v in s.items() if k != "device_id"} for s in steps]
    assert all(s == shared[0] for s in shared), "phones would receive different pushes"


def test_a_manual_run_builds_its_variables_instead_of_dying():
    """The 0.14.1-0.14.3 failure, and the reason three releases in a row did nothing when
    tested: a manual run (automation.trigger) has no `trigger` variable, so every
    template reaching for `trigger.to_state` raised UndefinedError while the variables
    were still being assembled -- before the first action, before even the persistent
    notification. The automation appeared to do absolutely nothing.

    A manual run is the only way to test this without waiting for a storm, which spec §8
    requires, so it has to describe live conditions rather than fall over."""
    v = render_variables(to_state=None,
                         live={"state": "2", "label": "Watch", "why": "upstream rain"})
    assert v["tier"] == 2
    assert v["label"] == "Watch"
    assert v["why"] == "upstream rain"
    assert v["is_critical"] is (2 >= automation()["variables"]["critical_from_tier"])
    assert "Tier 2" in v["push_title"]


def test_a_real_trigger_still_describes_the_state_that_fired_it():
    """The fallback must not cost the original race guard: reading live state when a
    trigger IS present would let the entity move on before the actions run, and the push
    would name a tier other than the one that fired. Trigger wins when it exists."""
    v = render_variables(
        to_state={"state": "4", "label": "Emergency", "why": "stage 2.60 ft"},
        live={"state": "0", "label": "All-clear", "why": "nothing elevated"})
    assert v["tier"] == 4, "fell back to live state despite having a trigger"
    assert v["label"] == "Emergency"
    assert v["why"] == "stage 2.60 ft"
    assert v["is_critical"] is True
    assert "Emergency" in v["push_title"] and "Tier 4" in v["push_title"]


def test_an_all_clear_renders_without_the_alarm():
    """Tier 0 must not come through as a critical alarm -- an all-clear that sounds like
    an emergency is worse than none."""
    v = render_variables(to_state={"state": "0", "label": "All-clear",
                                   "why": "nothing elevated"})
    assert v["is_critical"] is False
    assert v["push_title"] == "Creek all-clear"


def condition_passes(**render_kw):
    """Render the automation's condition against rendered variables, as HA would."""
    ctx = render_variables(**render_kw)
    tmpl = automation()["conditions"][0]["value_template"]
    out = jinja2.Environment().from_string(tmpl).render(**ctx).strip()
    return out == "True"


def test_an_escalation_across_a_restart_is_announced():
    """Watch -> (restart: unknown) -> Emergency used to send nothing: the old condition
    dropped every transition *from* unknown/unavailable. The comparison is now with the
    last tier actually announced."""
    assert condition_passes(to_state={"state": "4", "label": "Emergency", "why": "x"},
                            from_state="unknown", last_notified=2)


def test_a_restart_that_comes_back_at_the_same_tier_stays_quiet():
    assert not condition_passes(to_state={"state": "2", "label": "Watch", "why": "x"},
                                from_state="unknown", last_notified=2)


def test_the_entity_going_unavailable_is_never_announced():
    assert not condition_passes(to_state={"state": "unavailable"}, last_notified=2)


def test_a_removed_entity_does_not_crash_the_automation():
    """2026-09-22 21:37: the old Creek Modeling device was deleted while this automation
    still watched its tier entity. to_state was None and `trigger.to_state.state` raised
    "'None' has no attribute 'state'" — then it watched a dead entity for two days."""
    v = render_variables(removed=True, live={"state": "0", "label": "All-clear",
                                             "why": "nothing elevated"})
    assert v["from_trigger"] is False
    assert v["tier"] == 0


def test_a_drop_is_held_and_a_rise_is_not():
    drop = render_variables(to_state={"state": "0", "label": "All-clear", "why": ""},
                            last_notified=3)
    assert drop["hold_drop"] is True
    rise = render_variables(to_state={"state": "3", "label": "Warning", "why": ""},
                            last_notified=0)
    assert rise["hold_drop"] is False
    manual = render_variables(to_state=None, live={"state": "0", "label": "All-clear",
                                                   "why": ""}, last_notified=3)
    assert manual["hold_drop"] is False, "a dry run must never sit in a 15 min delay"


def test_updates_while_the_tier_stays_down_do_not_restart_the_hold():
    """2026-12-29: `why` carries the live stage, so nearly every poll fired the trigger and
    restarted the 15 min hold. Emergency -> Warning was still unannounced 40 min later, and
    a climb back to Emergency would have matched the last announced tier and been silent."""
    warning = {"state": "3", "label": "Warning", "why": "stage 2.12 ft"}
    kw = dict(to_state=warning, last_notified=4)
    assert condition_passes(from_state="4", running=0, **kw), "the drop starts a hold"
    assert not condition_passes(from_state="3", running=1, **kw), "only `why` changed"
    assert not condition_passes(from_state="2", running=1, **kw), "still below what was announced"
    assert not condition_passes(from_state="unavailable", running=1, **kw)
    # Up again and back down is a new drop, so it gets a full hold.
    assert condition_passes(from_state="4", running=1, **kw)
    # A reload cancels the hold; the next update has to be able to start another.
    assert condition_passes(from_state="3", running=0, **kw)


def test_a_rise_always_gets_past_a_running_hold():
    assert condition_passes(to_state={"state": "4", "label": "Emergency", "why": "x"},
                            from_state="2", last_notified=3, running=1)


def test_a_service_that_stops_during_the_hold_is_not_an_all_clear():
    check = next(a["value_template"] for a in automation()["actions"]
                 if a.get("condition") == "template" and "hold_drop" in a["value_template"])
    env = jinja2.Environment()
    def ok(state, tier, hold=True):
        return env.from_string(check).render(
            hold_drop=hold, tier=tier, last_notified=4, alert_entity="x",
            states=lambda _e: state,
            is_number=lambda v: str(v).replace(".", "", 1).isdigit()).strip() == "True"
    assert ok("3", 3) and ok("0", 0) and ok("4", 4, hold=False)
    assert not ok("4", 4), "climbed back during the hold"
    assert not ok("unavailable", 0) and not ok("unknown", 0)


def test_the_hold_is_the_first_action_and_the_state_is_reread_after_it():
    actions = automation()["actions"]
    assert "delay" in actions[0] and "hold_drop" in actions[0]["delay"]
    assert "variables" in actions[1] and "states(alert_entity)" in actions[1]["variables"]["tier"]


def test_it_always_comes_back_armed_and_a_new_tier_cancels_a_held_drop():
    a = automation()
    assert a["initial_state"] is True, "a restart must re-arm the alert"
    assert a["mode"] == "restart", "single drops, queued delays, a change behind a hold"


def test_pausing_spares_the_phones_but_not_the_record():
    """The pause condition must sit after the last-notified update and the persistent
    notification, and before every phone push."""
    actions = automation()["actions"]
    pause = next(i for i, a in enumerate(actions)
                 if a.get("condition") == "template" and "paused" in a["value_template"])
    setter = next(i for i, a in enumerate(actions)
                  if a.get("action") == "input_number.set_value")
    pushes = [i for i, a in enumerate(actions) if "device_id" in a]
    assert setter < pause < min(pushes)


def test_the_end_of_a_pause_re_announces_the_current_tier():
    trig = [t for t in automation()["triggers"] if t.get("trigger") == "event"]
    assert trig and trig[0]["event_type"] == "timer.finished"
    assert trig[0]["event_data"]["entity_id"] == "timer.creek_alerts_paused"
    doc = yaml.safe_load(PACKAGE.read_text(encoding="utf-8"))
    assert "creek_alerts_paused" in doc["timer"]
    assert doc["timer"]["creek_alerts_paused"]["restore"] is True
    assert "creek_pause_alerts" in doc["script"] and "creek_resume_alerts" in doc["script"]


def test_an_alert_left_off_is_re_armed():
    doc = yaml.safe_load(PACKAGE.read_text(encoding="utf-8"))
    rearm = next(a for a in doc["automation"] if a.get("id") == "creek_alert_rearm")
    trig = rearm["triggers"][0]
    assert trig["to"] == "off" and trig["entity_id"].startswith("automation.creek_alert")
    assert rearm["actions"][0]["action"] == "automation.turn_on"
    assert rearm["actions"][0]["target"]["entity_id"] == trig["entity_id"]


PRIMARY = "efa8fde8c961dd7d5c23feda71661457"

# What each phone-pushing automation is for. A new one has to be put in a list here.
OPERATOR_ONLY = {"creek_candidate_ready", "creek_house_water_sensor_problem"}
# Data problems are the operator's, except a gauge blind during a storm: see
# test_only_a_gauge_blind_during_a_storm_reaches_every_phone.
EVERY_PHONE = {"creek_data_watchdog_push", "creek_data_watchdog_clear",
               "creek_tier_change", "creek_house_water_detected", "creek_house_water_cleared"}


def _device_ids(node):
    """Every device_id under `node`, at any depth."""
    if isinstance(node, dict):
        return ([node["device_id"]] if "device_id" in node else []) + [
            i for v in node.values() for i in _device_ids(v)]
    if isinstance(node, list):
        return [i for v in node for i in _device_ids(v)]
    return []


def test_operator_alerts_reach_only_the_primary_phone_and_water_alerts_reach_all():
    """Also pins the ids: the repo copy once carried a second-phone id that was not in HA's
    device registry, which would have failed the whole automation at load."""
    everyone = {s["device_id"] for s in push_steps()}
    assert PRIMARY in everyone and len(everyone) >= 2
    seen = set()
    for path in sorted((ROOT / "ha-packages").glob("*.yaml")):
        for auto in yaml.safe_load(path.read_text(encoding="utf-8")).get("automation") or []:
            ids = _device_ids(auto["actions"])
            if not ids:
                continue
            seen.add(auto["id"])
            assert auto["id"] in OPERATOR_ONLY | EVERY_PHONE, f"{auto['id']}: who gets it?"
            want = {PRIMARY} if auto["id"] in OPERATOR_ONLY else everyone
            assert set(ids) == want, (auto["id"], ids)
    assert seen == OPERATOR_ONLY | EVERY_PHONE


def _render_data_problem(entity, distance, unit="in", depth="37.5984268188477",
                         telemetry_stale="off", frozen="on", trigger_id="gauge",
                         want=None):
    """(title, message, announced), or the variables named in `want`, of the data-problem push for one HA state."""
    push = _health_automation("creek_data_watchdog_push")
    live = {"sensor.outside_creek_gateway_sensor_distance": distance,
            "sensor.creek_gateway_creek_depth": depth,
            "binary_sensor.creek_telemetry_stale": telemetry_stale,
            "binary_sensor.outside_rate_of_rise_creek_stage_frozen": frozen,
            STORM: "on" if trigger_id == "storm" else "off",
            "timer.creek_alerts_paused": "idle"}
    env = jinja2.Environment()

    def to_float(value, default=0.0):
        try:
            return float(value)
        except ValueError:
            return default
    env.filters["float"] = to_float      # HA's: "unknown" gives the default
    ctx = {"trigger": SimpleNamespace(entity_id=entity, id=trigger_id),
           "states": lambda e: live.get(e, "unknown"),
           "is_state": lambda e, v: live.get(e) == v,
           "state_attr": lambda e, a: unit if a == "unit_of_measurement" else None}
    for key, raw in push["variables"].items():
        if isinstance(raw, str) and ("{{" in raw or "{%" in raw):
            raw = env.from_string(raw).render(**ctx).strip()
            raw = {"True": True, "False": False}.get(raw, raw)
            raw = float(raw) if key == "depth" else raw
        ctx[key] = raw
    if want:
        return [ctx[k] for k in want]
    step = next(a for a in push["actions"] if "device_id" in a)
    ok = all(env.from_string(c["value_template"]).render(**ctx).strip() == "True"
             for c in push["conditions"])
    return (env.from_string(step["title"]).render(**ctx),
            env.from_string(step["message"]).render(**ctx), ok)


FROZEN = "binary_sensor.outside_rate_of_rise_creek_stage_frozen"
STALE = "binary_sensor.rate_of_rise_creek_stage_stale"
STORM = "binary_sensor.rate_of_rise_creek_storm_in_progress"


def test_water_at_the_radar_is_reported_as_high_water_not_a_radar_fault():
    """2026-12-28 19:38: the depth was pinned at 37.6 in with 3.2 in of raw distance, and
    the push said the radar was probably returning a stale value."""
    for distance, unit in (("3.22834645669291", "in"), ("82", "mm")):
        title, message, ok = _render_data_problem(FROZEN, distance, unit)
        assert ok and title == "Creek above gauge range: at least 37.6 in", title
        assert "at least 37.6 in deep" in message and "6.7 in below the top" in message
        assert "stale value" not in message


def test_a_frozen_reading_within_range_is_still_a_radar_problem():
    for distance, unit in (("17.8", "in"), ("452", "mm"), ("unknown", "in")):
        title, message, ok = _render_data_problem(FROZEN, distance, unit, depth="25.7")
        assert ok and title.startswith("Creek data problem"), title
        assert "stale value" in message


def test_only_a_gauge_blind_during_a_storm_reaches_every_phone():
    push = _health_automation("creek_data_watchdog_push")
    others = {s["device_id"] for s in push_steps()} - {PRIMARY}
    assert _device_ids([a for a in push["actions"] if "if" not in a]) == [PRIMARY]
    branch = next(a for a in push["actions"] if "if" in a)
    assert set(_device_ids(branch["then"])) == others
    # is_critical itself (storm open and a gauge fault) is pinned below.
    assert [c["value_template"] for c in branch["if"]] == ["{{ is_critical }}"]
    env = jinja2.Environment()
    for step in branch["then"]:
        assert step["continue_on_error"] is True
        assert "alarm_stream" in step["data"]["channel"]
        for above, title, body in ((True, "STORM — Creek above gauge range", "higher than"),
                                   (False, "STORM — Creek gauge is not working", "may not come")):
            ctx = {"above_range": above, "headline": "Creek above gauge range"}
            assert env.from_string(step["title"]).render(**ctx).strip() == title
            assert body in env.from_string(step["message"]).render(**ctx)
    # Whatever was sent is cleared from every phone on recovery.
    clear = _health_automation("creek_data_watchdog_clear")
    assert set(_device_ids([a for a in clear["actions"] if "if" not in a])) == others | {PRIMARY}


def test_a_storm_opening_on_a_blind_gauge_alerts_every_phone():
    trig = next(t for t in _health_automation("creek_data_watchdog_push")["triggers"]
                if t["entity_id"] == STORM)
    assert (trig["id"], trig["from"], trig["to"]) == ("storm", "off", "on")
    want = ("entity", "is_critical", "push_tag")
    # Reported as the fault itself, under its own tag, so its recovery clears the push.
    assert _render_data_problem(STORM, "17.8", telemetry_stale="on", trigger_id="storm",
                                want=want) == [
        "binary_sensor.creek_telemetry_stale", True, "creek_watchdog_creek_telemetry_stale"]
    title, message, ok = _render_data_problem(STORM, "17.8", depth="25.7", trigger_id="storm")
    assert ok and title.startswith("STORM — Creek data problem") and "stale value" in message
    title, _, ok = _render_data_problem(STORM, "3.2", trigger_id="storm")
    assert ok and title.startswith("STORM — Creek above gauge range")


def test_a_storm_opening_on_a_working_gauge_says_nothing():
    assert not _render_data_problem(STORM, "17.8", frozen="off", trigger_id="storm")[2]


def test_stage_stale_does_not_repeat_the_above_range_push():
    assert not _render_data_problem(STALE, "3.2")[2]
    title, _, ok = _render_data_problem(STALE, "3.2", frozen="off")
    assert ok and title.startswith("Creek above gauge range")
    # Link down: the distance is an old one, so this is an ordinary data problem.
    title, _, ok = _render_data_problem(STALE, "3.2", telemetry_stale="on")
    assert ok and title.startswith("Creek data problem")


def _health_automation(auto_id):
    doc = yaml.safe_load((ROOT / "ha-packages" / "creek_node_health.yaml")
                         .read_text(encoding="utf-8"))
    return next(a for a in doc["automation"] if a["id"] == auto_id)


def test_data_problems_reach_a_phone_not_just_the_dashboard():
    push = _health_automation("creek_data_watchdog_push")
    steps = [a for a in push["actions"] if "device_id" in a]
    assert steps and all(s["continue_on_error"] is True for s in steps)
    watched = set()
    for t in push["triggers"]:
        ids = t["entity_id"] if isinstance(t["entity_id"], list) else [t["entity_id"]]
        watched.update(ids)
    for must in ("binary_sensor.creek_telemetry_stale",
                 "binary_sensor.outside_rate_of_rise_creek_stage_frozen",
                 "binary_sensor.outside_rate_of_rise_creek_stage_implausible",
                 "binary_sensor.creek_modeling_service_stale",
                 "binary_sensor.rate_of_rise_creek_upstream_data_missing"):
        assert must in watched, must
    # Every watched entity has its own advice text. The storm flag is not a fault itself.
    watched.discard(STORM)
    assert watched <= set(push["variables"]["advice"]), watched - set(push["variables"]["advice"])


def test_a_data_problem_is_critical_only_for_a_blind_gauge_during_a_storm():
    push = _health_automation("creek_data_watchdog_push")
    tmpl = push["variables"]["is_critical"]
    env = jinja2.Environment()

    def render(storm, trig_id):
        return env.from_string(tmpl).render(storm=storm,
                                            trigger=SimpleNamespace(id=trig_id)).strip()
    assert render(True, "gauge") == "True"
    assert render(False, "gauge") == "False"
    assert render(True, "rain") == "False"
    assert render(True, "storm") == "True"
    for step in (a for a in push["actions"] if "device_id" in a):
        assert "alarm_stream" in step["data"]["channel"]
        assert "Creek Watch" in step["data"]["channel"], "no new channel names"


def test_data_problem_pushes_respect_the_pause():
    push = _health_automation("creek_data_watchdog_push")
    assert any("creek_alerts_paused" in c.get("value_template", "")
               for c in push["conditions"])


def test_telemetry_recovery_reports_the_node_diagnostics():
    """When the creek node comes back, the phone should say why it was gone, not just fall
    silent. The node's first packet carries the answer (reset cause, cycle count, radio
    init failures); the recovery push reads those three entities after a short delay so
    the same packet's values have landed, on the ordinary Creek Watch channel, and only
    for the telemetry watchdog -- a cleared rain-gauge fault has nothing to say about the
    node. It respects the pause like every other push here."""
    clear = _health_automation("creek_data_watchdog_clear")
    branches = [a for a in clear["actions"] if isinstance(a, dict) and "if" in a]
    assert branches, "the clear automation has no conditional recovery push"
    branch = branches[0]
    conditions = " ".join(c.get("value_template", "") for c in branch["if"])
    assert "binary_sensor.creek_telemetry_stale" in conditions
    assert "creek_alerts_paused" in conditions
    then = branch["then"]
    assert any(isinstance(a, dict) and "delay" in a for a in then), (
        "no delay: the diagnostics from the same packet may not have landed yet")
    steps = [a for a in then if isinstance(a, dict) and "device_id" in a]
    assert {s["device_id"] for s in steps} == {PRIMARY}
    for step in steps:
        assert step["continue_on_error"] is True
        assert step["data"]["channel"] == "Creek Watch", "no new channel names"
        for entity_id in ("sensor.outside_creek_gateway_creek_node_reset_cause",
                          "sensor.outside_creek_gateway_creek_node_cycle",
                          "sensor.outside_creek_gateway_creek_node_radio_init_failures"):
            assert entity_id in step["message"], f"recovery push does not report {entity_id}"


def test_every_watchdog_the_pushes_name_exists():
    """A trigger on an entity nothing creates never fires — the silent version of the
    dashboard's "Entity not found"."""
    sys.path.insert(0, str(ROOT / "rate_of_rise"))
    from app.discovery import DiscoveryPublisher
    addon = set(DiscoveryPublisher(lambda *a: None, "creek").entity_ids().values())
    templates = set()
    for path in (ROOT / "ha-packages").glob("*.yaml"):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for block in doc.get("template") or []:
            # A trigger-based block also carries `triggers:` and `variables:`, which are not
            # entities.
            for domain, entries in block.items():
                templates.update(f"{domain}.{e['unique_id']}" for e in entries
                                 if isinstance(e, dict) and "unique_id" in e)
    gateway = {"binary_sensor.outside_creek_gateway_creek_node_radar_fault"}
    for auto_id in ("creek_data_watchdog_push", "creek_data_watchdog_clear"):
        for t in _health_automation(auto_id)["triggers"]:
            ids = t["entity_id"] if isinstance(t["entity_id"], list) else [t["entity_id"]]
            for e in ids:
                assert e in addon | templates | gateway, e


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("PASS", t.__name__)
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    main()
