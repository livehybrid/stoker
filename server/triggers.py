"""Triggers: fire a small, known set of events at a HEC target, on demand.

A spec describes sustained load and is delivered by a worker fleet. A trigger
is the opposite shape: the handful of events a detection is written to fire on
(a failed-login burst, one unauthorised logon, a recorded attack_data capture),
sent once, now, so somebody testing a detection, giving a demo or running a
pipeline can make the thing happen when they want it to.

**The control plane sends a trigger itself.** That is a deliberate exception to
the rule that it never generates load, and it is why a trigger is capped
(``STOKER_TRIGGER_MAX_EVENTS`` / ``STOKER_TRIGGER_MAX_BYTES``): launching a
fleet for thirty events means waiting for a container to schedule, claim a
lease and pass the release gate, which is the wrong cost for something a
person is waiting on. The control plane already speaks HEC to every target (the
Test connection probe), so a target that probes green can be triggered. Volume
still belongs to a run.

What a trigger can send (``kind``):

* ``replay`` - a rawreplay pack's recorded dataset, played once. This is the
  ``splunk/security_content`` attack_data case: every ``sc-*`` pack works.
* ``rendered`` - an eventgen pack, rendered in-process by the pack preview
  renderer (:func:`server.preview.render_events`), ``count`` events.
* ``inline`` - events pasted into the trigger itself, one per line.

**Timing.** A detection looks at a recent window, and a capture was recorded
years ago, so the capture's timeline is moved: its last event lands now and
every other event keeps its recorded distance from it. ``window_s`` instead
fits the whole capture into that many seconds (0 = one instant), and
``backdate_s`` ends the timeline that long ago, for a scheduled search whose
window stops short of now (``latest=-10m``). The event time travels as the HEC
envelope's ``time``, which the event endpoint treats as authoritative. The
timestamps written inside each event are moved by the same amount
(``rewrite_timestamps``, on by default), so an event opened in Splunk does not
claim to be from the day the capture was recorded; turn it off to send the
events byte-for-byte.

Nothing here logs or returns a HEC token: it is decrypted once per fire and
rides only the ``Authorization`` header.
"""

from __future__ import annotations

import dataclasses
import datetime
import gzip
import hashlib
import json
import logging
import math
import os
import re
import time
import uuid
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import httpx

from . import bundles, catrust, crypto, preview
from . import replaytimestamps as rts
from .config import get_settings
from .models import Pack, Target, Trigger, TriggerFire, utcnow

log = logging.getLogger("stoker.triggers")

KIND_REPLAY = "replay"
KIND_RENDERED = "rendered"
KIND_INLINE = "inline"

STATUS_OK = "ok"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"

# Indexed fields stamped on every event of a fire (unless the trigger opts
# out), so one fire's events can be found exactly: `stoker_fire_id::<id>`.
FIRE_ID_FIELD = "stoker_fire_id"
TRIGGER_NAME_FIELD = "stoker_trigger"

META_KEYS = ("index", "sourcetype", "source", "host")

# One HEC POST carries at most this much serialised envelope text. Well under
# the collector's default max_content_length, and the same size the worker's
# HEC client batches at.
_BATCH_BYTES = 512 * 1024
# Fetched datasets are cached here, under BUNDLE_DIR, so a fire never waits on
# (or fails because of) the dataset's origin once it has been fetched.
_DATASET_CACHE_DIRNAME = "trigger-datasets"
_LINE_SPLIT_RE = re.compile(r"\r\n|\n|\r")
# A recorded span longer than this is worth a note when no window is set: the
# first events land that far back, outside most scheduled search windows.
_LONG_SPAN_S = 3600.0


class TriggerError(Exception):
    """A trigger cannot be planned or fired as configured.

    ``status_code`` is the HTTP status the route answers with and ``code`` a
    stable machine-readable reason, so a pipeline can tell a payload that is
    too large from a pack that cannot be triggered.
    """

    def __init__(self, message, status_code=422, code="trigger_invalid"):
        # type: (str, int, str) -> None
        super().__init__(message)
        self.status_code = status_code
        self.code = code


@dataclasses.dataclass(frozen=True)
class Options:
    """A trigger's timing and delivery knobs, normalised with their defaults."""

    count: int = 1
    window_s: Optional[float] = None
    backdate_s: float = 0.0
    rewrite_timestamps: bool = True
    tag_events: bool = True
    replacements: Tuple[Tuple[str, str], ...] = ()


