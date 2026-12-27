// TypeScript mirrors of server/schemas.py (Pydantic v2 response/request models).
// Field names match the API on the wire exactly. Secret fields are write-only in
// the request models and never present in the response models by construction.
//
// Datetimes arrive as ISO 8601 strings over JSON; they are typed `string` here.

// --------------------------------------------------------------------------- //
// Targets
// --------------------------------------------------------------------------- //

export interface TargetCreate {
  name: string;
  hec_url: string;
  token: string; // write-only; never echoed back
  default_index?: string | null;
  env_tag?: string; // default "lab"
  max_concurrent_gb_day?: number | null;
  verify_tls?: boolean; // default true
}

// Partial update (PATCH). Only the fields present are changed; omit `token`
// (or send "") to keep the stored HEC token, send a new value to rotate it.
export interface TargetUpdate {
  name?: string;
  hec_url?: string;
  token?: string;
  default_index?: string | null;
  env_tag?: string;
  max_concurrent_gb_day?: number | null;
  verify_tls?: boolean;
}

export interface TargetOut {
  id: number;
  name: string;
  hec_url: string;
  default_index?: string | null;
  verify_tls: boolean;
  env_tag: string;
  max_concurrent_gb_day?: number | null;
  health_state: string; // unknown | green | amber | red
  health_detail?: string | null;
  last_health_at?: string | null;
  lifetime_gb: number;
  created_at: string;
}

export interface TargetTestResult {
  ok: boolean;
  health?: string | null; // up | down
  auth?: string | null; // ok | denied | unknown | error
  latency_ms?: number | null;
  detail?: string | null;
}

// --------------------------------------------------------------------------- //
// Repos
// --------------------------------------------------------------------------- //

export type RepoAuthKind = "none" | "pat" | "deploy_key";

export interface RepoCreate {
  url: string;
  auth_kind?: RepoAuthKind; // default "none"
  secret?: string | null; // write-only credential (PAT / deploy key)
  default_ref?: string; // default "main"
  trusted_code?: boolean; // default false
}

export interface RepoOut {
  id: number;
  url: string;
  auth_kind: string;
  has_secret: boolean;
  default_ref: string;
  head_sha?: string | null;
  last_synced_at?: string | null;
  sync_error?: string | null;
  trusted_code: boolean;
  created_at: string;
}

export interface RepoCreated extends RepoOut {
  // Returned once on create so the operator can configure the GitHub webhook.
  webhook_secret?: string | null;
}

export interface RepoSyncResult {
  head_sha?: string | null;
  packs_indexed: number;
  lint_failures: number;
}

// --------------------------------------------------------------------------- //
// Packs
// --------------------------------------------------------------------------- //

export interface PackCreate {
  name: string;
  source_path: string;
  description?: string | null;
}

export interface PackOut {
  id: number;
  name: string;
  source_path: string;
  description?: string | null;
  tags_json?: string[] | null;
  engines_json?: string[] | null;
  sourcetypes_json?: string[] | null;
  stanza_count?: number | null;
  est_bytes_per_event?: number | null;
  declared_per_day_gb?: number | null;
  verified: boolean;
  lint_status: string; // ok | error
  lint_errors_json?: string[] | null;
  repo_id?: number | null;
  indexed_sha?: string | null;
  created_at: string;
  // Ships with the image (STOKER_BUILTIN_PACKS_DIR) and re-registers at boot,
  // so it cannot be deleted.
  builtin?: boolean;
  // Its `mode = replay` stanzas; a backfill leaves these out.
  replay_stanzas?: string[];
}

// DELETE /api/packs/{id}?remote=true
// PATCH /api/packs/{id}. `warning` is set when the pack source could not
// follow the rename: the old archive is still there under the old name.
export interface PackRenameOut extends PackOut {
  old_name: string;
  remote_key: string | null;
  old_remote_key: string | null;
  old_remote_removed: boolean;
  warning: string | null;
}

export interface PackDeleteResult {
  remote_key: string;
  remote_existed: boolean;
}

