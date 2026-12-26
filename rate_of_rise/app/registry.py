"""Model registry — the source of truth for which artifact is active.

Wraps `/data/models/registry.json`. Holds the **active** model, an optional
**candidate** produced by the most recent retrain, and a **history** of retired
actives so a promotion can be rolled back. Pointer/metric bookkeeping lives here;
loading the artifact a version names is `model.py`'s job (xgboost JSON plus a
`.meta.json` sidecar — see `train.py` on why not a pickle). Keeping the two
separate means promote/rollback are testable without a broker, HA, or a trained
model.

"No ML model" is a first-class state here, not the absence of one: `active: null`
means `model.py` answers with its threshold estimate, and a history entry whose
version is null restores exactly that. Without it the *first* promotion — the one
with the least evidence behind it — would be the only one that could never be
undone, which is precisely backwards.

Schema (registry.json):
    {
      "active":    {"version", "metrics", "promoted_at"} | null,
      "candidate": {"version", "metrics", "created_at"}   | null,
      "history":   [ {"version", "metrics", "promoted_at", "retired_at"}, ... ],
      "event_count": int,
      "updated_at": iso8601
    }

A history entry's "version" is null for the threshold estimate; `snapshot()`
renders it as THRESHOLD_LABEL so the dashboard shows a word rather than a blank.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

log = logging.getLogger("app.registry")


def _now() -> str:
    # tz-aware to match the service's timestamp convention (see __main__._now_iso).
    return datetime.now().astimezone().isoformat(timespec="seconds")


class RegistryError(RuntimeError):
    """Raised when a promote/rollback is requested but the state doesn't allow it."""


# How `snapshot()` renders the "no ML model" state in the history list.
THRESHOLD_LABEL = "threshold"

# The metric that marks a candidate as having actually been scored. `train._skill_metrics`
# emits roc_auc (with hit rate and false-alarm rate) only when the held-out split had both
# classes in it; when it came back empty or single-class — the normal outcome on a short
# record, since flood positives are rare — it emits a `note` explaining that and nothing
# else. So "roc_auc is present" is exactly "a held-out split could tell us whether this
# model is any good".
#
# Checked by key rather than by importing train: registry.py stays free of xgboost and
# sklearn, so promote/rollback remain testable without them.
VALIDATION_METRIC = "roc_auc"


def is_validated(metrics: dict | None) -> bool:
    """Whether a candidate's metrics show it was scored against a held-out split *and*
    caught something there.

    An AUC alone is not enough. gbm-20260924T030456Z had roc_auc 0.608 and hit_rate 0.0 —
    it missed all 49 held-out positives — and "roc_auc is present" called that validated,
    so the dashboard said so while the model was driving Tier 3/4. A model that flags none
    of the rises it is tested on has been scored, and failed.
    """
    if not metrics or metrics.get(VALIDATION_METRIC) is None:
        return False
    return (metrics.get("hit_rate") or 0.0) > 0.0


# "Ready to promote" bars. Raised in 0.28.8 from the starting values of 0.24.1 (AUC 0.60,
# hit rate 20 %, false alarms 80 %), which were set low on purpose until the record held
# real storms. It now holds four that passed 2 ft, and on 2026-12-26 a candidate read
# "ready" on "caught 49 %, 4 % false alarms", two row counts that say little about whether
# it warns ahead of a rise. So the bars are higher, and two of them are counted by rise
# (train._rise_metrics) rather than by 5-minute row.
#
# An ML probability can still only *add* tiers (tiers.compute_tier takes the max over every
# rule, and stage/rate/rain/NWS rules run regardless), so a weak promoted model costs false
# alarms, not missed floods. Promotion stays a button press whatever this says.
READY_MIN_TEST_POSITIVES = 3   # below this a hit rate is one or two coin flips
READY_MIN_ROC_AUC = 0.80       # ranks rises above calm rows well, not just better than chance
READY_MIN_HIT_RATE = 0.35      # flags at least a third of the held-out positive rows
READY_MAX_FALSE_ALARM_RATE = 0.30  # at least 7 in 10 of its flagged rows were real
READY_MIN_TEST_RISES = 2       # one storm in the test window is an anecdote
READY_MIN_RISES_WARNED = 0.5   # flagged at least half the rises before the creek got there
# Not a bar, a caution: every model so far has put 88-89 % of its split gain on the 6 h rain
# forecast, and on 2026-12-14 one forecast update took the active model from 100 % to 0 in
# five minutes with the creek still rising. Blocking on it would block every candidate.
CAUTION_TOP_INPUT_SHARE = 0.75