@dataclasses.dataclass
class TriggerConfig:
    """Everything one fire (or preview) needs, saved or not."""

    name: str
    target: Target
    pack: Optional[Pack] = None
    events_text: Optional[str] = None
    overrides: Dict[str, str] = dataclasses.field(default_factory=dict)
    options: Options = dataclasses.field(default_factory=Options)
    refresh_dataset: bool = False


@dataclasses.dataclass
class Plan:
    """What a fire would send: each event's text and time, and where it goes."""

    kind: str
    events: List[str]
    times: List[float]
    meta: Dict[str, str]
    timestamps_parsed: int
    recorded_span_s: Optional[float]
    source_label: str
    notes: List[str]

    @property
    def earliest_s(self):
        # type: () -> Optional[float]
        return min(self.times) if self.times else None

    @property
    def latest_s(self):
        # type: () -> Optional[float]
        return max(self.times) if self.times else None

    @property
    def bytes_total(self):
        # type: () -> int
        return sum(len(e.encode("utf-8", errors="replace")) for e in self.events)


@dataclasses.dataclass
class SendResult:
    events_sent: int
    bytes_sent: int
    http_status: Optional[int]
    error: Optional[str]


# --------------------------------------------------------------------------- #
# Options
# --------------------------------------------------------------------------- #

def options_from(raw):
    # type: (Optional[Mapping[str, Any]]) -> Options
    """Normalise a stored ``options_json`` (or a request's options) to Options.

    Tolerant on purpose: the stored value was validated when it was written,
    and a field added later must not make an older row unreadable.
    """
    raw = dict(raw or {})
    replacements = []  # type: List[Tuple[str, str]]
    for item in raw.get("replacements") or []:
        if not isinstance(item, Mapping):
            continue
        find = item.get("find")
        if not isinstance(find, str) or find == "":
            continue
        replace = item.get("replace")
        replacements.append((find, replace if isinstance(replace, str) else ""))
    window = raw.get("window_s")
    try:
        window_s = None if window is None else max(0.0, float(window))
    except (TypeError, ValueError):
        window_s = None
    try:
        backdate_s = max(0.0, float(raw.get("backdate_s") or 0.0))
    except (TypeError, ValueError):
        backdate_s = 0.0
    try:
        count = max(1, int(raw.get("count") or 1))
    except (TypeError, ValueError):
        count = 1
    return Options(
        count=count,
        window_s=window_s,
        backdate_s=backdate_s,
        rewrite_timestamps=bool(raw.get("rewrite_timestamps", True)),
        tag_events=bool(raw.get("tag_events", True)),
        replacements=tuple(replacements),
    )


def clean_overrides(raw):
    # type: (Optional[Mapping[str, Any]]) -> Dict[str, str]
    """Keep only the four metadata keys, with blank values dropped."""
    out = {}  # type: Dict[str, str]
    for key in META_KEYS:
        value = (raw or {}).get(key)
        if value is None:
            continue
        value = str(value).strip()
        if value:
            out[key] = value
    return out


def config_for(trigger, target=None, pack=None, body=None):
    # type: (Trigger, Optional[Target], Optional[Pack], Optional[Mapping[str, Any]]) -> TriggerConfig
    """A saved trigger's effective config, with one fire's overrides applied.

    ``body`` is the fire request: any of ``overrides`` (merged over the saved
    ones, key by key), ``count`` / ``window_s`` / ``backdate_s`` /
    ``replacements`` (each replaces the saved value when present) and
    ``refresh_dataset``. Only keys actually present change anything, so an
    empty body fires the trigger exactly as saved.
    """
    body = dict(body or {})
    overrides = clean_overrides(trigger.overrides_json)
    overrides.update(clean_overrides(body.get("overrides")))
    options = dict(trigger.options_json or {})
    for key in ("count", "window_s", "backdate_s", "replacements",
                "rewrite_timestamps", "tag_events"):
        if key in body:
            options[key] = body[key]
    return TriggerConfig(
        name=trigger.name,
        target=target if target is not None else trigger.target,
        pack=pack if pack is not None else trigger.pack,
        events_text=trigger.events_text,
        overrides=overrides,
        options=options_from(options),
        refresh_dataset=bool(body.get("refresh_dataset")),
    )


# --------------------------------------------------------------------------- #
# Timeline
# --------------------------------------------------------------------------- #