// Optional form fields accompanying a pack-archive upload
// (POST /api/packs/upload, multipart). Both fall back to the pack.yaml values
// (then the archive's directory name) when omitted.
export interface PackUploadMeta {
  name?: string;
  description?: string;
}

export interface PackPreview {
  stanzas: string[];
  sample_lines: Record<string, string[]>;
  lint_status: string;
  lint_errors: string[];
}

export interface PackPreviewRun {
  events: string[];
}

// Where packs are mirrored to and from (STOKER_PACK_SOURCE). `location` never
// carries credentials; `error` is set when a source is configured but unusable.
export interface PackSourceInfo {
  configured: boolean;
  writable: boolean;
  kind: string | null;          // s3 | directory
  location: string | null;
  error: string | null;
}

// The shared configuration copy (STOKER_CONFIG_SOURCE), and what it last did.
export interface ConfigSyncResult {
  at: string;
  ok: boolean;
  error?: string;
  found?: boolean;
  created?: { targets: number; repos: number; specs: number };
  skipped?: number;
  counts?: { targets: number; repos: number; specs: number };
}

export interface ConfigSourceInfo extends PackSourceInfo {
  object: string;
  last_pull: ConfigSyncResult | null;
  last_push: ConfigSyncResult | null;
  // Rows the last pull could not apply here, kept in every push.
  carried: number;
}

export interface ConfigImportReport {
  targets: number;
  repos: number;
  specs: number;
  // Absent from a control plane older than triggers.
  triggers?: number;
  skipped: string[];
  warnings: string[];
  found?: boolean;
}

export interface PackPublishResult {
  published: boolean;
  key: string | null;
  location: string | null;
  detail: string | null;
}

// --------------------------------------------------------------------------- //
// Metric packs (UI-authored `metricgen` config -> engine: metrics)
// --------------------------------------------------------------------------- //

export type MetricKind = "gauge" | "count" | "counter";

export type PatternType =
  | "constant"
  | "sine"
  | "business_hours"
  | "business_double_hump"
  | "ramp"
  | "spike"
  | "random_walk";

export interface MetricDimension {
  key: string;
  values: string[];
}

export interface MetricPattern {
  type: PatternType;
  [param: string]: unknown;
}

export interface MetricDef {
  name: string;
  kind: MetricKind;
  unit?: string;
  min: number;
  p95: number;
  max: number;
  noise?: number;
  pattern: MetricPattern;
  // scale[dimensionKey][dimensionValue] = multiplier applied to this metric's
  // min/p95/max for series carrying that dimension value.
  scale?: Record<string, Record<string, number>>;
}

export interface MetricgenConfig {
  resolution_s: number;
  tz_offset_hours?: number;
  seed?: number;
  sourcetype?: string;
  dimensions: MetricDimension[];
  metrics: MetricDef[];
}

export interface MetricPackCreate {
  name: string;
  description?: string | null;
  config: MetricgenConfig;
}

export interface MetricPackDetail {
  id: number;
  name: string;
  description?: string | null;
  engines_json?: string[] | null;
  sourcetypes_json?: string[] | null;
  verified: boolean;
  lint_status: string;
  lint_errors_json?: string[] | null;
  created_at: string;
  config: MetricgenConfig;
  series_count: number;
}

export interface MetricPreviewRequest {
  config: MetricgenConfig;
  metric?: string | null;
  cell?: Record<string, string> | null;
  points?: number;
}

export interface MetricPreviewPoint {
  hour: number;
  activity: number;
  center: number;
  value: number;
}

export interface MetricPreviewResponse {
  metric: string;
  unit?: string | null;
  kind: string;
  guides: { min: number; p95: number; max: number };
  points: MetricPreviewPoint[];
  series_count: number;
}

// --------------------------------------------------------------------------- //
// Fleets
// --------------------------------------------------------------------------- //

// A registered fleet (deployment target). `config` is the server's redacted
// addressing view (namespace / kube context / Portainer endpoint), never
// credential material.
export interface FleetOut {
  id: number;
  name: string;
  driver: string; // "swarm" | "k8s" | "fake"
  config?: Record<string, unknown> | null;
  created_at: string;
}

