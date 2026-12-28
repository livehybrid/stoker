"""Agent orchestration: claim, prepare, pace, heartbeat, drain.

The Agent wires config -> control -> bundle -> conf rewrite -> socket
listener -> engine -> run loop, and owns the drain path. Collaborators are
injectable (hec_factory, engine_factory, control) so the whole flow is
testable without eventgen or a live control plane.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Optional

from . import bundle as bundle_mod
from . import confrewrite
from .config import Config
from .control import (ControlClient, DeadManError, StandaloneControl,
                      SupersededError)
from .engine import (STOP_GRACE_S, EngineError, EngineRunner,
                     MetricsRunner, RawReplayRunner, eventgen_impl)
from .metrics import (CpuTracker, EngineCpuTracker, Metrics,
                      read_cpu_limit_cores, read_rss_mb)
from . import shaping
from .pacing import TokenBucket
from .slice import SliceError, SpecSlice, parse_iso8601
from .sockserver import SocketInUseError, SocketServer, make_filler

log = logging.getLogger("stoker.agent")

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_AUTH_STANDALONE = 3
EXIT_DEADMAN = 4
EXIT_NO_OUTPUT = 5  # the engine produced nothing post-T0 and would not recover

RETARGET_IN_PLACE_BAND = 0.15
DEFAULT_BYTES_PER_EVENT = 256.0
FLUSH_TIMEOUT_S = 20.0

_HEARTBEAT_KEYS = ("events_total", "bytes_total", "hec_2xx", "hec_4xx",
                   "hec_5xx", "hec_timeouts", "retries", "queue_depth")


def _default_hec_factory(url, token, gzip_enabled, verify_tls, ack, ca_bundle=None):
    # Imported lazily: hec_client needs requests wiring only at runtime.
    from .hec_client import HecClient
    return HecClient(url, token, gzip_enabled=gzip_enabled,
                     verify_tls=verify_tls, ack=ack, ca_bundle=ca_bundle)


def _default_engine_factory(conf_path, socket_path, cwd=None, extra_env=None):
    return EngineRunner(conf_path, socket_path, cwd=cwd, extra_env=extra_env)


class _RawReplayView(object):
    """A ReplayConfig with ``mode`` overridden to match the run's pacing.

    ``bundle.ReplayConfig`` carries the pack's declared mode; the agent derives
    the operative mode from whether the run is gated. Rather than mutate the
    pack config (or duplicate its fields), this thin adapter presents the same
    attributes with ``mode`` replaced, so the factory sees one consistent object.
    """

    __slots__ = ("dataset", "mode", "time_multiple", "ts_field",
                 "ts_regex", "ts_strptime")

    def __init__(self, replay, mode):
        # type: (Any, str) -> None
        self.dataset = replay.dataset
        self.mode = mode
        self.time_multiple = replay.time_multiple
        self.ts_field = replay.ts_field
        self.ts_regex = replay.ts_regex
        self.ts_strptime = replay.ts_strptime


def _default_rawreplay_engine_factory(replay, socket_path, cwd=None,
                                      log_dir=None):
    # type: (Any, str, Optional[str], Optional[str]) -> RawReplayRunner
    """Build the PISTON engine runner from a resolved pack replay config.

    ``replay`` is a ``bundle.ReplayConfig`` (dataset absolutised, mode +
    time_multiple + optional cadence hints). The engine mode is NOT taken from
    here directly: the agent passes the mode that matches the run's pacing (see
    ``Agent.run``); this default factory simply wires the runner from the config
    it is handed (the agent overrides ``replay.mode`` before calling)."""
    return RawReplayRunner(
        socket_path, replay.dataset, replay.mode,
        time_multiple=replay.time_multiple,
        ts_field=replay.ts_field, ts_regex=replay.ts_regex,
        ts_strptime=replay.ts_strptime, cwd=cwd, log_dir=log_dir)


def _default_metrics_engine_factory(config_path, socket_path, slot, total_workers,
                                    resolution_s=None, backfill_start_s=None,
                                    backfill_end_s=None, backfill_resolution_s=None,
                                    cwd=None, log_dir=None):
    # type: (str, str, int, int, Optional[float], Optional[float], Optional[float], Optional[float], Optional[str], Optional[str]) -> MetricsRunner
    """Build the metrics engine runner from a written config file + this worker's
    shard coordinates (slot / total_workers stride the series matrix). A backfill
    window, when present, makes the engine emit historical points then exit."""
    return MetricsRunner(
        socket_path, config_path, slot, total_workers,
        resolution_s=resolution_s, backfill_start_s=backfill_start_s,
        backfill_end_s=backfill_end_s, backfill_resolution_s=backfill_resolution_s,
        cwd=cwd, log_dir=log_dir)


def _metrics_series_total(metricgen):
    # type: (Dict[str, Any]) -> int
    """Size of a metricgen config's dimension cross-product (series count).

    Mirrors the metrics engine's ``build_series`` (and the control plane's
    ``bundles.metrics_series_count``): each dimension with a key and a
    non-empty values list multiplies the matrix; no dimensions = one
    unlabelled series. Duplicated here (it is four lines) so the agent does
    not import the engine package just to size the shard it already knows the
    stride of.
    """
    dims = metricgen.get("dimensions") or []
    total = 1
    for d in dims:
        if isinstance(d, dict) and d.get("key") and \
                isinstance(d.get("values"), list) and d["values"]:
            total *= len(d["values"])
    return total


class Agent(object):
    def __init__(self, config, hec_factory=None, engine_factory=None,
                 control=None, clock=time.time, rawreplay_engine_factory=None,
                 metrics_engine_factory=None):
        # type: (Config, Optional[Callable], Optional[Callable], Optional[Any], Callable[[], float], Optional[Callable], Optional[Callable]) -> None
        self._cfg = config
        self._hec_factory = hec_factory or _default_hec_factory
        self._engine_factory = engine_factory or _default_engine_factory
        # PISTON: a separate injectable factory so tests can stub the raw-replay
        # engine independently of the eventgen one (their constructors differ).
        self._rawreplay_engine_factory = (
            rawreplay_engine_factory or _default_rawreplay_engine_factory)
        # Metrics engine: likewise injectable so tests can stub it.
        self._metrics_engine_factory = (
            metrics_engine_factory or _default_metrics_engine_factory)
        self._control_override = control
        self._clock = clock
        self._drain_event = threading.Event()
        self._drain_reason = None  # type: Optional[str]
        self._exit_code = EXIT_OK
        self._state = "starting"
        self._fencing_paused = False
        # Operator pause (the control plane answered "pause"): output is held
        # until any other command arrives. paused_s is the control plane's total
        # paused time, which moves a bounded run's deadline out.
        self._operator_paused = False
        self._paused_s = 0.0
        # resources, torn down in run()'s finally
        self._hec = None
        self._bucket = None
        self._sock = None
        self._engine = None
        self._engine_started = False
        self._engine_cpu = EngineCpuTracker()
        self._cpu_limit_cores = read_cpu_limit_cores()
        # Assigned work: how many discrete work units this worker actually
        # holds (metrics: owned series; eventgen: stanzas that will emit;
        # rawreplay: the one dataset). None until known (pre-prepare, or an
        # engine this agent cannot size). Reported on every heartbeat so a
        # worker that holds NOTHING (workers > shardable work) explains
        # itself to the control plane instead of sitting at 0 EPS unexplained.
        self._assigned_work = None    # type: Optional[int]
        self._assigned_reason = None  # type: Optional[str]
        # Which eventgen implementation this worker runs (firebox | python)
        # and which socket envelope it speaks; reported on heartbeats.
        self._engine_impl = None      # type: Optional[str]
        # rate_shape=pack: the curve the bucket follows, and the unshaped
        # (average) eps it is scaled from.
        self._shape = None            # type: Optional[shaping.ShapeCurve]
        self._shape_share = None      # type: Optional[float]
        self._envelope = None         # type: Optional[str]
        # measured-eps window
        self._last_events = 0
        self._last_events_t = None  # type: Optional[float]
        self._last_bytes = 0
        self._last_bytes_t = None  # type: Optional[float]

    # -- public ------------------------------------------------------------

    def request_drain(self, reason):
        # type: (str) -> None
        if not self._drain_event.is_set():
            log.info("drain requested: %s", reason)
            self._drain_reason = reason
            self._drain_event.set()

    @property
    def state(self):
        return self._state

    def run(self):
        # type: () -> int
        cfg = self._cfg
        workdir = tempfile.mkdtemp(prefix="stoker-run-")
        control = None
        sl = None
        cpu = CpuTracker()
        # Standalone: a metrics port another agent already holds is a warning,
        # never a reason to stop delivering events. Managed: unchanged.
        metrics = (Metrics(cfg.metrics_port, tolerate_busy_port=True)
                   if cfg.standalone else Metrics(cfg.metrics_port))
        conf_path = os.path.join(workdir, "eventgen.conf")
        try:
            try:
                control, sl = self._claim(cfg)
                self._state = "preparing"
                pack = bundle_mod.fetch_bundle(
                    sl.bundle_url, workdir,
                    sha256=sl.bundle_sha256, jwt=cfg.run_jwt)
                gated = sl.rate_mode != "count_interval"
                share_eps = self._gating_eps(sl, pack.estimates)
                is_rawreplay = sl.engine == "rawreplay"
                is_metrics = sl.engine == "metrics"
                self._setup_shape(sl, pack, is_rawreplay or is_metrics)
                if self._shape is not None:
                    self._shape_share = share_eps
                    share_eps = self._shape.rate(share_eps, self._clock())
                if not is_rawreplay and not is_metrics:
                    # eventgen: rewrite the pack's conf for this worker's share.
                    # A backfill window turns it into an eventgen backfill run.
                    backfill_window_s = None
                    backfill_end_offset_s = None
                    backfill_mode = "window"
                    backfill_density_eps = None
                    if sl.backfill_start_s is not None and sl.backfill_end_s is not None:
                        backfill_window_s = sl.backfill_end_s - sl.backfill_start_s
                        # How far back the window ENDS. Zero for the common
                        # "last N" case; positive for a historical range, which
                        # is what stops every window being pinned to now.
                        backfill_end_offset_s = max(0.0, self._clock() - sl.backfill_end_s)
                        backfill_mode = self._backfill_mode()
                        # Every worker sweeps the SAME range, each writing its
                        # own share of the density, so the window fills in order
                        # whatever the fleet size.
                        if sl.backfill_density_eps:
                            backfill_density_eps = (
                                float(sl.backfill_density_eps)
                                / max(1, int(sl.total_workers or 1)))
                        log.info("backfill: %.0fs window ending %.0fs ago, %s mode"
                                 ", density %s eps for this worker",
                                 backfill_window_s, backfill_end_offset_s,
                                 backfill_mode,
                                 "unstated" if backfill_density_eps is None
                                 else "%.4g" % backfill_density_eps)
                    confrewrite.rewrite_file(
                        pack.conf_path, conf_path, sl.rate_mode, self._engine_share(sl),
                        cfg.overdrive, pack.samples_dir,
                        slot=sl.slot, total_workers=sl.total_workers,
                        backfill_window_s=backfill_window_s,
                        backfill_end_offset_s=backfill_end_offset_s,
                        backfill_mode=backfill_mode,
                        backfill_density_eps=backfill_density_eps)
                    self._record_assigned_eventgen(conf_path, sl)
                # PISTON / metrics: the conf-rewrite is skipped entirely; those
                # engines read their config from the pack (replay / metricgen).

                # ca_bundle is passed on the one and only path, never
                # conditionally: a seam whose fakes take fewer arguments than
                # the real factory is how the fleet-position bug stayed hidden.
                self._hec = self._hec_factory(
                    sl.hec_url, cfg.hec_token, gzip_enabled=sl.hec_gzip,
                    verify_tls=cfg.hec_verify_tls, ack=sl.hec_ack,
                    ca_bundle=cfg.hec_ca_bundle)
                self._bucket = TokenBucket(share_eps or 1.0, cfg.catchup_s,
                                           self._clock)
                self._bucket.pause()  # nothing flows before T0
                # park the anchor far ahead so pre-release lag_s reads 0
                self._bucket.anchor_at(self._clock() + 1e9)
                envelope, engine_env = self._eventgen_envelope(
                    cfg, sl, is_rawreplay or is_metrics)
                metrics.start()
                # Standalone listeners are exclusive: refuse a path another live
                # agent is listening on, and remove only their own file on stop.
                self._sock = SocketServer(cfg.output_socket, self._hec,
                                          self._bucket, make_filler(sl),
                                          gated=gated, envelope=envelope,
                                          exclusive=cfg.standalone)
                if cfg.standalone:
                    log.info("output socket: %s", cfg.output_socket)
                self._sock.start()
                # cwd rooted at the pack so the engine resolves relative pack
                # paths (eventgen's file-token replacement samples/foo.sample;
                # rawreplay uses an absolute dataset path but inherits it too)
                # against the pack, not the container working directory.
                if is_rawreplay:
                    self._engine = self._build_rawreplay_engine(sl, pack,
                                                                gated, workdir)
                elif is_metrics:
                    self._engine = self._build_metrics_engine(sl, pack, workdir)
                else:
                    # One call, always passing extra_env (None is the factory's
                    # own default). Two branches here is how the fleet position
                    # came to ride only one envelope: the slot keeps workers'
                    # identities apart, so a path that silently omitted it had
                    # every worker minting the same ones.
                    self._engine = self._engine_factory(conf_path,
                                                        cfg.output_socket,
                                                        pack.pack_dir,
                                                        extra_env=engine_env)
                if gated and not is_metrics and not is_rawreplay:
                    # Warm the engine; the paused bucket holds output back. This
                    # is ONLY safe for eventgen, which templates events on demand
                    # and simply blocks in its output plugin when the paused
                    # socket fills, resuming cleanly at T0. Hot-emitting engines
                    # must NOT be warmed pre-T0:
                    #   * metrics self-paces on a wall-clock grid or (backfill)
                    #     emits its whole window hot and exits;
                    #   * rawreplay (PISTON) streams the dataset as fast as the
                    #     socket accepts, relying entirely on socket backpressure.
                    # Warming either into a paused pipeline pushes output at a
                    # reader that has stopped; the socket stalls and the engine
                    # wedges producing 0 events even after T0 (and the zero-output
                    # watchdog is eventgen-only, so nothing recovers it). Both
                    # start at T0 instead (below), into an ACTIVE bucket.
                    self._engine.start()
                    self._engine_started = True

                self._state = "ready"
                control.ready(sl.slot, sl.lease_id)
                t0 = self._await_release(control, sl)
                if t0 is not None:
                    anchor = sl.effective_t0 if sl.effective_t0 else t0
                    self._wait_until(t0)
                    if not self._drain_event.is_set():
                        self._bucket.anchor_at(anchor)
                        self._bucket.resume()
                        if not self._engine_started:
                            # not warmed pre-T0 (count_interval, or any metrics
                            # run incl. backfill): start now, at T0.
                            self._engine.start()
                            self._engine_started = True
                        self._state = "generating"
                        deadline = (anchor + sl.duration_s) \
                            if sl.duration_s else None
                        self._run_loop(control, sl, deadline, cpu, metrics,
                                       conf_path, pack)
            except DeadManError as exc:
                log.error("dead-man: %s", exc)
                self._exit_code = EXIT_DEADMAN
                self.request_drain("dead-man")
            except SupersededError as exc:
                log.error("superseded: %s", exc)
                self.request_drain("superseded")
            except (bundle_mod.BundleError, SliceError,
                    confrewrite.ConfRewriteError, EngineError,
                    SocketInUseError) as exc:
                log.error("setup failed: %s", exc)
                self._exit_code = EXIT_CONFIG
                self.request_drain("setup-failure")

            self._shutdown(control, sl)
            return self._exit_code
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    # -- phases -----------------------------------------------------------

    def _claim(self, cfg):
        # type: (Config) -> tuple
        if cfg.standalone:
            control = self._control_override or StandaloneControl(self._clock)
            return control, SpecSlice.from_standalone(cfg)
        control = self._control_override or ControlClient(
            cfg.control_url, cfg.run_id, cfg.run_jwt, deadman_s=cfg.deadman_s)
        self._state = "claiming"
        doc = control.claim(cfg.holder, cfg.hint_slot)
        return control, SpecSlice.from_claim(doc)

    def _build_rawreplay_engine(self, sl, pack, gated, workdir):
        # type: (SpecSlice, Any, bool, str) -> Any
        """Build the PISTON engine runner for a rawreplay slice.

        The pack must carry a resolved replay config (``pack.replay``); its
        absence on a rawreplay run is a hard configuration error (raised as
        ``EngineError`` so the setup-failure path drains with EXIT_CONFIG).

        The engine **mode is derived from the run's pacing, not the pack's
        declared mode**, so the two halves of the contract always agree:

        * gated run (rate_mode eps / per_day_gb) -> engine RATE mode: emit
          ``time = null`` HOT and let the agent's token bucket pace + stamp now,
          looping the dataset to fill the duration;
        * ungated run (rate_mode count_interval) -> engine CADENCE mode: the
          engine reproduces the recorded inter-event gaps x time_multiple and
          stamps ``time = now + offset`` (engine-paced; the socket reader is not
          gated). This is the existing "replay is engine-paced, workers = 1" rule.

        The pack's ``time_multiple`` and cadence timestamp hints (ts_regex /
        ts_strptime / ts_field) are carried through unchanged; only ``mode`` is
        overridden to match the pacing.
        """
        replay = getattr(pack, "replay", None)
        if replay is None:
            raise EngineError(
                "engine=rawreplay but the pack declares no replay config "
                "(expected a `replay:` section with a dataset path in "
                "pack.yaml or stoker.json)")
        mode = "rate" if gated else "cadence"
        if replay.mode != mode:
            log.info("rawreplay: run rate_mode=%s -> engine mode=%s "
                     "(pack declared %s; pacing wins)",
                     sl.rate_mode, mode, replay.mode)
        # A per-run log dir under the workdir keeps the runner's log-dir base
        # valid without polluting the pack.
        log_dir = os.path.join(workdir, "rawreplay-logs")
        resolved = _RawReplayView(replay, mode)
        # Replay is never sharded (the control plane forces workers = 1): this
        # worker always holds the one dataset.
        self._set_assigned(1, "dataset")
        return self._rawreplay_engine_factory(
            resolved, self._cfg.output_socket, pack.pack_dir, log_dir=log_dir)

    def _build_metrics_engine(self, sl, pack, workdir):
        # type: (SpecSlice, Any, str) -> Any
        """Build the metrics engine runner for a metrics slice.

        The pack must carry a resolved ``metricgen`` config; its absence on a
        metrics run is a hard configuration error (EngineError -> setup-failure
        drains with EXIT_CONFIG). The config is written to the workdir as JSON for
        the engine to read (STOKER_METRICS_CONFIG); this worker's slot /
        total_workers stride the series matrix so the fleet partitions it without
        overlap. Metrics runs are engine-paced (count_interval / ungated), like
        rawreplay cadence: the engine emits on its own resolution grid.
        """
        metricgen = getattr(pack, "metricgen", None)
        if not metricgen:
            raise EngineError(
                "engine=metrics but the pack declares no metricgen config "
                "(expected a `metricgen` block with a metrics list in stoker.json)")
        config_path = os.path.join(workdir, "metrics-config.json")
        try:
            with open(config_path, "w", encoding="utf-8") as fh:
                json.dump(metricgen, fh)
        except OSError as exc:
            raise EngineError("cannot write metrics config: %s" % exc)
        log_dir = os.path.join(workdir, "metrics-logs")
        resolution = metricgen.get("resolution_s")
        # This worker's shard of the series matrix is series[slot::total]; the
        # owned count is knowable up front, so report it (and warn loudly when
        # it is zero — this worker will generate nothing for the whole run).
        total_series = _metrics_series_total(metricgen)
        owned = len(range(sl.slot, total_series, sl.total_workers))
        self._set_assigned(
            owned, "series",
            reason_when_zero=(
                "no series assigned: the pack's series matrix has %d series "
                "and slot %d of %d workers owns none"
                % (total_series, sl.slot, sl.total_workers)))
        return self._metrics_engine_factory(
            config_path, self._cfg.output_socket, sl.slot, sl.total_workers,
            resolution_s=resolution, backfill_start_s=sl.backfill_start_s,
            backfill_end_s=sl.backfill_end_s,
            backfill_resolution_s=sl.backfill_resolution_s,
            cwd=pack.pack_dir, log_dir=log_dir)

    def _backfill_mode(self):
        # type: () -> str
        """How a backfill produces its history.

        ``sweep`` is firebox's native ordered backfill: it walks the range from
        the start, so the window fills and a run that is cut short leaves a
        shorter complete history. ``window`` is the widening every other
        eventgen can manage, where each event gets a uniformly random time
        across the whole range and a part-finished run reads as a sparse smear.

        Decided on the worker rather than in the control plane for the same
        reason as ``conf_declares_rotation``: only the worker knows which engine
        binary it will actually run.
        """
        if os.environ.get("STOKER_ENGINE_CMD"):
            return "window"  # a custom launcher: implementation unknown
        try:
            impl, _binary = eventgen_impl()
        except EngineError:
            return "window"
        return "sweep" if impl == "firebox" else "window"

    def _eventgen_envelope(self, cfg, sl, other_engine):
        # type: (Config, SpecSlice, bool) -> tuple
        """Pick the socket envelope for an eventgen run.

        With firebox as the engine (and no STOKER_ENGINE_CMD override, whose
        launcher may not be firebox) the agent asks for the **HEC-line
        envelope**: firebox applies the slice's metadata rules itself
        (override > engine value > default) and emits final HEC objects, and
        the socket reader only paces and forwards bytes. Returns
        ``(envelope, extra_env_for_the_engine_or_None)``; the classic
        ``"stoker"`` envelope for every other engine, for the Python eventgen,
        or when STOKER_FAST_ENVELOPE=0."""
        self._envelope = "stoker"
        if other_engine:
            return "stoker", None
        # The fleet position has to reach the engine on EVERY path below, not
        # just the HEC-envelope one. The slot is the only thing keeping two
        # workers' identities apart, so a path that dropped it would have all N
        # workers mint the SAME identities and merge every journey, silently and
        # invisibly in the data. STOKER_FAST_ENVELOPE=0 is a supported setting,
        # so that path is reachable in a real deployment.
        rotation = self._rotation_env(sl)
        if os.environ.get("STOKER_ENGINE_CMD"):
            return "stoker", rotation  # a custom launcher: implementation unknown
        try:
            impl, _binary = eventgen_impl()
        except EngineError:
            return "stoker", rotation
        self._engine_impl = impl
        if impl != "firebox" or not cfg.fast_envelope:
            return "stoker", rotation
        self._envelope = "hec"
        policy = {"overrides": dict(sl.overrides), "defaults": sl.hec_defaults()}
        log.info("firebox will emit HEC-line envelopes; the agent forwards bytes")
        return "hec", dict({"STOKER_ENVELOPE": "hec",
                            "STOKER_ENVELOPE_META": json.dumps(policy)},
                           **rotation)

    def _rotation_env(self, sl):
        # type: (SpecSlice) -> Dict[str, str]
        """This worker's position in the fleet, for identity rotation.

        The slot is the digit that keeps workers disjoint: every worker walks
        the same event ordinals, and it is ``slot`` alone that stops two of them
        minting the same identity. Sent on every eventgen path and for every
        pack, rotating or not: one code path, two environment variables, and no
        way for a configuration change to quietly take it away.
        """
        return {"STOKER_ROTATE_WORKERS": str(int(sl.total_workers or 1)),
                "STOKER_ROTATE_SLOT": str(int(sl.slot or 0))}

    def _setup_shape(self, sl, pack, other_engine):
        # type: (SpecSlice, Any, bool) -> None
        """rate_shape=pack on an eventgen eps run (not a backfill): read the
        pack's time-of-day maps before the rewrite strips them."""
        self._shape = None
        if (sl.rate_shape or "flat") != "pack":
            return
        if other_engine or sl.rate_mode != "eps" or sl.backfill_start_s is not None:
            log.info("rate_shape=pack applies to eventgen eps runs only; running flat")
            return
        try:
            curve = shaping.curve_from_conf(pack.conf_path)
        except confrewrite.ConfRewriteError as exc:
            log.warning("cannot read the pack's rate maps (%s); running flat", exc)
            return
        if curve is None:
            log.warning("rate_shape=pack but the pack declares no time-of-day maps; running flat")
            return
        self._shape = curve
        log.info("shaping eps to the pack's time-of-day curve: peak %.2fx the average",
                 curve.peak_ratio)

    def _engine_share(self, sl):
        # type: (SpecSlice) -> Optional[float]
        """What the conf rewrite should make the engine produce: the share, or
        with shaping the curve's peak, so the busiest hour is never starved."""
        if self._shape is not None and sl.rate_value is not None:
            return sl.rate_value * self._shape.peak_ratio
        return sl.rate_value

    def _apply_shape(self):
        # type: () -> None
        """Re-aim the bucket at the curve's current rate. retarget() keeps
        owed(t) continuous, so crossing an hour boundary neither bursts nor
        stalls. Skipped for changes under 0.5% to avoid churn."""
        if self._shape is None or self._bucket is None or self._shape_share is None:
            return
        want = self._shape.rate(self._shape_share, self._clock())
        have = self._bucket.rate
        if abs(want - have) > 0.005 * max(have, 1e-9):
            self._bucket.retarget(want)

    def _set_assigned(self, count, unit, reason_when_zero=None):
        # type: (int, str, Optional[str]) -> None
        """Record how much work this worker holds (reported on heartbeats).

        ``count`` is the number of discrete work units (series / stanzas /
        datasets) this slot owns; ``unit`` names them for the log line. When
        the count is zero the worker will generate NOTHING for the entire run,
        so this logs a WARNING and keeps ``reason_when_zero`` (a short human
        explanation) to send with every heartbeat — the control plane surfaces
        it on the lease so an operator sees *why* the slot sits at 0 EPS.
        """
        self._assigned_work = int(count)
        if count > 0:
            self._assigned_reason = None
            return
        self._assigned_reason = reason_when_zero or ("no %s assigned" % unit)
        log.warning("this worker holds no work (%s) and will generate nothing "
                    "for the entire run", self._assigned_reason)

    def _record_assigned_eventgen(self, conf_path, sl):
        # type: (str, SpecSlice) -> None
        """Derive assigned work from the freshly-rewritten eventgen conf.

        Counts the stanzas that will actually emit for this worker (see
        ``confrewrite.assigned_stanza_count``): in ``count_interval`` mode the
        per-stanza count split can leave a surplus slot with every count at 0.
        Best-effort — a conf that was just written but cannot be re-read must
        not fail the run over telemetry.
        """
        try:
            parser = confrewrite.load_conf(conf_path)
            assigned = confrewrite.assigned_stanza_count(parser, sl.rate_mode)
        except confrewrite.ConfRewriteError as exc:
            log.warning("could not size assigned work from %s: %s",
                        conf_path, exc)
            return
        self._set_assigned(
            assigned, "stanzas",
            reason_when_zero=(
                "no stanza count assigned: the pack's per-stanza counts split "
                "across %d workers leave slot %d with zero everywhere"
                % (sl.total_workers, sl.slot)))

    def _gating_eps(self, sl, estimates):
        # type: (SpecSlice, Dict[str, Any]) -> Optional[float]
        if sl.rate_mode == "eps":
            return float(sl.rate_value)
        if sl.rate_mode == "per_day_gb":
            bpe = estimates.get("bytes_per_event")
            try:
                bpe = float(bpe) if bpe else 0.0
            except (TypeError, ValueError):
                bpe = 0.0
            if bpe <= 0:
                bpe = DEFAULT_BYTES_PER_EVENT
                log.warning("bundle declares no bytes_per_event estimate; "
                            "gating per_day_gb with %.0f B/event", bpe)
            return sl.rate_value * 1e9 / bpe / 86400.0
        return None  # count_interval: engine-paced, no gating

    def _await_release(self, control, sl):
        # type: (Any, SpecSlice) -> Optional[float]
        """Poll heartbeat until the release command; returns T0 (epoch)."""
        if sl.released:
            # claim already released (re-issued lease): effective_t0 anchors
            return sl.effective_t0 if sl.effective_t0 else self._clock()
        while not self._drain_event.is_set():
            self._check_fencing(control)
            resp = control.heartbeat(self._heartbeat_payload(sl))
            if resp is not None:
                command = resp.get("command")
                if command == "release":
                    return parse_iso8601(resp["t0"]) if resp.get("t0") \
                        else self._clock()
                if command == "drain":
                    self.request_drain("control-drain")
                    return None
            # Dead-man also applies before T0: heartbeat() swallows transport
            # failures to None, so a control plane that dies after ready() but
            # before releasing us would otherwise hang here forever (only
            # SIGTERM would break it). Self-evict after the dead-man window so
            # the fleet slot is released. StandaloneControl never expires.
            if control.deadman_expired():
                self._exit_code = EXIT_DEADMAN
                self.request_drain("dead-man")
                return None
            self._drain_event.wait(sl.telemetry_interval_s)
        return None

    def _wait_until(self, t0):
        # type: (float) -> None
        while not self._drain_event.is_set():
            remaining = t0 - self._clock()
            if remaining <= 0:
                return
            self._drain_event.wait(min(remaining, 0.05))

    def _run_loop(self, control, sl, deadline, cpu, metrics, conf_path, pack):
        # type: (Any, SpecSlice, Optional[float], CpuTracker, Metrics, str, Any) -> None
        interval = sl.telemetry_interval_s
        next_hb = time.monotonic() + interval
        # Zero-output watchdog: an engine can be alive but producing nothing (an
        # eventgen multiprocessing fork hang, a rawreplay engine wedged on a
        # stalled socket), giving 0 eps with no error and no recovery. Track
        # socket progress and restart the engine in place if it stalls; the
        # process-group stop() clears the hung tree.
        #
        # Scope is "the run is GATED (agent-paced) and the engine is not metrics",
        # not "engine == eventgen":
        #   * a gated run paces delivery itself, so the engine is expected to feed
        #     the socket CONTINUOUSLY -- silence really is a stall. This now also
        #     covers rawreplay in rate mode, which previously had no watchdog at
        #     all and so could sit silently at 0 forever;
        #   * an UNGATED run (count_interval eventgen, rawreplay cadence) is
        #     engine-paced and may legitimately idle longer than the window
        #     between emissions, so watching it would false-positive and restart a
        #     healthy engine;
        #   * metrics is excluded outright: it self-paces on a wall-clock grid
        #     (a resolution above the window is normal) and a backfill sweep
        #     legitimately finishes and exits.
        zero_out_s = self._cfg.zero_output_s if self._cfg else 0.0
        gated_run = sl.rate_mode != "count_interval"
        watchdog_on = (zero_out_s > 0 and gated_run and sl.engine != "metrics"
                       and self._sock is not None and self._engine is not None)
        last_received = self._sock.received if self._sock else 0
        last_progress = time.monotonic()
        engine_restarts = 0
        # A firebox backfill walks the range in order and cannot be resumed from
        # where it stopped, which changes what a stall means (see below).
        sweeping = (sl.backfill_start_s is not None
                    and sl.engine not in ("rawreplay", "metrics")
                    and self._backfill_mode() == "sweep")
        while not self._drain_event.is_set():
            now_wall = self._clock()
            # A pause moves the end out by however long the run was paused; a
            # worker that is paused right now never ends on its deadline.
            end_at = (deadline + self._paused_s) if deadline is not None else None
            if (end_at is not None and now_wall >= end_at
                    and not self._operator_paused):
                self.request_drain("duration-complete")
                break
            if self._operator_paused:
                # Silence is expected while paused: keep the watchdog quiet.
                last_progress = time.monotonic()
                if self._sock is not None:
                    last_received = self._sock.received
            if self._engine_started and not self._engine.is_alive():
                log.warning("engine exited (rc=%s); draining",
                            self._engine.returncode)
                self.request_drain("engine-exit")
                break
            if watchdog_on and self._engine.is_alive():
                received = self._sock.received
                if received > last_received:
                    last_received = received
                    last_progress = time.monotonic()
                elif time.monotonic() - last_progress >= zero_out_s:
                    if sweeping:
                        # A sweep is stateful: it walks the range from the
                        # start, so a restart re-sends the part it has already
                        # written and can no longer reach the end within the
                        # deadline. Restarting would turn a stall into
                        # duplicated history plus an unfinished window, so say
                        # what happened instead of papering over it.
                        log.error("no engine output for %.0fs during a backfill "
                                  "sweep; restarting would re-send the history "
                                  "already written, so draining as failed",
                                  zero_out_s)
                        self._exit_code = EXIT_NO_OUTPUT
                        self.request_drain("no-engine-output")
                        break
                    if engine_restarts < self._cfg.zero_output_max_restarts:
                        engine_restarts += 1
                        log.warning("no engine output for %.0fs (0 eps); "
                                    "restarting engine (attempt %d/%d)",
                                    zero_out_s, engine_restarts,
                                    self._cfg.zero_output_max_restarts)
                        try:
                            self._engine.restart()
                        except EngineError as exc:
                            log.error("engine restart failed: %s; draining", exc)
                            self._exit_code = EXIT_NO_OUTPUT
                            self.request_drain("no-engine-output")
                            break
                        last_progress = time.monotonic()
                        last_received = self._sock.received
                    else:
                        log.error("engine produced nothing after %d restarts; "
                                  "draining as failed", engine_restarts)
                        self._exit_code = EXIT_NO_OUTPUT
                        self.request_drain("no-engine-output")
                        break
            snap = self._hec.snapshot()
            if snap.get("auth_failed"):
                if self._cfg.standalone:
                    self._exit_code = EXIT_AUTH_STANDALONE
                self.request_drain("hec-auth-failed")
                break
            if control.deadman_expired():
                self._exit_code = EXIT_DEADMAN
                self.request_drain("dead-man")
                break
            self._check_fencing(control)
            self._apply_shape()

            if time.monotonic() >= next_hb:
                next_hb = time.monotonic() + interval
                payload = self._heartbeat_payload(sl, cpu=cpu, snap=snap)
                metrics.update(snap, eps=payload["eps"],
                               lag_s=payload["lag_s"],
                               rss_mb=payload["rss_mb"],
                               cpu_pct=payload["cpu_pct"])
                resp = control.heartbeat(payload)  # may raise Superseded
                if resp is not None:
                    self._check_fencing(control)  # ack may lift the pause
                    self._apply_command(resp, sl, conf_path, pack)

            timeout = max(0.0, next_hb - time.monotonic())
            if deadline is not None and not self._operator_paused:
                timeout = min(timeout, max(
                    0.0, deadline + self._paused_s - self._clock()))
            self._drain_event.wait(min(timeout, interval) or 0.001)

    def _check_fencing(self, control):
        # type: (Any) -> None
        if self._cfg.standalone or self._bucket is None:
            return
        if control.should_pause():
            if not self._fencing_paused:
                log.warning("fencing: %.0f s without heartbeat ack; pausing",
                            control.seconds_since_ack())
                self._bucket.pause()
                self._fencing_paused = True
                self._state = "paused"
        elif self._fencing_paused:
            self._fencing_paused = False
            if self._operator_paused:
                # The lease is confirmed but the operator still has the run
                # paused: stay held until the control plane says otherwise.
                log.info("fencing: heartbeat ack confirmed lease; run still paused")
                return
            log.info("fencing: heartbeat ack confirmed lease; resuming")
            self._bucket.resume()
            self._state = "generating"

    def _apply_command(self, resp, sl, conf_path, pack):
        # type: (Dict[str, Any], SpecSlice, str, Any) -> None
        command = resp.get("command")
        paused_s = resp.get("paused_s")
        if isinstance(paused_s, (int, float)) and not isinstance(paused_s, bool) \
                and paused_s >= 0:
            self._paused_s = float(paused_s)
        if command == "pause":
            self._operator_pause()
            return
        if command != "drain" and self._operator_paused:
            self._operator_resume(sl)
        if command in (None, "continue", "release"):
            return
        if command == "drain":
            self.request_drain("control-drain")
        elif command == "retarget":
            self._retarget(resp.get("share") or {}, sl, conf_path, pack)
        else:
            log.warning("unknown control command %r ignored", command)

    def _operator_pause(self):
        # type: () -> None
        """Hold output: the operator paused the run."""
        if self._operator_paused or self._bucket is None:
            return
        log.info("control: run paused by operator; holding output")
        self._bucket.pause()
        self._operator_paused = True
        self._state = "paused"

    def _operator_resume(self, sl):
        # type: (SpecSlice) -> None
        """Release output after an operator pause, without a catch-up burst.

        The bucket is re-anchored at now, so the paused interval is not owed and
        replayed. A live metrics engine walks a wall-clock grid and would
        otherwise emit every tick it missed, stamped in the past, so it is
        restarted onto the current grid instead.
        """
        if not self._operator_paused or self._bucket is None:
            return
        self._operator_paused = False
        if self._fencing_paused:
            return  # the fence lifts on the next ack and resumes then
        log.info("control: run resumed by operator (paused %.0fs in total)",
                 self._paused_s)
        self._bucket.anchor_at(self._clock())
        self._bucket.resume()
        self._state = "generating"
        if (sl.engine == "metrics" and sl.backfill_start_s is None
                and self._engine is not None and self._engine_started):
            try:
                self._engine.restart()
            except EngineError as exc:
                log.error("metrics engine restart after resume failed: %s", exc)
                self._exit_code = EXIT_NO_OUTPUT
                self.request_drain("no-engine-output")

    def _retarget(self, share, sl, conf_path, pack):
        # type: (Dict[str, Any], SpecSlice, str, Any) -> None
        if len(share) != 1:
            log.warning("retarget share must carry exactly one key: %r", share)
            return
        key = next(iter(share))
        mode = {"eps": "eps", "per_day_gb": "per_day_gb",
                "count": "count_interval"}.get(key)
        if mode != sl.rate_mode:
            log.warning("retarget mode %r does not match run mode %r; ignored",
                        key, sl.rate_mode)
            return
        try:
            new_value = float(share[key])
        except (TypeError, ValueError):
            log.warning("retarget share.%s not numeric: %r", key, share[key])
            return
        if new_value <= 0:
            log.warning("retarget share.%s must be > 0", key)
            return
        old_value = sl.rate_value
        sl.rate_value = new_value
        new_eps = self._gating_eps(sl, pack.estimates)
        if self._shape is not None:
            self._shape_share = new_eps
            new_eps = self._shape.rate(new_eps, self._clock())
        if sl.rate_mode == "count_interval":
            log.info("retarget count %s -> %s: conf rewrite + engine restart",
                     old_value, new_value)
            self._rewrite_and_restart(sl, conf_path, pack)
            return
        ratio = new_value / old_value if old_value else float("inf")
        if abs(ratio - 1.0) <= RETARGET_IN_PLACE_BAND:
            log.info("retarget %s %.6g -> %.6g in place", sl.rate_mode,
                     old_value, new_value)
            self._bucket.retarget(new_eps)
        else:
            log.info("retarget %s %.6g -> %.6g beyond headroom: conf rewrite "
                     "+ engine restart (expect a 5-10 s gap)", sl.rate_mode,
                     old_value, new_value)
            self._bucket.retarget(new_eps)
            self._rewrite_and_restart(sl, conf_path, pack)

    def _rewrite_and_restart(self, sl, conf_path, pack):
        # type: (SpecSlice, str, Any) -> None
        confrewrite.rewrite_file(
            pack.conf_path, conf_path, sl.rate_mode, self._engine_share(sl),
            self._cfg.overdrive, pack.samples_dir,
            slot=sl.slot, total_workers=sl.total_workers)
        self._record_assigned_eventgen(conf_path, sl)
        gap_start = time.monotonic()
        self._engine.restart()
        self._engine_started = True
        log.info("engine restarted in %.1f s", time.monotonic() - gap_start)

    # -- telemetry ---------------------------------------------------------

    def _measured_eps(self, events_total):
        # type: (int) -> float
        now = time.monotonic()
        if self._last_events_t is None:
            self._last_events, self._last_events_t = events_total, now
            return 0.0
        delta_t = now - self._last_events_t
        eps = (events_total - self._last_events) / delta_t if delta_t > 0 \
            else 0.0
        self._last_events, self._last_events_t = events_total, now
        return round(eps, 3)

    def _measured_bps(self, bytes_total):
        # type: (int) -> float
        """Bytes/second over the interval, from the cumulative bytes_total delta
        (the mirror of _measured_eps). The control plane derives bps nowhere, so
        without this the dashboard's MB/s series is flat at 0 even while eps
        flows. First call seeds the baseline and returns 0."""
        now = time.monotonic()
        if self._last_bytes_t is None:
            self._last_bytes, self._last_bytes_t = bytes_total, now
            return 0.0
        delta_t = now - self._last_bytes_t
        bps = (bytes_total - self._last_bytes) / delta_t if delta_t > 0 else 0.0
        self._last_bytes, self._last_bytes_t = bytes_total, now
        return round(bps, 1)

    def _heartbeat_payload(self, sl, cpu=None, snap=None):
        # type: (SpecSlice, Optional[CpuTracker], Optional[Dict[str, Any]]) -> Dict[str, Any]
        if snap is None:
            snap = self._hec.snapshot() if self._hec else {}
        payload = {"slot": sl.slot, "lease_id": sl.lease_id}
        for key in _HEARTBEAT_KEYS:
            payload[key] = snap.get(key, 0)
        payload["dropped"] = snap.get("dropped", 0)
        payload["eps"] = self._measured_eps(payload["events_total"])
        payload["bps"] = self._measured_bps(payload["bytes_total"])
        payload["lag_s"] = round(self._bucket.lag_s(), 3) if self._bucket \
            and not self._bucket.closed else 0.0
        payload["rss_mb"] = round(read_rss_mb(), 1)
        payload["cpu_pct"] = round(cpu.sample(), 1) if cpu else 0.0
        # Engine CPU and thread count (optional, additive): cpu_pct above is
        # the agent alone, while the engine subprocess does the generating.
        # 100 is one core; omitted until the engine has run for an interval.
        if cpu is not None:
            engine = self._engine
            engine_pct = self._engine_cpu.sample(getattr(engine, "pid", None))
            if engine_pct is not None:
                payload["engine_cpu_pct"] = round(engine_pct, 1)
            threads = getattr(engine, "generator_threads", None)
            if isinstance(threads, int):
                payload["engine_threads"] = threads
            if self._cpu_limit_cores:
                payload["cpu_limit_cores"] = self._cpu_limit_cores
        payload["state"] = self._state
        if snap.get("auth_failed"):
            payload["auth_failed"] = True
        # Assigned work (optional, additive): omitted entirely until known, so
        # the wire body is byte-compatible with a control plane that predates
        # the field (its heartbeat model ignores unknown keys).
        if self._assigned_work is not None:
            payload["assigned_work"] = self._assigned_work
            if self._assigned_reason:
                payload["assigned_reason"] = self._assigned_reason
        # Engine implementation report (optional, additive, same rules): which
        # eventgen runs and which socket envelope it speaks.
        if self._engine_impl is not None:
            payload["engine_impl"] = self._engine_impl
            payload["envelope"] = self._envelope or "stoker"
        return payload

    # -- drain ---------------------------------------------------------------

    def _shutdown(self, control, sl):
        # type: (Any, Optional[SpecSlice]) -> None
        self._state = "draining"
        reason = self._drain_reason or "complete"
        log.info("draining (%s)", reason)
        # Every stage below is clamped against one global deadline so the whole
        # drain stays within the SIGTERM budget even when both the HEC and the
        # control plane are unreachable (their per-stage timeouts would
        # otherwise sum well past it).
        drain_deadline = time.monotonic() + self._cfg.drain_budget_s

        def remaining():
            # type: () -> float
            return max(0.0, drain_deadline - time.monotonic())

        # Stop intake first so pacing stays exact: unreleased socket data is
        # dropped by design; only the HEC queue is flushed.
        if self._bucket is not None:
            self._bucket.close()
        # Signal the HEC client to stop before joining the socket reader: a
        # reader parked inside hec.put() on a full queue (degraded HEC) is only
        # released by this, not by bucket.close(), so without it the socket
        # join would burn its whole timeout for nothing.
        if self._hec is not None:
            self._hec.begin_stop()
        if self._sock is not None:
            self._sock.stop(join_timeout_s=min(5.0, remaining()))
        if self._engine is not None and self._engine_started:
            self._engine.stop(grace_s=min(STOP_GRACE_S, remaining()))
        flushed = True
        summary = {}  # type: Dict[str, Any]
        if self._hec is not None:
            flushed = self._hec.flush_and_stop(min(FLUSH_TIMEOUT_S, remaining()))
            summary = self._hec.snapshot()
            if self._cfg.standalone and summary.get("auth_failed"):
                self._exit_code = EXIT_AUTH_STANDALONE
        summary["reason"] = reason
        summary["flushed"] = flushed
        summary["state"] = "drained"
        if self._sock is not None:
            summary["socket_received"] = self._sock.received
            summary["socket_malformed"] = self._sock.malformed
        if self._bucket is not None:
            summary["discarded_s"] = round(self._bucket.discarded_s, 3)
        log_tail = self._engine.log_tail() if self._engine is not None else []
        if control is not None and sl is not None:
            control.final(sl.slot, summary, log_tail, deadline=drain_deadline,
                          lease_id=sl.lease_id)
        log.info("drain complete: %s", summary)
