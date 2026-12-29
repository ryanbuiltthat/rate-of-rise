"""Plain-assert tests for training_exclusions.
Run: python rate_of_rise/tests/test_exclusions.py"""
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app.__main__ as service  # noqa: E402
import app.config as config  # noqa: E402
from app.exclusions import drop_excluded, parse  # noqa: E402

START = 1798506464.0    # 2026-12-29T01:07:44Z


def test_a_closed_and_an_open_range():
    assert parse(["2026-12-29T01:07:44Z/2026-12-29T02:07:44Z"]) == [(START, START + 3600)]
    assert parse(["2026-12-28T20:07:44-05:00/"]) == [(START, float("inf"))]
    assert parse(["2026-12-29T01:07:44Z"]) == [(START, float("inf"))]
    assert parse(None) == [] and parse(["", None]) == []


def test_an_unreadable_entry_is_skipped_and_the_rest_kept():
    good = "2026-12-29T01:07:44Z/"
    for bad in ("yesterday/", "2026-12-28T20:07:44/", "2026-12-29T01:07:44Z/2026-12-28T00:00:00Z"):
        assert parse([bad, good]) == [(START, float("inf"))], bad


def test_only_rows_inside_a_range_go():
    df = pd.DataFrame({"ts": [START - 1, START, START + 10, START + 11], "v": [1, 2, 3, 4]})
    kept = drop_excluded(df, [(START, START + 10)])
    assert kept["v"].tolist() == [1, 4] and kept.index.tolist() == [0, 1]
    assert len(df) == 4
    assert drop_excluded(df, [(START, float("inf"))])["v"].tolist() == [1]
    assert drop_excluded(df, []) is df and drop_excluded(None, [(0, 1)]) is None


def test_every_learner_gets_the_filtered_rows():
    """The nightly batch end to end, with each trainer replaced by a recorder."""
    df = pd.DataFrame({"ts": [START - 300, START + 300]})
    dataset = SimpleNamespace(frame=lambda: df, consolidate=lambda: 2)
    seen = {}

    def spy(name, result):
        def f(frame, *a, **k):
            seen[name] = frame["ts"].tolist()
            return result
        return f

    none = SimpleNamespace(version=None, reason="x", metrics={})
    lag = {"lag_minutes": None, "response": None, "correlation": None, "reason": None}
    fakes = {"train_rise": spy("rise", none), "train_crest": spy("crest", none),
             "estimate_lag": spy("lag", lag), "save_lag": lambda *a: None,
             "_publish_model_health": lambda *a: "ml", "_publish_registry": lambda *a: None}
    saved = {k: getattr(service, k) for k in fakes}
    real_train = service.train.train
    for k, v in fakes.items():
        setattr(service, k, v)
    service.train.train = spy("flood", None)
    try:
        cfg = config.Config(training_exclusions=[(START, float("inf"))])
        models = SimpleNamespace(set_reason=lambda *a: None, reload=lambda: None)
        service._nightly_batch(cfg, dataset, SimpleNamespace(publish=lambda *a, **k: None),
                               SimpleNamespace(event_count=lambda: 99),
                               SimpleNamespace(active_version=None), {}, None, models, models)
    finally:
        service.train.train = real_train
        for k, v in saved.items():
            setattr(service, k, v)
    assert seen == {k: [START - 300] for k in ("flood", "rise", "crest", "lag")}, seen


def test_the_shipped_default_covers_the_2026_12_28_submersion():
    options = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))["options"]
    path = Path(tempfile.mkdtemp()) / "options.json"
    path.write_text(json.dumps(options), encoding="utf-8")
    real = config._OPTIONS_JSON
    config._OPTIONS_JSON = path
    try:
        assert config.Config.load().training_exclusions == [(START, float("inf"))]
    finally:
        config._OPTIONS_JSON = real


def main():
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok  ", name)
    print("all exclusion tests passed")


if __name__ == "__main__":
    main()
