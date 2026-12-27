"""The RFM69 gateway must publish the entity IDs the rest of the system reads.

`stage_entity` in the add-on's config.yaml, and the creek entities on the dashboard, are
just strings — nothing connects them to the firmware. If the gateway's device name or a
sensor name changes, the add-on reads an entity that does not exist, which in Home
Assistant is silence rather than an error: `get_float` returns None, stage stays null, and
tiers 3-4 simply never fire. Every watchdog stays green throughout, because "no stage" is
also what "no sensor built yet" looks like.

That is not hypothetical here. The retired ESP32-C6 node published `sensor.creek_stage`;
when the Moteino + RFM69 gateway replaced it the gateway published only raw distance, and
nothing re-pointed `stage_entity` — so the pipeline ran for weeks reporting `stage_stale`
and quietly falling back to a USGS proxy. This test is what catches that class of break.

Home Assistant builds an ESPHome entity_id as slugify("<friendly_name> <entity name>"), so
device `Creek Gateway` + sensor `Stage` -> sensor.creek_gateway_stage.

Run: python rate_of_rise/tests/test_esphome_entities.py
"""
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
GATEWAY = ROOT / "firmware" / "esp32_rfm69_gateway" / "gateway.base.yaml"
ADDON_CONFIG = ROOT / "rate_of_rise" / "config.yaml"
DASHBOARD = ROOT / "dashboards" / "creek_flood_watch.yaml"

# Domains an ESPHome config declares that become HA entities.
ENTITY_DOMAINS = ("sensor", "binary_sensor", "text_sensor", "number", "switch", "button")


class _EsphomeLoader(yaml.SafeLoader):
    """ESPHome YAML carries tags SafeLoader rejects (`!secret`, `!lambda`)."""


_EsphomeLoader.add_multi_constructor(
    "!", lambda loader, suffix, node: f"<{suffix}>"
)


def _substitute(raw: str, subs: dict) -> str:
    for key, value in subs.items():
        raw = raw.replace("${%s}" % key, str(value))
    return raw


def load_gateway(path: Path | None = None) -> dict:
    raw = (path or GATEWAY).read_text(encoding="utf-8")
    subs = yaml.load(raw, Loader=_EsphomeLoader).get("substitutions", {})
    return yaml.load(_substitute(raw, subs), Loader=_EsphomeLoader)


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def gateway_entity_ids(path: Path | None = None) -> dict[str, str]:
    """{entity name: entity_id} for every named entity a gateway declares (the v1 gateway
    unless `path` names another base file).

    Covers both the plain platform lists and the named sub-sensors the rfm69_gateway and
    creek_store components nest one level down (distance/battery_voltage/rssi/...).
    """
    doc = load_gateway(path)
    prefix = doc["esphome"]["friendly_name"]
    out = {}

    def add(name, domain):
        out[name] = f"{domain}.{slugify(prefix)}_{slugify(name)}"

    def collect(domain, entry):
        for key, value in entry.items():
            if key == "name" and isinstance(value, str):
                add(value, domain)
            elif isinstance(value, dict) and "name" in value:
                add(value["name"], domain)

    for domain in ENTITY_DOMAINS:
        for entry in doc.get(domain) or []:
            collect(domain, entry)

    # The component block is a mapping, not a list, and its sub-sensors carry the domain
    # implicitly: everything it exposes is a sensor except the two called out here.
    non_sensor = {"node_status": "binary_sensor", "ota_status": "text_sensor",
                  "reset_cause": "text_sensor"}
    non_sensor.update({"sd_fault": "binary_sensor", "clock_source": "text_sensor"})
    for block in ("rfm69_gateway", "creek_store"):
        for key, value in (doc.get(block) or {}).items():
            if isinstance(value, dict) and "name" in value:
                add(value["name"], non_sensor.get(key, "sensor"))
    return out


def test_gateway_publishes_the_stage_entity_the_addon_reads():
    expected = yaml.safe_load(ADDON_CONFIG.read_text(encoding="utf-8"))["options"]["stage_entity"]
    ids = set(gateway_entity_ids().values())
    assert expected in ids, (
        f"add-on reads {expected!r} but the gateway publishes {sorted(ids)}")


def test_gateway_publishes_the_node_status_entity_the_addon_reads():
    """The link check is only a check if it names an entity that exists.

    A typo here fails open — HAClient.get_bool returns None for a missing entity, which
    FeatureBuilder._link_usable reads as "no link sensor configured" and falls back to the
    weaker age check. Silent, and exactly when it matters least to be wrong quietly.
    """
    expected = yaml.safe_load(ADDON_CONFIG.read_text(encoding="utf-8"))["options"][
        "creek_node_status_entity"]
    ids = set(gateway_entity_ids().values())
    assert expected in ids, (
        f"add-on reads {expected!r} but the gateway publishes {sorted(ids)}")


GATEWAY_V2 = ROOT / "firmware" / "esp32s3_feather_gateway" / "gateway.base.yaml"
# ha-packages/creek_node_health.yaml's statistics-platform sensors: package entities, but
# not template ones, so package_entity_ids() does not list them.
PACKAGE_PLATFORM_SENSORS = {"sensor.creek_node_battery_predawn",
                            "sensor.creek_node_battery_max_24h"}


