"""Pydantic v2 request/response models for the operator and agent APIs.

Response models never carry secret material (a test asserts no HEC token or
other secret appears in any GET body). Request models validate the shapes the
contract defines; the agent-facing slice / heartbeat-command models must match
``docs/WORKER-CONTRACT.md`` and the worker's ``SpecSlice.from_claim`` /
``ControlClient.heartbeat`` byte-for-byte on the wire.

Field names on the agent models mirror the JSON keys the worker sends and
expects exactly; do not rename them without updating the worker.
"""

from __future__ import annotations

import datetime
import re
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Git repo url/ref allowlists (defence against option-injection into git argv).
_ALLOWED_URL_SCHEMES = ("https://", "ssh://", "git://", "file://")
_SCP_URL_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._/-]+$")

# Engines the control plane can register/run on a spec. Kept in step with
# ``server.engines.known.ENGINES`` (imported lazily in the validator to avoid a
# heavy import at module load).
from .engines.known import ENGINES as _KNOWN_ENGINES  # noqa: E402

# --------------------------------------------------------------------------- #
# Shared config: allow ORM attribute reads for response models.
# --------------------------------------------------------------------------- #

_ORM = ConfigDict(from_attributes=True)


# --------------------------------------------------------------------------- #
# Targets
# --------------------------------------------------------------------------- #

class TargetCreate(BaseModel):
    name: str
    hec_url: str
    token: str = Field(repr=False)  # secret in; never echoed back
    default_index: Optional[str] = None
    env_tag: str = "lab"
    max_concurrent_gb_day: Optional[float] = None
    verify_tls: bool = True


class TargetUpdate(BaseModel):
    """Partial target update (PATCH). Every field is optional; only the fields
    present in the request body are changed. ``token`` is write-only: send a new
    value to rotate the HEC token, or omit it (or send an empty string) to keep
    the stored one. ``max_concurrent_gb_day`` sent as null clears the cap."""

    name: Optional[str] = None
    hec_url: Optional[str] = None
    token: Optional[str] = Field(default=None, repr=False)
    default_index: Optional[str] = None
    env_tag: Optional[str] = None
    max_concurrent_gb_day: Optional[float] = None
    verify_tls: Optional[bool] = None


class TargetOut(BaseModel):
    """Target view. No token field exists here by construction."""

    model_config = _ORM

    id: int
    name: str
    hec_url: str
    default_index: Optional[str] = None
    verify_tls: bool
    env_tag: str
    max_concurrent_gb_day: Optional[float] = None
    health_state: str
    health_detail: Optional[str] = None
    last_health_at: Optional[datetime.datetime] = None
    lifetime_gb: float
    created_at: datetime.datetime


class TargetTestResult(BaseModel):
    ok: bool
    health: Optional[str] = None
    auth: Optional[str] = None
    latency_ms: Optional[float] = None
    detail: Optional[str] = None


# --------------------------------------------------------------------------- #
# Repos (git repo sync for sample packs)
# --------------------------------------------------------------------------- #

class RepoCreate(BaseModel):
    """Register a git repo. ``secret`` is a PAT or deploy key: write-only, never
    echoed. ``auth_kind`` selects how it is applied (none | pat | deploy_key)."""

    url: str
    auth_kind: str = "none"  # none | pat | deploy_key
    secret: Optional[str] = Field(default=None, repr=False)  # write-only credential
    default_ref: str = "main"
    trusted_code: bool = False

    @field_validator("url")
    @classmethod
    def _validate_url(cls, v):
        # type: (str) -> str
        # An unvalidated url reaches `git clone <url>` as a positional; a value
        # beginning with '-' would be parsed as an option and the ext:: transport
        # runs arbitrary commands. Allowlist real transports and reject a leading
        # dash. (GIT_ALLOW_PROTOCOL and a '--' argv guard back this up in sync.py.)
        v = (v or "").strip()
        if not v:
            raise ValueError("url is required")
        if v.startswith("-"):
            raise ValueError("url must not start with '-'")
        if not (v.startswith(_ALLOWED_URL_SCHEMES) or _SCP_URL_RE.match(v)):
            raise ValueError(
                "url must be https://, ssh://, git://, file:// or scp-style "
                "user@host:path")
        return v

    @field_validator("default_ref")
    @classmethod
    def _validate_default_ref(cls, v):
        # type: (str) -> str
        v = (v or "").strip() or "main"
        if v.startswith("-") or not _SAFE_REF_RE.match(v):
            raise ValueError(
                "default_ref may contain only letters, digits, '.', '_', '/', "
                "'-' and must not start with '-'")
        return v

    @field_validator("auth_kind")
    @classmethod
    def _validate_auth_kind(cls, v):
        # type: (str) -> str
        v = (v or "none").strip()
        if v not in ("none", "pat", "deploy_key"):
            raise ValueError("auth_kind must be none, pat or deploy_key")
        return v


class RepoOut(BaseModel):
    """Repo view. No credential field exists here by construction; ``has_secret``
    reports only whether a credential is stored, never its value.
    ``webhook_secret`` is returned once on create so the operator can configure
    the GitHub webhook; it is not a target/HEC secret."""

    model_config = _ORM

    id: int
    url: str
    auth_kind: str
    has_secret: bool
    default_ref: str
    head_sha: Optional[str] = None
    last_synced_at: Optional[datetime.datetime] = None
    sync_error: Optional[str] = None
    trusted_code: bool
    created_at: datetime.datetime


class RepoCreated(RepoOut):
    """Create response: adds the webhook secret once (so it can be configured on
    the GitHub side). Subsequent GETs never include it."""

    webhook_secret: Optional[str] = None


class RepoSyncResult(BaseModel):
    """Result of a sync (manual or webhook-triggered)."""

    head_sha: Optional[str] = None
    packs_indexed: int
    lint_failures: int


