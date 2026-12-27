// Typed fetch client for the Stoker operator API.
//
// Same-origin: the control plane serves this UI and exposes the operator API
// under `/api`. Every function here maps to exactly one endpoint in
// server/routes/api.py; request/response shapes come from src/lib/types.ts,
// which mirrors server/schemas.py.
//
// Error handling is centralised: any non-2xx throws an `ApiError` carrying the
// status and the API's error body (FastAPI's `{"detail": ...}`, where `detail`
// may be a string or a structured object like `slice_exceeds_ceiling`). No
// secret values are ever sent in query strings or logged.

import type {
  AuthStatus,
  BackfillEstimate,
  BackfillEstimateRequest,
  FleetOut,
  LoginRequest,
  MetricPackCreate,
  MetricPackDetail,
  MetricPreviewRequest,
  MetricPreviewResponse,
  MetricsOut,
  PackOut,
  BuilderAnalyseResponse,
  BuilderBreakMode,
  BuilderConfig,
  BuilderPreviewResponse,
  WordlistInfo,
  PackPreview,
  PackPreviewRun,
  PackDeleteResult,
  PackRenameOut,
  PackPublishResult,
  PackSourceInfo,
  ConfigImportReport,
  ConfigSourceInfo,
  PseudonymKeyInfo,
  PackUploadMeta,
  RepoCreate,
  RepoCreated,
  RepoOut,
  RepoSyncResult,
  RescaleRequest,
  RunCreated,
  RunDetail,
  RunEventOut,
  RunLaunch,
  RunLogsOut,
  RunProgress,
  RunOut,
  ScaleRequest,
  SetupRequest,
  SpecCreate,
  SpecEstimate,
  SpecOut,
  SpecUpdate,
  StopRequest,
  TargetCreate,
  TargetUpdate,
  TargetOut,
  TargetTestResult,
  TriggerBody,
  TriggerCreate,
  TriggerFireOut,
  TriggerFireRequest,
  TriggerOut,
  TriggerPreview,
  UserCreate,
  UserOut,
  UserUpdate,
} from "./types";

export const API_BASE = "/api";

// The login route; a central 401 handler sends the browser here when a session
// has expired or is missing. Kept as a constant so the router and the fetch
// wrapper agree on the path.
export const LOGIN_PATH = "/login";

// Paths (relative to API_BASE) that must NEVER trigger the 401 -> /login
// redirect: the login/setup POSTs report bad-credential 401s to their own forms,
// and the public status probe is expected to be callable while signed out. A
// redirect here would either loop (already on /login) or swallow the form error.
const NO_REDIRECT_ON_401 = ["/auth/login", "/auth/setup", "/auth/status"];

// Set by the app at startup to perform the actual navigation on a 401. Kept
// injectable so this module has no hard dependency on the router instance (and
// so tests can stub it). Falls back to a location assignment.
type RedirectFn = () => void;
let onUnauthorized: RedirectFn | null = null;

/** Register the handler invoked once when an API call returns 401. */
export function setUnauthorizedHandler(fn: RedirectFn | null): void {
  onUnauthorized = fn;
}

function redirectToLogin(): void {
  if (onUnauthorized) {
    onUnauthorized();
    return;
  }
  // Fallback: hard navigation (avoids a redirect loop when already on /login).
  if (
    typeof window !== "undefined" &&
    window.location.pathname !== LOGIN_PATH
  ) {
    window.location.assign(LOGIN_PATH);
  }
}

/**
 * Thrown on any non-2xx response. `detail` is the API's error payload: a plain
 * string for simple errors, or a structured object for the typed rejections the
 * contract defines (e.g. `{error: "slice_exceeds_ceiling", suggested_workers}`).
 */
export class ApiError extends Error {
  readonly status: number;
  readonly detail: unknown;

  constructor(status: number, detail: unknown, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

type Query = Record<string, string | number | boolean | null | undefined>;

function buildUrl(path: string, query?: Query): string {
  const url = `${API_BASE}${path}`;
  if (!query) return url;
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null) continue;
    params.append(key, String(value));
  }
  const qs = params.toString();
  return qs ? `${url}?${qs}` : url;
}