def plan_times(recorded, end_s, window_s=None):
    # type: (Sequence[Optional[float]], float, Optional[float]) -> List[float]
    """Place events on a timeline that ends at ``end_s``.

    ``recorded`` is each event's recorded epoch, ``None`` where no timestamp
    was recognised. Three shapes:

    * ``window_s is None`` - keep the recorded gaps. The latest recorded event
      lands at ``end_s`` and every other event keeps its distance from it, so
      a capture that was not in time order is not reordered either.
    * ``window_s == 0`` - every event at ``end_s``.
    * ``window_s > 0`` - the capture is scaled so it spans exactly that many
      seconds. Events with nothing to scale (no timestamps, or all the same
      one) are spread evenly across the window in the order they came.

    An event with no timestamp takes the recorded time of the event before it
    (the first known one, when it leads), so it keeps its place in the
    capture. With no timestamps at all and no window, everything lands at
    ``end_s``: there is no recorded shape to keep.
    """
    n = len(recorded)
    if n == 0:
        return []
    if window_s is not None and window_s <= 0:
        return [end_s] * n
    known = [t for t in recorded if t is not None]
    if not known:
        return _spread_evenly(n, end_s, window_s) if window_s else [end_s] * n

    filled = []  # type: List[float]
    prev = known[0]
    for value in recorded:
        if value is not None:
            prev = value
        filled.append(prev)
    latest = max(filled)
    span = latest - min(filled)
    if window_s is None:
        scale = 1.0
    elif span <= 0:
        return _spread_evenly(n, end_s, window_s)
    else:
        scale = window_s / span
    return [end_s - (latest - t) * scale for t in filled]


def _spread_evenly(n, end_s, window_s):
    # type: (int, float, float) -> List[float]
    if n == 1:
        return [end_s]
    step = window_s / (n - 1)
    return [end_s - step * (n - 1 - i) for i in range(n)]


def recorded_span(recorded):
    # type: (Sequence[Optional[float]]) -> Optional[float]
    """Seconds between the earliest and latest recognised timestamp, or None."""
    known = [t for t in recorded if t is not None]
    if not known:
        return None
    return max(known) - min(known)


# --------------------------------------------------------------------------- #
# Rewriting the timestamps inside an event's text
# --------------------------------------------------------------------------- #

_MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_EPOCH0 = datetime.datetime(1970, 1, 1)
_NS = 10 ** 9


def shift_timestamps(text, delta_s, year=None):
    # type: (str, float, Optional[int]) -> str
    """Move every ISO 8601 and syslog-style timestamp in ``text`` by ``delta_s``.

    Every timestamp moves by the same amount, so the times inside one event
    stay consistent with each other (a process start still precedes the event
    that reports it). Each is written back in the shape it was read in: the
    same separator, the same number of fractional digits, the same zone
    designator. The arithmetic is on integer nanoseconds, so a nine-digit
    fraction survives exactly.

    Epoch numbers are left alone: a ten-digit run is too often an id. A
    syslog timestamp has no year, so ``year`` (default: the current UTC year)
    supplies one for the calendar arithmetic.
    """
    if not delta_s:
        return text
    delta_ns = int(round(delta_s * _NS))
    if year is None:
        year = datetime.datetime.now(datetime.timezone.utc).year

    def _iso(m):
        # type: (re.Match) -> str
        y, mo, d, hh, mm, ss, frac, offset = m.groups()
        try:
            wall = datetime.datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss))
            moved = _shift_wall(wall, frac, delta_ns)
        except (ValueError, OverflowError):
            return m.group(0)
        if moved is None:
            return m.group(0)
        new_wall, new_ns = moved
        out = "%04d-%02d-%02d%s%02d:%02d:%02d" % (
            new_wall.year, new_wall.month, new_wall.day,
            m.string[m.start(4) - 1],
            new_wall.hour, new_wall.minute, new_wall.second)
        if frac:
            out += m.string[m.start(7) - 1] + ("%09d" % new_ns)[:len(frac)]
        return out + (offset or "")

    def _syslog(m):
        # type: (re.Match) -> str
        mon, day, hh, mm, ss = m.groups()
        month = rts._MONTHS.get(mon.lower())
        if month is None:
            return m.group(0)
        try:
            wall = datetime.datetime(year, month, int(day), int(hh), int(mm), int(ss))
            moved = _shift_wall(wall, None, delta_ns)
        except (ValueError, OverflowError):
            return m.group(0)
        if moved is None:
            return m.group(0)
        new_wall, _ns = moved
        gap = m.string[m.end(1):m.start(2)]
        if day.startswith("0"):
            day_text, gap_text = "%02d" % new_wall.day, gap
        elif len(day) == 1 and len(gap) == 1:
            # "Jul 1": unpadded. Anything else is the syslog convention, a
            # day right-aligned in two columns ("Jul  1" / "Jul 15").
            day_text, gap_text = "%d" % new_wall.day, gap
        else:
            day_text, gap_text = "%2d" % new_wall.day, " "
        name = _MONTH_ABBR[new_wall.month - 1]
        if mon.isupper():
            name = name.upper()
        elif mon.islower():
            name = name.lower()
        return "%s%s%s%s%02d:%02d:%02d" % (
            name, gap_text, day_text, m.string[m.end(2):m.start(3)],
            new_wall.hour, new_wall.minute, new_wall.second)

    text = rts._ISO_RE.sub(_iso, text)
    return rts._SYSLOG_RE.sub(_syslog, text)