# Plain names for the inputs a model most often leans on, for the dashboard.
_INPUT_NAMES = {
    "qpf_6h_in": "the 6-hour rain forecast",
    "qpf_24h_in": "the 24-hour rain forecast",
    "rain_1h_in": "rain in the last hour",
    "rain_3h_in": "rain in the last 3 hours",
    "rain_6h_in": "rain in the last 6 hours",
    "rain_24h_in": "rain in the last 24 hours",
    "upstream_rain_24h_in": "upstream rain in the last 24 hours",
    "api_index_in": "how wet the ground already is",
    "stage_ft": "the creek's current height",
    "stage_change_1h_in": "how much the creek rose in the last hour",
    "stage_above_6h_low_in": "how far the creek is above its 6-hour low",
    "rate_of_rise_in_min": "how fast the creek is rising",
    "radar_cells_tracked": "storm cells on radar",
}


def _top_input(m: dict) -> tuple[str | None, float | None]:
    """(name, share 0-1) of the input the model leans on most. Candidates trained before
    0.28.8 carry only the "name 88%" strings, so those are parsed."""
    if m.get("top_input") and m.get("top_input_share") is not None:
        return str(m["top_input"]), float(m["top_input_share"])
    top = m.get("top_inputs") or []
    try:
        name, pct = str(top[0]).rsplit(" ", 1)
        return name, float(pct.rstrip("%")) / 100.0
    except (IndexError, ValueError):
        return None, None


def _duration(minutes: float) -> str:
    minutes = int(round(minutes))
    hours, rest = divmod(minutes, 60)
    if not hours:
        return f"{rest} min"
    return f"{hours} h {rest:02d} min" if rest else f"{hours} h"