function messageFromDetail(status: number, detail: unknown): string {
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object") {
    const d = detail as Record<string, unknown>;
    if (typeof d.detail === "string") return d.detail;
    if (typeof d.error === "string") return d.error;
    try {
      return JSON.stringify(detail);
    } catch {
      /* fall through */
    }
  }
  return `request failed with status ${status}`;
}

async function request<T>(
  method: string,
  path: string,
  opts: { query?: Query; body?: unknown; form?: FormData } = {},
): Promise<T> {
  const init: RequestInit = {
    method,
    headers: { Accept: "application/json" },
  };
  if (opts.form !== undefined) {
    // multipart/form-data (file uploads): pass the FormData through and let
    // the browser set the Content-Type itself — it must carry the generated
    // boundary, so setting the header manually here would break parsing.
    init.body = opts.form;
  } else if (opts.body !== undefined) {
    (init.headers as Record<string, string>)["Content-Type"] =
      "application/json";
    init.body = JSON.stringify(opts.body);
  }

  const res = await fetch(buildUrl(path, opts.query), init);

  // 204 No Content (deletes) — nothing to parse.
  if (res.status === 204) {
    return undefined as T;
  }

  const text = await res.text();
  let payload: unknown = undefined;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = text; // non-JSON body (unexpected); keep raw
    }
  }

  if (!res.ok) {
    // FastAPI puts the error under `detail`; unwrap it when present.
    const detail =
      payload && typeof payload === "object" && "detail" in payload
        ? (payload as { detail: unknown }).detail
        : payload;
    // Central session handling: a 401 on any endpoint other than the auth
    // endpoints themselves means the session is gone -> go to the login page.
    // The error is still thrown so a caller mid-flight can react/cleanup.
    if (res.status === 401 && !NO_REDIRECT_ON_401.includes(path)) {
      redirectToLogin();
    }
    throw new ApiError(res.status, detail, messageFromDetail(res.status, detail));
  }

  return payload as T;
}

// --------------------------------------------------------------------------- //
// Targets
// --------------------------------------------------------------------------- //

export const targets = {
  list: () => request<TargetOut[]>("GET", "/targets"),
  get: (id: number) => request<TargetOut>("GET", `/targets/${id}`),
  create: (body: TargetCreate) =>
    request<TargetOut>("POST", "/targets", { body }),
  update: (id: number, body: TargetUpdate) =>
    request<TargetOut>("PATCH", `/targets/${id}`, { body }),
  delete: (id: number) => request<void>("DELETE", `/targets/${id}`),
  test: (id: number) =>
    request<TargetTestResult>("POST", `/targets/${id}/test`),
};

// --------------------------------------------------------------------------- //
// Fleets
// --------------------------------------------------------------------------- //

export const fleets = {
  list: () => request<FleetOut[]>("GET", "/fleets"),
};

// --------------------------------------------------------------------------- //
// Repos
// --------------------------------------------------------------------------- //

export const repos = {
  list: () => request<RepoOut[]>("GET", "/repos"),
  get: (id: number) => request<RepoOut>("GET", `/repos/${id}`),
  create: (body: RepoCreate) =>
    request<RepoCreated>("POST", "/repos", { body }),
  delete: (id: number) => request<void>("DELETE", `/repos/${id}`),
  sync: (id: number) => request<RepoSyncResult>("POST", `/repos/${id}/sync`),
};

// --------------------------------------------------------------------------- //
// Packs
// --------------------------------------------------------------------------- //