def _shift_wall(wall, frac, delta_ns):
    # type: (datetime.datetime, Optional[str], int) -> Optional[Tuple[datetime.datetime, int]]
    """``wall`` (+ a fractional digit string) moved by ``delta_ns``, split back
    into a whole-second wall clock and its nanoseconds. A wall clock moved by a
    fixed amount keeps its zone designator, so no offset arithmetic is needed.
    """
    frac_ns = int(((frac or "") + "000000000")[:9])
    total = int((wall - _EPOCH0).total_seconds()) * _NS + frac_ns + delta_ns
    whole, ns = divmod(total, _NS)
    return _EPOCH0 + datetime.timedelta(seconds=whole), ns


# --------------------------------------------------------------------------- #
# Payload loading
# --------------------------------------------------------------------------- #

def split_events(text):
    # type: (str) -> List[str]
    """One event per non-blank line (the rawreplay engine's own rule)."""
    return [line for line in _LINE_SPLIT_RE.split(text) if line.strip()]


def _check_caps(events, settings, what):
    # type: (Sequence[str], Any, str) -> None
    max_events = int(settings.trigger_max_events)
    if len(events) > max_events:
        raise TriggerError(
            "%s holds %d events, over the %d a trigger may send. A trigger is "
            "for the few events a detection fires on; replay a capture this "
            "size with a run (a spec on the rawreplay engine)."
            % (what, len(events), max_events),
            code="trigger_too_large")
    total = sum(len(e.encode("utf-8", errors="replace")) for e in events)
    if total > int(settings.trigger_max_bytes):
        raise TriggerError(
            "%s is %d bytes, over the %d a trigger may send. Replay a capture "
            "this size with a run (a spec on the rawreplay engine)."
            % (what, total, int(settings.trigger_max_bytes)),
            code="trigger_too_large")


def _decode(data):
    # type: (bytes) -> str
    return data.decode("utf-8", errors="replace")


def _read_capped(path, max_bytes):
    # type: (str, int) -> bytes
    """Read a dataset file, gunzipping a ``.gz`` (as Piston does, by
    extension), and refuse one that expands past ``max_bytes``."""
    opener = gzip.open if path.endswith(".gz") else open
    try:
        with opener(path, "rb") as handle:
            data = handle.read(max_bytes + 1)
    except (OSError, EOFError) as exc:
        raise TriggerError("could not read the pack's dataset: %s" % exc)
    if len(data) > max_bytes:
        raise TriggerError(
            "the pack's dataset is over the %d bytes a trigger may send. Replay "
            "a capture this size with a run (a spec on the rawreplay engine)."
            % max_bytes, code="trigger_too_large")
    return data