def test_dashboard_creek_entities_are_published_by_the_gateway():
    """The dashboard's non-add-on `sensor.creek_*` references must come from the gateway.

    Scoped to sensor.creek_* deliberately: add-on entities carry the `rate_of_rise_`
    device prefix (test_dashboard_entities.py owns those), so they never match this
    pattern in the first place. HA-package template sensors (sensor.creek_node_pack_health)
    do match it, and are not the gateway's; test_dashboard_entities.py checks those against
    the packages, so they are set aside here.
    """
    from test_dashboard_entities import package_entity_ids

    # Comments discuss entities in prose and globs ("sensor.creek_gateway_*"), which are not
    # references; scanning them would fail the test on its own documentation.
    dash = "\n".join(line for line in DASHBOARD.read_text(encoding="utf-8").splitlines()
                     if not line.lstrip().startswith("#"))
    referenced = (set(re.findall(r"\bsensor\.creek_[a-z0-9_]+\b", dash))
                  - package_entity_ids() - PACKAGE_PLATFORM_SENSORS)
    # Both gateways: the Operator tab's "Radio link & gateways" card (0.28.8) shows the v2
    # gateway beside v1. An ESPHome text_sensor is a `sensor` in Home Assistant.
    published = {entity_id.replace("text_sensor.", "sensor.", 1)
                 for path in (GATEWAY, GATEWAY_V2)
                 for entity_id in gateway_entity_ids(path).values()}
    missing = sorted(referenced - published)
    assert not missing, f"dashboard references entities the gateway does not publish: {missing}"


def test_every_entity_lands_under_the_creek_prefix():
    """The repo's convention (DOCS.md): gateway entities are `sensor.creek_*`. A
    friendly_name that does not start with "Creek" would silently renames every entity at
    once and break every reference in the add-on config and the dashboard together."""
    bad = [eid for eid in gateway_entity_ids().values()
           if not re.match(r"^[a-z_]+\.creek_[a-z0-9_]+$", eid)]
    assert not bad, f"entities outside the creek_ prefix convention: {bad}"


def test_stage_and_depth_are_both_published():
    """Stage feeds app/tiers.py (feet); depth is the human-readable one (inches). They are
    the same measurement, so losing either silently halves what the system can show."""
    names = set(gateway_entity_ids())
    for required in ("Stage", "Creek Depth"):
        assert required in names, f"gateway no longer publishes {required!r}: {sorted(names)}"


def test_wake_accounting_entities_are_published():
    """Average current is derived from these two plus battery voltage, with no shunt on the
    pack (docs/node-hardware.md, "Measuring average draw without a shunt").

    Dropping either one breaks the measurement silently rather than loudly: the overnight
    voltage slope still computes and still looks entirely reasonable, it is just no longer
    divisible by a known number of wakes, so the mV/h -> mA step quietly reverts to being an
    assumption. Nothing errors, and the resulting current is wrong by whatever the duty cycle
    drifted. Counting battery rows instead is not a fallback -- HA's recorder dedups identical
    states and the node's 6.45 mV ADC quantum makes those common, which undercounts wakes by
    roughly 60 % and does it in a way that correlates with pack activity.
    """
    names = set(gateway_entity_ids())
    for required in ("Creek Node Packets", "Creek Node Fast Sampling"):
        assert required in names, f"gateway no longer publishes {required!r}: {sorted(names)}"


def test_fast_sampling_flag_is_actually_sent_by_the_node():
    """The gateway can only publish the cadence flag if the node still puts it on the wire.

    These are two separate codebases flashed over two different paths -- the node over RFM69
    OTA, the gateway over WiFi -- so they can and do drift apart. If `fast` were dropped from
    the payload the gateway would publish "not fast" forever, which is indistinguishable from
    a node that simply never sees a rise.
    """
    for fmt in node_payload_formats():
        assert "f" in payload_keys(fmt), (
            f"node firmware no longer sends the `f` (fast) flag the gateway publishes: {fmt!r}")


def test_radar_diagnostic_window_ships_disabled():
    """The #17 diagnostic deliberately blinds the radar, so it must never ship armed.

    Flashed with DIAG_RADAR_WINDOW_ENABLE at 1, the node stops reading the creek for up to
    20 minutes at a stretch, two hours a day, forever — and it does so silently, because a
    held-off rail produces the same null distance as a Modbus timeout. On a flashy basin
    where rainfall-to-crest is tens of minutes, a forgotten 1 here is a blind window during
    exactly the event the system exists to catch. Flip it to 1 to run the test, flip it back
    before the build that stays on the pole.
    """
    node_src = (ROOT / "firmware" / "moteino_creek_node" / "src" / "main.cpp").read_text(
        encoding="utf-8")
    match = re.search(r"#define\s+DIAG_RADAR_WINDOW_ENABLE\s+(\d+)", node_src)
    assert match, "could not find DIAG_RADAR_WINDOW_ENABLE in the node firmware"
    assert match.group(1) == "0", (
        "the radar-rail diagnostic is armed; it blinds the creek sensor and must be "
        "reverted to 0 before this firmware goes on the pole")