export const packs = {
  // `repo` filters to packs indexed from that repo id (alias: repo_id).
  list: (repo?: number) =>
    request<PackOut[]>("GET", "/packs", { query: { repo } }),
  get: (id: number) => request<PackOut>("GET", `/packs/${id}`),
  // Upload a pack archive (.tar.gz/.tgz/.tar or .zip; the server detects the
  // format from the content). Multipart: the file plus optional name /
  // description form fields. The response is an ordinary PackOut — a pack
  // that fails lint still registers, with the errors in lint_errors_json.
  upload: (file: File, meta: PackUploadMeta = {}) => {
    const form = new FormData();
    form.append("file", file);
    if (meta.name) form.append("name", meta.name);
    if (meta.description) form.append("description", meta.description);
    return request<PackOut>("POST", "/packs/upload", { form });
  },
  // Delete a locally-registered pack (an uploaded pack's extracted directory
  // is removed server-side). 409 when a spec references it, it came from a
  // repo (delete the repo instead) or it is builtin. `remote` also removes its
  // archive from the pack source first (409 when that is read-only, 502 when
  // the delete fails, in which case the local pack is kept); the response then
  // says whether the archive was actually in the bucket.
  // Rename a local pack. Its id (and so every spec and run) is unchanged; the
  // server also rewrites pack.yaml and moves the pack-source archive.
  rename: (id: number, name: string) =>
    request<PackRenameOut>("PATCH", `/packs/${id}`, { body: { name } }),
  delete: (id: number, remote = false) =>
    request<PackDeleteResult | undefined>("DELETE", `/packs/${id}`, {
      query: remote ? { remote: true } : undefined,
    }),
  // URL of the pack export (.tar.gz) — the archive `upload` accepts on another
  // instance. Used as a plain <a download> href rather than fetched: the
  // browser streams the file straight to disk and the session cookie rides
  // along (same origin). `includeDataset` false skips FETCHING a rawreplay
  // dataset_url (a pack whose dataset is already a local file carries it
  // either way), giving a fast copy that needs network on the receiving side.
  exportUrl: (id: number, includeDataset = true) =>
    `${API_BASE}/packs/${id}/export${includeDataset ? "" : "?include_dataset=false"}`,
  // Push this pack to the configured pack source (s3:// or a directory) now.
  // Packs are mirrored on save already; this is the "did that land, and send it
  // again" affordance, and the only way to mirror a pack that predates the
  // source being configured. 409 when no source is set or it is read-only.
  publish: (id: number) =>
    request<PackPublishResult>("POST", `/packs/${id}/publish`),
  preview: (id: number) =>
    request<PackPreview>("GET", `/packs/${id}/preview`),
  // Render a few sample events in-process (no fleet, no HEC target). `n` is
  // clamped server-side to a sane maximum.
  previewRun: (id: number, n = 10) =>
    request<PackPreviewRun>("GET", `/packs/${id}/preview_run`, {
      query: { n },
    }),
};

// --------------------------------------------------------------------------- //
// Metric packs (UI-authored metricgen config -> engine: metrics)
// --------------------------------------------------------------------------- //

export const metricPacks = {
  create: (body: MetricPackCreate) =>
    request<PackOut>("POST", "/metric-packs", { body }),
  update: (id: number, body: MetricPackCreate) =>
    request<PackOut>("PUT", `/metric-packs/${id}`, { body }),
  get: (id: number) =>
    request<MetricPackDetail>("GET", `/metric-packs/${id}`),
  // Compute one metric's 24 h curve from a (possibly in-progress) config.
  preview: (body: MetricPreviewRequest) =>
    request<MetricPreviewResponse>("POST", "/metric-packs/preview", { body }),
};

// --------------------------------------------------------------------------- //
// Pack builder (sample events -> eventgen pack with shipped word lists)
// --------------------------------------------------------------------------- //

// Where packs are mirrored to and from. Cached hard by the caller: it reflects
// deployment environment variables, which cannot change without a restart.
export const packSource = () =>
  request<PackSourceInfo>("GET", "/pack-source");