def _fetched_dataset(replay, settings, refresh=False):
    # type: (Mapping[str, Any], Any, bool) -> bytes
    """A ``dataset_url`` pack's dataset, fetched once and then kept.

    Cached under ``BUNDLE_DIR/trigger-datasets`` keyed by the URL (and the
    pinned sha256, when the pack declares one), so a fire is not at the mercy
    of the origin being reachable at the moment somebody is giving a demo.
    ``refresh`` fetches again and replaces the cached copy. The fetch is the
    bundle builder's own (https only, public hosts only, every redirect hop
    re-checked), capped at what a trigger may send.
    """
    url = replay["fetch_url"]
    pinned = replay.get("dataset_sha256") or ""
    key = hashlib.sha256(("%s\n%s" % (url, pinned)).encode("utf-8")).hexdigest()
    cache_dir = os.path.join(settings.bundle_dir, _DATASET_CACHE_DIRNAME)
    path = os.path.join(cache_dir, key + ".dat")
    max_bytes = int(settings.trigger_max_bytes)
    if not refresh and os.path.isfile(path):
        return _read_capped(path, max_bytes)
    try:
        data = bundles._fetch_dataset_url(
            url, max_bytes=max_bytes,
            timeout_s=float(settings.rawreplay_fetch_timeout_s),
            expected_sha256=pinned or None)
    except bundles.BundleError as exc:
        if "exceeds" in str(exc):
            raise TriggerError(
                "the pack's dataset is over the %d bytes a trigger may send. "
                "Replay a capture this size with a run (a spec on the "
                "rawreplay engine)." % max_bytes, code="trigger_too_large")
        raise TriggerError("could not fetch the pack's dataset: %s" % exc,
                           status_code=502, code="dataset_fetch_failed")
    try:
        os.makedirs(cache_dir, exist_ok=True)
        tmp = "%s.tmp.%d" % (path, os.getpid())
        with open(tmp, "wb") as handle:
            handle.write(data)
        os.replace(tmp, path)
    except OSError as exc:
        # The fetch succeeded; failing to keep it only costs the next fire a
        # re-fetch, so it must not fail this one.
        log.warning("could not cache trigger dataset for %s: %s", url, exc)
    return data


def _pack_dir(db, pack, settings):
    # type: (Any, Pack, Any) -> str
    # The same directory a run's bundle is built from: the pinned per-SHA
    # snapshot for a repo pack, so a resync cannot change what a trigger sends
    # between previewing it and firing it.
    from . import lifecycle

    return lifecycle._pack_build_dir(db, pack, settings)


def _pack_yaml_defaults(pack_dir):
    # type: (str) -> Dict[str, str]
    doc = bundles._read_pack_yaml(pack_dir)
    defaults = doc.get("defaults") if isinstance(doc, dict) else None
    return clean_overrides(defaults if isinstance(defaults, dict) else {})


def resolve_meta(overrides, defaults, target):
    # type: (Mapping[str, str], Mapping[str, str], Target) -> Dict[str, str]
    """Where the events go: the trigger's own value, else the pack's.

    The index is the exception: the target's default index outranks the pack's.
    A pack says ``index: main`` because it has to say something, while the
    target's default is the index its HEC token is actually allowed to write
    to, which is the one that matters when the two disagree. A key resolved to
    nothing is left out of the envelope, so the HEC token's own default applies.
    """
    meta = {}  # type: Dict[str, str]
    for key in META_KEYS:
        value = overrides.get(key)
        if not value and key == "index":
            value = (target.default_index or "").strip() or None
        if not value:
            value = defaults.get(key)
        if value:
            meta[key] = value
    return meta


def _apply_replacements(events, replacements):
    # type: (List[str], Sequence[Tuple[str, str]]) -> List[str]
    if not replacements:
        return events
    out = []
    for event in events:
        for find, replace in replacements:
            event = event.replace(find, replace)
        out.append(event)
    return out