# --------------------------------------------------------------------------- #
# Packs
# --------------------------------------------------------------------------- #

class PackCreate(BaseModel):
    name: str
    source_path: str
    description: Optional[str] = None


# ``POST /api/packs/upload`` has no request model here by design: it is a
# multipart/form-data request (a ``file`` archive part plus optional ``name`` /
# ``description`` form fields), which FastAPI binds via File()/Form() in the
# route rather than a JSON body model. Its response is :class:`PackOut` — an
# uploaded pack is an ordinary local pack row, and the lint outcome rides the
# same ``lint_status`` / ``lint_errors_json`` fields every other pack uses, so
# the operator sees WHY a bad pack failed lint in the create response itself.


class PackOut(BaseModel):
    model_config = _ORM

    id: int
    name: str
    source_path: str
    description: Optional[str] = None
    tags_json: Optional[Any] = None
    engines_json: Optional[Any] = None
    sourcetypes_json: Optional[Any] = None
    stanza_count: Optional[int] = None
    est_bytes_per_event: Optional[float] = None
    declared_per_day_gb: Optional[float] = None
    verified: bool
    lint_status: str
    lint_errors_json: Optional[Any] = None
    repo_id: Optional[int] = None
    indexed_sha: Optional[str] = None
    created_at: datetime.datetime
    # Lives under STOKER_BUILTIN_PACKS_DIR: ships with the image and cannot be
    # deleted (it re-registers at boot). Computed, not stored.
    builtin: bool = False
    # Its ``mode = replay`` stanzas, read from eventgen.conf. A backfill
    # leaves these out: a replay cannot be held to a past range. Computed.
    replay_stanzas: List[str] = Field(default_factory=list)


class PackRename(BaseModel):
    """``PATCH /api/packs/{id}``: the pack's new name."""

    name: str


class PackRenameOut(PackOut):
    """The renamed pack, plus what happened to its copy in the pack source.

    ``warning`` is set when the bucket could not follow (read-only source, a
    refused write or delete): the rename stands, but the old archive is
    still there and comes back under the old name at the next boot.
    """

    old_name: str
    remote_key: Optional[str] = None
    old_remote_key: Optional[str] = None
    old_remote_removed: bool = False
    warning: Optional[str] = None