export const packBuilder = {
  wordlists: () => request<WordlistInfo[]>("GET", "/pack-builder/wordlists"),
  wordlist: (name: string) =>
    request<{ name: string; count: number; values: string[] }>(
      "GET",
      `/pack-builder/wordlists/${encodeURIComponent(name)}`,
    ),
  analyse: (text: string, mode: BuilderBreakMode = "auto", breaker?: string | null) =>
    request<BuilderAnalyseResponse>("POST", "/pack-builder/analyse", {
      body: { text, mode, breaker: breaker || null },
    }),
  saveWordlist: (body: { name: string; title?: string; description?: string; values: string[]; columns?: string[] | null }) =>
    request<WordlistInfo>("POST", "/pack-builder/wordlists", { body }),
  deleteWordlist: (name: string) =>
    request<void>("DELETE", `/pack-builder/wordlists/${encodeURIComponent(name)}`),
  // `already` echoes the events a previous build pseudonymised, so previewing
  // a reopened pack does not hash its stand-ins again. Advisory only: a SAVE
  // reads the authoritative list from the pack on disk, never from here.
  preview: (config: BuilderConfig, n = 20, seed?: number, already?: string[]) =>
    request<BuilderPreviewResponse>("POST", "/pack-builder/preview", {
      body: { config, n, seed, already },
    }),
  pseudonymKey: () =>
    request<PseudonymKeyInfo>("GET", "/pack-builder/pseudonym-key"),
  create: (config: BuilderConfig) =>
    request<PackOut>("POST", "/pack-builder/packs", { body: { config } }),
  get: (id: number) =>
    request<{ pack_id: number; config: BuilderConfig }>("GET", `/pack-builder/packs/${id}`),
  update: (id: number, config: BuilderConfig) =>
    request<PackOut>("PUT", `/pack-builder/packs/${id}`, { body: { config } }),
};

// --------------------------------------------------------------------------- //
// Specs
// --------------------------------------------------------------------------- //

export const specs = {
  list: () => request<SpecOut[]>("GET", "/specs"),
  get: (id: number) => request<SpecOut>("GET", `/specs/${id}`),
  create: (body: SpecCreate) => request<SpecOut>("POST", "/specs", { body }),
  update: (id: number, body: SpecUpdate) =>
    request<SpecOut>("PUT", `/specs/${id}`, { body }),
  delete: (id: number) => request<void>("DELETE", `/specs/${id}`),
  estimate: (id: number) =>
    request<SpecEstimate>("GET", `/specs/${id}/estimate`),
  // POST /specs/{id}/run — validate + provision the spec into a run.
  run: (id: number, body: RunLaunch = {}) =>
    request<RunCreated>("POST", `/specs/${id}/run`, { body }),
  backfillEstimate: (id: number, body: BackfillEstimateRequest) =>
    request<BackfillEstimate>("POST", `/specs/${id}/backfill_estimate`, { body }),
};

// --------------------------------------------------------------------------- //
// Runs
// --------------------------------------------------------------------------- //

export const runs = {
  list: () => request<RunOut[]>("GET", "/runs"),
  get: (id: number) => request<RunDetail>("GET", `/runs/${id}`),
  // Delete a finished run with its leases, samples and events. 409 while it
  // is still live: stop it first.
  delete: (id: number) => request<void>("DELETE", `/runs/${id}`),
  metrics: (id: number, res = "5s", window = "15m") =>
    request<MetricsOut>("GET", `/runs/${id}/metrics`, {
      query: { res, window },
    }),
  progress: (id: number, points = 120) =>
    request<RunProgress>("GET", `/runs/${id}/progress`, { query: { points } }),
  logs: (id: number, opts: { slot?: number; tail?: number } = {}) =>
    request<RunLogsOut>("GET", `/runs/${id}/logs`, {
      query: { slot: opts.slot, tail: opts.tail },
    }),
  events: (id: number) =>
    request<RunEventOut[]>("GET", `/runs/${id}/events`),
  stop: (id: number, body: StopRequest = {}) =>
    request<RunOut>("POST", `/runs/${id}/stop`, { body }),
  scale: (id: number, body: ScaleRequest) =>
    request<RunOut>("POST", `/runs/${id}/scale`, { body }),
  rescale: (id: number, body: RescaleRequest) =>
    request<RunOut>("POST", `/runs/${id}/rescale`, { body }),
  pause: (id: number) => request<RunOut>("POST", `/runs/${id}/pause`),
  resume: (id: number) => request<RunOut>("POST", `/runs/${id}/resume`),
};

// --------------------------------------------------------------------------- //
// Auth (session lifecycle + first-access setup)
// --------------------------------------------------------------------------- //