def readiness_checks(metrics: dict | None) -> list[dict]:
    """Every check a candidate is put through, in the order the dashboard shows them.

    Each is {"ok": True | False | None, "reason": str, "plain": str}: `ok` None is a caution
    that does not hold the candidate back, `reason` is the short technical form (what
    `promotion_readiness` returns and the phone push carries) and `plain` says the same
    thing for someone who has never heard of a held-out split.
    """
    m = metrics or {}
    if m.get(VALIDATION_METRIC) is None:
        note = m.get("note") or "no held-out metrics"
        return [{"ok": False, "reason": f"not scored: {note}",
                 "plain": ("It could not be tested. The newest part of the record, which is "
                           "kept back to test on, had no creek rise in it to test against "
                           "(or only rises). The next storm fixes that.")}]
    checks = []

    def add(ok, reason, plain):
        checks.append({"ok": ok, "reason": reason, "plain": plain})

    positives = int(m.get("test_positives") or 0)
    auc = float(m[VALIDATION_METRIC])
    hit = float(m.get("hit_rate") or 0.0)
    fa = m.get("false_alarm_rate")
    rises = m.get("rises")

    add(positives >= READY_MIN_TEST_POSITIVES,
        f"only {positives} held-out positive(s); need {READY_MIN_TEST_POSITIVES}",
        f"Enough to test on: {positives} five-minute readings taken in the 3 hours before "
        f"the creek reached Warning level (at least {READY_MIN_TEST_POSITIVES} needed).")
    if rises is not None:
        rises, warned = int(rises), int(m.get("rises_warned") or 0)
        add(rises >= READY_MIN_TEST_RISES,
            f"only {rises} rise(s) in the held-out window; need {READY_MIN_TEST_RISES}",
            f"Tested on {rises} real rise{'s' if rises != 1 else ''} it had never seen "
            f"(at least {READY_MIN_TEST_RISES} needed).")
        if rises:
            lead = m.get("rise_lead_minutes")
            how_early = f", typically {_duration(lead)} ahead" if lead is not None else ""
            add(warned >= READY_MIN_RISES_WARNED * rises,
                f"warned ahead of {warned} of {rises} rises; "
                f"need {READY_MIN_RISES_WARNED:.0%}",
                f"It spoke up before the creek reached Warning level on {warned} of those "
                f"{rises} rises{how_early} (at least half needed).")
    add(hit >= READY_MIN_HIT_RATE,
        f"caught {hit:.0%} of {positives} held-out positives; need {READY_MIN_HIT_RATE:.0%}",
        f"While a rise was on its way, it was saying so {hit:.0%} of the time "
        f"(at least {READY_MIN_HIT_RATE:.0%} needed).")
    if fa is None:
        add(False, f"false-alarm rate undefined > {READY_MAX_FALSE_ALARM_RATE:.0%}",
            "It never raised the alarm at all during the test, so there is nothing to "
            "judge its alarms by.")
    else:
        fa = float(fa)
        stray = m.get("false_alarms")
        stray_txt = ("" if stray is None else
                     f" {int(stray)} separate alarm{'s' if int(stray) != 1 else ''} came "
                     f"with no rise near {'them' if int(stray) != 1 else 'it'}.")
        add(fa <= READY_MAX_FALSE_ALARM_RATE,
            f"false-alarm rate {fa:.0%} > {READY_MAX_FALSE_ALARM_RATE:.0%}",
            f"When it raised the alarm it was right {1 - fa:.0%} of the time "
            f"(at least {1 - READY_MAX_FALSE_ALARM_RATE:.0%} needed).{stray_txt}")
    add(auc >= READY_MIN_ROC_AUC,
        f"AUC {auc:.2f} < {READY_MIN_ROC_AUC:.2f}",
        f"It tells risky moments from calm ones: {auc:.2f} on a scale where 0.50 is a coin "
        f"flip and 1.00 is perfect (at least {READY_MIN_ROC_AUC:.2f} needed).")

    active = m.get("active_same_test")
    if isinstance(active, dict):
        worse = _worse_than_active(m)
        if "rises_warned" in active and rises:
            theirs = (f"The model in use now warned ahead of {int(active['rises_warned'])} "
                      f"of the same {rises} rises.")
        else:
            theirs = (f"The model in use now caught {float(active.get('hit_rate') or 0):.0%} "
                      f"on the same readings.")
        add(not worse, worse or "not worse than active",
            ("It does worse than the model in use now on the same storms: it catches less "
             "and false-alarms more. " if worse else
             "It is not behind the model in use now on the same storms. ") + theirs)

    name, share = _top_input(m)
    if name and share is not None and share >= CAUTION_TOP_INPUT_SHARE:
        add(None, f"leans {share:.0%} on {name}",
            f"Caution, not a fail: {share:.0%} of its decisions hang on one thing, "
            f"{_INPUT_NAMES.get(name, name)}. If that one reading is wrong or changes "
            f"suddenly, the model swings with it.")
    return checks


def promotion_readiness(metrics: dict | None) -> tuple[bool, str]:
    """(ready, reason) for a candidate's metrics against the READY_* bars above: the first
    check that failed, or a one-line summary when none did."""
    m = metrics or {}
    checks = readiness_checks(m)
    failed = [c for c in checks if c["ok"] is False]
    if m.get(VALIDATION_METRIC) is None:
        return False, failed[0]["reason"]
    positives = int(m.get("test_positives") or 0)
    summary = (f"caught {float(m.get('hit_rate') or 0.0):.0%} of {positives} held-out "
               f"positives, {float(m.get('false_alarm_rate') or 0.0):.0%} false alarms, "
               f"AUC {float(m[VALIDATION_METRIC]):.2f}")
    if m.get("rises") is not None:
        summary = (f"warned ahead of {int(m.get('rises_warned') or 0)} of "
                   f"{int(m['rises'])} rises, {summary}")
    if not failed:
        return True, summary
    reason = failed[0]["reason"]
    # Being behind the active model is read against the candidate's own numbers.
    return False, f"{summary}; {reason}" if reason.startswith("worse than active") else reason


def plain_checks(metrics: dict | None) -> list[str]:
    """`readiness_checks` as ready-to-show lines for the dashboard."""
    mark = {True: "✅", False: "❌", None: "⚠️"}
    return [f"{mark[c['ok']]} {c['plain']}" for c in readiness_checks(metrics)]