// --------------------------------------------------------------------------- //
// Specs
// --------------------------------------------------------------------------- //

export type RateMode = "eps" | "per_day_gb" | "count_interval";

export interface SpecCreate {
  name: string;
  pack_id: number;
  // Additional pack ids merged with pack_id into one bundle at run time
  // (eventgen packs only). Omitted/empty = the classic single-pack spec.
  extra_pack_ids?: number[] | null;
  target_id: number;
  ref?: string; // default "local"
  engine?: string; // default "eventgen"
  overrides?: Record<string, string> | null;
  rate_mode?: RateMode; // default "eps"
  rate_value?: number | null;
  interval_s?: number | null;
  workers?: number; // default 1
  duration_s?: number | null;
  fleet?: string; // default "swarm-local"
  strict_release?: boolean; // default false
  driver_opts?: Record<string, unknown> | null;
  // Eventgen implementation: "firebox" | "python"; null/omitted = auto
  // (firebox when the worker image carries it). Ignored by other engines.
  eventgen_impl?: string | null;
  // false keeps the classic socket envelope with firebox; null = HEC-line.
  fast_envelope?: boolean | null;
  // "pack": eps follows the pack's time-of-day maps (eps = average); null = flat.
  rate_shape?: string | null;
}

// Partial update; unset fields are left unchanged (send only what changes).
export type SpecUpdate = Partial<{
  name: string;
  pack_id: number;
  // A list replaces the merged-pack set; [] clears back to single-pack.
  extra_pack_ids: number[] | null;
  target_id: number;
  ref: string;
  engine: string;
  overrides: Record<string, string> | null;
  rate_mode: RateMode;
  rate_value: number | null;
  interval_s: number | null;
  workers: number;
  duration_s: number | null;
  fleet: string;
  strict_release: boolean;
  driver_opts: Record<string, unknown> | null;
  eventgen_impl: string | null;
  fast_envelope: boolean | null;
  rate_shape: string | null;
}>;

export interface SpecOut {
  id: number;
  name: string;
  pack_id: number;
  extra_pack_ids_json?: number[] | null;
  target_id: number;
  ref: string;
  engine: string;
  overrides_json?: Record<string, unknown> | null;
  rate_mode: string;
  rate_value?: number | null;
  interval_s?: number | null;
  workers: number;
  duration_s?: number | null;
  fleet: string;
  strict_release: boolean;
  driver_opts_json?: Record<string, unknown> | null;
  eventgen_impl?: string | null;
  fast_envelope?: boolean | null;
  rate_shape?: string | null;
  created_at: string;
  /** How many runs reference this spec (filled by the list and get routes). */
  run_count?: number;
  /** The most recently launched run of this spec, or null if it never ran. */
  last_run?: SpecLastRun | null;
}

export interface SpecLastRun {
  id: number;
  state: string;
  created_at: string;
  t0?: string | null;
  ended_at?: string | null;
  end_reason?: string | null;
}

export interface SpecEstimate {
  workers: number;
  rate_mode: string;
  per_worker_share?: number | null;
  per_worker_eps?: number | null;
  per_worker_gb_day?: number | null;
  ceiling_pct?: number | null;
  ceiling_limit?: number | null;
  limiting_factor?: string | null;
  ok: boolean;
  suggested_workers?: number | null;
  detail?: string | null;
}

// --------------------------------------------------------------------------- //
// Runs
// --------------------------------------------------------------------------- //

export interface RunLaunch {
  overrides?: Record<string, string> | null;
  // Backfill: generate the last `window` seconds of history then finish.
  backfill_window_s?: number | null;
  backfill_resolution_s?: number | null; // metrics coarse step
  backfill_cap_eps?: number | null; // delivery cap
}

export interface BackfillEstimateRequest {
  window_s: number;
  resolution_s?: number | null;
  cap_eps?: number | null;
}

export interface BackfillEstimate {
  engine: string;
  events: number;
  bytes?: number | null;
  seconds: number;
  cap_eps: number;
  deliver_eps: number;
  series?: number | null;
  warning: string;
  skipped_stanzas?: string[];
  density_eps?: number | null;
  detail?: string | null;
}