class PackPreview(BaseModel):
    """Stanza names plus the first sample lines, for the operator preview."""

    stanzas: List[str]
    sample_lines: Dict[str, List[str]] = Field(default_factory=dict)
    lint_status: str
    lint_errors: List[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Metric packs (UI-authored `metricgen` config -> engine: metrics)
# --------------------------------------------------------------------------- #

class MetricPackCreate(BaseModel):
    """Create/update a metric pack from a builder `metricgen` config.

    ``config`` is the whole ``metricgen`` object (``resolution_s``,
    ``tz_offset_hours``, ``seed``, ``dimensions``, ``metrics``); it is validated
    by ``bundles.lint_metrics_config`` at the route, not schema-enforced here, so
    the flexible pattern/scale shapes stay open.
    """

    name: str
    description: Optional[str] = None
    config: Dict[str, Any]


class MetricPackDetail(BaseModel):
    """A metric pack with its builder config, for the editor."""

    id: int
    name: str
    description: Optional[str] = None
    engines_json: Optional[Any] = None
    sourcetypes_json: Optional[Any] = None
    verified: bool
    lint_status: str
    lint_errors_json: Optional[Any] = None
    created_at: datetime.datetime
    config: Dict[str, Any]
    series_count: int


class MetricPreviewRequest(BaseModel):
    """Preview one metric's daily curve from an (in-progress) builder config."""

    config: Dict[str, Any]
    metric: Optional[str] = None                 # name; default = first metric
    cell: Optional[Dict[str, str]] = None        # a dimension combo for scaling
    points: int = 96                             # samples across 24 h


class MetricPreviewPoint(BaseModel):
    hour: float
    activity: float
    center: float
    value: float


class MetricPreviewResponse(BaseModel):
    metric: str
    unit: Optional[str] = None
    kind: str
    guides: Dict[str, float]                      # {min, p95, max} (cell-scaled)
    points: List[MetricPreviewPoint]
    series_count: int


class PackPreviewRun(BaseModel):
    """Rendered preview events from a pack (no fleet, no HEC target).

    A lightweight in-process render of ``n`` events by cycling the pack's sample
    lines and applying the common token replacements (timestamp / ipv4 /
    integer). For pack authoring and the new-job wizard; not a load path."""

    events: List[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Fleets (deployment targets a spec's ``fleet`` name resolves against)
# --------------------------------------------------------------------------- #

class FleetOut(BaseModel):
    """A registered fleet, for the spec wizard's fleet picker.

    ``config`` is a REDACTED view of ``fleets.config_json``: only a small
    allowlist of addressing keys (namespace, kube context, Portainer endpoint,
    ...) is exposed, never credential material (the EKS fleet design stores
    encrypted access keys in ``config_json``, which must not leave the server,
    even as ciphertext).

    ``ceilings`` maps each engine with a ceiling table to its EFFECTIVE
    per-worker ceilings on THIS fleet (built-in defaults overlaid with env
    config and the fleet's own ``config_json`` override — see
    engines.ceilings.resolve_ceilings). A null bound means it is disabled. The
    wizard reads these so its live arithmetic always matches the submit guard.
    """

    id: int
    name: str
    driver: str
    config: Optional[Dict[str, Any]] = None
    ceilings: Optional[Dict[str, Dict[str, Optional[float]]]] = None
    created_at: datetime.datetime


# --------------------------------------------------------------------------- #
# Specs (Appendix A JobSpec)
# --------------------------------------------------------------------------- #

_EVENTGEN_IMPLS = ("auto", "firebox", "python")


def _normalise_impl(v):
    # type: (Optional[str]) -> Optional[str]
    """``auto``/blank -> None (the worker's default), else a known implementation."""
    if v is None:
        return None
    v = v.strip().lower()
    if v in ("", "auto"):
        return None
    if v not in _EVENTGEN_IMPLS:
        raise ValueError("eventgen_impl must be one of %s" % ", ".join(_EVENTGEN_IMPLS))
    return v


def _normalise_shape(v):
    # type: (Optional[str]) -> Optional[str]
    """``flat``/blank -> None (the historical default), ``pack`` kept."""
    if v is None:
        return None
    v = v.strip().lower()
    if v in ("", "flat"):
        return None
    if v != "pack":
        raise ValueError("rate_shape must be flat or pack")
    return v


class SpecCreate(BaseModel):
    name: str
    pack_id: int
    # Additional pack ids to merge with ``pack_id`` into one bundle at run time
    # (eventgen packs only; the route validates and the submit gate enforces).
    # Omitted/None/empty = the classic single-pack spec.
    extra_pack_ids: Optional[List[int]] = None
    target_id: int
    ref: str = "local"
    engine: str = "eventgen"  # eventgen | rawreplay
    overrides: Optional[Dict[str, str]] = None
    rate_mode: str = "eps"  # eps | per_day_gb | count_interval
    rate_value: Optional[float] = None
    interval_s: Optional[int] = None
    workers: int = 1
    duration_s: Optional[int] = None
    fleet: str = "swarm-local"
    strict_release: bool = False
    driver_opts: Optional[Dict[str, Any]] = None
    # Which eventgen implementation the workers run: auto (firebox when the
    # image carries it, else the vendored Python eventgen), firebox (required)
    # or python (forced). Stored as None for auto; ignored by other engines.
    eventgen_impl: Optional[str] = None
    # False keeps the classic socket envelope even with firebox
    # (STOKER_FAST_ENVELOPE=0); None/True = the HEC-line envelope default.
    fast_envelope: Optional[bool] = None
    # flat (default) or pack: follow the pack's time-of-day maps with the
    # configured eps as the average (eventgen eps runs only).
    rate_shape: Optional[str] = None

    @field_validator("eventgen_impl")
    @classmethod
    def _validate_eventgen_impl(cls, v):
        # type: (Optional[str]) -> Optional[str]
        return _normalise_impl(v)

    @field_validator("rate_shape")
    @classmethod
    def _validate_rate_shape(cls, v):
        # type: (Optional[str]) -> Optional[str]
        return _normalise_shape(v)

    @field_validator("engine")
    @classmethod
    def _validate_engine(cls, v):
        # type: (str) -> str
        v = (v or "eventgen").strip() or "eventgen"
        if v not in _KNOWN_ENGINES:
            raise ValueError(
                "engine must be one of %s" % ", ".join(_KNOWN_ENGINES))
        return v


class SpecUpdate(BaseModel):
    """Partial update; unset fields are left unchanged."""

    name: Optional[str] = None
    pack_id: Optional[int] = None
    # Send a list to replace the merged-pack set, [] to clear it back to a
    # single-pack spec; omit to leave it unchanged (exclude_unset semantics).
    extra_pack_ids: Optional[List[int]] = None
    target_id: Optional[int] = None
    ref: Optional[str] = None
    engine: Optional[str] = None
    overrides: Optional[Dict[str, str]] = None
    rate_mode: Optional[str] = None
    rate_value: Optional[float] = None
    interval_s: Optional[int] = None
    workers: Optional[int] = None
    duration_s: Optional[int] = None
    fleet: Optional[str] = None
    strict_release: Optional[bool] = None
    driver_opts: Optional[Dict[str, Any]] = None
    # Send "auto" (or null) to clear back to the worker default.
    eventgen_impl: Optional[str] = None
    fast_envelope: Optional[bool] = None
    rate_shape: Optional[str] = None

    @field_validator("eventgen_impl")
    @classmethod
    def _validate_eventgen_impl(cls, v):
        # type: (Optional[str]) -> Optional[str]
        return _normalise_impl(v)

    @field_validator("rate_shape")
    @classmethod
    def _validate_rate_shape(cls, v):
        # type: (Optional[str]) -> Optional[str]
        return _normalise_shape(v)

    @field_validator("engine")
    @classmethod
    def _validate_engine(cls, v):
        # type: (Optional[str]) -> Optional[str]
        if v is None:
            return v
        v = v.strip()
        if v not in _KNOWN_ENGINES:
            raise ValueError(
                "engine must be one of %s" % ", ".join(_KNOWN_ENGINES))
        return v


class SpecOut(BaseModel):
    model_config = _ORM

    id: int
    name: str
    pack_id: int
    extra_pack_ids_json: Optional[List[int]] = None
    target_id: int
    ref: str
    engine: str
    overrides_json: Optional[Dict[str, Any]] = None
    rate_mode: str
    rate_value: Optional[float] = None
    interval_s: Optional[int] = None
    workers: int
    duration_s: Optional[int] = None
    fleet: str
    strict_release: bool
    driver_opts_json: Optional[Dict[str, Any]] = None
    eventgen_impl: Optional[str] = None
    fast_envelope: Optional[bool] = None
    rate_shape: Optional[str] = None
    created_at: datetime.datetime
    # Filled by GET /specs only (the list), so a batch of specs can be checked
    # at a glance for which have run and how the latest run ended. Other routes
    # leave the defaults.
    run_count: int = 0
    last_run: Optional["SpecLastRun"] = None


class SpecLastRun(BaseModel):
    """The most recent run of a spec, as the specs list shows it."""

    id: int
    state: str
    created_at: datetime.datetime
    t0: Optional[datetime.datetime] = None
    ended_at: Optional[datetime.datetime] = None
    end_reason: Optional[str] = None


SpecOut.model_rebuild()


class SpecEstimate(BaseModel):
    """Per-worker share, ceiling headroom and approximate rates for the UI."""

    workers: int
    rate_mode: str
    per_worker_share: Optional[float] = None
    per_worker_eps: Optional[float] = None
    per_worker_gb_day: Optional[float] = None
    ceiling_pct: Optional[float] = None
    ceiling_limit: Optional[float] = None
    limiting_factor: Optional[str] = None
    ok: bool
    suggested_workers: Optional[int] = None
    detail: Optional[str] = None
    # The EFFECTIVE per-worker ceilings the check ran against (built-in table
    # overlaid with env config and the spec's fleet override — see
    # engines.ceilings.resolve_ceilings). None = the engine has no ceiling
    # table at all; a null bound inside means that bound is disabled. The UI
    # uses these instead of its hardcoded mirror of the defaults.
    ceilings: Optional[Dict[str, Optional[float]]] = None


# --------------------------------------------------------------------------- #
# Runs
# --------------------------------------------------------------------------- #

class RunLaunch(BaseModel):
    """Body for POST /specs/{id}/run: last-minute override values.

    A **backfill** run generates history (events stamped at their historical
    time) then finishes. Give it a window one of two ways:

    * ``backfill_window_s`` - the last N seconds, ending now.
    * ``backfill_start_s`` + ``backfill_end_s`` - an explicit epoch range, for
      "January to April" rather than "the last 90 days". Supplying both wins.

    Delivery runs at ``backfill_cap_eps``, defaulting to the instance's
    ``STOKER_BACKFILL_CAP_EPS`` and then to DEFAULT_BACKFILL_CAP_EPS. That is a
    whole-run rate shared across the fleet, not a per-worker one.
    """

    overrides: Optional[Dict[str, str]] = None
    backfill_window_s: Optional[int] = None
    # An explicit historical range (epoch seconds). Both or neither.
    backfill_start_s: Optional[float] = None
    backfill_end_s: Optional[float] = None
    backfill_resolution_s: Optional[float] = None   # metrics coarse step
    backfill_cap_eps: Optional[float] = None         # delivery ceiling (not a forced rate)


class BackfillEstimateRequest(BaseModel):
    window_s: Optional[int] = None
    start_s: Optional[float] = None
    end_s: Optional[float] = None
    resolution_s: Optional[float] = None
    cap_eps: Optional[float] = None


class BackfillEstimate(BaseModel):
    engine: str
    events: int
    bytes: Optional[int] = None
    seconds: float                                   # est. delivery time at deliver_eps
    cap_eps: float                                   # the ceiling
    deliver_eps: float                               # actual delivery rate (spec eps, clamped)
    density_eps: Optional[float] = None              # how dense the history is
    series: Optional[int] = None                     # metrics only
    warning: str
    # Replay stanzas the backfill leaves out (see RunCreated).
    skipped_stanzas: List[str] = Field(default_factory=list)
    # Why the estimate is less certain than it looks, when it is.
    detail: Optional[str] = None


class RunCreated(BaseModel):
    run_id: int
    state: str
    # A backfill run's replay stanzas, switched off for the run because a
    # replay cannot be held to a past range. Empty otherwise.
    backfill_skipped_stanzas: List[str] = Field(default_factory=list)


class LeaseOut(BaseModel):
    """A lease roster entry (non-secret). ``final_log_tail`` is exposed via
    the logs endpoint, not here."""

    model_config = _ORM

    slot: int
    lease_id: str
    share_json: Optional[Dict[str, Any]] = None
    holder: Optional[str] = None
    node: Optional[str] = None
    state: str
    last_heartbeat_at: Optional[datetime.datetime] = None
    effective_t0: Optional[datetime.datetime] = None
    restarts: int


class RunEventOut(BaseModel):
    model_config = _ORM

    ts: datetime.datetime
    actor: str
    kind: str
    detail_json: Optional[Any] = None


class RunOut(BaseModel):
    """Run summary (list view)."""

    model_config = _ORM

    id: int
    spec_id: int
    state: str
    degraded: bool
    resolved_sha: Optional[str] = None
    bundle_id: Optional[int] = None
    started_by: Optional[str] = None
    created_at: datetime.datetime
    t0: Optional[datetime.datetime] = None
    ended_at: Optional[datetime.datetime] = None
    end_reason: Optional[str] = None
    totals_json: Optional[Any] = None
    # Operator pause: when the current pause began (null while not paused) and
    # seconds spent in earlier pauses.
    paused_at: Optional[datetime.datetime] = None
    paused_s: float = 0.0


class RunDetail(RunOut):
    """Run detail (single view): adds the frozen snapshot, roster and events."""

    spec_snapshot_json: Optional[Any] = None
    leases: List[LeaseOut] = Field(default_factory=list)
    events: List[RunEventOut] = Field(default_factory=list)


class MetricSampleOut(BaseModel):
    model_config = _ORM

    slot: int
    ts: datetime.datetime
    events_total: Optional[int] = None
    bytes_total: Optional[int] = None
    eps: Optional[float] = None
    bps: Optional[float] = None
    hec_2xx: Optional[int] = None
    hec_4xx: Optional[int] = None
    hec_5xx: Optional[int] = None
    hec_timeouts: Optional[int] = None
    retries: Optional[int] = None
    queue_depth: Optional[int] = None
    lag_s: Optional[float] = None
    rss_mb: Optional[float] = None
    cpu_pct: Optional[float] = None
    engine_cpu_pct: Optional[float] = None
    engine_threads: Optional[int] = None
    cpu_limit_cores: Optional[float] = None


class MetricsOut(BaseModel):
    run_id: int
    resolution: str
    window: str
    samples: List[MetricSampleOut] = Field(default_factory=list)


class ProgressPoint(BaseModel):
    ts: int  # epoch milliseconds
    done: int


class RunProgressOut(BaseModel):
    """How far a bounded run has got and when it should finish.

    ``kind``: ``backfill`` (events done against events planned, finish from
    the actual rate), ``duration`` (a live run that ends on the clock) or
    ``unbounded`` (nothing to estimate).
    """

    run_id: int
    state: str
    kind: str
    started_at: Optional[datetime.datetime] = None
    target_eps: Optional[float] = None
    rate_window_s: float
    planned_events: Optional[int] = None
    done_events: Optional[int] = None
    remaining_events: Optional[int] = None
    fraction: Optional[float] = None
    recent_eps: Optional[float] = None
    stale: bool = False
    eta_s: Optional[float] = None
    expected_end: Optional[datetime.datetime] = None
    target_end: Optional[datetime.datetime] = None
    series: List[ProgressPoint] = Field(default_factory=list)


class RunLogsOut(BaseModel):
    run_id: int
    slot: Optional[int] = None
    tail: int
    lines: List[str] = Field(default_factory=list)


class StopRequest(BaseModel):
    force: bool = False


class ScaleRequest(BaseModel):
    workers: int


class RescaleRequest(BaseModel):
    rate_value: float


# --------------------------------------------------------------------------- #
# Agent-facing API (must match the worker on the wire)
# --------------------------------------------------------------------------- #

class ClaimRequest(BaseModel):
    """Body of POST /api/agent/runs/{run_id}/claim (from the worker)."""

    holder: str
    hint_slot: Optional[int] = None
    protocol_version: int = 1


class BundleRef(BaseModel):
    url: str
    sha256: Optional[str] = None


class HecSlice(BaseModel):
    """The ``hec`` object in a slice. The HEC token is NEVER here (the driver
    projects it as an env var; see the worker contract)."""

    url: str
    index: Optional[str] = None
    sourcetype: Optional[str] = None
    gzip: bool = True
    ack: bool = False


class TelemetrySlice(BaseModel):
    interval_s: float = 5


class PackSourceInfo(BaseModel):
    """Where packs are mirrored to and from (``STOKER_PACK_SOURCE``).

    Reported so the Packs page can say whether pushing is possible at all,
    instead of the whole feature being an invisible side effect of two
    environment variables. ``location`` is an ``s3://bucket/prefix`` or a
    directory and never carries credentials: boto3 takes those from its own
    chain. ``error`` is set when the source is configured but unusable (a typo,
    an s3 source in an image without boto3), which belongs on the page rather
    than in a log nobody reads.
    """

    configured: bool
    writable: bool
    kind: Optional[str] = None          # s3 | directory
    location: Optional[str] = None
    error: Optional[str] = None


class PackPublishResult(BaseModel):
    """The outcome of pushing one pack to the pack source."""

    published: bool
    key: Optional[str] = None
    location: Optional[str] = None
    detail: Optional[str] = None


class BackfillSlice(BaseModel):
    """The ``backfill`` object in a slice: the historical window the worker fills.

    Present only on a backfill run. ``start_s`` / ``end_s`` are epoch seconds and
    need not end at now (an arbitrary historical range is the point);
    ``resolution_s`` is the metrics step (null for eventgen, which derives its
    window from ``end_s - start_s``). ``density_eps`` is how dense the history
    should be, fleet-wide, which is NOT the delivery rate in ``share``: the
    engine generates at the density, the token bucket releases at the share.
    Every field is declared here or the claim's response_model strips it (see
    :func:`server.lifecycle.build_slice`)."""

    start_s: float
    end_s: float
    resolution_s: Optional[float] = None
    density_eps: Optional[float] = None


class SpecSliceOut(BaseModel):
    """The claim response: the worker's share of a run.

    Mirrors ``docs/WORKER-CONTRACT.md`` and ``SpecSlice.from_claim`` exactly.
    ``share`` carries exactly one key (eps | per_day_gb | count). ``effective_t0``
    is an ISO 8601 Z string or null. No secret fields.
    """

    run_id: int
    slot: int
    total_workers: int
    lease_id: str
    engine: str
    bundle: BundleRef
    share: Dict[str, float]
    duration_s: Optional[float] = None
    hec: HecSlice
    overrides: Dict[str, str] = Field(default_factory=dict)
    telemetry: TelemetrySlice = Field(default_factory=TelemetrySlice)
    released: bool = False
    effective_t0: Optional[str] = None
    # Present only on a backfill run; None otherwise. MUST be declared or the
    # response_model silently drops the backfill window from every claim.
    backfill: Optional[BackfillSlice] = None
    # "pack" on a shaped eps run; absent otherwise. Declared for the same reason.
    rate_shape: Optional[str] = None


class ReadyRequest(BaseModel):
    slot: int
    lease_id: Optional[str] = None


class HeartbeatRequest(BaseModel):
    """Body of POST heartbeat. Counters are parsed defensively (all optional);
    unknown extra keys are ignored so a newer worker never 422s an old server."""

    model_config = ConfigDict(extra="ignore")

    slot: int
    lease_id: Optional[str] = None
    protocol_version: int = 1
    state: Optional[str] = None
    events_total: Optional[int] = None
    bytes_total: Optional[int] = None
    eps: Optional[float] = None
    bps: Optional[float] = None
    hec_2xx: Optional[int] = None
    hec_4xx: Optional[int] = None
    hec_5xx: Optional[int] = None
    hec_timeouts: Optional[int] = None
    retries: Optional[int] = None
    dropped: Optional[int] = None
    queue_depth: Optional[int] = None
    lag_s: Optional[float] = None
    rss_mb: Optional[float] = None
    cpu_pct: Optional[float] = None
    engine_cpu_pct: Optional[float] = None
    engine_threads: Optional[int] = None
    cpu_limit_cores: Optional[float] = None
    auth_failed: Optional[bool] = None


class HeartbeatCommand(BaseModel):
    """The heartbeat response command.

    ``command`` is one of continue | release | retarget | drain | superseded.
    ``t0`` accompanies release (ISO 8601 Z), ``share`` accompanies retarget, and
    ``jwt`` may ride any response for a rolling refresh. ``exclude_none`` at
    serialisation keeps the body minimal (the worker reads only what it needs).
    """

    model_config = ConfigDict(extra="ignore")

    command: str
    t0: Optional[str] = None
    share: Optional[Dict[str, float]] = None
    jwt: Optional[str] = Field(default=None, repr=False)


class FinalRequest(BaseModel):
    slot: int
    # The holder's lease id, so the control plane can fence a superseded worker's
    # final (its slot reclaimed after a lapse) exactly as ready/heartbeat do.
    # Optional for backward compatibility with a worker that predates the field.
    lease_id: Optional[str] = None
    summary: Dict[str, Any] = Field(default_factory=dict)
    log_tail: List[str] = Field(default_factory=list)


class Empty(BaseModel):
    """Empty ``{}`` response body (ready / final / heartbeat-less acks)."""


# --------------------------------------------------------------------------- #
# Auth (local users + trusted-proxy SSO)
# --------------------------------------------------------------------------- #

# Allowed roles, most to least privileged; mirrors config.VALID_ROLES.
_AUTH_ROLES = ("viewer", "operator", "admin")


class UserOut(BaseModel):
    """A user view for the operator API. The password hash never appears here
    (there is no field for it by construction) and is never serialised.

    ``id`` / ``created_at`` are optional so a **transient API-token principal**
    (``source="token"``, ``id=None``, no persisted row) also serialises when it
    reaches ``/api/auth/me`` or ``/api/auth/status``; a real user always carries
    both, so this is a widening that changes no persisted-user response."""

    model_config = _ORM

    id: Optional[int] = None
    username: str
    email: Optional[str] = None
    role: str
    source: str  # local | proxy | token
    active: bool
    created_at: Optional[datetime.datetime] = None
    last_login_at: Optional[datetime.datetime] = None


class UserCreate(BaseModel):
    """Create a local user (admin only). ``password`` is write-only and never
    echoed back; a proxy user is created implicitly, not through this shape."""

    username: str
    password: str = Field(repr=False)
    role: str = "operator"
    email: Optional[str] = None

    @field_validator("username")
    @classmethod
    def _validate_username(cls, v):
        # type: (str) -> str
        v = (v or "").strip()
        if not v:
            raise ValueError("username is required")
        if len(v) > 255:
            raise ValueError("username must be at most 255 characters")
        return v

    @field_validator("password")
    @classmethod
    def _validate_password(cls, v):
        # type: (str) -> str
        if not v:
            raise ValueError("password is required")
        return v

    @field_validator("role")
    @classmethod
    def _validate_role(cls, v):
        # type: (str) -> str
        v = (v or "operator").strip()
        if v not in _AUTH_ROLES:
            raise ValueError("role must be one of %s" % ", ".join(_AUTH_ROLES))
        return v


class UserUpdate(BaseModel):
    """Partial update of a user (admin only). Unset fields are left unchanged.
    ``password`` is write-only; setting it rehashes the account's credential."""

    role: Optional[str] = None
    password: Optional[str] = Field(default=None, repr=False)
    active: Optional[bool] = None
    email: Optional[str] = None

    @field_validator("role")
    @classmethod
    def _validate_role(cls, v):
        # type: (Optional[str]) -> Optional[str]
        if v is None:
            return v
        v = v.strip()
        if v not in _AUTH_ROLES:
            raise ValueError("role must be one of %s" % ", ".join(_AUTH_ROLES))
        return v

    @field_validator("password")
    @classmethod
    def _validate_password(cls, v):
        # type: (Optional[str]) -> Optional[str]
        if v is None:
            return v
        if not v:
            raise ValueError("password must not be empty")
        return v


class LoginRequest(BaseModel):
    """Body of ``POST /api/auth/login``. Password is write-only."""

    username: str
    password: str = Field(repr=False)


class SetupRequest(BaseModel):
    """Body of ``POST /api/auth/setup``: create the very first admin.

    Only honoured when zero users exist; the created user is always an admin.
    Password is write-only.
    """

    username: str
    password: str = Field(repr=False)

    @field_validator("username")
    @classmethod
    def _validate_username(cls, v):
        # type: (str) -> str
        v = (v or "").strip()
        if not v:
            raise ValueError("username is required")
        if len(v) > 255:
            raise ValueError("username must be at most 255 characters")
        return v

    @field_validator("password")
    @classmethod
    def _validate_password(cls, v):
        # type: (str) -> str
        if not v:
            raise ValueError("password is required")
        return v


# --------------------------------------------------------------------------- #
# API tokens (non-interactive bearer credentials)
# --------------------------------------------------------------------------- #

class ApiTokenCreate(BaseModel):
    """Create an API token (admin only).

    ``name`` is a unique human label. ``role`` is the authorisation the token
    grants (viewer | operator | admin). ``expires_in_days`` optionally sets a
    hard expiry that many days from now; omit for a non-expiring token.
    """

    name: str
    role: str = "viewer"
    expires_in_days: Optional[int] = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v):
        # type: (str) -> str
        v = (v or "").strip()
        if not v:
            raise ValueError("name is required")
        if len(v) > 255:
            raise ValueError("name must be at most 255 characters")
        return v

    @field_validator("role")
    @classmethod
    def _validate_role(cls, v):
        # type: (str) -> str
        v = (v or "viewer").strip()
        if v not in _AUTH_ROLES:
            raise ValueError("role must be one of %s" % ", ".join(_AUTH_ROLES))
        return v

    @field_validator("expires_in_days")
    @classmethod
    def _validate_expires(cls, v):
        # type: (Optional[int]) -> Optional[int]
        if v is None:
            return v
        if v <= 0:
            raise ValueError("expires_in_days must be a positive integer")
        return v


class ApiTokenOut(BaseModel):
    """Token metadata (list / management view). Never carries the secret or its
    hash: there is no field for either by construction, so a listing can never
    leak a usable credential."""

    model_config = _ORM

    id: int
    name: str
    role: str
    prefix: str = Field(validation_alias="token_prefix")
    created_by: Optional[str] = None
    created_at: datetime.datetime
    expires_at: Optional[datetime.datetime] = None
    last_used_at: Optional[datetime.datetime] = None
    revoked_at: Optional[datetime.datetime] = None


class ApiTokenCreated(BaseModel):
    """Create response: the ONLY place the plaintext ``token`` is returned.

    The secret is shown once here and is unrecoverable afterwards (only its hash
    is stored). ``prefix`` is the display label that later appears in listings."""

    id: int
    name: str
    role: str
    token: str = Field(repr=False)  # the plaintext secret, returned once
    prefix: str
    created_at: datetime.datetime
    expires_at: Optional[datetime.datetime] = None


class AuthStatus(BaseModel):
    """Public login-page status (safe when unauthenticated).

    * ``authenticated`` — whether this request already carries a valid session
      or a trusted-proxy identity.
    * ``setup_needed`` — zero users exist and no proxy trust is configured, so
      the first-access setup flow should be shown.
    * ``sso_enabled`` — a trusted proxy is configured, so an SSO sign-in path
      exists (the UI may offer it / rely on the proxy redirect).
    * ``user`` — the resolved user when authenticated, else null.
    """

    authenticated: bool
    setup_needed: bool
    sso_enabled: bool
    user: Optional[UserOut] = None




# --------------------------------------------------------------------------- #
# Triggers (on-demand one-shot sends)
# --------------------------------------------------------------------------- #

# A trigger is addressed by name from CI (POST /api/triggers/<name>/fire), so
# the name is kept URL-safe, and never all digits: a numeric path segment is
# read as an id.
_TRIGGER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_TRIGGER_META_KEYS = ("index", "sourcetype", "source", "host")
# Pasted events are stored on the trigger row; anything larger belongs in a pack.
TRIGGER_EVENTS_TEXT_MAX = 256 * 1024
_TRIGGER_MAX_REPLACEMENTS = 50
# Thirty days: far beyond any scheduled search window, and a guard against a
# typo that would write events into a bucket that is frozen on arrival.
_TRIGGER_MAX_OFFSET_S = 30 * 86400.0


def _validate_trigger_name(v):
    # type: (str) -> str
    v = (v or "").strip()
    if not _TRIGGER_NAME_RE.match(v):
        raise ValueError(
            "name must be 1 to 120 characters of letters, digits, '.', '_' or "
            "'-', starting with a letter or digit")
    if v.isdigit():
        raise ValueError("name must not be all digits (it would be read as an id)")
    return v


def _validate_trigger_overrides(v):
    # type: (Optional[Dict[str, Any]]) -> Optional[Dict[str, str]]
    if v is None:
        return None
    unknown = sorted(k for k in v if k not in _TRIGGER_META_KEYS)
    if unknown:
        raise ValueError(
            "overrides accepts only %s; got %s"
            % (", ".join(_TRIGGER_META_KEYS), ", ".join(unknown)))
    return {k: str(val).strip() for k, val in v.items()
            if val is not None and str(val).strip()}


class TriggerReplacement(BaseModel):
    """A literal find-and-replace applied to every event's text before it is
    sent: swap a capture's user, host or address for one your own detection,
    asset list or identity list knows."""

    find: str = Field(min_length=1, max_length=500)
    replace: str = Field(default="", max_length=500)


class TriggerOptions(BaseModel):
    """When a trigger's events land, and how they are sent.

    * ``count`` - events to render (an eventgen pack only; a replay pack or
      pasted events send what they hold, once).
    * ``window_s`` - fit the events into this many seconds. ``null`` keeps the
      recorded gaps, ``0`` lands everything at one instant.
    * ``backdate_s`` - end the timeline this long ago instead of now, for a
      scheduled search whose window stops short of now.
    * ``rewrite_timestamps`` - also move the ISO 8601 / syslog timestamps
      inside each event's text (replay and pasted events), so an event opened
      in Splunk reads as having happened when its ``_time`` says. On by
      default; off sends the events byte-for-byte (``_time`` is right either
      way, it travels separately).
    * ``tag_events`` - stamp ``stoker_fire_id`` and ``stoker_trigger`` on each
      event as indexed fields, so one fire's events can be found exactly.
    * ``replacements`` - literal find-and-replace pairs, applied in order.
    """

    count: int = Field(default=1, ge=1)
    window_s: Optional[float] = Field(default=None, ge=0, le=_TRIGGER_MAX_OFFSET_S)
    backdate_s: float = Field(default=0.0, ge=0, le=_TRIGGER_MAX_OFFSET_S)
    rewrite_timestamps: bool = True
    tag_events: bool = True
    replacements: List[TriggerReplacement] = Field(
        default_factory=list, max_length=_TRIGGER_MAX_REPLACEMENTS)


class _TriggerBody(BaseModel):
    """What a trigger sends and where. Exactly one of ``pack_id`` (a replay
    pack's dataset, or an eventgen pack to render) and ``events`` (events
    pasted in, one per line) is set."""

    pack_id: Optional[int] = None
    events: Optional[str] = Field(default=None, max_length=TRIGGER_EVENTS_TEXT_MAX)
    target_id: int
    overrides: Optional[Dict[str, str]] = None
    options: TriggerOptions = Field(default_factory=TriggerOptions)

    @field_validator("overrides", mode="before")
    @classmethod
    def _clean_overrides(cls, v):
        # type: (Any) -> Any
        return _validate_trigger_overrides(v)

    @field_validator("events")
    @classmethod
    def _blank_events_is_none(cls, v):
        # type: (Optional[str]) -> Optional[str]
        return v if v and v.strip() else None

    def payload_error(self):
        # type: () -> Optional[str]
        """Why the payload source is invalid, or None. Checked by the route so
        the answer is one clear sentence rather than a pydantic tree."""
        if self.pack_id is None and self.events is None:
            return "give the trigger a pack_id or some events to send"
        if self.pack_id is not None and self.events is not None:
            return "give the trigger a pack_id or events, not both"
        return None


class TriggerCreate(_TriggerBody):
    name: str
    description: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        # type: (str) -> str
        return _validate_trigger_name(v)


class TriggerUpdate(TriggerCreate):
    """PUT replaces the whole trigger (the same body as create)."""


class TriggerPreviewRequest(_TriggerBody):
    """Preview a trigger that has not been saved: the same body, no name."""

    limit: int = Field(default=20, ge=1, le=200)
    refresh_dataset: bool = False


class TriggerFireRequest(BaseModel):
    """Body for POST /triggers/{id-or-name}/fire. Every field is optional; an
    empty body fires the trigger exactly as saved. A field given here applies
    to this fire only: ``overrides`` merge over the saved ones key by key, the
    rest replace the saved value."""

    overrides: Optional[Dict[str, str]] = None
    count: Optional[int] = Field(default=None, ge=1)
    window_s: Optional[float] = Field(default=None, ge=0, le=_TRIGGER_MAX_OFFSET_S)
    backdate_s: Optional[float] = Field(default=None, ge=0, le=_TRIGGER_MAX_OFFSET_S)
    replacements: Optional[List[TriggerReplacement]] = Field(
        default=None, max_length=_TRIGGER_MAX_REPLACEMENTS)
    # Fetch a dataset_url pack's dataset again instead of using the kept copy.
    refresh_dataset: bool = False

    @field_validator("overrides", mode="before")
    @classmethod
    def _clean_overrides(cls, v):
        # type: (Any) -> Any
        return _validate_trigger_overrides(v)


class TriggerFireOut(BaseModel):
    """One firing: what was sent, where it landed and how HEC answered.

    ``search`` is an SPL search that finds exactly this fire's events. ``ok``
    is the one field a pipeline needs: every event was accepted."""

    fire_id: str
    trigger_id: int
    trigger: str
    ok: bool
    status: str  # ok | partial | failed
    fired_at: datetime.datetime
    fired_by: Optional[str] = None
    events_total: int
    events_sent: int
    bytes_sent: int
    earliest_s: Optional[float] = None
    latest_s: Optional[float] = None
    duration_ms: Optional[float] = None
    http_status: Optional[int] = None
    error: Optional[str] = None
    kind: Optional[str] = None
    payload: Optional[str] = None
    target_id: Optional[int] = None
    target: Optional[str] = None
    index: Optional[str] = None
    sourcetype: Optional[str] = None
    source: Optional[str] = None
    host: Optional[str] = None
    tagged: bool = False
    search: Optional[str] = None


class TriggerOut(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    pack_id: Optional[int] = None
    pack_name: Optional[str] = None
    # Whether the trigger carries pasted events, and how many. The text itself
    # is returned only by GET /triggers/{id} (it can be a quarter of a megabyte).
    has_events: bool = False
    events_count: int = 0
    events: Optional[str] = None
    target_id: int
    target_name: Optional[str] = None
    overrides: Dict[str, str] = Field(default_factory=dict)
    options: TriggerOptions = Field(default_factory=TriggerOptions)
    created_by: Optional[str] = None
    created_at: datetime.datetime
    fire_count: int = 0
    last_fire: Optional[TriggerFireOut] = None


class TriggerPreviewEvent(BaseModel):
    time_s: float
    event: str


class TriggerPreviewOut(BaseModel):
    """What a fire would send, without sending it."""

    kind: str  # replay | rendered | inline
    payload: str
    events_total: int
    bytes_total: int
    timestamps_parsed: int
    # Seconds between the earliest and latest recognised timestamp; null when
    # none was recognised (or for a rendered pack, which records none).
    recorded_span_s: Optional[float] = None
    earliest_s: Optional[float] = None
    latest_s: Optional[float] = None
    meta: Dict[str, str] = Field(default_factory=dict)
    notes: List[str] = Field(default_factory=list)
    events: List[TriggerPreviewEvent] = Field(default_factory=list)


__all__ = [
    # targets
    "TargetCreate", "TargetOut", "TargetTestResult",
    # repos
    "RepoCreate", "RepoOut", "RepoCreated", "RepoSyncResult",
    # packs
    "PackCreate", "PackOut", "PackPreview", "PackPreviewRun",
    # specs
    "SpecCreate", "SpecUpdate", "SpecOut", "SpecEstimate",
    # runs
    "RunLaunch", "RunCreated", "LeaseOut", "RunEventOut", "RunOut", "RunDetail",
    "MetricSampleOut", "MetricsOut", "RunLogsOut",
    "StopRequest", "ScaleRequest", "RescaleRequest",
    # agent
    "ClaimRequest", "BundleRef", "HecSlice", "TelemetrySlice", "SpecSliceOut",
    "ReadyRequest", "HeartbeatRequest", "HeartbeatCommand", "FinalRequest", "Empty",
    # auth
    "UserOut", "UserCreate", "UserUpdate", "LoginRequest", "SetupRequest", "AuthStatus",
    # api tokens
    "ApiTokenCreate", "ApiTokenOut", "ApiTokenCreated",
    # triggers
    "TriggerCreate", "TriggerUpdate", "TriggerOut", "TriggerOptions",
    "TriggerReplacement", "TriggerFireRequest", "TriggerFireOut",
    "TriggerPreviewRequest", "TriggerPreviewOut", "TriggerPreviewEvent",
]