def _worse_than_active(m: dict) -> str | None:
    """Why the candidate is worse than the active model on the same held-out rows, or None.

    Clearing the bars above says a candidate is usable, not that it beats what is already
    driving alerts. gbm-20261220T080130Z cleared them (30 % caught, 27 % false alarms)
    while the active model had caught 55 % with 10 % false alarms on the same storms. Only
    a candidate that catches less *and* false-alarms more, at both the Warning and the Watch
    cut-offs, is held back here: a trade between the two is a judgement for the operator,
    and the comparison is in the metrics for them to make it.
    """
    active = m.get("active_same_test")
    if not isinstance(active, dict):
        return None

    def worse_at(prefix: str) -> bool:
        hit, a_hit = m.get(f"{prefix}hit_rate"), active.get(f"{prefix}hit_rate")
        fa, a_fa = m.get(f"{prefix}false_alarm_rate"), active.get(f"{prefix}false_alarm_rate")
        if hit is None or a_hit is None or fa is None or a_fa is None:
            return False
        return float(hit) < float(a_hit) and float(fa) > float(a_fa)

    if not (worse_at("") and worse_at("watch_")):
        return None
    return (f"worse than active {active.get('version')} on the same rows "
            f"(it caught {float(active['hit_rate']):.0%} with "
            f"{float(active['false_alarm_rate']):.0%} false alarms)")


def _validation_caveat(metrics: dict) -> str:
    """Why a model is not validated, in words the operator can act on."""
    if metrics.get(VALIDATION_METRIC) is None:
        return metrics.get("note") or f"no {VALIDATION_METRIC} in its metrics"
    return (f"it caught none of the {metrics.get('test_positives', '?')} held-out "
            f"positives it was tested on (hit rate 0)")


