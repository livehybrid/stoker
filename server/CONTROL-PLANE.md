# Stoker control plane

Reference for `server/` — the FastAPI control plane. This documents the code as
shipped: the data model and run lifecycle, the driver interface and its concrete
drivers, the two worker engines, the auth subsystem, and the HTTP surface. The
system design lives at `data/eventgen-orchestrator/DESIGN.md` in the AIOS
workspace; `docs/WORKER-CONTRACT.md` is the authoritative agent-side wire
protocol and this control plane matches it. Where prose and code disagree, the
code wins — every claim here was checked against `server/`.

The control plane never generates load, with one capped exception: a trigger
(`triggers.py`) sends a small fixed set of events to a target itself. It owns state (the DB is the source of
truth), issues per-run leases, releases workers at a shared T0, drives the run
state machine, and pushes commands to workers on their heartbeat responses. The
driver is queried for desired/running counts, never trusted as a store.

## Module layout (`server/`)

```
app.py               uvicorn entry, app factory, lifespan (supervisor + maintenance + dogfood loops), auth middleware, router registration, serves ui/dist if present
config.py            env parsing -> frozen Settings (secrets repr=False)
db.py                SQLAlchemy engine/session, get_db dependency, Base, init_db (create_all)
models.py            ORM models (below)
crypto.py            Fernet encrypt/decrypt of target tokens; per-run JWT mint/verify (PyJWT HS256, domain-separated key)
auth.py              app-level auth backend: bcrypt password hashing, signed session cookie, trusted-proxy SSO resolver, bootstrap/setup helpers
schemas.py           pydantic v2 request/response models (no secret fields by construction)
engines/apportion.py largest-remainder share split
engines/ceilings.py  configurable per-engine ceilings (fleet > env > defaults) + slice-exceeds-ceiling check
engines/known.py     known-engine registry
bundles.py           pack lint (eventgen + rawreplay) + content-addressed tar builder + rawreplay dataset fetch
packupload.py        safe extraction of an uploaded pack archive (traversal/link/bomb guards)
preview.py           pack preview / preview_run rendering
triggers.py          triggers: plan a one-shot (payload, timeline, metadata) and send it to HEC
replaytimestamps.py  byte-identical copy of the rawreplay engine's timestamp parser (drift-guarded by a test)
gitsync/sync.py      git clone/fetch + pack indexing (custom-code + path-escape guards)
drivers/base.py      ExecutionDriver Protocol, RunSnapshot, DriverRef, DriverStatus, DriverError/NotFound
drivers/fake.py      in-process driver (records desired state; optional local worker subprocess spawner)
drivers/swarm.py     SwarmDriver via Portainer API
drivers/k8s.py       K8sDriver via the kubernetes client (Indexed Jobs)
drivers/__init__.py  get_driver(fleet) selection + per-fleet-name cache
lifecycle.py         run state machine, provision/scale/rescale/stop, supervisor tick, boot reconciliation, claim/ready/heartbeat/final, fleet seeding
metrics_lifecycle.py metric_samples roll-up + prune; optional dogfood self-telemetry to HEC
routes/agent.py      /api/agent/* (per-run JWT bearer)
routes/api.py        /api/* operator endpoints (targets/repos/hooks/packs/specs/runs)
routes/auth.py       /api/auth/* (session + setup) and /api/users/* (admin-only user CRUD)
routes/triggers.py   /api/triggers/* (CRUD, preview, fire, fire history)
tests/               pytest incl. drivers/test_conformance.py and an end-to-end test driving the real worker agent
```

`app.py` registers routers by importing their `router` objects, so feature
modules never edit `app.py`.

## Data model (SQLAlchemy 2.0, dialect-agnostic)

`*_json` columns use `JSONB().with_variant(JSON(), "sqlite")` so prod is
Postgres JSONB and the test suite runs on SQLite. Timestamps are timezone-aware
UTC (defaults set in Python). Secret columns store ciphertext / hashes and are
never serialised into any response schema (a test asserts no secret material
appears in any GET body).

- **targets**: id, name (unique), hec_url, token_encrypted (Fernet ciphertext of the HEC token), default_index, verify_tls (bool, default true), env_tag (lab/prod, default lab), max_concurrent_gb_day (float, null), health_state (unknown/green/amber/red), health_detail, last_health_at, lifetime_gb (float, default 0), created_at.
- **repos**: id, url, auth_kind (none/pat/deploy_key), secret_encrypted (Fernet ciphertext of a PAT or deploy key, write-only), default_ref (default main), head_sha, last_synced_at, sync_error, webhook_secret (per-repo HMAC secret, generated on create), trusted_code (bool — gates the custom-code default-deny), created_at.
- **packs**: id, name, source_path, description, tags_json, engines_json, sourcetypes_json, stanza_count, est_bytes_per_event (float), declared_per_day_gb (float, null), verified (bool), lint_status (ok/error/unknown), lint_errors_json, repo_id (fk, null for a locally-registered pack), indexed_sha (repo head SHA when git-synced, null for a local pack), created_at.
- **bundles**: id, pack_id (fk, null), digest (unique, sha256 of the tarball), size_bytes, path, created_at. Immutable, content-addressed.
- **specs**: id, name, pack_id (fk), ref (default local), target_id (fk), engine (`eventgen` | `rawreplay`, default eventgen), overrides_json (index/sourcetype/source/host, values may contain `{slot}`), rate_mode (eps/per_day_gb/count_interval, default eps), rate_value (float, null), interval_s (null), workers (int, default 1), duration_s (null=unbounded), fleet (default swarm-local), strict_release (bool), driver_opts_json, created_at.
- **runs**: id, spec_id (fk), spec_snapshot_json (frozen, non-secret only), resolved_sha, bundle_id (fk), state (pending/preparing/provisioning/releasing/running/paused/draining/completed/stopped/failed), degraded (bool), jwt_kid, driver_ref_json, started_by, created_at, t0 (null until release), ended_at, end_reason, totals_json, paused_at (start of the current pause, null when not paused), paused_s (seconds in earlier pauses).
- **worker_leases**: id, run_id (fk), slot (int), share_json (one key: eps|per_day_gb|count), lease_id (unique str), holder (str null), node (str null), state (free/claimed/ready/running/lost/done), last_heartbeat_at, effective_t0, restarts (int), final_log_tail_json. Unique (run_id, slot). The lease is the unit of fencing identity.
- **metric_samples**: id, run_id, slot, ts, and the heartbeat counters (events_total, bytes_total, eps, bps, hec_2xx, hec_4xx, hec_5xx, hec_timeouts, retries, queue_depth, lag_s, rss_mb, cpu_pct). Appended per successful heartbeat; rolled up and pruned by the maintenance loop.
- **run_events**: id, run_id, ts, actor (system/operator/agent), kind, detail_json. Append-only audit trail; every state transition writes one.
- **fleets**: id, name (unique), driver (swarm/k8s/inprocess/fake), config_json (portainer endpoint id + host; or k8s `namespace` + optional `kube_context` / `in_cluster` / `node_selector`; or inprocess `max_workers` / `control_url`; or fake), version_info, last_seen_at, created_at. `fake-local` (fake), `swarm-local` (swarm) and `k8s-local` (k8s, namespace from `K8S_NAMESPACE`, default nodeSelector from `K8S_NODE_SELECTOR`) are seeded at first boot from config, plus `inprocess-local` (inprocess) when `STOKER_INPROCESS_FLEET` is set; further fleets (e.g. a second cluster) are operator-added rows.
- **users**: id, username (unique), password_hash (passlib bcrypt, null for proxy/SSO users, never serialised), email, role (viewer/operator/admin, default operator), source (local/proxy, default local), active (bool, default true), created_at, last_login_at.
- **triggers**: id, name (unique, URL-safe), description, pack_id (fk, null), events_text (pasted events, null; exactly one of the two is set), target_id (fk), overrides_json (index/sourcetype/source/host), options_json (count, window_s, backdate_s, rewrite_timestamps, tag_events, replacements), created_by, created_at. Added by migration `0009_triggers`.
- **trigger_fires**: id, trigger_id (fk), fire_id (unique, stamped on the events), fired_at, fired_by, status (ok/partial/failed), events_total, events_sent, bytes_sent, earliest_s, latest_s, duration_ms, http_status, error, detail_json (kind, payload, target, resolved metadata, the search hint). One row per fire; deleted with its trigger.