def test_diagnostic_peek_gap_stays_under_the_rate_of_rise_window():
    """The blind gap between peeks must stay shorter than the add-on's own rate window.

    DIAG_PEEK_EVERY cycles at REPORT_INTERVAL_S is how long the node can go without looking
    at the creek during the diagnostic. MAX_RATE_GAP_S (300 s) is the longest gap the node
    will still compute a rate of rise across, so a peek interval below it would let the node
    manufacture a rate from two readings straddling a blind stretch. Above it the node
    correctly declines to compute a rate at all, which is the honest behaviour — but the gap
    still has to be bounded, or the safety peek stops being a safety peek.
    """
    node_src = (ROOT / "firmware" / "moteino_creek_node" / "src" / "main.cpp").read_text(
        encoding="utf-8")

    def define(name):
        m = re.search(rf"#define\s+{name}\s+(\d+)", node_src)
        assert m, f"could not find {name} in the node firmware"
        return int(m.group(1))

    gap_s = define("DIAG_PEEK_EVERY") * define("REPORT_INTERVAL_S")
    assert gap_s <= 1800, (
        f"diagnostic blind gap is {gap_s} s; rainfall-to-crest here is tens of minutes, "
        "so anything beyond ~30 min stops being a peek and becomes an outage")


def test_ota_url_points_at_the_tag_the_firmware_workflow_publishes():
    """`node_hex_url` and firmware-hex.yml's FIRMWARE_TAG have to name the same release.

    They are two files with no reference between them, and the failure is silent in the worst
    direction: a mismatched tag makes the fetch 404, the gateway reports `fetch error http
    404`, and the node keeps running whatever it already had. Nothing on the dashboard
    changes, so an OTA that never happened looks exactly like an OTA that did.

    Also pins the URL to a release asset rather than raw.githubusercontent.com. The raw form
    served the committed copy, which the workflow can no longer push to main now that main
    requires pull requests — it would serve a stale image indefinitely, with a 200.
    """
    workflow = (ROOT / ".github" / "workflows" / "firmware-hex.yml").read_text(
        encoding="utf-8")
    tag_match = re.search(r"FIRMWARE_TAG:\s*(\S+)", workflow)
    assert tag_match, "could not find FIRMWARE_TAG in firmware-hex.yml"
    tag = tag_match.group(1)

    subs = yaml.load(GATEWAY.read_text(encoding="utf-8"), Loader=_EsphomeLoader)[
        "substitutions"]
    url = subs["node_hex_url"]

    assert "raw.githubusercontent.com" not in url, (
        "node_hex_url points at the committed firmware.hex; that copy is no longer pushed "
        "to main automatically and will silently go stale")
    assert f"/releases/download/{tag}/" in url, (
        f"node_hex_url {url!r} does not fetch from the {tag!r} release the workflow publishes")


def test_diagnostic_image_is_built_published_and_reachable_by_one_button():
    """Running the #17 diagnostic must stay a single button press, end to end.

    Three things have to line up and none of them reference each other: CI has to build the
    armed image and attach it to the release, the gateway has to point at that asset, and a
    button has to exist to push it. Break any one and the failure is a dead end for the person
    trying to use it — the button is there but 404s, or the asset exists but nothing installs
    it. The whole point of the design is that nobody has to arm, build and convert anything by
    hand, so the wiring that makes that true is worth pinning.
    """
    workflow = (ROOT / ".github" / "workflows" / "firmware-hex.yml").read_text(
        encoding="utf-8")
    assert "firmware-diag.hex" in workflow, (
        "the workflow no longer builds the armed diagnostic image")
    # Both publish paths, not just one. `create` runs when the release is new and `upload`
    # when it already exists, and they name their assets separately -- the create path once
    # shipped with only firmware.hex, which published a release the diagnostic button could
    # not use while the workflow reported success.
    for command in ("gh release create", "gh release upload"):
        line = next((l for l in workflow.splitlines()
                     if command in l and not l.strip().startswith("#")), None)
        assert line is not None, f"{command!r} is gone from the workflow"
        assert "firmware-diag.hex" in line, (
            f"{command!r} does not publish the diagnostic image: {line.strip()!r}")
    assert "DIAG_RADAR_WINDOW_ENABLE 1" in workflow, (
        "the workflow no longer arms the diagnostic build at build time")

    tag = re.search(r"FIRMWARE_TAG:\s*(\S+)", workflow).group(1)
    subs = yaml.load(GATEWAY.read_text(encoding="utf-8"), Loader=_EsphomeLoader)[
        "substitutions"]
    assert f"/releases/download/{tag}/firmware-diag.hex" in subs["node_diag_hex_url"], (
        "node_diag_hex_url does not fetch the diagnostic asset the workflow publishes")

    names = set(gateway_entity_ids())
    assert "Push Node Diagnostic Firmware" in names, (
        "no button installs the diagnostic image; it would have to be flashed by hand")