export interface RunCreated {
  run_id: number;
  state: string;
  // A backfill run's replay stanzas, switched off for the run.
  backfill_skipped_stanzas?: string[];
}

export interface LeaseOut {
  slot: number;
  lease_id: string;
  // Alongside the single rate key (eps | per_day_gb | count), share_json may
  // carry private underscore-prefixed bookkeeping the control plane stores on
  // the lease: `_assigned_work` (how many work units the worker reported it
  // holds — metrics series / eventgen stanzas / a replay dataset) and
  // `_assigned_reason` (a short explanation when it holds none). Read them via
  // leaseAssignedWork()/leaseAssignedReason() in features/runs/LeaseTable.
  // An eventgen worker also reports `_engine_impl` (firebox | python) and
  // `_envelope` (hec | stoker); see leaseEngineImpl() there.
  share_json?: Record<string, unknown> | null;
  holder?: string | null;
  node?: string | null;
  state: string;
  last_heartbeat_at?: string | null;
  effective_t0?: string | null;
  restarts: number;
  // Worker-reported assigned work, once LeaseOut (server/schemas.py) exposes
  // it top-level; today the same data arrives inside share_json (see above).
  // Optional in both directions so old servers/new UIs interoperate.
  assigned_work?: number | null;
  assigned_reason?: string | null;
}

export interface RunEventOut {
  ts: string;
  actor: string;
  kind: string;
  detail_json?: unknown;
}

export interface RunOut {
  id: number;
  spec_id: number;
  state: string;
  degraded: boolean;
  resolved_sha?: string | null;
  bundle_id?: number | null;
  started_by?: string | null;
  created_at: string;
  t0?: string | null;
  ended_at?: string | null;
  end_reason?: string | null;
  totals_json?: unknown;
  /** When the current operator pause began; null while not paused. */
  paused_at?: string | null;
  /** Seconds spent in earlier, finished pauses. */
  paused_s?: number;
}

export interface RunDetail extends RunOut {
  spec_snapshot_json?: unknown;
  leases: LeaseOut[];
  events: RunEventOut[];
}

export interface MetricSampleOut {
  slot: number;
  ts: string;
  events_total?: number | null;
  bytes_total?: number | null;
  eps?: number | null;
  bps?: number | null;
  hec_2xx?: number | null;
  hec_4xx?: number | null;
  hec_5xx?: number | null;
  hec_timeouts?: number | null;
  retries?: number | null;
  queue_depth?: number | null;
  lag_s?: number | null;
  rss_mb?: number | null;
  cpu_pct?: number | null;
  /** The engine subprocess (100 = one core); cpu_pct is the agent alone. */
  engine_cpu_pct?: number | null;
  engine_threads?: number | null;
  /** Cores the worker's container may use. */
  cpu_limit_cores?: number | null;
}

export interface MetricsOut {
  run_id: number;
  resolution: string;
  window: string;
  samples: MetricSampleOut[];
}

/** GET /runs/{id}/progress: how far a bounded run has got, and its finish. */
export interface RunProgress {
  run_id: number;
  state: string;
  /** backfill: events against plan; duration: ends on the clock; unbounded. */
  kind: "backfill" | "duration" | "unbounded";
  started_at: string | null;
  target_eps: number | null;
  rate_window_s: number;
  planned_events: number | null;
  done_events: number | null;
  remaining_events: number | null;
  fraction: number | null;
  /** The fleet's actual throughput over the trailing rate window. */
  recent_eps: number | null;
  /** Running, but no heartbeat recently: nothing to project from. */
  stale: boolean;
  eta_s: number | null;
  /** At the actual rate. */
  expected_end: string | null;
  /** At the target rate, for comparison. */
  target_end: string | null;
  series: { ts: number; done: number }[];
}

export interface RunLogsOut {
  run_id: number;
  slot?: number | null;
  tail: number;
  lines: string[];
}

export interface StopRequest {
  force?: boolean; // default false
}

export interface ScaleRequest {
  workers: number;
}

export interface RescaleRequest {
  rate_value: number;
}