def _humanise(seconds):
    # type: (float) -> str
    seconds = int(round(seconds))
    for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
        if seconds >= size:
            major, rest = divmod(seconds, size)
            if unit == "d" and rest >= 3600:
                return "%d d %d h" % (major, rest // 3600)
            if unit == "h" and rest >= 60:
                return "%d h %d min" % (major, rest // 60)
            return "%d %s" % (major, unit)
    return "%d s" % seconds


def build_plan(db, cfg, now_s=None, settings=None):
    # type: (Any, TriggerConfig, Optional[float], Optional[Any]) -> Plan
    """Resolve a trigger into the exact events and times a fire would send.

    Pure apart from reading the pack (and, for a ``dataset_url`` pack whose
    dataset is not cached yet, fetching it). Raises :class:`TriggerError` for
    anything that cannot be fired as configured.
    """
    if settings is None:
        settings = get_settings()
    if now_s is None:
        now_s = time.time()
    opts = cfg.options
    end_s = now_s - opts.backdate_s
    notes = []  # type: List[str]

    if cfg.pack is None:
        events = split_events(cfg.events_text or "")
        if not events:
            raise TriggerError("the trigger has no events to send")
        _check_caps(events, settings, "the pasted text")
        kind, defaults, label, parser = KIND_INLINE, {}, "pasted events", rts.TimestampParser()
    else:
        pack = cfg.pack
        if pack.builder_config_json is not None:
            raise TriggerError(
                "pack %r is a metric pack. A trigger sends events; metric data "
                "points have nothing for a detection to match." % pack.name,
                code="trigger_pack_unsupported")
        pack_dir = _pack_dir(db, pack, settings)
        if not os.path.isdir(pack_dir):
            raise TriggerError(
                "pack %r is not on this control plane (its directory is "
                "missing); resync its repo or upload it again" % pack.name,
                status_code=409, code="pack_unavailable")
        label = pack.name
        if bundles.is_rawreplay_pack(pack_dir):
            replay, errors = bundles.parse_replay_config(pack_dir)
            if errors:
                raise TriggerError(
                    "pack %r cannot be replayed: %s" % (pack.name, "; ".join(errors)))
            if replay.get("dataset"):
                path = bundles._safe_join_pack(pack_dir, replay["dataset"])
                if path is None or not os.path.isfile(path):
                    raise TriggerError(
                        "pack %r names a dataset that is not in the pack" % pack.name)
                data = _read_capped(path, int(settings.trigger_max_bytes))
            else:
                data = _fetched_dataset(replay, settings, refresh=cfg.refresh_dataset)
            events = split_events(_decode(data))
            if not events:
                raise TriggerError("pack %r has an empty dataset" % pack.name)
            _check_caps(events, settings, "pack %r" % pack.name)
            kind = KIND_REPLAY
            defaults = _pack_yaml_defaults(pack_dir)
            try:
                parser = rts.TimestampParser(regex=replay.get("ts_regex"),
                                             strptime_fmt=replay.get("ts_strptime"))
            except re.error as exc:
                raise TriggerError(
                    "pack %r has a replay.ts_regex that does not compile: %s"
                    % (pack.name, exc))
        else:
            if opts.count > int(settings.trigger_max_events):
                raise TriggerError(
                    "a trigger may send at most %d events; count is %d"
                    % (int(settings.trigger_max_events), opts.count),
                    code="trigger_too_large")
            times = plan_times([None] * opts.count, end_s, opts.window_s)
            events = preview.render_events(
                pack_dir, [datetime.datetime.fromtimestamp(t) for t in times])
            if not events:
                raise TriggerError(
                    "pack %r has no sample stanza to render. A trigger renders "
                    "the pack's first sample-mode stanza." % pack.name,
                    code="trigger_pack_unsupported")
            _check_caps(events, settings, "pack %r" % pack.name)
            defaults = _pack_yaml_defaults(pack_dir)
            defaults.update(preview.sample_stanza_metadata(pack_dir))
            return Plan(
                kind=KIND_RENDERED,
                events=_apply_replacements(events, opts.replacements),
                times=times,
                meta=resolve_meta(cfg.overrides, defaults, cfg.target),
                timestamps_parsed=0,
                recorded_span_s=None,
                source_label=label,
                notes=notes,
            )

    # replay / inline: the events carry their own recorded times.
    recorded = [parser.parse(event) for event in events]
    parsed = sum(1 for t in recorded if t is not None)
    span = recorded_span(recorded)
    times = plan_times(recorded, end_s, opts.window_s)

    if parsed == 0:
        if not opts.window_s:
            notes.append(
                "No timestamp was recognised in these events, so they all land "
                "at the same instant. Set a window to spread them out.")
    elif parsed < len(events):
        notes.append(
            "%d of %d events have no recognisable timestamp; each takes the "
            "time of the event before it." % (len(events) - parsed, len(events)))
    if opts.window_s is None and span is not None and span > _LONG_SPAN_S:
        notes.append(
            "The capture spans %s, so its first event lands that long ago. Set "
            "a window to bring the whole capture into the recent past."
            % _humanise(span))

    if opts.rewrite_timestamps:
        year = datetime.datetime.now(datetime.timezone.utc).year
        events = [
            event if was is None else shift_timestamps(event, new - was, year=year)
            for event, was, new in zip(events, recorded, times)
        ]
    return Plan(
        kind=kind,
        events=_apply_replacements(events, opts.replacements),
        times=times,
        meta=resolve_meta(cfg.overrides, defaults, cfg.target),
        timestamps_parsed=parsed,
        recorded_span_s=span,
        source_label=label,
        notes=notes,
    )


# --------------------------------------------------------------------------- #
# Delivery
# --------------------------------------------------------------------------- #

def build_envelopes(plan, fields=None):
    # type: (Plan, Optional[Mapping[str, str]]) -> List[bytes]
    """One serialised HEC envelope per planned event."""
    out = []  # type: List[bytes]
    for event, when in zip(plan.events, plan.times):
        doc = {"time": round(when, 3)}  # type: Dict[str, Any]
        doc.update(plan.meta)
        doc["event"] = event
        if fields:
            doc["fields"] = dict(fields)
        out.append(json.dumps(doc, separators=(",", ":"), ensure_ascii=False)
                   .encode("utf-8", errors="replace"))
    return out


def _batches(envelopes, limit=_BATCH_BYTES):
    # type: (Sequence[bytes], int) -> List[List[bytes]]
    batches, current, size = [], [], 0  # type: List[List[bytes]], List[bytes], int
    for envelope in envelopes:
        if current and size + len(envelope) > limit:
            batches.append(current)
            current, size = [], 0
        current.append(envelope)
        size += len(envelope) + 1
    if current:
        batches.append(current)
    return batches


def _hec_error_text(resp):
    # type: (Any) -> str
    """The collector's own reason, e.g. ``Incorrect index`` (never the token)."""
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("text"):
            return "%s (code %s)" % (body["text"], body.get("code"))
    except ValueError:
        pass
    return (resp.text or "").strip()[:200]


def send(plan, target, token, fields=None, settings=None, client_factory=None):
    # type: (Plan, Target, str, Optional[Mapping[str, str]], Optional[Any], Optional[Callable[..., Any]]) -> SendResult
    """POST a plan's events to the target's HEC event endpoint, in order.

    Stops at the first batch the collector does not accept: a later batch
    would only produce a capture with a hole in it, and the result reports how
    many events did land, so a partial delivery is visible as one. One attempt
    per batch, no retry: a person is waiting on the answer, and a retry that
    half-succeeded would double-send events a detection counts.
    """
    if settings is None:
        settings = get_settings()
    endpoint = target.hec_url.rstrip("/") + "/services/collector/event"
    headers = {
        "Authorization": "Splunk %s" % token,
        "Content-Type": "application/json",
        "Content-Encoding": "gzip",
    }
    verify = catrust.httpx_verify_arg(bool(target.verify_tls),
                                      getattr(settings, "ca_bundle", None))
    factory = client_factory or httpx.Client
    envelopes = build_envelopes(plan, fields)
    raw_sizes = [len(e.encode("utf-8", errors="replace")) for e in plan.events]
    sent = 0
    bytes_sent = 0
    status = None  # type: Optional[int]
    error = None  # type: Optional[str]
    try:
        with factory(timeout=float(settings.trigger_hec_timeout_s), verify=verify) as http:
            for batch in _batches(envelopes, _BATCH_BYTES):
                try:
                    resp = http.post(endpoint, headers=headers,
                                     content=gzip.compress(b"\n".join(batch)))
                except httpx.HTTPError as exc:
                    error = "could not reach HEC: %s: %s" % (type(exc).__name__, exc)
                    break
                status = resp.status_code
                if status != 200:
                    error = "HEC answered HTTP %d: %s" % (status, _hec_error_text(resp))
                    break
                bytes_sent += sum(raw_sizes[sent:sent + len(batch)])
                sent += len(batch)
    except httpx.HTTPError as exc:
        error = "could not reach HEC: %s: %s" % (type(exc).__name__, exc)
    return SendResult(events_sent=sent, bytes_sent=bytes_sent,
                      http_status=status, error=error)


def search_hint(meta, earliest_s, latest_s, fire_id=None):
    # type: (Mapping[str, str], Optional[float], Optional[float], Optional[str]) -> str
    """An SPL search that finds exactly what a fire wrote.

    With the fire id stamped on the events that one indexed field is enough;
    without it the search narrows by metadata and the time range instead.
    """
    parts = ['index="%s"' % meta["index"] if meta.get("index") else "index=*"]
    if fire_id:
        parts.append("%s::%s" % (FIRE_ID_FIELD, fire_id))
    else:
        for key in ("sourcetype", "source", "host"):
            if meta.get(key):
                parts.append('%s="%s"' % (key, meta[key].replace('"', '\\"')))
    if earliest_s is not None and latest_s is not None:
        parts.append("earliest=%d latest=%d"
                     % (math.floor(earliest_s), math.floor(latest_s) + 1))
    return " ".join(parts)


def new_fire_id():
    # type: () -> str
    return uuid.uuid4().hex[:16]


def fire(db, trigger, actor="operator", body=None, settings=None, now_s=None,
         client_factory=None):
    # type: (Any, Trigger, str, Optional[Mapping[str, Any]], Optional[Any], Optional[float], Optional[Callable[..., Any]]) -> TriggerFire
    """Fire a saved trigger once and record the outcome.

    Returns the committed :class:`TriggerFire` row; its ``status`` is ``ok``
    (every event accepted), ``partial`` or ``failed``. A trigger that cannot be
    planned at all raises :class:`TriggerError` and records nothing: that is a
    configuration fault, not a delivery outcome.
    """
    if settings is None:
        settings = get_settings()
    cfg = config_for(trigger, body=body)
    target = cfg.target
    if not target.token_encrypted:
        raise TriggerError(
            "target %r has no HEC token; set one before firing at it" % target.name,
            status_code=409, code="target_no_token")
    plan = build_plan(db, cfg, now_s=now_s, settings=settings)

    fire_id = new_fire_id()
    fields = None
    if cfg.options.tag_events:
        fields = {FIRE_ID_FIELD: fire_id, TRIGGER_NAME_FIELD: trigger.name}
    token = crypto.decrypt(target.token_encrypted, settings=settings)
    started = time.monotonic()
    result = send(plan, target, token, fields=fields, settings=settings,
                  client_factory=client_factory)
    duration_ms = round((time.monotonic() - started) * 1000.0, 1)

    total = len(plan.events)
    if result.events_sent >= total:
        status = STATUS_OK
    elif result.events_sent > 0:
        status = STATUS_PARTIAL
    else:
        status = STATUS_FAILED
    sent_times = plan.times[:result.events_sent]
    earliest = min(sent_times) if sent_times else None
    latest = max(sent_times) if sent_times else None
    row = TriggerFire(
        trigger_id=trigger.id,
        fire_id=fire_id,
        fired_at=utcnow(),
        fired_by=actor,
        status=status,
        events_total=total,
        events_sent=result.events_sent,
        bytes_sent=result.bytes_sent,
        earliest_s=earliest,
        latest_s=latest,
        duration_ms=duration_ms,
        http_status=result.http_status,
        error=result.error,
        detail_json={
            "kind": plan.kind,
            "payload": plan.source_label,
            "target_id": target.id,
            "target": target.name,
            "meta": dict(plan.meta),
            "tagged": bool(fields),
            "timestamps_parsed": plan.timestamps_parsed,
            "recorded_span_s": plan.recorded_span_s,
            "search": search_hint(plan.meta, earliest, latest,
                                  fire_id if fields else None),
        },
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    log.info("trigger %r fired by %s at target %r: %s, %d/%d events in %.0f ms",
             trigger.name, actor, target.name, status, result.events_sent,
             total, duration_ms)
    return row


def preview_plan(plan, limit=20):
    # type: (Plan, int) -> Dict[str, Any]
    """A plan as the preview response: the totals plus its first events."""
    limit = max(1, min(int(limit), 200))
    return {
        "kind": plan.kind,
        "payload": plan.source_label,
        "events_total": len(plan.events),
        "bytes_total": plan.bytes_total,
        "timestamps_parsed": plan.timestamps_parsed,
        "recorded_span_s": plan.recorded_span_s,
        "earliest_s": plan.earliest_s,
        "latest_s": plan.latest_s,
        "meta": dict(plan.meta),
        "notes": list(plan.notes),
        "events": [{"time_s": when, "event": event}
                   for event, when in list(zip(plan.events, plan.times))[:limit]],
    }


__all__ = [
    "FIRE_ID_FIELD",
    "KIND_INLINE",
    "KIND_RENDERED",
    "KIND_REPLAY",
    "Options",
    "Plan",
    "STATUS_FAILED",
    "STATUS_OK",
    "STATUS_PARTIAL",
    "TRIGGER_NAME_FIELD",
    "TriggerConfig",
    "TriggerError",
    "build_envelopes",
    "build_plan",
    "clean_overrides",
    "config_for",
    "fire",
    "options_from",
    "plan_times",
    "preview_plan",
    "recorded_span",
    "resolve_meta",
    "search_hint",
    "send",
    "shift_timestamps",
    "split_events",
]