def test_diagnostic_window_is_one_shot():
    """A forgotten diagnostic image has to expire on its own.

    The safety argument for shipping an armed build at all is that it costs one window, once —
    not a blind window every day until somebody notices. That rests entirely on the latch, and
    on the latch only closing once the window has produced usable data (so a storm-shortened
    night retries instead of burning the single shot and needing a human to intervene). Lose
    either half and the design quietly becomes one that depends on remembering to revert.
    """
    node_src = (ROOT / "firmware" / "moteino_creek_node" / "src" / "main.cpp").read_text(
        encoding="utf-8")
    assert "diagCompleted" in node_src, "the one-shot latch is gone"
    assert re.search(r"diagHeld\s*>=\s*DIAG_MIN_USEFUL_HOLDS", node_src), (
        "the latch no longer requires a usable sample, so a cut-short window burns the shot")


def test_rolling_firmware_release_is_published_as_a_prerelease():
    """The add-on's `v<version>` releases must stay the repository's "Latest".

    GitHub gives "Latest" to whichever release is newest, so the rolling firmware release
    takes it by default -- and did, until this was fixed: the front page of a public
    repository advertised node firmware as the project's latest release, above the add-on it
    exists to ship. Home Assistant itself is unaffected (Supervisor reads `version:` from
    rate_of_rise/config.yaml on the default branch and never looks at releases), but the label
    misrepresents the project and is a trap for any future code reaching for /releases/latest.

    It must be `--prerelease` specifically. `--latest=false` and the API's `make_latest=false`
    are only honoured at creation and do not move the label off a release already holding it;
    that was verified against the live release. Both publish paths need it, for the same
    reason the asset list does: create runs when the tag is new, upload-then-edit when it
    already exists.
    """
    workflow = (ROOT / ".github" / "workflows" / "firmware-hex.yml").read_text(
        encoding="utf-8")
    body = [l for l in workflow.splitlines() if not l.strip().startswith("#")]

    create = next((n for n, l in enumerate(body) if 'gh release create "$TAG"' in l), None)
    assert create is not None, "the create path is gone from the workflow"
    assert any("--prerelease" in l for l in body[create:create + 8]), (
        'the create path does not pass --prerelease; a new rolling release would take the '
        '"Latest" label from the add-on')

    edit = next((l for l in body if 'gh release edit "$TAG"' in l), None)
    assert edit is not None, "the release-edit call is gone from the workflow"
    assert "--prerelease" in edit, "the upload path does not re-assert --prerelease"


def test_ota_url_does_not_use_the_floating_latest_release():
    """`/releases/latest/` resolves repo-wide, and release.yml publishes `v*` add-on releases.

    Those carry no firmware.hex, so pointing the gateway at `latest` means the next add-on
    version bump turns the OTA URL into a 404 — a break with no causal connection to anything
    anyone touched in the firmware.
    """
    subs = yaml.load(GATEWAY.read_text(encoding="utf-8"), Loader=_EsphomeLoader)[
        "substitutions"]
    assert "/releases/latest/" not in subs["node_hex_url"], (
        "node_hex_url uses the floating latest release; an add-on release would break it")


def test_diagnostic_window_is_measured_from_uptime_not_the_rtc():
    """The window must not be derived from the RTC's absolute value.

    `rtc.begin()` takes `resetTime = false`, and RTCZero preserves the clock whenever the
    reset cause is watchdog, system or external — which is exactly how RFM69_OTA reboots the
    node. After a wireless push the RTC therefore carries on from wherever it was, anchored
    to the last time the battery was physically connected, and `secondsOfDay()` is not
    seconds-since-boot. The 2026-09-23 run parked the window at an offset that the 8.4 h the
    diagnostic image ran never swept across: it opened zero times, and the unchanged battery
    slope that produced read exactly like a confirmed diagnosis.

    Accumulated deltas do not care what the clock reads, only how much it advances.
    """
    node_src = (ROOT / "firmware" / "moteino_creek_node" / "src" / "main.cpp").read_text(
        encoding="utf-8")
    match = re.search(r"static bool inDiagWindow\(\)\s*\{(.*?)\n\}", node_src, re.DOTALL)
    assert match, "inDiagWindow() is gone"
    body = match.group(1)
    assert "diagUptimeS" in body, "the window no longer uses accumulated uptime"
    assert "secondsOfDay()" not in body, (
        "inDiagWindow() reads the RTC directly again; that value survives an OTA reboot and "
        "is not time-since-boot")
    assert "tickDiagUptime" in node_src, "nothing accumulates the uptime"


def test_diagnostic_active_is_sent_by_the_node_and_published():
    """A held cycle and a failed Modbus read both publish a null distance.

    Nothing else tells them apart, which made "did the diagnostic window actually run?" a
    question only a recorder query could answer — and it was asked twice, both times after an
    unchanged slope had already been read as a result. This flag is that question answered on
    the dashboard, so the next run reports on itself.
    """
    for fmt in node_payload_formats():
        assert "g" in payload_keys(fmt), f"the node no longer sends the `g` (diag) flag: {fmt!r}"
    names = set(gateway_entity_ids())
    assert "Creek Node Diagnostic Active" in names, (
        f"gateway does not publish the diagnostic flag: {sorted(names)}")