`runs.spec_snapshot_json` embeds the target by id plus non-secret fields only.

## Run lifecycle (server-owned)

State machine: `pending -> preparing -> provisioning -> releasing -> running ->
draining -> {completed | stopped}`, with `failed` reachable from
provisioning/auto-abort/boot-reconcile, and `running <-> paused` on an operator
pause/resume (a paused run can still be stopped). Terminal states are
`{completed, stopped, failed}`. Every transition appends a `run_event`.

**Pause**: while `paused` every heartbeat answers `pause` and workers hold
output with their leases still renewed. A bounded run's end moves out by the
time spent paused: the supervisor's duration check uses `t0 + duration_s +
paused`, heartbeats carry the running total as `paused_s` for the worker's own
deadline, and the k8s driver's `activeDeadlineSeconds` is pushed out (by a 24 h
headroom while paused, then exactly on resume). Engine-paced runs
(`count_interval`) cannot be paused. On resume the worker re-anchors its pacing
at now, so the paused interval is not replayed, and a live metrics engine is
restarted onto the current wall-clock grid.

**Forced stop totals**: a forced stop marks leases `done` without a final
report, so each slot's latest heartbeat counters are folded into `totals_json`
first; otherwise the run would show no events or volume.

- **Provision** (`lifecycle.provision_run`, called by `POST /api/specs/{id}/run` after the route's submit gates): force workers=1 for a replay engine; freeze `spec_snapshot_json` (non-secret, target embedded by id); resolve the bundle (build from the pack dir if absent, reuse the content-addressed digest otherwise); create the run row (pending) to allocate its id; transition to preparing; apportion shares across `workers` slots by largest-remainder and seed the `worker_leases` rows (all `free`); mint the per-run JWT (store `jwt_kid` on the run); `driver.create(RunSnapshot, workers)` and store the `DriverRef`; transition to provisioning. A failed `driver.create` fails the run loudly (never a silent hang).
- **Claim / ready / release** (`lifecycle.claim_lease` / `mark_ready` / `evaluate_release`): agents claim free leases (lowest free slot, honouring `hint_slot`); a claim records the holder, sets the lease `claimed`, stamps `last_heartbeat_at` and `effective_t0` (run t0 on first claim, now on re-issue). When every non-lost lease is `ready` (or the supervisor forces a partial release on timeout), `t0 = now + RELEASE_DELAY_S` (2 s) and the run moves provisioning -> releasing, then -> running on the first post-T0 heartbeat.
- **Supervisor tick** (`lifecycle.supervisor_tick`, every ~2 s in the lifespan):
  - **lease lapse**: a claimed/ready/running lease whose deadline `max(last_heartbeat_at + LEASE_LAPSE_S, boot_time + BOOT_GRACE_S)` has passed (30 s heartbeat window; 60 s extra grace after a control-plane restart so a restart never lapses the estate) becomes `lost`, its share freed; run_event.
  - **release timeout**: a provisioning run past `PROVISION_TIMEOUT_S` (120 s) with >=1 ready releases the ready subset, re-apportions across ready slots and marks `degraded` — unless `strict_release`, which fails the run instead.
  - **auto-abort**: more than `AUTO_ABORT_LOST_FRACTION` (0.5) of running leases lost, sustained for `AUTO_ABORT_LOST_S` (300 s) -> fail; a sustained HEC auth-fail flag across half the fleet -> fail; duration elapsed -> drain.
  - **target-health backpressure** (opt-in, `STOKER_BACKPRESSURE_DRAIN`): when the share of the fleet's *recent* HEC delivery attempts that failed (5xx + timeouts, per-slot last-two-samples delta) meets `STOKER_BACKPRESSURE_MIN_FAILED_FRACTION` (0.5) and holds for `STOKER_BACKPRESSURE_SUSTAINED_S` (60 s), the supervisor acts per `STOKER_BACKPRESSURE_ACTION`. **`step_down` (default)**: the run rate is multiplied by `STOKER_BACKPRESSURE_STEP_FACTOR` (0.5) and generation CONTINUES, re-apportioned and pushed to live workers as a `retarget` via the same `rescale_run` path an operator rescale uses; the run is marked `degraded` and a `backpressure_step_down` event recorded. One step per sustained window (the step resets the streak clock, so the rate cannot collapse on consecutive ticks). It escalates to a drain once the run is at the floor (`STOKER_BACKPRESSURE_MIN_RATE_FRACTION`, 0.1, of the ORIGINALLY requested rate — recorded on the snapshot at the first step so repeated halvings cannot creep below it) and still failing, or when the run is conf-paced (`count_interval`) and so has no run rate to step. **`drain`**: the run is stopped gracefully (sent data stays valid) and its target flagged red. Either way it is on the audit trail (`backpressure_detected` / `backpressure_cleared` / `backpressure_step_down` / a `backpressure-drain` state transition). A single failing tick only starts the clock; a healthy tick clears it, so a blip never acts. Disabled by default, so no run changes behaviour until an operator opts in.
  - **drain -> destroy**: a draining run past `STOP_GRACE_S` (45 s) since the drain event is destroyed via the driver.
  - **completion**: when all leases are done/lost the run reaches its terminal state from `end_reason`.
  - The 600 s dead-man is the worker's own job; the server just observes the resulting lapse.
- **Boot reconciliation** (`lifecycle.reconcile_on_boot`, one-shot on startup): phase 1 probes each non-terminal DB run's stored `DriverRef` via `driver.status` — adopt when the workload is present, fail as orphaned when it is gone or was never launched. Phase 2 sweeps stray workloads: for each driver that supports `list_run_ids`, destroy any labelled workload whose run id is not a live DB run. A driver that cannot enumerate (`NotImplementedError`) or whose enumeration errors is skipped for the sweep (never treated as "all strays").
- **Stop / scale / rescale**: `stop_run` -> draining, next heartbeats answer `drain`, `driver.stop(grace 45)`, then destroy after grace (or immediately when `force`). `scale_run` -> `driver.scale`, add/remove lease rows and re-apportion, changed shares pushed as `retarget` on the next heartbeat (a shrunk slot's worker self-supersedes). `rescale_run` -> re-apportion the same worker count and `retarget`. Replay runs are clamped to 1 worker in `scale_run` (belt-and-braces; the route rejects a grow up front).

## Engines

Two worker engines select via `STOKER_ENGINE` (default `eventgen`); the control
plane sets it in the worker env only for a non-default engine so the eventgen
env stays byte-for-byte unchanged.

- **eventgen** (vendored 7.2.1): templates events from a pack's samples per its `eventgen.conf`.
- **rawreplay ("Piston")**: replays a recorded dataset. RATE mode is agent-paced (the same token bucket as eventgen; the dataset loops and is re-stamped to now); CADENCE mode is engine-paced from the recorded inter-event gaps. This is the `splunk/security_content` attack_data use case.

**Replay is single-worker**, enforced in three places:
- **Submit** (`routes/api.py` `run_spec`): `_is_replay_run(spec, pack)` is true when the spec engine is `rawreplay`, the pack is a rawreplay pack (`pack.yaml` `engine`/`replay:`), or the pack's `eventgen.conf` has a `mode = replay` stanza. If so and `workers != 1`, `409 replay_single_worker`.
- **Provision** (`lifecycle.provision_run`): `effective_workers` clamps a `rawreplay` spec to 1 (and corrects the snapshot's worker count).
- **Scale** (`routes/api.py` `scale_run_endpoint` and `lifecycle.scale_run`): a grow of a replay run is rejected `409 replay_single_worker` at the route and clamped to 1 in the lifecycle.

Per-worker ceilings (`engines/ceilings.py`) default to 25 GB/day and 5000 EPS
for both engines; a replay run is one worker so per-worker == whole-run. The
defaults are deliberately conservative and CONFIGURABLE, resolved most specific
wins (`resolve_ceilings`): a fleet row's `config_json.max_gb_day_per_worker` /
`config_json.max_eps_per_worker` beats the env
(`STOKER_MAX_GB_DAY_PER_WORKER` / `STOKER_MAX_EPS_PER_WORKER`, plus per-engine
`STOKER_MAX_GB_DAY_PER_WORKER_<ENGINE>`-style suffixes), which beats the
built-in table. A value of `0` (or negative) at any layer DISABLES that bound —
an operator who has measured a worker at 200 GB/day can turn the guard off. The
same resolved table feeds the submit guard, `GET /specs/{id}/estimate` (echoed
in its `ceilings` field) and each fleet's `ceilings` map in `GET /api/fleets`
(what the wizard's live arithmetic uses), so the estimate and the guard can
never disagree. An engine with no built-in table (e.g. `metrics`) has no
ceiling and always passes.

### rawreplay (Piston) packs

A rawreplay pack declares `engine: rawreplay` and a `replay:` section (`dataset`
a pack-relative path **or** `dataset_url` an https URL; `mode: rate|cadence`;
`time_multiple`) with sourcetype/source in `defaults`, and needs no
`eventgen.conf`. Lint (`bundles.lint_rawreplay_pack`): a local `dataset` exists
and is path-contained, or a `dataset_url` is a valid https URL to a public host;
`est_bytes_per_event` is measured from a local dataset. `build_from_pack`
includes a local dataset in the tarball; a `dataset_url` (with no local dataset)
is fetched at build time (https only, public-host only, size-capped via
`RAWREPLAY_MAX_DATASET_BYTES`, sha-verified when `dataset_sha256` is declared)
and embedded at `dataset/replay.dat`. A local `dataset` alongside a
`dataset_url` treats the URL as provenance only (never fetched). `stoker.json`
records the resolved `replay` block so the worker reads it. Git-sync recognises
a rawreplay pack (engine/`replay:`, no conf) as valid, sets
`engines_json=["rawreplay"]`, and keeps the custom-code + path-escape guards.

## ExecutionDriver

```python
@dataclass
class RunSnapshot: run_id:int; image:str; env:dict[str,str]; labels:dict[str,str]; \
    driver_opts:dict; stop_grace_s:int = 45