// Configuration backup. A plain URL rather than a fetch: the browser streams
// the file to disk and sends the session cookie itself, as the pack export
// link does.
export const config = {
  exportUrl: (includeSecrets = true) =>
    `${API_BASE}/config/export?secrets=${includeSecrets ? "include" : "exclude"}`,
  import: (doc: unknown) =>
    request<ConfigImportReport>(
      "POST", "/config/import", { body: doc as Record<string, unknown> }),
  // The shared copy in STOKER_CONFIG_SOURCE: where it is, and pull/push now.
  source: () => request<ConfigSourceInfo>("GET", "/config/source"),
  pull: () => request<ConfigImportReport>("POST", "/config/source/pull"),
  push: () =>
    request<{ pushed: boolean; targets: number; repos: number; specs: number }>(
      "POST", "/config/source/push"),
};

export const auth = {
  // Public: safe to call while signed out. Reports whether a session/SSO is
  // active, whether first-access setup is needed, and whether SSO is configured.
  status: () => request<AuthStatus>("GET", "/auth/status"),
  // The signed-in user (401 when there is no session -> central redirect).
  me: () => request<UserOut>("GET", "/auth/me"),
  login: (body: LoginRequest) =>
    request<UserOut>("POST", "/auth/login", { body }),
  logout: () => request<void>("POST", "/auth/logout"),
  // Create the very first admin (only honoured while zero users exist).
  setup: (body: SetupRequest) =>
    request<UserOut>("POST", "/auth/setup", { body }),
};

// --------------------------------------------------------------------------- //
// Users (admin-only management)
// --------------------------------------------------------------------------- //

export const users = {
  list: () => request<UserOut[]>("GET", "/users"),
  get: (id: number) => request<UserOut>("GET", `/users/${id}`),
  create: (body: UserCreate) => request<UserOut>("POST", "/users", { body }),
  update: (id: number, body: UserUpdate) =>
    request<UserOut>("PATCH", `/users/${id}`, { body }),
  delete: (id: number) => request<void>("DELETE", `/users/${id}`),
};

// --------------------------------------------------------------------------- //
// Triggers (fire a known set of events on demand)
// --------------------------------------------------------------------------- //

function isFireResult(value: unknown): value is TriggerFireOut {
  return (
    !!value &&
    typeof value === "object" &&
    typeof (value as { fire_id?: unknown }).fire_id === "string"
  );
}

// `ref` is a trigger's id or its name: the API takes either.
export const triggers = {
  list: () => request<TriggerOut[]>("GET", "/triggers"),
  get: (ref: number | string) =>
    request<TriggerOut>("GET", `/triggers/${encodeURIComponent(ref)}`),
  create: (body: TriggerCreate) =>
    request<TriggerOut>("POST", "/triggers", { body }),
  update: (ref: number | string, body: TriggerCreate) =>
    request<TriggerOut>("PUT", `/triggers/${encodeURIComponent(ref)}`, { body }),
  delete: (ref: number | string) =>
    request<void>("DELETE", `/triggers/${encodeURIComponent(ref)}`),
  // What an unsaved trigger would send. Sends nothing.
  preview: (body: TriggerBody & { limit?: number; refresh_dataset?: boolean }) =>
    request<TriggerPreview>("POST", "/triggers/preview", { body }),
  previewSaved: (ref: number | string, limit = 20) =>
    request<TriggerPreview>(
      "GET", `/triggers/${encodeURIComponent(ref)}/preview`, { query: { limit } }),
  // A fire HEC refused is a 502 carrying the same body as a success (so a
  // pipeline's `curl --fail` stops on it). For the page that is a result to
  // show, not an exception: only a fire that could not be attempted throws.
  fire: async (
    ref: number | string,
    body: TriggerFireRequest = {},
  ): Promise<TriggerFireOut> => {
    try {
      return await request<TriggerFireOut>(
        "POST", `/triggers/${encodeURIComponent(ref)}/fire`, { body });
    } catch (err) {
      if (err instanceof ApiError && err.status === 502 && isFireResult(err.detail)) {
        return err.detail;
      }
      throw err;
    }
  },
  fires: (ref: number | string, limit = 50) =>
    request<TriggerFireOut[]>(
      "GET", `/triggers/${encodeURIComponent(ref)}/fires`, { query: { limit } }),
};

// Grouped export for `import { api } from "@/lib/api"` ergonomics.
export const api = {
  targets,
  fleets,
  repos,
  packs,
  packSource,
  metricPacks,
  packBuilder,
  specs,
  runs,
  triggers,
  auth,
  users,
  config,
};
export default api;