// --------------------------------------------------------------------------- //
// Auth (local users + trusted-proxy SSO)
// --------------------------------------------------------------------------- //

// Authorisation roles, most to least privileged. `admin` gates user management.
export type Role = "viewer" | "operator" | "admin";
export const ROLES: Role[] = ["viewer", "operator", "admin"];

// How an identity was established: a local password account, or asserted by a
// trusted reverse proxy (SSO).
export type UserSource = "local" | "proxy";

export interface UserOut {
  id: number;
  username: string;
  email?: string | null;
  role: string; // one of Role; kept wide so an unknown server value still renders
  source: string; // local | proxy
  active: boolean;
  created_at: string;
  last_login_at?: string | null;
}

export interface UserCreate {
  username: string;
  password: string; // write-only; never echoed back
  role?: Role; // default "operator"
  email?: string | null;
}

// Partial update; unset fields are left unchanged. `password` rehashes the
// account's credential when present (write-only).
export type UserUpdate = Partial<{
  role: Role;
  password: string;
  active: boolean;
  email: string | null;
}>;

export interface LoginRequest {
  username: string;
  password: string; // write-only
}

export interface SetupRequest {
  username: string;
  password: string; // write-only; creates the very first admin
}

export interface AuthStatus {
  authenticated: boolean;
  setup_needed: boolean;
  sso_enabled: boolean;
  user?: UserOut | null;
}

// --------------------------------------------------------------------------- //
// Pack builder (/api/pack-builder): sample events -> eventgen pack
// --------------------------------------------------------------------------- //

export type BuilderReplacementKind =
  | "timestamp"
  | "list"
  | "linked"
  | "pseudonym"
  | "values"
  | "ipv4"
  | "guid"
  | "mac"
  | "integer"
  | "float"
  | "hex"
  | "static"
  | "sequence";

export interface BuilderReplacement {
  kind: BuilderReplacementKind;
  format?: string; // timestamp: strftime
  list?: string; // list: word list name
  table?: string; // linked: table name (one row per event across its fields)
  column?: string; // linked: column of that table
  // pseudonym: null keeps the value's own shape and width; a widen object
  // fixes the output shape and length instead (a bigger space, fewer merges).
  widen?: { shape: "digits" | "hex" | "guid"; length?: number } | null;
  rotate?: boolean; // pseudonym: a new identity per replay (needs firebox)
  rewrite_residuals?: boolean; // pseudonym: rewrite the value elsewhere too
  values?: string[]; // values: custom / observed values
  min?: number; // integer, float
  max?: number;
  decimals?: number; // float
  length?: number; // hex
  value?: string; // static
  start?: number; // sequence
}

export interface BuilderToken {
  id: string;
  field: string;
  pattern: string; // regex; group 1 is replaced when present, else the whole match
  enabled: boolean;
  replacement: BuilderReplacement;
}

export interface BuilderSuggestion extends BuilderToken {
  kind: string; // timestamp | csv | json | kv | access | bare | phrase | wordlist
  why: string;
  alternative?: BuilderReplacement; // the unlinked replacement, when auto-linked
  examples: string[];
  matches: number; // sample events the pattern matched
}

// [start, end, token id] spans each token rewrites, per event.
export type BuilderHighlights = Array<Array<[number, number, string]>>;

export type BuilderBreakMode = "auto" | "line" | "csv" | "regex";

export interface BuilderAnalyseResponse {
  events: number;
  event_list: string[];
  format: "lines" | "json" | "csv" | "splunk_csv" | "multiline";
  breaker: string | null;
  header: string[] | null;
  suggestions: BuilderSuggestion[];
  highlights: BuilderHighlights;
}

export interface BuilderConfig {
  name: string;
  description?: string;
  sourcetype?: string | null;
  tags?: string[];
  events: string[];
  breaker?: string | null; // multi-line events: eventgen breaker regex
  tokens: BuilderToken[];
  count: number;
  interval: number;
  order: "sequential" | "random";
  // Set when any field rotates. The scope is per pack because it is one
  // setting on the eventgen stanza: "pass" counts replays of the sample and
  // gives the most identities, "window" counts clock windows so the same id
  // appears in every sourcetype of that window. `fields` is server-written.
  rotation?: { scope: "pass" | "window"; period?: number; fields?: string[] } | null;
}