def test_radar_fault_entities_are_published():
    """A packet carrying no reading is the radar's fault, not the radio's.

    The link plainly works or the packet would not have arrived, so this has to be flagged
    separately from the link going quiet — they are different repairs, one at the pole and one
    at the radio. Without it a dead radar looks like `unknown` on a dashboard and nothing else.
    """
    names = set(gateway_entity_ids())
    for required in ("Creek Node Radar Fault", "Creek Node Radar Failures"):
        assert required in names, f"gateway no longer publishes {required!r}: {sorted(names)}"


def test_radar_fault_ignores_diagnostic_holds():
    """A diagnostic hold publishes a null distance on purpose (open question #17).

    Counting those would raise a radar fault every time the diagnostic ran — a false alarm on
    a schedule, which is the fastest way to teach someone to ignore the real one.
    """
    header = (ROOT / "firmware" / "esp32_rfm69_gateway" / "components" / "rfm69_gateway" /
              "rfm69_gateway.h").read_text(encoding="utf-8")
    assert "radar_failures_" in header, "the radar failure streak is gone"
    assert re.search(r"if \(!held\)", header), (
        "the radar failure counter no longer excludes diagnostic holds")


def test_blanking_zone_matches_the_sensor_datasheet():
    """SEN0676 minimum range is 0.15 m; anything closer is not a measurement. The stage
    lambda uses this to reject a lost target, so a too-small value publishes noise as depth."""
    subs = yaml.load(GATEWAY.read_text(encoding="utf-8"), Loader=_EsphomeLoader)["substitutions"]
    assert int(subs["blanking_mm"]) >= 150, "blanking zone below the datasheet minimum range"


def test_node_and_gateway_agree_on_the_blanking_zone():
    """The node decides whether an unsettled radar answer may be reported by how close the
    creek last was to the blanking zone; the gateway decides what "inside the blanking
    zone" means. If the two drift apart, the node's near-the-ceiling exception stops lining
    up with the gateway's clamp."""
    subs = yaml.load(GATEWAY.read_text(encoding="utf-8"), Loader=_EsphomeLoader)["substitutions"]
    node_src = (ROOT / "firmware" / "moteino_creek_node" / "src" / "main.cpp").read_text(
        encoding="utf-8")
    m = re.search(r"#define\s+SENSOR_BLANKING_MM\s+(\d+)", node_src)
    assert m, "SENSOR_BLANKING_MM missing from the node firmware"
    assert int(m.group(1)) == int(subs["blanking_mm"])


def test_an_unsettled_radar_far_from_the_ceiling_reports_no_reading():
    """2026-09-17: a cold radar answered 0, the node reported it because it "never settled",
    the gateway clamped it to 37.6 in, and a dry creek raised Tier 4 Emergency. Away from
    the ceiling an unsettled answer must travel as null (a radar fault), not as a reading."""
    node_src = (ROOT / "firmware" / "moteino_creek_node" / "src" / "main.cpp").read_text(
        encoding="utf-8")
    body = node_src[node_src.index("static int32_t readRadarDistance()"):]
    body = body[:body.index("\nstatic void radarPowerDown()")]
    tail = body[body.index("SENSOR_READY_TIMEOUT_MS) break;"):]
    assert "nearCeiling" in tail and "UNSETTLED_TRUST_WITHIN_MM" in tail
    assert tail.rstrip().rstrip("}").rstrip().endswith("return -1;"), (
        "the unsettled path no longer ends in 'no reading'")


def test_installation_height_default_is_the_surveyed_value():
    """43.5 in = 1105 mm, creekbed -> sensor face. If this drifts from the survey the whole
    depth scale shifts, and nothing else in the system can tell."""
    doc = load_gateway()
    number = next(n for n in doc["number"] if n.get("id") == "mount_height_mm")
    assert int(number["initial_value"]) == 1105, (
        f"installation height default is {number['initial_value']}, surveyed value is 1105 mm")
    assert number["restore_value"] is True, (
        "restore_value must stay true or a reflash silently reverts the datum to the default")


# ESP32-C3 strapping pins: GPIO2, GPIO8, GPIO9. Wiring the radio to GPIO9 (BOOT) holds it
# low through reset via MISO and the chip comes up in ROM download mode — no WiFi, no logs,
# nothing. Verified on hardware; see the WIRING comment in gateway.base.yaml.
C3_STRAPPING_PINS = {"2", "8", "9"}


def test_no_radio_pin_lands_on_a_strapping_pin():
    subs = yaml.load(GATEWAY.read_text(encoding="utf-8"), Loader=_EsphomeLoader)["substitutions"]
    assigned = {k: str(v) for k, v in subs.items() if k.endswith("_pin")}
    bad = {k: v for k, v in assigned.items() if v in C3_STRAPPING_PINS}
    assert not bad, f"radio pins on ESP32-C3 strapping lines: {bad}"