@dataclass
class DriverRef: kind:str; id:str; raw:dict            # opaque handle stored on runs.driver_ref_json
@dataclass
class DriverStatus: desired:int; running:int; tasks:list[dict]  # slot/holder/node/state, best-effort

class ExecutionDriver(Protocol):
    def create(self, run: RunSnapshot, workers: int) -> DriverRef: ...
    def scale(self, ref: DriverRef, workers: int) -> None: ...
    def stop(self, ref: DriverRef, grace_s: int) -> None: ...
    def destroy(self, ref: DriverRef) -> None: ...
    def status(self, ref: DriverRef) -> DriverStatus: ...
    def logs(self, ref: DriverRef, slot: int | None, tail: int) -> str: ...
    def list_run_ids(self) -> set[int]: ...   # OPTIONAL 7th method (discovery only), raises NotImplementedError if unsupported
```

Six methods are the conformance contract; `list_run_ids` is an optional
discovery-only 7th method used solely by the boot stray-sweep. `DriverError` on
any backend failure; `NotFound` (a subclass) when a workload is genuinely absent,
so callers can tell "gone" from "transient". `get_driver(fleet)` maps a fleet
row (or a driver-name string) to a driver and caches one instance per fleet name.

- **SwarmDriver** (`drivers/swarm.py`): drives the Portainer Docker API at `{host}/api/endpoints/{ep}/docker/...` with `X-API-Key: <portainer_token>`, endpoint id from the fleet config (default 6), `verify=False` for the self-signed cert, short timeouts. One run == one replicated swarm service named `stoker-run-<id>` labelled `stoker.run=<id>`. `create` = `POST /docker/services/create` with `Mode.Replicated.Replicas=N`, `TaskTemplate.ContainerSpec.Image` + `Env`, `RestartPolicy.Condition=on-failure`, `StopGracePeriod` (ns) and a node-spread placement preference. `scale` re-reads the current spec and mutates only `Mode.Replicated.Replicas`. `stop`/`destroy` via service update/remove. `status` reads `/tasks?filters={"service":["stoker-run-<id>"]}` (best-effort slot mapping; swarm has no stable slot). `logs` via the service/task log endpoints. `list_run_ids` parses the `stoker.run` label (or the `stoker-run-<id>` name). Never mounts docker.sock.
- **K8sDriver** (`drivers/k8s.py`): drives the kubernetes client (BatchV1/CoreV1), namespace from the fleet config (default: the `K8S_NAMESPACE` setting). Auth: the fleet config's explicit choice wins (`in_cluster: true` -> the pod service account; `kube_context` -> that kubeconfig context, k3s local vs EKS driven from outside); with neither, auto-detect tries a kubeconfig first and falls back to the in-cluster service account, so a control plane deployed **inside** a cluster (an EKS pod) works with zero fleet config. An auth failure raises a DriverError naming what was tried, never a raw "Invalid kube-config file" traceback.
- **InProcessDriver** (`drivers/inprocess.py`): FakeDriver's spawn mode productized — one run == N real `stoker_agent` subprocesses of the control-plane process, speaking the normal managed contract against `http://127.0.0.1:<PORT>` (never hairpinning through `PUBLIC_BASE_URL`). For SMALL workloads: workers share the control plane's CPU/memory with no container isolation, so the worker count is capped (`STOKER_INPROCESS_MAX_WORKERS`, default 2; fleet `config_json.max_workers` overrides — enforced at the submit gate and again in `create`/`scale`) and custom-code packs are refused at submit unconditionally. Opt-in: the driver only builds under `STOKER_INPROCESS_FLEET=1` and requires the worker source in the image (`/app/worker`, shipped by `server/Dockerfile`; a repo checkout uses the sibling `worker/` tree). Each slot gets its own `STOKER_OUTPUT_SOCKET` (shared /tmp), the per-worker prometheus port is disabled (heartbeats already carry the counters), and worker stdout/stderr is captured into a bounded ring so `GET /runs/{id}/logs` works. Workers die with the control-plane process — after a restart the boot stray-sweep sees an empty in-memory fleet, matching reality. One run == one Indexed `batch/v1` Job named `stoker-run-<id>` labelled `stoker.run=<id>`. `create` writes a per-run ephemeral **Secret** carrying the HEC token (referenced via `secretKeyRef`, never inline in the pod env) then the **Job** with `completionMode: Indexed`, `parallelism == completions == N`, `backoffLimit`, and `ttlSecondsAfterFinished` as the stray-catcher; the Secret is adopted under the Job via an `ownerReference` so it is GC'd with the Job. `scale` is Elastic Indexed Jobs (k8s >= 1.27): patch `parallelism` and `completions` together. `stop`/`destroy` delete the Job with `propagationPolicy: Foreground` (the Secret GCs via its ownerRef). `status` reads the Job (desired = `spec.parallelism`) and lists pods (the Indexed-Job pod env carries each pod's completion index, which the worker reads as its slot). `logs` reads pod logs. EKS Terraform for the cluster lives under `infra/`.
- **FakeDriver** (`drivers/fake.py`): records desired replicas in memory and returns a synthetic `DriverRef`/`DriverStatus`; used by conformance and the operator-API tests. An optional mode spawns the real worker as a local subprocess for the end-to-end test.

## Auth

App-level auth (`auth.py`, `routes/auth.py`, and the middleware in `app.py`).
Vendor-neutral: no dependency on any specific IdP. Two identity sources feed one
`users` table.