class ModelRegistry:
    def __init__(self, data_dir: Path):
        self._path = data_dir / "models" / "registry.json"
        self._data = self._load()

    # --- persistence -----------------------------------------------------
    def _load(self) -> dict:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = {}
        except (ValueError, OSError) as exc:  # corrupt/unreadable — start clean, don't crash
            log.warning("registry.json unreadable (%s); starting empty", exc)
            raw = {}
        return {
            "active": raw.get("active"),
            "candidate": raw.get("candidate"),
            "history": list(raw.get("history", [])),
            "event_count": int(raw.get("event_count", 0)),
            "updated_at": raw.get("updated_at"),
        }

    def _save(self) -> None:
        self._data["updated_at"] = _now()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        log.debug("registry saved: %s", self.snapshot())

    # --- reads -----------------------------------------------------------
    @property
    def event_count(self) -> int:
        return int(self._data.get("event_count", 0))

    @property
    def active_version(self) -> str | None:
        active = self._data.get("active")
        return active.get("version") if active else None

    @property
    def candidate_version(self) -> str | None:
        candidate = self._data.get("candidate")
        return candidate.get("version") if candidate else None

    @property
    def candidate_validated(self) -> bool:
        """Whether the candidate was scored on a held-out split and caught something."""
        candidate = self._data.get("candidate")
        return bool(candidate) and is_validated(candidate.get("metrics"))

    def snapshot(self) -> dict:
        """Compact, JSON-serializable view for the `creek/status/registry` topic."""
        active = self._data.get("active") or {}
        candidate = self._data.get("candidate") or {}
        if candidate:
            ready, ready_reason = promotion_readiness(candidate.get("metrics"))
        else:
            ready, ready_reason = False, "no candidate"
        return {
            "active_version": active.get("version"),
            "active_metrics": active.get("metrics", {}),
            "candidate_version": candidate.get("version"),
            "candidate_metrics": candidate.get("metrics", {}),
            "history": [h.get("version") or THRESHOLD_LABEL
                        for h in self._data.get("history", [])],
            "event_count": self.event_count,
            # Published as an attribute of the Active Model sensor, so "this model was
            # never scored" stays on the dashboard for as long as it is active. The
            # command result that said so at promote time scrolls away; the model does
            # not. True with nothing active — the threshold estimate makes no claim a
            # held-out split could check, so flagging it would be noise.
            "active_validated": not self.warning(),
            "candidate_ready": ready,
            "candidate_ready_reason": ready_reason,
            # The same verdict check by check, in plain words, for the Model review card.
            "candidate_checks": plain_checks(candidate.get("metrics")) if candidate else [],
        }

    # --- writes ----------------------------------------------------------
    def set_event_count(self, n: int) -> None:
        self._data["event_count"] = int(n)
        self._save()

    def set_candidate(self, version: str, metrics: dict | None = None) -> None:
        """Record the output of a retrain as the promotable candidate."""
        self._data["candidate"] = {
            "version": version,
            "metrics": metrics or {},
            "created_at": _now(),
        }
        self._save()

    def promote(self) -> str:
        """Make the candidate the active model.

        The outgoing state is always pushed to the front of `history` — including the
        "no ML model" state, recorded as a null version — so every promotion has
        somewhere to roll back to. Returns the newly-active version.

        Promoting an unvalidated candidate warns rather than refuses. The warning is
        worth making loud: a promoted model's probability alone raises Tier 3 at
        WARNING_PROBABILITY and Tier 4 at EMERGENCY_PROBABILITY (`tiers.py`), so a model
        whose held-out split could not score it is driving the alarm on nobody's say-so.
        That is not hypothetical — the first candidate this add-on produced scored
        `test_positives: 0` on 19 test rows and raised a Warning on the next inference.
        But refusing would put the operator's own judgement behind a gate they cannot
        open, so the call stays theirs; `warning()` carries the caveat, and
        `snapshot()["active_validated"]` keeps it visible for as long as the model is
        active rather than only at the moment of the press.
        """
        candidate = self._data.get("candidate")
        if not candidate:
            raise RegistryError("no candidate to promote")
        metrics = candidate.get("metrics", {})

        # dict(... or {"version": None}) is the whole fix for "no history to roll back
        # to": before, an absent active recorded nothing, so the first promotion could
        # never be undone.
        outgoing = dict(self._data.get("active") or {"version": None})
        outgoing["retired_at"] = _now()
        self._data["history"].insert(0, outgoing)
        self._data["active"] = {
            "version": candidate["version"],
            "metrics": metrics,
            "promoted_at": _now(),
        }
        self._data["candidate"] = None
        self._save()
        version = self._data["active"]["version"]
        caveat = self.warning()
        if caveat:
            log.warning("Promoted %s to active — %s", version, caveat)
        else:
            log.info("Promoted %s to active", version)
        return version

    def warning(self) -> str | None:
        """What is worth telling the operator about the active model, or None.

        Only one caveat today: the active model was never scored. Phrased as a whole
        sentence because it is published verbatim — a command result the operator reads
        once, and a sensor attribute they can read at any time afterwards.
        """
        active = self._data.get("active")
        if not active or is_validated(active.get("metrics")):
            return None
        note = _validation_caveat(active.get("metrics") or {})
        return (f"{active['version']} was never validated ({note}); its probability alone "
                f"can raise Tier 3/4 if ml_drives_alerts is on, so watch the first tiers "
                f"it produces")

    def rollback(self) -> str | None:
        """Undo a promote: restore the previous active, or the threshold estimate.

        The model being demoted is kept as the candidate so it isn't lost and can be
        re-promoted. Returns the restored version, or None when the restored state is
        "no ML model" — `model.py` then answers with its threshold estimate.
        """
        history = self._data.get("history", [])
        active = self._data.get("active")
        if history:
            restored = history.pop(0)
        elif active:
            # A model is active but nothing was recorded behind it — the state every
            # registry written before 0.20.2 is left in by its first promotion, since
            # promote() then recorded an outgoing active only when one already existed.
            # That promotion came from the threshold estimate, so that is where undoing
            # it goes. Without this the operator's only way back is hand-editing
            # registry.json on the HA host, with a model they distrust still driving the
            # alarm in the meantime.
            log.info("No recorded predecessor for %s — rolling back to the threshold "
                     "estimate", active.get("version"))
            restored = {"version": None}
        else:
            raise RegistryError("nothing to roll back: no active model and no history")

        if active:
            demoted = dict(active)
            demoted.pop("promoted_at", None)
            self._data["candidate"] = {
                "version": demoted["version"],
                "metrics": demoted.get("metrics", {}),
                "created_at": _now(),
            }
        version = restored.get("version")
        self._data["active"] = None if version is None else {
            "version": version,
            "metrics": restored.get("metrics", {}),
            "promoted_at": _now(),
        }
        self._save()
        log.info("Rolled back to %s", version or "the threshold estimate")
        return version