def test_pin_assignments_are_unique():
    subs = yaml.load(GATEWAY.read_text(encoding="utf-8"), Loader=_EsphomeLoader)["substitutions"]
    pins = [str(v) for k, v in subs.items() if k.endswith("_pin")]
    assert len(pins) == len(set(pins)), f"a GPIO is assigned twice: {pins}"


def test_radio_frequency_matches_the_node_firmware():
    """Band mismatch is silent: both radios initialize fine and simply never hear each
    other. The node's FREQUENCY lives in C, so it can only be checked as text."""
    subs = yaml.load(GATEWAY.read_text(encoding="utf-8"), Loader=_EsphomeLoader)["substitutions"]
    node_src = (ROOT / "firmware" / "moteino_creek_node" / "src" / "main.cpp").read_text(
        encoding="utf-8")
    match = re.search(r"#define\s+FREQUENCY\s+RF69_(\d+)MHZ", node_src)
    assert match, "could not find FREQUENCY in the node firmware"
    assert match.group(1) == str(subs["rfm69_frequency"]), (
        f"gateway is on {subs['rfm69_frequency']} MHz but the node is on {match.group(1)} MHz")


# ─── Node diagnostics on the wire (2026-09-30) ───────────────────────────────────────────
# The node went silent four times 9/27-9/29 and nothing in the telemetry could say whether it
# had reset, resumed, or was awake with a dead radio. These tests pin the three fields that
# answer that, and the frame budget they have to fit in.

NODE_SRC = ROOT / "firmware" / "moteino_creek_node" / "src" / "main.cpp"
GATEWAY_H = (ROOT / "firmware" / "esp32_rfm69_gateway" / "components" / "rfm69_gateway"
             / "rfm69_gateway.h")
GATEWAY_PY = (ROOT / "firmware" / "esp32_rfm69_gateway" / "components" / "rfm69_gateway"
              / "__init__.py")

# RFM69::sendFrame() silently truncates past RF69_MAX_DATA_LEN (61). The node comment says so;
# this is the number it has to be checked against.
RF69_MAX_DATA_LEN = 61

# Widest value each key can carry: SEN0676 40 m ceiling, the VIN divider's 6600 mV ceiling,
# one-digit flags, a full byte for the reset cause and init-failure count, uint16 cycles.
PAYLOAD_WORST_CASE = {"d": "40000", "v": "6600", "f": "1", "g": "1",
                      "r": "255", "n": "65535", "i": "255"}


def node_payload_formats() -> list[str]:
    """Every snprintf(payload, ...) format string in main.cpp, with C escapes resolved.

    Adjacent string literals are concatenated the way the compiler would, so a format split
    across lines is read as one string.
    """
    src = NODE_SRC.read_text(encoding="utf-8")
    formats = []
    for m in re.finditer(r"snprintf\(payload,\s*sizeof\(payload\),", src):
        pos = m.end()
        pieces = []
        while True:
            lit = re.match(r'\s*"((?:[^"\\]|\\.)*)"', src[pos:])
            if not lit:
                break
            pieces.append(lit.group(1))
            pos += lit.end()
        assert pieces, "snprintf(payload, ...) with no format string"
        formats.append("".join(pieces).replace('\\"', '"'))
    assert len(formats) >= 2, "expected a with-distance and a null-distance payload format"
    return formats


def payload_keys(fmt: str) -> list[str]:
    return re.findall(r'"(\w+)":', fmt)


def worst_case_payload(fmt: str) -> str:
    def sub(m):
        key = m.group(1)
        assert key in PAYLOAD_WORST_CASE, f"no worst-case value defined for payload key {key!r}"
        return f'"{key}":{PAYLOAD_WORST_CASE[key]}'
    return re.sub(r'"(\w+)":%(?:ld|lu|u|d)', sub, fmt)


def test_payload_reports_reset_cause_cycle_and_radio_init_failures():
    """`r` is PM->RCAUSE, `n` counts cycles since boot, `i` counts radio init attempts that
    failed since the last successful transmit. Together the first packet after an outage says
    whether the node rebooted (n back to 0, r says why), resumed (n continues), or sat awake
    with a radio that would not come up (i > 0)."""
    for fmt in node_payload_formats():
        keys = set(payload_keys(fmt))
        assert {"r", "n", "i"} <= keys, f"payload {fmt!r} is missing diagnostics: {sorted(keys)}"


def test_payload_worst_case_fits_the_radio_frame():
    """Past 61 bytes the radio truncates and the gateway logs a JSON parse failure while the
    node logs a perfect packet. Check the widest possible rendering of every format."""
    for fmt in node_payload_formats():
        rendered = worst_case_payload(fmt)
        assert "%" not in rendered, f"unhandled placeholder in {rendered!r}"
        assert len(rendered) <= RF69_MAX_DATA_LEN, (
            f"{len(rendered)} bytes > {RF69_MAX_DATA_LEN}: {rendered}")