- **Local password users**: passlib **bcrypt** `password_hash`. `POST /api/auth/login` verifies the password and sets a signed, TTL-bounded **session cookie** (`stoker_session`; `itsdangerous` `URLSafeTimedSerializer` keyed off `STOKER_MASTER_KEY` with the salt `stoker-session-v1`, domain-separated from the Fernet and run-JWT uses of the same key; the cookie carries only the user id). Cookie is HttpOnly + SameSite=Lax; `Secure` follows the actual request scheme (honouring `X-Forwarded-Proto` behind a TLS-terminating proxy). Login failures are uniform ("invalid credentials") so they are not a user-enumeration oracle; a proxy/SSO account (no password) cannot log in via the password form.
- **Trusted-proxy SSO**: a reverse proxy (e.g. Traefik forward-auth to an IdP) asserts the authenticated username in the configured header (`STOKER_AUTH_HEADER`, default `X-Forwarded-User`). The header is honoured **only** when the immediate socket peer (`request.client.host` — the proxy) falls inside one of `STOKER_TRUSTED_PROXIES`; a direct client that sends the header is ignored (no spoofing). It is the real peer address, never any `X-Forwarded-For`. A proxy-asserted user is created on first sight (`source="proxy"`, role from `STOKER_PROXY_DEFAULT_ROLE`, default operator). Proxy-header resolution wins over the session cookie.
- **API tokens (CI/CD)**: admin-issued service credentials for non-interactive callers (`api_tokens` table). `POST /api/tokens` (admin only) returns a one-time secret `stk_<random>`; only its **sha256 hash** and a display prefix (`stk_ab12cd34`) are stored, never the plaintext. A caller presents it as `Authorization: Bearer stk_...`; `resolve_api_token` looks it up by the hash column, rejects a revoked (`DELETE /api/tokens/{id}` soft-revoke) or expired token, and throttles the `last_used_at` write. Each token carries its own role, so a CI token can launch runs as `operator` without holding admin. It resolves to a **transient principal** (`username="token:<name>"`, no `users` row) so the audit trail attributes runs and actions to the specific token. The `stk_` prefix domain-separates a token from the worker's per-run JWT (`eyJ…`), and `/api/agent` is exempt regardless, so the two never collide. Resolution order: trusted-proxy header, then API token, then session cookie.
- **Roles** (`viewer` < `operator` < `admin`), enforced by the `_auth_guard` middleware over guarded `/api/*`:
  - `/api/users` and `/api/users/*` require **admin** (also enforced per-route via `require_admin`).
  - any other **mutating** request (non GET/HEAD/OPTIONS) requires **operator** or **admin** — a `viewer` gets 403 and cannot create/delete targets, launch runs, or register repos.
  - **safe** methods (GET/HEAD/OPTIONS) need only an authenticated user of any role.
- **Bootstrap and first-run**: on startup `bootstrap_admin` creates a local admin from `STOKER_ADMIN_USER` + `STOKER_ADMIN_PASSWORD` when both are set and that username is absent (idempotent; never resets an existing password, never logs it). With no admin and no proxy trust, the instance is in first-run mode: the guard stands down (`auth_active` is false) so the first admin can be created via `POST /api/auth/setup` (only allowed while zero users exist; a Postgres advisory lock serialises concurrent setup). Once any user exists, or proxy trust is configured, auth engages.
- **Kill switch**: `STOKER_AUTH_DISABLED` skips the guard entirely with a loud warning (local dev only). Traefik basic-auth has been removed; auth is this subsystem.
- **User management** (`/api/users`, admin only): list / create / patch (role, password, active, email) / delete. Two integrity guards: you cannot delete or demote/deactivate the **last active admin**, and you cannot delete **yourself**. No hash is ever returned (`UserOut` has no hash field).
- **Exempt from the session guard**: `/api/agent/*` (per-run JWT) and `/api/hooks/*` (per-repo webhook HMAC) authenticate their own way, plus the unauthenticated auth entry points the login page needs before a session exists (`/api/auth/login`, `/logout`, `/status`, `/setup`). The SPA shell, hashed `/assets`, `/healthz` and the OpenAPI docs are public (the HTML is public; the API it calls is what is protected, so the UI redirects to login on a 401).
- **OpenAPI / Swagger**: the interactive docs are at `/docs` (Swagger UI) and `/redoc`, and the spec at `/openapi.json`. A custom `app.openapi()` declares the `bearerAuth` security scheme (the API token) as a global requirement, so Swagger UI shows an **Authorize** box (paste an `stk_` token) and the spec is usable for client codegen. The docs surface the API shape only, never a secret.

## Agent-facing API (`/api/agent`, `Authorization: Bearer <per-run JWT>`)

Matches `docs/WORKER-CONTRACT.md` and the worker's `control.py` on the wire. The
worker treats the JWT as opaque. `require_run_jwt` decodes the bearer (PyJWT
HS256, key domain-separated from the Fernet use), checks the `run_id` claim
equals the path run id and that it is unexpired, else 401. A request whose
`lease_id` is not the current holder of its slot gets `{"command":"superseded"}`
on heartbeat (200) and 409 on ready/final.

- `POST /api/agent/runs/{run_id}/claim` `{holder, hint_slot?, protocol_version}` -> the spec slice (`run_id`, `slot`, `total_workers`, `lease_id`, `engine`, `bundle{url,sha256}`, `share{<one key>}`, `duration_s`, `hec{url,index,sourcetype,gzip,ack}`, `overrides`, `telemetry{interval_s}`, `released`, `effective_t0`). Issues the lowest free lease (honouring `hint_slot`), records holder, state `claimed`, stamps the heartbeat clock and `effective_t0`. `share` carries exactly one key matching `rate_mode`. `overrides.host` etc. have `{slot}` substituted. A re-claim of a still-held lease by the same holder is idempotent.
- `POST /api/agent/runs/{run_id}/ready` `{slot, lease_id}` -> `{}`. Marks the lease ready; may trigger release evaluation. 409 when `lease_id` is not the slot holder.
- `POST /api/agent/runs/{run_id}/heartbeat` `{slot, lease_id, protocol_version, ...counters..., state}` -> a command: `continue` normally; `release` with `t0` once T0 is set; `retarget` with `share` when the stored slot share changed (scale/rescale); `pause` while the operator has the run paused; `drain` when draining/stopping or the protocol version is unsupported; `superseded` when this lease_id is no longer the slot holder. May carry a fresh `jwt` when the token is near expiry. A successful heartbeat renews the lease and appends the counters to `metric_samples`.
- `POST /api/agent/runs/{run_id}/final` `{slot, summary, log_tail}` -> `{}`. Stores `final_log_tail`, folds `summary` into `runs.totals_json`, marks the lease done; when all leases are done/lost the run reaches its terminal state.
- `GET /api/agent/bundles/{digest}.tgz` -> the tarball bytes (JWT-checked; the run must reference that bundle by `bundle_id` or `resolved_sha`). 404 unknown/missing, 401 bad token, 403 when the run does not reference the bundle.

## Operator API (`/api`, session/role-guarded)

All of `/api` (except `/api/hooks/github`) sits behind the auth middleware:
reads need an authenticated viewer, writes need operator+, `/api/users` and
`/api/tokens` need admin. Callers authenticate with a session cookie, a
trusted-proxy header, or an API token (`Authorization: Bearer stk_...`).

**Targets**
- `POST /api/targets` `{name, hec_url, token, default_index, env_tag, max_concurrent_gb_day, verify_tls?}` -> target (token Fernet-encrypted at rest, never echoed). 409 on a duplicate name.
- `GET /api/targets`, `GET /api/targets/{id}`.
- `POST /api/targets/{id}/test` probes `/services/collector/health` + an auth ping -> `{ok, health, auth, latency_ms, detail}` and updates `health_state`.
- `DELETE /api/targets/{id}` (409 when referenced by a spec).

**Repos (git-sync of sample packs)**
- `POST /api/repos` `{url, auth_kind(none|pat|deploy_key), secret?, default_ref?, trusted_code?}` -> repo with a one-time `webhook_secret` (credential Fernet-encrypted, never echoed; only its presence is reported on later GETs).
- `GET /api/repos`, `GET /api/repos/{id}`, `DELETE /api/repos/{id}` (409 when a pack it indexed is referenced by a spec; otherwise its packs are removed with it).
- `POST /api/repos/{id}/sync` clones/fetches and indexes packs -> sync counts (502 `sync_failed` with a secret-free reason on git/index failure).
- `POST /api/hooks/github` — GitHub push webhook, HMAC-verified against the matching repo's `webhook_secret` over the raw body (`X-Hub-Signature-256`); a `push` event resyncs, others are acknowledged and ignored. Uniform 401 on a bad/unrecognised signature (no secret-probing oracle). Not session-guarded (GitHub cannot present a session).