export interface BuilderPreviewResponse {
  events: string[];
  warnings: string[];
  /** Problems the save will refuse; kept apart so many warnings cannot bury them. */
  blocking?: string[];
  bytes_per_event: number;
  highlights: BuilderHighlights;
}

/** Whether this instance holds a pseudonym key, and its public fingerprint. */
export interface PseudonymKeyInfo {
  exists: boolean;
  name: string;
  fingerprint: string | null;
  algorithm: string;
  created_at: string | null;
}

export interface WordlistInfo {
  name: string;
  title: string;
  description: string;
  kind: "list" | "table";
  columns?: string[]; // tables only
  custom: boolean; // saved by an operator (deletable)
  count: number;
  sample: string[];
}

// --------------------------------------------------------------------------- //
// Triggers: a saved one-shot (events + a target), fired on demand. Mirrors the
// Trigger* schemas in server/schemas.py.
// --------------------------------------------------------------------------- //

export interface TriggerReplacement {
  find: string;
  replace: string;
}

export interface TriggerOptions {
  // Events to render (eventgen packs only; a replay pack sends its dataset).
  count: number;
  // null = keep the recorded gaps; 0 = one instant; N = fit into N seconds.
  window_s: number | null;
  // End the timeline this many seconds ago rather than now.
  backdate_s: number;
  rewrite_timestamps: boolean;
  tag_events: boolean;
  replacements: TriggerReplacement[];
}

export type TriggerOverrides = Partial<
  Record<"index" | "sourcetype" | "source" | "host", string>
>;

// Exactly one of pack_id / events.
export interface TriggerBody {
  pack_id?: number | null;
  events?: string | null;
  target_id: number;
  overrides?: TriggerOverrides;
  options?: Partial<TriggerOptions>;
}

export interface TriggerCreate extends TriggerBody {
  name: string;
  description?: string | null;
}

// Every field is optional: anything present applies to that one fire only.
export interface TriggerFireRequest {
  overrides?: TriggerOverrides;
  count?: number;
  window_s?: number | null;
  backdate_s?: number;
  replacements?: TriggerReplacement[];
  refresh_dataset?: boolean;
}

// POST /api/triggers/{ref}/fire: 200 when every event was accepted, 502 with
// the same body when HEC refused or was unreachable.
export interface TriggerFireOut {
  fire_id: string;
  trigger_id: number;
  trigger: string;
  ok: boolean;
  status: string; // ok | partial | failed
  fired_at: string;
  fired_by?: string | null;
  events_total: number;
  events_sent: number;
  bytes_sent: number;
  earliest_s?: number | null;
  latest_s?: number | null;
  duration_ms?: number | null;
  http_status?: number | null;
  error?: string | null;
  kind?: string | null; // replay | rendered | inline
  payload?: string | null;
  target_id?: number | null;
  target?: string | null;
  index?: string | null;
  sourcetype?: string | null;
  source?: string | null;
  host?: string | null;
  tagged: boolean;
  // SPL that finds exactly what this fire wrote.
  search?: string | null;
}

export interface TriggerOut {
  id: number;
  name: string;
  description?: string | null;
  pack_id?: number | null;
  pack_name?: string | null;
  has_events: boolean;
  events_count: number;
  // The pasted events; only on a single-trigger GET.
  events?: string | null;
  target_id: number;
  target_name?: string | null;
  overrides: TriggerOverrides;
  options: TriggerOptions;
  created_by?: string | null;
  created_at: string;
  fire_count: number;
  last_fire?: TriggerFireOut | null;
}

export interface TriggerPreview {
  kind: string;
  payload: string;
  events_total: number;
  bytes_total: number;
  timestamps_parsed: number;
  recorded_span_s?: number | null;
  earliest_s?: number | null;
  latest_s?: number | null;
  meta: TriggerOverrides;
  notes: string[];
  events: { time_s: number; event: string }[];
}