def test_gateway_reads_every_key_the_node_sends():
    """A key the node sends and the gateway never looks up is a field that costs radio bytes
    and reaches nobody."""
    gateway = GATEWAY_H.read_text(encoding="utf-8")
    for fmt in node_payload_formats():
        for key in payload_keys(fmt):
            assert f'root["{key}"]' in gateway, f"gateway never reads payload key {key!r}"


def test_gateway_still_accepts_the_previous_payload_keys():
    """The gateway is flashed over WiFi and the node over the radio, so for a while one side
    runs the old format. The gateway has to decode both or the swap-over blanks the creek."""
    gateway = GATEWAY_H.read_text(encoding="utf-8")
    for key in ("distance_mm", "battery_mv", "fast", "diag"):
        assert f'root["{key}"]' in gateway, f"gateway dropped the legacy payload key {key!r}"


def test_gateway_publishes_the_node_diagnostic_entities():
    names = set(gateway_entity_ids())
    for required in ("Creek Node Reset Cause", "Creek Node Cycle",
                     "Creek Node Radio Init Failures"):
        assert required in names, f"gateway does not publish {required!r}: {sorted(names)}"
    ids = gateway_entity_ids()
    assert ids["Creek Node Reset Cause"].startswith("text_sensor."), (
        "reset cause must be a text_sensor so HA shows the cause by name")
    py = GATEWAY_PY.read_text(encoding="utf-8")
    for conf in ("reset_cause", "cycle", "radio_init_failures"):
        assert f'"{conf}"' in py, f"component schema has no {conf!r} option"


def _node_define(src: str, name: str) -> float:
    m = re.search(rf"#define\s+{name}\s+([\d.]+)", src)
    assert m, f"could not find {name} in the node firmware"
    return float(m.group(1))


def test_fast_mode_trigger_cannot_be_tripped_by_sensor_jitter():
    """9/27-9/29 the node spent ~90 % of its time in 5 s fast mode on a quiet creek: a 1 mm
    jitter over 6 s read as 10 mm/min. The trigger must ask for a drop no single-sample
    jitter can produce (the SEN0676 is +/-5 mm), measured against a reading minutes old."""
    src = NODE_SRC.read_text(encoding="utf-8")
    assert _node_define(src, "RISE_MIN_DROP_MM") >= 5, "trigger drop is inside single-sample jitter"
    assert _node_define(src, "RISE_LOOKBACK_MIN_S") >= 240, "lookback shorter than four minutes"


def test_fast_mode_still_engages_before_a_warning_is_plausible():
    """The node must be sampling fast before the add-on's Warning rate can trip, so the crest
    is sampled at 5 s. The implied trigger rate is the minimum drop over the *longest* lookback
    the node accepts."""
    src = NODE_SRC.read_text(encoding="utf-8")
    tiers = (ROOT / "rate_of_rise" / "app" / "tiers.py").read_text(encoding="utf-8")
    warning_in_min = float(
        re.search(r"WARNING_RATE_OF_RISE_IN_MIN\s*=\s*([\d.]+)", tiers).group(1))
    node_mm_min = (_node_define(src, "RISE_MIN_DROP_MM") * 60.0
                   / _node_define(src, "RISE_LOOKBACK_MAX_S"))
    assert node_mm_min <= warning_in_min * 25.4, (
        f"node fast-mode trigger {node_mm_min:.2f} mm/min is above the add-on Warning "
        f"{warning_in_min * 25.4:.2f} mm/min; the crest would be sampled at 60 s")


def _function_body(src: str, signature: str) -> str:
    body = src[src.index(signature):]
    return body[:body.index("\n}\n") + 3]


def test_watchdog_is_clocked_from_the_internal_oscillator():
    """The #43 watchdog ran from GCLK2, the RTC's own crystal generator. A stalled crystal
    then stopped the wake alarm and the watchdog together. The WDT has to run from OSCULP32K,
    which cannot stop, on a generator the RTC does not use."""
    body = _function_body(NODE_SRC.read_text(encoding="utf-8"), "static void wdtEnable()")
    assert "GCLK_GENCTRL_SRC_OSCULP32K" in body, "watchdog generator is not sourced from OSCULP32K"
    assert "GCLK_CLKCTRL_GEN_GCLK2" not in body, "watchdog still shares the RTC's GCLK2"


def test_watchdog_stays_armed_through_standby():
    """A node that never wakes is the failure that needed catching. sleepSeconds() must not
    stand the watchdog down; it naps in slices shorter than the WDT period and feeds it."""
    src = NODE_SRC.read_text(encoding="utf-8")
    body = _function_body(src, "static void sleepSeconds(")
    assert "wdtDisable()" not in body, "sleepSeconds() disarms the watchdog before standby"
    assert "wdtFeed()" in body, "sleepSeconds() never feeds the watchdog between naps"
    assert _node_define(src, "SLEEP_NAP_MAX_S") < 16, (
        "a nap longer than the 16 s watchdog period would reset the node")


