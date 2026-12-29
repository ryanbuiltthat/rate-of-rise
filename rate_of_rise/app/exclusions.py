"""Time ranges left out of training (the `training_exclusions` option).

For stretches when the gauge was reporting but its readings meant nothing, which no check
on the numbers can recognise. The case it was written for: on 2026-12-28 the creek rose to
the radar itself. The link stayed up and the readings were ordinary-looking numbers, first
pinned at the range ceiling and then scattered between 0 and 7 in of distance.

Whole rows are dropped, not just their stage. The flood model labels a row with no usable
stage ahead of it "no danger", so blanking the stage alone would teach it that the worst
hours of a flood were safe. The dataset on disk is never changed: take a range out of the
option and the next retrain uses those rows again.
"""
from __future__ import annotations

import logging
from datetime import datetime

import numpy as np

log = logging.getLogger("app.exclusions")


def _stamp(text: str) -> float:
    when = datetime.fromisoformat(text.strip())
    if when.tzinfo is None:
        raise ValueError("time has no UTC offset")
    return when.timestamp()


def parse(entries) -> list[tuple[float, float]]:
    """[(start_ts, end_ts)] from "start/end" strings; a blank end means "still going".

    Times are ISO 8601 with an explicit offset or Z. An entry that cannot be read is
    skipped with an error in the log rather than stopping the service: alerting matters
    more than training.
    """
    out = []
    for raw in entries or []:
        text = str(raw or "").strip()
        if not text:
            continue
        start, _, end = text.partition("/")
        try:
            lo = _stamp(start)
            hi = _stamp(end) if end.strip() else float("inf")
            if hi <= lo:
                raise ValueError("end is not after start")
        except ValueError as exc:
            log.error("training_exclusions entry %r ignored, its rows WILL be trained on: "
                      "%s (expected start/end, e.g. 2026-12-29T01:00:00Z/"
                      "2026-12-29T09:00:00Z)", text, exc)
            continue
        out.append((lo, hi))
    return out


def drop_excluded(df, windows):
    """`df` without the rows whose `ts` falls in any window (both ends included)."""
    if df is None or not windows or "ts" not in df or not len(df):
        return df
    ts = df["ts"].to_numpy(dtype=float)
    out = np.zeros(len(ts), dtype=bool)
    for lo, hi in windows:
        out |= (ts >= lo) & (ts <= hi)
    if out.any():
        log.info("training_exclusions: %d of %d rows left out", int(out.sum()), len(df))
    return df[~out].reset_index(drop=True)