**Packs**
- `POST /api/packs` `{name, source_path, description?}` registers and lints a local pack directory; sets `verified`/`lint_status`/engines/sourcetypes/`est_bytes_per_event`.
- **Builtin packs**: at every boot, each pack root under `STOKER_BUILTIN_PACKS_DIR` (`/app/packs` in the image — the repo's bundled starter packs) is registered/re-linted as a local pack (`lifecycle.seed_builtin_packs`), named by its `pack.yaml` `name` (e.g. `packs/apigw` → `api-gateway`). Idempotent by `source_path`; a name already taken by another pack is skipped (a dead-path local row is repointed instead); a lint failure registers the pack with `lint_status=error` and never blocks boot. Unset the env to disable.
- `POST /api/packs/upload` — multipart upload of a pack **archive** (`file` part: `.tar.gz`/`.tgz`/`.tar` or `.zip`, detected from the CONTENT, never the filename; optional `name` / `description` form fields, falling back to pack.yaml then the archive's directory name). The no-git path: the archive is extracted under `PACK_UPLOAD_DIR` (a persistent volume, so uploads survive a restart) and registered through the same lint-and-store path as `POST /api/packs`, so the pack flows into specs/bundles/runs identically. The archive may be rooted at the pack itself or wrap it in a single top-level directory (how a customer tars a folder); anything else is refused with a message describing both shapes. Extraction (`server/packupload.py`) treats the archive as hostile: traversal members (`../`, absolute, drive-letter/UNC paths) are refused with realpath containment as a second layer; symlink/hardlink members are refused outright (the same arbitrary-file-read exfiltration `bundles._iter_pack_files` blocks at bundle time — a link into the control plane's filesystem would ship its target to every worker); device/fifo/special members are refused; the member count, per-member bytes and total bytes are capped, with the byte caps enforced on the bytes actually produced **while streaming** (a lying zip header cannot defeat them) and the upload body itself capped (`413 pack_upload_too_large`). A rejected upload is `400 pack_upload_rejected{detail}` with an operator-facing reason and leaves nothing on disk. A pack that extracts but **fails lint still registers** (`lint_status=error`, run submits stay blocked — same as `POST /api/packs`), so the response carries the lint errors instead of discarding them. Mutating, so operator+.
- `DELETE /api/packs/{id}` — delete a locally-registered pack. Guards mirror `DELETE /api/repos/{id}`: `409` when any spec references the pack, `409` for a repo-indexed pack (delete or resync the repo instead). An uploaded pack's extracted directory (realpath-inside `PACK_UPLOAD_DIR` only) is removed with the row; any other `source_path` (builtin packs, operator-registered directories) is left on disk. Bundles are content-addressed and shared, so they stay.
- `GET /api/packs` (optional `?repo=<id>` / `?repo_id=<id>` filter), `GET /api/packs/{id}`.
- `POST /api/pack-builder/pseudonym-lookup` `{values[<=200], widen?}` -> `{key_fingerprint, results[{value, stand_in, format}]}`: what a real identifier became, so an operator can search for it. `widen` must match the field's policy (the policy is part of the identity). A deliberate oracle and no new privilege (any operator can learn the same mapping by saving a pack), so the actor and the value COUNT are logged, never the values; it never creates a key, so a lookup before the first pseudonymising save is `409 pseudonym_key_unavailable`.
- `GET /api/pack-builder/pseudonym-key` -> `{exists, name, fingerprint, algorithm, created_at}` for the instance's consistent-pseudonym key. **Never creates one**, so opening the builder cannot mint a key as a side effect. The key itself (32 random bytes, Fernet ciphertext in `pseudonym_keys`, migration 0006 whose downgrade deliberately does not drop the table) is created by the first `POST`/`PUT` of a pack carrying a `pseudonym` field, and is refused while `STOKER_MASTER_KEY` is auto-generated (`409 pseudonym_key_unavailable`) because a key under an ephemeral master key is unreadable after a restart and would orphan every pack built with it. `POST /api/pack-builder/preview` accepts an optional `already` (events a previous build pseudonymised) so a reopened pack's stand-ins are not hashed twice; a SAVE ignores it and reads the authoritative list from the pack on disk. Pseudonymisation happens at BUILD time (the sample text is rewritten, no eventgen token is emitted), so every engine and every existing worker image replays the stand-ins unchanged.
- `GET /api/packs/{id}/export?include_dataset=<bool>` -> the pack as a reproducible `.tar.gz` (`application/gzip`, `Content-Disposition: attachment`), the mirror of `POST /api/packs/upload`: the archive is rooted at one directory named after the pack and carries `pack.yaml`, `default/eventgen.conf`, `samples/**`, `stoker.json`, `README.md`, the rawreplay dataset and `stoker-builder.json` (so a builder pack stays editable on the receiving instance). A repo pack is materialised at its pinned `indexed_sha`; a UI-authored metric pack, which has no directory, gets a synthesised `pack.yaml` + `stoker.json` carrying its `metricgen`. `include_dataset` (default true) fetches a rawreplay `dataset_url` through the bundle build's SSRF-safe, size-capped path, embeds it at `dataset/replay.dat` and adds a `dataset:` key to the exported pack.yaml, so the pack replays on an air-gapped instance (a local `dataset` always beats `dataset_url`). Only that fixed allowlist of pack-relative paths is ever read — never a walk of `source_path`, because `POST /api/packs` accepts an arbitrary operator-supplied path and a walk would turn "may register a path" into "may download any readable file"; symlinks and paths escaping the pack root are refused as at bundle time. The export is held to the **receiving** instance's `PACK_UPLOAD_MAX_*` limits and `409 pack_export_failed{detail}` names the one it breaches (also `409` when the pack has no directory here, e.g. a repo pack whose clone is gone). Read-only, so viewer+. Response headers: `X-Stoker-Pack-Name`, `X-Stoker-Export-Members`, `X-Stoker-Dataset-Embedded`.
- `GET /api/packs/{id}/preview` -> stanzas + first 10 sample lines per stanza + lint status.
- `GET /api/packs/{id}/preview_run?n=<N>` -> N rendered events (a dry-run render for review).

**Fleets**
- `GET /api/fleets` -> the registered fleets (`{id, name, driver, config, ceilings, created_at}`). The UI's fleet picker is fed from this so a spec's `fleet` name always matches something the control plane can launch on. `config` is REDACTED to an addressing allowlist (`namespace`, `kube_context`, `in_cluster`, `portainer_endpoint`, `portainer_host`, `verify_tls`, plus the plain-number ceiling overrides `max_gb_day_per_worker` / `max_eps_per_worker`) — credentials (even Fernet ciphertext) never appear in a GET body. `ceilings` maps each engine with a ceiling table to its EFFECTIVE per-worker bounds on this fleet (defaults + env + fleet override; null = disabled), which the wizard's live arithmetic uses so it always matches the submit guard.

**Specs**
- `POST /api/specs` (JobSpec), `GET /api/specs`, `GET /api/specs/{id}`.
- `GET /api/specs/{id}/estimate` -> per-worker share, pct of ceiling, approx eps/gb, `ok` bool, and the resolved `ceilings` the check ran against (fleet > env > defaults; a null bound = disabled).
- `GET /api/specs/{id}/export` -> `{spec, references, curl}` to reproduce the spec in CI/CD: `spec` is a minimal `SpecCreate` body (None fields dropped), `references` names the pack + target (id **and** name, for remapping across environments) and `curl` is a ready-to-run `POST /api/specs` using `$STOKER_URL` / `$STOKER_TOKEN`. No secrets (the target token stays server-side; recreate the target separately).
- `PUT /api/specs/{id}`, `DELETE /api/specs/{id}` (409 when the spec has runs).
- **Multi-pack specs.** A spec carries a primary `pack_id` plus an optional `extra_pack_ids` list (stored as the nullable `specs.extra_pack_ids_json`, added by migration `0003_spec_extra_pack_ids`). Absent/empty = the classic single-pack spec, byte-for-byte unchanged. When set, `_resolve_bundle` builds the run's bundle with `bundles.build_from_packs`: the union of every pack's stanzas and sample files, each prefixed `<namespace>--` where the namespace is the pack name sanitised to `[A-Za-z0-9_-]` (de-duplicated by pack id when two names sanitise alike). Stanza and sample filenames are renamed together, so each stanza still resolves its sample against the single flat `sampleDir` the conf rewrite stamps. Inputs are sorted by namespace before emission, so the same set of packs always yields the same digest regardless of selection order — preserving content-addressed bundle dedup. `est_bytes_per_event` is recomputed across the merged sample set. Guarded by `_multi_pack_guard` at spec create, spec update AND run submit (`422 multi_pack_engine_unsupported`): eventgen only, since rawreplay is a single dataset forced to one worker and a metrics pack has no files to merge.
- `POST /api/specs/{id}/run` `{overrides?}` -> `201 {run_id, state}` after the submit gates (in order): pack lint ok (`422 pack_lint_failed`); engine/pack consistency (`422 engine_pack_mismatch` — a rawreplay spec on a non-rawreplay pack); in-process fleet constraints when the spec's fleet row is `driver=inprocess` (`422 inprocess_worker_cap{max_workers}` over the cap; `422 inprocess_custom_code_denied{errors}` for a pack with `bin/` or a `generator =` stanza — `trusted_code` does not override on this fleet); replay-single-worker (`409 replay_single_worker` when a replay run has workers>1); per-worker slice vs the RESOLVED ceiling — fleet `config_json` override > env > built-in defaults, the same table the estimate view reports (`422 slice_exceeds_ceiling{suggested_workers, limiting_factor, detail}`); per-target concurrent-GB cap (`409 target_cap_exceeded{headroom_gb_day, detail}`); target health (`409 target_unhealthy` when red; unknown/amber pass). Then the spec's `fleet` NAME is resolved through the `fleets` table (`lifecycle.resolve_fleet_driver`: a registered fleet row builds its configured driver; a bare driver name `fake|swarm|k8s|inprocess` still works ad hoc; an unknown name is `422 unknown_fleet` listing the registered fleets, and a registered fleet whose driver refuses to build — e.g. the in-process fleet disabled or its worker source missing — is `422 fleet_unavailable`). Then provision. A driver failure surfaces as `502 provision_failed`. (`started_by` records the resolving caller — a username, or `token:<name>` for an API token — falling back to `operator` only in the bootstrap / auth-disabled window; the same actor is stamped on the run's audit events for stop/scale/rescale.)

**Runs**
- `GET /api/runs`, `GET /api/runs/{id}` (state, snapshot, totals, lease roster, event log).
- `GET /api/runs/{id}/metrics?res=5s&window=15m` -> samples within the window (raw samples ordered by ts/slot; `res` is echoed for the UI).
- `GET /api/runs/{id}/progress?points=120` -> progress of a bounded run. `kind=backfill`: `planned_events` (from the snapshot's `backfill_plan`, or window x density for older runs), `done_events`, `recent_eps` (fleet throughput over the trailing 300 s), `eta_s` / `expected_end` at that actual rate, `target_end` at the delivery target, and a down-sampled `series` of cumulative events for the burn-down. `kind=duration`: a live run's clock end (start + duration + paused time). `kind=unbounded`: nothing to estimate.
- `GET /api/runs/{id}/logs?slot=&tail=` -> recent worker log lines from the driver (falls back to a lease's stored `final_log_tail` for a finished run whose workload is gone). `tail` clamped to [1, 5000].
- `GET /api/runs/{id}/events` -> the append-only audit trail.
- `POST /api/runs/{id}/stop {force?}` -> drain (or immediate destroy when `force`). Works on a paused run.
- `POST /api/runs/{id}/pause` -> hold output (`409 not_running` unless running; `409 pause_unsupported` for a `count_interval` run).
- `POST /api/runs/{id}/resume` -> resume output and bank the paused time (`409 not_paused` unless paused). Scale and rescale answer `409 run_paused` while paused.
- `POST /api/runs/{id}/scale {workers}` -> re-apportion + push `retarget` (`409 replay_single_worker` for a replay run; `422` when workers<1).
- `POST /api/runs/{id}/rescale {rate_value}` -> re-apportion the same worker count + push `retarget` (`422` when rate_value<=0).

**Triggers** (see `docs/TRIGGERS.md`; `{ref}` is an id or a name)
- `POST /api/triggers` `{name, description?, pack_id | events, target_id, overrides?, options?}` -> trigger. 409 on a duplicate name; 422 for an unknown pack/target or a payload naming neither or both.
- `GET /api/triggers` (each with `fire_count` and `last_fire`), `GET /api/triggers/{ref}` (adds the pasted `events`), `PUT /api/triggers/{ref}`, `DELETE /api/triggers/{ref}` (its fire history goes with it).
- `POST /api/triggers/preview` (unsaved body) and `GET /api/triggers/{ref}/preview?limit=` -> `{kind, payload, events_total, bytes_total, timestamps_parsed, recorded_span_s, earliest_s, latest_s, meta, notes, events[{time_s, event}]}`. Sends nothing; a `dataset_url` pack's dataset is fetched and kept if it is not held yet.
- `POST /api/triggers/{ref}/fire` `{overrides?, count?, window_s?, backdate_s?, replacements?, refresh_dataset?}` (body optional) -> the fire result `{fire_id, ok, status, events_total, events_sent, bytes_sent, earliest_s, latest_s, http_status, error, target, index, sourcetype, source, host, tagged, search, ...}`. `200` when HEC accepted every event; `502` with the same body when it refused or was unreachable (`status` `failed` or `partial`). A fire that cannot be attempted is a 4xx `{error, detail}` (`trigger_too_large`, `trigger_pack_unsupported`, `pack_unavailable`, `target_no_token`, `dataset_fetch_failed`) and records nothing. One attempt, no retry.
- `GET /api/triggers/{ref}/fires?limit=` -> fire history, newest first.
- `DELETE /api/targets/{id}` and `DELETE /api/packs/{id}` answer 409 while a trigger uses them.

**Ops / auth**
- `GET /healthz` -> liveness with build/db info (public, no secrets).
- `GET /api/auth/status` (public), `POST /api/auth/login`, `POST /api/auth/logout`, `POST /api/auth/setup`, `GET /api/auth/me` (session required).
- `GET|POST /api/users`, `PATCH|DELETE /api/users/{id}` (admin only).

**API tokens** (admin only; see Auth)
- `POST /api/tokens` `{name, role, expires_in_days?}` -> `201 {id, name, role, token, prefix, created_at, expires_at}` — the secret `token` (`stk_...`) is returned **only** here. 409 on a duplicate name.
- `GET /api/tokens` -> metadata only (id, name, role, prefix, created_by, created_at, expires_at, last_used_at, revoked_at); never the secret or its hash.
- `DELETE /api/tokens/{id}` -> `204` soft-revoke (idempotent; 404 unknown). The row survives with `revoked_at` set for the audit trail.

## Metric roll-up + prune, and dogfood telemetry

`metrics_lifecycle.py`, driven by two slow background loops in the lifespan
alongside the fast supervisor.

- **Roll-up + prune** (`roll_up_and_prune`, ~hourly via `metric_maintenance_interval_s`): fine-grained `metric_samples` older than `METRIC_ROLLUP_AFTER_H` (48 h) are grouped by `(run_id, slot, epoch // METRIC_ROLLUP_BUCKET_S)` (60 s buckets) and each multi-row bucket is collapsed to one aggregate row (`last` of cumulative counters, `mean` of gauges, `sum` of interval deltas; the aggregate's `ts` is the bucket floor). Rows older than `METRIC_PRUNE_AFTER_D` (30 days) are hard-deleted. Work is chunked (`METRIC_DELETE_CHUNK`, 5000) and committed per batch so a huge prune never blocks the supervisor; the pass is idempotent.
- **Dogfood self-telemetry** (optional, enabled only when both `DOGFOOD_HEC_URL` and `DOGFOOD_HEC_TOKEN` are set): a `stoker:job` HEC event per run state transition (`run_id`, `spec_id`, `from`, `to`, `end_reason`, `degraded`), and a periodic `stoker:metrics` aggregate per active run (`dogfood_metrics_interval_s`, ~30 s): `run_id`, `spec_id`, `state`, `eps`, `bps`, `events_total`, `bytes_total`, `lag_s_max` (worst live worker's pacing lag), `live_workers`, `reporting_workers`, cumulative `hec_2xx/4xx/5xx/hec_timeouts/retries`, and `target_eps` (the run's intended eps, present only for an `eps` run so a dashboard can plot delivered-vs-target). Every dogfood path is a best-effort no-op when disabled; HEC failures are swallowed and the token is never logged. `host` on the envelope is the public base URL's host. The shippable `dashboards/stoker-observability` Splunk app renders these two sourcetypes (fleet overview + per-run drill-down).

## Config (env)

Parsed once into a frozen `Settings` (`config.py`); secret fields are `repr=False`.

- **Core**: `DATABASE_URL` (default `sqlite:///./stoker.db`; prod `postgresql+psycopg://...`), `STOKER_MASTER_KEY` (Fernet key; or `STOKER_MASTER_KEY_FILE` for a mounted secret; a dev key is generated with a loud warning if neither is set), `STOKER_JWT_TTL_S` (default 3600), `PUBLIC_BASE_URL` (what workers use to reach the control plane and bundles; defaults to `http://localhost:<PORT>`), `WORKER_IMAGE` (default `ghcr.io/livehybrid/stoker-worker:latest`; prod pins `@sha256:<digest>`), `BUNDLE_DIR` (default `/data/bundles`), `REPO_CLONE_DIR` (default `/data/repos`), `PORT` (default 8080).
- **Swarm**: `PORTAINER_HOST`, `PORTAINER_TOKEN` (tier-0, secret), `PORTAINER_ENDPOINT` (default 6).
- **Kubernetes**: `K8S_NAMESPACE` (default `stoker`) — the namespace the seeded `k8s-local` fleet runs worker Jobs in; per-fleet `config_json.namespace` overrides. `K8S_NODE_SELECTOR` (`key=value[,key=value...]`, default unset) — fleet-level default nodeSelector for worker Jobs, seeded into `k8s-local`'s config_json; a spec's `driver_opts.node_selector` overrides it per run. `K8S_TOLERATIONS` (`key[=value][:effect][,...]`, default unset) — fleet-level default pod tolerations for worker Jobs, seeded into `k8s-local`'s config_json, so workers pinned to a reserved node group tolerate its `NoSchedule` taint (a spec's `driver_opts.tolerations` overrides). Kube auth needs no env: kubeconfig or the pod service account is auto-detected (see K8sDriver).
- **Ceilings**: `STOKER_MAX_GB_DAY_PER_WORKER` / `STOKER_MAX_EPS_PER_WORKER` (unset = the built-in 25 GB/day / 5000 EPS per-worker defaults; `0` or negative = that bound disabled) — the submit-time per-worker ceiling for every engine with a table; `STOKER_MAX_GB_DAY_PER_WORKER_<ENGINE>` / `STOKER_MAX_EPS_PER_WORKER_<ENGINE>` (engine name uppercased, e.g. `..._EVENTGEN`) narrow it to one engine; per-fleet `config_json.max_gb_day_per_worker` / `config_json.max_eps_per_worker` override all of these for runs on that fleet.
- **Target-health backpressure**: `STOKER_BACKPRESSURE_DRAIN` (default off) — act on a run whose HEC target is failing to accept data. `STOKER_BACKPRESSURE_ACTION` (`step_down` | `drain`, default `step_down`) — halve the rate and keep generating, or stop the run. `STOKER_BACKPRESSURE_STEP_FACTOR` (default 0.5) — the multiplier per step; `STOKER_BACKPRESSURE_MIN_RATE_FRACTION` (default 0.1) — the floor as a fraction of the originally requested rate, below which a still-failing run drains. `STOKER_BACKPRESSURE_MIN_FAILED_FRACTION` (default 0.5) — the share of recent fleet delivery attempts (5xx + timeouts) that counts as the target struggling; `STOKER_BACKPRESSURE_SUSTAINED_S` (default 60) — how long that must hold before acting, and between successive steps. See the supervisor-tick backpressure bullet.
- **In-process fleet**: `STOKER_INPROCESS_FLEET` (default off) — seeds `inprocess-local` and allows its driver to build; workers then run as subprocesses of the control plane (small workloads, see InProcessDriver). `STOKER_INPROCESS_MAX_WORKERS` (default 2, min 1) — the worker cap; per-fleet `config_json.max_workers` overrides.
- **Backfill**: `STOKER_BACKFILL_CAP_EPS` (default 5000) — how fast a backfill delivers its history when the launch does not say, a property of the estate rather than of one job. A launch may raise or lower it (`backfill_cap_eps`, also a field in the wizard); the per-worker ceilings above are what actually bound it either way, and the launch route checks the backfill's own delivery rate against them (422 `backfill_exceeds_ceiling`) because the ordinary ceiling check validates the spec's rate, which a backfill does not deliver at. Note the spec's eps is the **density** of the history (how many events the window holds), not the delivery rate: they used to be one number, which made `events / eps` cancel so a backfill always took exactly as long as the period it covered. The density travels to the worker as `backfill.density_eps` in the claim slice, because on firebox the history is produced by the engine's **ordered sweep** (`backfill` / `backfillEnd` / `backfillOnly`) rather than by widening one timestamp window: the window fills from its start, so a run cut short by the duration backstop leaves a shorter complete history instead of a sparse smear across the whole range. See `docs/WORKER-CONTRACT.md` for both modes.
- **Config backup/restore**: `STOKER_CONFIG_IMPORT` (unset by default) — a path to a mounted JSON file, or the JSON itself, restored at boot by `configio.import_from_env`. Carries targets, pack repos, specs and triggers (never runs, metrics, fire history or packs); nothing is addressed by primary key, so a spec names its target and pack and the file restores onto an empty database. Secrets travel as the stored Fernet ciphertext, so a restore needs the **same `STOKER_MASTER_KEY`** — the export records an 8-hex fingerprint of the key and warns loudly when they differ rather than leaving every target unable to authenticate. The import is an idempotent upsert and never raises: a malformed file is logged and skipped, because a typo in a ConfigMap must not stop the control plane starting. Export it from `GET /api/config/export` (admin only; `?secrets=exclude` for a copy safe to commit).
- **Shared config copy**: `STOKER_CONFIG_SOURCE` (`s3://bucket/prefix`, or a local directory) holds the same document as `GET /api/config/export`, as one object, `stoker-config.json`. It is pulled at boot, after `STOKER_CONFIG_IMPORT` and the pack source so a spec in it finds its pack, and on demand from the Configuration page (`POST /api/config/source/pull`): the same idempotent upsert as an import, so a pull never removes anything made here. `STOKER_CONFIG_SOURCE_WRITE=1` additionally pushes the document whenever this instance's configuration changes, secrets as ciphertext so a restore needs the same `STOKER_MASTER_KEY`. Changes are found by comparing the document every 15 s with the last one pulled or pushed rather than by hooking each route, so a route added later cannot forget to back up; `POST /api/config/source/push` pushes now and is a `409` on a read-only instance rather than a way around the switch. A row the pull could not apply (usually a spec whose git pack has not synced yet) is carried in every push instead of being dropped, because pushing this instance's view verbatim would delete it from the shared copy on the first unrelated edit. A copy made under a different master key never replaces a secret already set here. `GET /api/config/source` reports the location (never a credential) and the last pull and push. Upload encryption follows `STOKER_CONFIG_SOURCE_SSE` / `STOKER_CONFIG_SOURCE_SSE_KMS_KEY_ID`, falling back to the pack source's.
- **Pack sources**: `STOKER_PACK_REPOS` (comma-separated git URLs) registers those repos at boot and lets the normal git-sync own them from there, so they get the same lint, ref pinning, webhooks and custom-code gating as a repo added in the UI; it only ever creates, so an operator's later edit to a ref or credential survives a restart. `STOKER_PACK_SOURCE` (`s3://bucket/prefix`, or a local directory) imports one `.tar.gz` per pack at boot, in the same archive format Download and Upload pack already speak; matched by pack name, so re-running imports only what is new, and one unreadable object is reported against its own archive rather than aborting the sync. `STOKER_PACK_SOURCE_WRITE=1` additionally pushes packs built or uploaded here back to that prefix — a separate switch because the common case is a shared mirror several instances read, and one of them silently overwriting it would be hard to notice. `GET /api/pack-source` reports what is configured (never any credential) so the Packs page can name the destination, and `POST /api/packs/{id}/publish` pushes one pack on demand: the automatic mirror-on-save was invisible, had no answer to "did that land?", and never covered a pack that predated the source being configured. Both "no source" and "read-only source" are `409`s there, because each is configuration an operator must change rather than a transient failure. S3 credentials come from the usual boto3 chain (instance role, env, profile); boto3 is imported lazily, so an image that never points at S3 never loads it.
- **Triggers**: `STOKER_TRIGGER_MAX_EVENTS` (default 20000) and `STOKER_TRIGGER_MAX_BYTES` (default 32 MiB) cap what one fire may send (the control plane sends it itself, so it stays small; the byte cap also bounds a fetched dataset); `STOKER_TRIGGER_HEC_TIMEOUT_S` (default 30) is the timeout of each HEC request a fire makes. Fetched trigger datasets are kept under `BUNDLE_DIR/trigger-datasets`.
- **Builtin packs**: `STOKER_BUILTIN_PACKS_DIR` (unset by default; `/app/packs` in the image) — a directory of pack roots registered and re-linted at every boot as local packs.
- **Target TLS**: `STOKER_CA_BUNDLE` (unset by default) — a PEM bundle (a file, or a directory of them) that verifies a HEC endpoint behind a **private or internal CA**. Used only where the target's own `verify_tls` is on, so it composes with that switch rather than replacing it; verification stays off for a target that asked for it off. A path that does not exist is a **fatal boot error**, because a deployment handed a certificate that then quietly verified against the public trust store is the exact failure this prevents, and it would surface only as every target reading `down` for a reason nothing names. A file that is not PEM is refused with the `openssl x509 -inform der` command that converts it, since a `.der` from a Windows CA export is what an operator is usually holding. **Projected to fleet workers as PEM text** (`STOKER_CA_BUNDLE_PEM`), not as a path: a worker is its own container, so a control-plane path means nothing there, and a CA certificate is public material so an env var is the right carrier. The worker accepts either spelling and the inline one wins. Without a bundle the only setting that works against a private CA is `verify_tls=false`, which ships a HEC token over a connection nothing checked. See `server/catrust.py`.
- **Auth**: `STOKER_ADMIN_USER` + `STOKER_ADMIN_PASSWORD` (bootstrap admin; password secret), `STOKER_SESSION_TTL` (default 43200 = 12 h), `STOKER_TRUSTED_PROXIES` (comma-separated CIDR/IP; empty = no proxy trusted; a malformed entry is a hard boot error), `STOKER_AUTH_HEADER` (default `X-Forwarded-User`), `STOKER_PROXY_DEFAULT_ROLE` (default operator; validated against viewer/operator/admin at boot), `STOKER_AUTH_DISABLED` (kill switch).
- **Metric maintenance**: `METRIC_ROLLUP_AFTER_H` (48), `METRIC_PRUNE_AFTER_D` (30), `METRIC_ROLLUP_BUCKET_S` (60), `METRIC_MAINTENANCE_INTERVAL_S` (3600), `METRIC_DELETE_CHUNK` (5000).
- **Dogfood**: `DOGFOOD_HEC_URL`, `DOGFOOD_HEC_TOKEN` (secret; both required to enable), `DOGFOOD_METRICS_INTERVAL_S` (30), `DOGFOOD_GZIP` (true).
- **rawreplay**: `RAWREPLAY_MAX_DATASET_BYTES` (default 512 MiB; cap on a `dataset_url` fetch), `RAWREPLAY_FETCH_TIMEOUT_S` (default 120).
- **Pack upload**: `PACK_UPLOAD_DIR` (default `/data/uploads`) — where `POST /api/packs/upload` extracts packs to; mount a volume here (alongside `BUNDLE_DIR` / `REPO_CLONE_DIR`) so uploads survive a restart. The extraction-bomb caps, all enforced on actual bytes while streaming: `PACK_UPLOAD_MAX_ARCHIVE_BYTES` (default 256 MiB; the upload body), `PACK_UPLOAD_MAX_TOTAL_BYTES` (default 1 GiB; total uncompressed), `PACK_UPLOAD_MAX_MEMBER_BYTES` (default 512 MiB; any single member — sized to match the rawreplay dataset cap), `PACK_UPLOAD_MAX_MEMBERS` (default 10000).
- **Pack builder**: `PACK_BUILDER_MAX_FIELDS` (default 2000), the number of fields a builder pack may switch on; switched-off fields count towards a ceiling of five times that. Each field is a regex scanned over the whole event on every render, so wide packs generate far fewer events per second (see the builder limits in `docs/PACKS.md`).

## Crypto

- **Fernet** (`crypto.encrypt`/`decrypt`) for target HEC tokens and repo credentials at rest; the master key is a urlsafe-base64 32-byte Fernet key.
- **Per-run JWT** (PyJWT, HS256): claims `run_id`, `kid` (key id stored on the run), `iss`, `iat`, `exp` (now + `jwt_ttl_s`). The signing key is derived from the master key, domain-separated so it is not the raw Fernet key. The worker treats the token as opaque.

## Testing

- Unit: apportionment (sums exactly), ceilings, lease state machine, JWT round-trip + tamper reject, bundle build/dedup, rawreplay lint/fetch, gitsync + gitsync security guards, pack-upload extraction guards (traversal/link/special members, streaming byte caps, cleanup), auth (password hashing, session, proxy trust, role gating, last-admin/self-delete guards), boot reconcile, release gate, heartbeat, driver conformance (FakeDriver; K8sDriver against a mock), target-token never echoed.
- Integration/e2e (`tests/test_e2e.py`): start the app with a FakeDriver, create target+pack+spec, `POST /run`, then drive the **real** `stoker_agent` through claim -> ready -> release at T0 -> heartbeats -> final, asserting the run reaches `completed`, leases end `done`, and `metric_samples` accrued — reusing the vendored engine and a tiny pack to prove the whole path without a swarm.
- Test DB is SQLite (dialect-agnostic models); prod is Postgres. CI runs the server suite alongside the worker suite.

## Deploy

`infra/stacks/stoker/` holds the deploy stack (the stoker app + `postgres:16` +
`tiredofit/db-backup`, on the traefik + internal networks, `stop_grace_period:
45s`) and `deploy.py` (Portainer, env from `/opt/aios/.env`). `server/Dockerfile`
is python:3.12-slim, non-root, uvicorn, serving `ui/dist` when present. Reachable
at your configured host (e.g. https://stoker.mydomain.com) and on the LAN at
http://<swarm-node-ip>:8091 (Portainer swarm). Images `ghcr.io/livehybrid/stoker` +
`ghcr.io/livehybrid/stoker-worker` (multi-arch, cosign-signed). Postgres 16 backing store.

## Conventions

British English in prose; no secret material in logs (JWT / token / master key /
bcrypt hash / webhook secret never logged); the control plane never generates
load; the DB is the source of truth and the driver is queried, never trusted as a
store; push not pull (commands ride heartbeat responses). Python 3.12, FastAPI,
SQLAlchemy 2.0, pydantic v2, httpx, PyJWT, cryptography, passlib/bcrypt,
itsdangerous, kubernetes.