def test_standby_entry_disables_systick():
    """ArduinoLowPower's guard for the SAMD21 'sporadically never wakes from standby' lockup:
    SysTick's interrupt is masked across the WFI and restored after."""
    src = NODE_SRC.read_text(encoding="utf-8")
    assert "SysTick->CTRL &= ~SysTick_CTRL_TICKINT_Msk" in src, "SysTick not masked before WFI"
    assert "SysTick->CTRL |= SysTick_CTRL_TICKINT_Msk" in src, "SysTick not restored after WFI"
    assert "LowPower.standby()" not in src, (
        "LowPower.standby() has no SysTick guard; use the local wrapper")


def test_radio_init_retries_before_skipping_a_transmit():
    """The leading theory for the silent nights is the RFM69 failing its 50 ms ModeReady
    check after the per-wake reset pulse. One attempt per wake turns a slow radio into a
    mute node; a few attempts with a longer settle should not."""
    src = NODE_SRC.read_text(encoding="utf-8")
    assert _node_define(src, "RADIO_INIT_ATTEMPTS") >= 2


def test_battery_is_read_before_the_radar_rail_comes_up():
    """Since the 2026-10-04 rework one cable down the pole arm carries the radar boost and the
    Moteino together, so the Moteino's VIN sits below the charger's output by the cable's drop
    at whatever current is flowing. Read with the radar powered (~60 mA) that was ~0.2 V, which
    hid the charger's 4.4 V daytime rail from the pack-health check. Read before the rail comes
    up, only the Moteino's own ~10 mA flows and the error is a few hundredths of a volt."""
    src = NODE_SRC.read_text(encoding="utf-8")
    loop = src[src.index("void loop() {"):]
    battery = loop.index("readBatteryMv()")
    radar = loop.index("readRadarDistance()")
    assert battery < radar, "loop() reads the battery after powering the radar rail"



# ─── Gateway radio self-recovery (2026-12-20) ────────────────────────────────────────────
# On 2026-12-18 the gateway stayed online but heard nothing for 3.7 h while the node kept
# transmitting, and only a gateway restart brought the radio back. The gateway now resets its
# own radio after a silence.

V2_GATEWAY_BASE = ROOT / "firmware" / "esp32s3_feather_gateway" / "gateway.base.yaml"


def _method_body(src: str, signature: str) -> str:
    start = src.index(signature)
    depth = 0
    for i in range(src.index("{", start), len(src)):
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
    raise AssertionError(f"unbalanced braces after {signature!r}")


def test_gateway_resets_its_radio_after_a_silence():
    gateway = GATEWAY_H.read_text(encoding="utf-8")
    loop = _method_body(gateway, "void loop() override")
    assert "recover_radio_()" in loop, "loop() never tries to recover a deaf radio"
    assert "radio_recovery_timeout_ms_" in loop, "recovery is not tied to the silence timeout"
    recover = _method_body(gateway, "void recover_radio_()")
    assert "start_radio_()" in recover, "recovery does not restart the radio"
    assert "detachInterrupt(" in recover, "recovery re-attaches the interrupt without detaching"
    assert "mark_failed" not in recover, "a failed recovery must retry later, not give up"
    start = _method_body(gateway, "RadioStart start_radio_()")
    assert "reset_pin_" in start and "initialize(" in start and "encrypt(" in start, (
        "start_radio_() must pulse reset, initialize and restore encryption")


def test_the_first_packet_after_a_radio_recovery_says_how_long_it_took():
    """Seconds after a reset means the gateway was deaf; hours means the node was down. The
    recovery counter alone cannot tell those apart."""
    gateway = GATEWAY_H.read_text(encoding="utf-8")
    recover = _method_body(gateway, "void recover_radio_()")
    assert "recovered_since_packet_ = true" in recover
    assert "status_set_warning()" in recover, "a radio that will not restart is not shown"
    assert "Node heard again" in gateway and "recovered_since_packet_ = false" in gateway


def test_radio_recovery_never_runs_during_an_ota():
    """The fetch, the armed window and the transfer all need the radio exactly as it is."""
    loop = _method_body(GATEWAY_H.read_text(encoding="utf-8"), "void loop() override")
    guard = loop[loop.rindex("if", 0, loop.index("this->recover_radio_()")):]
    for flag in ("ota_fetching_", "ota_armed_", "ota_active_"):
        assert f"!this->{flag}" in guard, f"recovery can fire while {flag} is set"


def test_radio_recovery_is_configurable_and_counted():
    py = GATEWAY_PY.read_text(encoding="utf-8")
    assert '"radio_recovery_timeout"' in py and '"radio_recoveries"' in py
    assert re.search(r'CONF_RADIO_RECOVERY_TIMEOUT, default="10min"', py), (
        "the recovery timeout should default to 10 min")
    ids = gateway_entity_ids()
    assert ids.get("Radio Recoveries") == "sensor.creek_gateway_radio_recoveries", ids
    assert "radio_recoveries:" in V2_GATEWAY_BASE.read_text(encoding="utf-8"), (
        "the v2 gateway shares the component and should publish the count too")


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("PASS", t.__name__)
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    main()
