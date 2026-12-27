"""Plain-assert tests for option loading.
Run: python rate_of_rise/tests/test_config.py"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Config, _num, _optional  # noqa: E402

# Optional options that arrive as environment variables through `bashio::config`, paired
# with the Config attribute each lands in. Every one of these enables a source when it is
# non-empty, which is what makes bashio's "null" dangerous rather than merely untidy.
OPTIONAL_ENV = {
    "GOOGLE_FLOODS_API_KEY": "google_floods_api_key",
    "WU_API_KEY": "wu_api_key",
    "NWM_REACH_ID": "nwm_reach_id",
}


def load_with(**env):
    """Config.load() with `env` applied over the real environment, then restored."""
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update({k: v for k, v in env.items() if v is not None})
    for k, v in env.items():
        if v is None:
            os.environ.pop(k, None)
    try:
        return Config.load()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_bashio_renders_an_unset_optional_as_the_string_null():
    """The whole point. bashio does not give back an empty string for an option the
    operator never filled in -- it gives back "null", which is truthy, so an unset
    option reads as configured and enables a source that then fails every single poll
    against a bogus key. 0.21.0 shipped the Google Floods source that way."""
    assert _optional("null") == ""
    assert _optional(" null ") == ""


def test_a_real_value_survives_untouched():
    assert _optional("  AIzaSyExample  ") == "AIzaSyExample"
    assert _optional("01534000") == "01534000"


def test_absent_and_empty_are_empty():
    assert _optional(None) == ""
    assert _optional("") == ""
    assert _optional("   ") == ""


def test_a_value_merely_containing_null_is_not_treated_as_unset():
    """Only the exact sentinel. An API key is opaque and could legitimately contain
    these characters; blanking it would disable a correctly configured source."""
    assert _optional("nullify-me-123") == "nullify-me-123"
    assert _optional("NULL") == "NULL"


def test_every_optional_option_is_normalized_on_the_way_into_config():
    """The guard has to sit on the loader, not on each use site. It used to live in
    sources/__init__.py for nwm_reach_id alone, so the next optional added -- the Google
    Floods key -- simply did not get it."""
    for env_name, attr in OPTIONAL_ENV.items():
        cfg = load_with(**{env_name: "null"})
        assert getattr(cfg, attr) == "", f"{env_name} -> {attr}"


def test_a_configured_optional_still_arrives():
    cfg = load_with(GOOGLE_FLOODS_API_KEY="a-real-key", NWM_REACH_ID="01534000")
    assert cfg.google_floods_api_key == "a-real-key"
    assert cfg.nwm_reach_id == "01534000"


def test_a_new_numeric_option_missing_from_an_old_install_uses_its_default():
    """An option added in a newer version renders as "null" through bashio until
    Supervisor merges defaults in; float("null") would stop the service at startup."""
    assert _num({"X": "null"}, "X", 10.0) == 10.0
    assert _num({}, "X", 2.0) == 2.0
    assert _num({"X": "  "}, "X", 2.0) == 2.0
    assert _num({"X": "abc"}, "X", 2.0) == 2.0
    assert _num({"X": "12.5"}, "X", 2.0) == 12.5


def test_ponding_threshold_arrives_and_defaults():
    assert load_with(PONDING_SATURATION_PCT="82").ponding_saturation_pct == 82.0
    assert load_with(PONDING_SATURATION_PCT="null").ponding_saturation_pct == 78.0


def test_the_new_gauge_options_arrive():
    cfg = load_with(RATE_OF_RISE_WINDOW_MINUTES="15", MAX_STAGE_RISE_IN_MIN="3.5")
    assert cfg.rate_of_rise_window_minutes == 15.0
    assert cfg.max_stage_rise_in_min == 3.5
    cfg = load_with(RATE_OF_RISE_WINDOW_MINUTES="null", MAX_STAGE_RISE_IN_MIN=None)
    assert cfg.rate_of_rise_window_minutes == 10.0
    assert cfg.max_stage_rise_in_min == 2.0


def test_ml_does_not_drive_alerts_unless_asked():
    assert Config().ml_drives_alerts is False
    assert Config.load().ml_drives_alerts is False


def _load_with(opts: dict):
    import json
    import tempfile
    from pathlib import Path
    from app import config as config_mod
    d = Path(tempfile.mkdtemp())
    (d / "options.json").write_text(json.dumps(opts), encoding="utf-8")
    old = config_mod._OPTIONS_JSON
    config_mod._OPTIONS_JSON = d / "options.json"
    try:
        return config_mod.Config.load()
    finally:
        config_mod._OPTIONS_JSON = old


def test_backfill_options_default_off():
    cfg = _load_with({})
    assert cfg.gateway_store_url == ""
    assert cfg.gateway_store_token == ""
    assert cfg.backfill_entity_map == ""
    assert cfg.backfill_shadow_map == ""
    assert cfg.ha_ws_url == "ws://supervisor/core/websocket"


def test_backfill_options_are_read_and_trimmed():
    cfg = _load_with({"gateway_store_url": " http://192.168.30.21/ ",
                      "gateway_store_token": "abc", "backfill_entity_map": '{"node": {}}',
                      "backfill_shadow_map": None})
    assert cfg.gateway_store_url == "http://192.168.30.21/"
    assert cfg.gateway_store_token == "abc"
    assert cfg.backfill_entity_map == '{"node": {}}'
    assert cfg.backfill_shadow_map == ""


def test_every_option_has_a_label_and_help_text():
    """The Configuration tab shows `translations/en.yaml`; an option missing from it shows
    as its raw key (`rate_of_rise_confirm_samples`), which is what every option did until
    0.28.8."""
    import yaml
    root = Path(__file__).resolve().parents[1]
    schema = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))["schema"]
    labels = yaml.safe_load(
        (root / "translations" / "en.yaml").read_text(encoding="utf-8"))["configuration"]
    assert sorted(labels) == sorted(schema), (
        f"unlabelled: {sorted(set(schema) - set(labels))}, "
        f"stale: {sorted(set(labels) - set(schema))}")
    for key, entry in labels.items():
        assert entry.get("name") and entry.get("description"), key
        assert "_" not in entry["name"], f"{key}: the label is still a raw option name"


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("PASS", t.__name__)
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    main()
