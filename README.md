# Stoker

Stoker is a web UI and control plane for orchestrating fleets of Splunk HEC data generators. You configure a job (a sample pack, a target, a rate and a worker count) in the UI or over the API, press start, and Stoker launches disposable worker containers on Docker Swarm or Kubernetes that stream events over HEC to Splunk at an exact aggregate rate. Three worker engines ship: **eventgen** templates fresh events from samples, **Piston** replays a recorded dataset byte-for-byte (the `splunk/security_content` attack_data use case), and **metrics** generates synthetic Splunk metric data points over a shaped time series. Any run can optionally **backfill** the last N hours or days of history first.

Status: **shipped and running.** The worker image, the FastAPI + SQLAlchemy control plane, the React UI, both execution drivers (Swarm via Portainer and Kubernetes Indexed Jobs) with EKS Terraform, app-level auth and git pack sync are all live. See [Live deployment](#live-deployment).

## Architecture

```mermaid
flowchart TB
    subgraph clients[" "]
        UI["Browser UI<br/>(React / Vite / Splunk UI)"]
        OPS["Operators<br/>(REST API)"]
    end

    subgraph cp["FastAPI control plane (server/)"]
        API["Operator + agent API<br/>lifecycle · leases · apportion<br/>bundles · metrics · gitsync"]
        AUTH["App auth<br/>local users (bcrypt) + session cookie<br/>trusted-proxy SSO"]
    end

    PG[("Postgres 16<br/>targets · packs · specs<br/>runs · leases · metrics")]
    GIT[["Git repos<br/>(PAT / deploy key)"]]

    subgraph drivers["Execution driver"]
        SWARM["SwarmDriver<br/>(Portainer API)"]
        K8S["K8sDriver<br/>(Indexed batch/v1 Jobs)"]
    end

    subgraph worker["Worker container (x N slots)"]
        AGENT["Agent<br/>claim/heartbeat/drain · token-bucket<br/>pacing (~+/-1%) · HEC client"]
        ENG["Engine subprocess<br/>eventgen · rawreplay/Piston · metrics"]
    end

    SPLUNK[["Splunk targets<br/>(HEC)"]]

    UI --> AUTH
    OPS --> AUTH
    AUTH --> API
    API <--> PG
    GIT -. "synced into packs" .-> API
    API -->|create/scale/stop| SWARM
    API -->|create/scale/stop| K8S
    SWARM -->|launch| worker
    K8S -->|launch| worker
    ENG -->|"NDJSON over unix socket"| AGENT
    AGENT <-->|"per-run JWT: claim/heartbeat/final"| API
    AGENT -->|"gzip HEC POST"| SPLUNK
```

The control plane never generates load itself. It owns state in Postgres (the source of truth), mints a per-run JWT, and drives a pluggable **ExecutionDriver** to launch worker containers. Each worker is an **agent** plus an **engine subprocess**: the engine only produces events and hands each one to the agent over a local unix socket (NDJSON); the agent owns metadata stamping, the pacing token bucket, HEC delivery and the whole control-plane conversation. Commands (release at T0, retarget, drain) ride heartbeat responses (push, not poll).

## Features

- **Three worker engines.** `eventgen` templates events from samples; its default implementation is **[firebox](https://github.com/livehybrid/firebox)**, a multi-threaded Rust rewrite of `splunk_eventgen generate` compiled into the worker image (private submodule `worker/engines/firebox`), with the vendored `splunk/eventgen` 7.2.1 kept as the fallback. Each spec chooses per run: **Engine implementation** auto / firebox / python and whether firebox uses the HEC-line socket envelope (projected to workers as `STOKER_EVENTGEN_IMPL` / `STOKER_FAST_ENVELOPE`); the lease roster shows the engine each worker actually launched (see [docs/BENCHMARKS.md](docs/BENCHMARKS.md)). `rawreplay` / **Piston** replays a recorded dataset byte-for-byte, re-stamped to now, either at a chosen rate (dataset loops) or at the recorded cadence. `metrics` generates synthetic Splunk **metric** data points over a shaped time series. `STOKER_ENGINE` selects; default `eventgen`.
- **Pack builder.** Paste or upload real events and Stoker suggests the fields to vary (timestamps, IPs, users, cities, status codes, sizes, GUIDs ...), offers 27 shipped word lists (cities, names, usernames, hostnames, user agents, internal IPs ...) or the values it saw, previews the generated events live, and saves an ordinary eventgen pack you can reopen and rebuild. See [docs/PACKS.md](docs/PACKS.md#building-a-pack-from-sample-events-pack-builder).
- **Metric builder.** Author a matrix of Splunk metrics (dimensions × metrics) with day-shaped values (sine, business double-hump, ramp, random-walk, …) in the UI, with a live daily-curve preview; `gauge` / `count` / `counter` kinds and per-cell scaling. Runs on the `metrics` engine, sharding the series matrix across workers. See [docs/PACKS.md](docs/PACKS.md#metric-packs-metricgen).
- **Exact-rate pacing.** A token bucket paces delivery against the wall clock to within ~+/-1% of the target aggregate rate, sharded across N workers by largest-remainder. Modes: EPS, GB/day, or count/interval. A submit-time guard rejects a per-worker slice above the engine's **configurable ceiling** (eventgen default 250 GB/day and 10,000 EPS per worker, measured with firebox; a spec pinned to the Python engine keeps 25 GB/day and 5,000 EPS) and suggests the fleet size that would fit; raise or disable it globally (`STOKER_MAX_GB_DAY_PER_WORKER` / `STOKER_MAX_EPS_PER_WORKER`, `0` = no limit, per-engine `_EVENTGEN`-style suffixes) or per fleet (`config_json.max_gb_day_per_worker` / `max_eps_per_worker` — a fleet of beefy nodes on the target's LAN can go much harder). The wizard's live estimate uses the same resolved values the guard enforces.
- **Backfill.** Any run can prepend the last N hours or days of history: events are stamped at their historical time and delivered fast (up to a 5000-eps ceiling) before the run finishes. Metrics sweep the diurnal shape across the window; eventgen fills it at uniform density; the delivery rate honours the spec's own eps, clamped to the ceiling. Opt in per run in the wizard (with a live event/time/size estimate) or via `backfill_window_s` on the launch API. A date range in the wizard runs from 00:00 UTC on the From date up to, but not including, 00:00 UTC on the To date, so all of July is From 1 July, To 1 August; the wizard shows the exact span it covers. The launch API's `backfill_start_s` / `backfill_end_s` take epoch seconds, for local-time boundaries. Replay stanzas (`mode = replay`) are left out of a backfill, because a replay cannot be held to a past range (it would replay up to now and carry on live): the wizard and the launch response name them, and a pack with nothing but replay stanzas cannot be backfilled. A backfill run's page shows its progress (events written against events planned), the fleet's actual throughput over the last five minutes against the target, an estimated finish from that actual rate (with the target's finish beside it), and a burn-down chart. Cloning a backfill run, or a spec whose latest run was a backfill, carries the backfill settings over: a trailing window stays a trailing window, a date range stays that range.
- **Target-health backpressure.** Opt-in (`STOKER_BACKPRESSURE_DRAIN`): when a HEC target stops accepting data — a sustained share of the fleet's recent delivery attempts failing with 5xx/timeouts — the supervisor acts rather than keep hammering it. By default it **steps the rate down** (halves it, once per sustained window) so the campaign settles at a rate the target can actually take, escalating to a clean drain only once the run is at the floor and still failing; `STOKER_BACKPRESSURE_ACTION=drain` stops the run outright instead. A single bad tick only starts the clock; a healthy one clears it, so a blip never acts. Every decision is on the run's audit trail. Thresholds and the step are tunable; disabled by default.
- **Dedicated node placement (Kubernetes).** `K8S_NODE_SELECTOR` (e.g. `workload=stoker`) seeds the `k8s-local` fleet with a default nodeSelector so worker Jobs land on node groups you set aside for load generation; `K8S_TOLERATIONS` (e.g. `workload=stoker:NoSchedule`) lets them tolerate a taint reserving that group, so the taint can stay `NoSchedule` rather than being weakened. A spec's `driver_opts.node_selector` / `driver_opts.tolerations` override per run. See [Configuration](#configuration).
- **Two execution drivers, plus in-process.** SwarmDriver (Docker Swarm via the Portainer API, never mounting docker.sock) and K8sDriver (Kubernetes elastic Indexed `batch/v1` Jobs, k3s or EKS — via a kubeconfig, or the pod service account when the control plane itself runs in-cluster, auto-detected). For small workloads, an opt-in **in-process fleet** (`STOKER_INPROCESS_FLEET=1`) runs real workers as subprocesses of the control-plane container — no execution backend at all — capped in worker count and with custom-code packs refused. A FakeDriver backs the tests. Fleets `fake-local`, `swarm-local` and `k8s-local` (and `inprocess-local` when enabled) are seeded at first boot and listed by `GET /api/fleets`. EKS Terraform under `infra/aws/stoker-eks/`. The SwarmDriver pins each run's worker image to a registry digest, so a fleet always runs the intended build (a floating `:latest` that a node has cached is never silently reused).
- **App-level auth.** Local password users (bcrypt) with a signed HttpOnly session cookie, roles `viewer < operator < admin`, a default admin seeded from env or a first-visit setup screen, user management, and trusted-proxy-header SSO (a header honoured only from a trusted peer). Vendor-neutral: no dependency on any specific IdP. `/api/agent` (per-run JWT) and `/api/hooks` (webhook HMAC) are exempt.
- **API access for CI/CD + Swagger.** Admin-issued API tokens (`stk_...`, role-scoped, stored only as a SHA-256 hash, revocable, optional expiry) authenticate non-interactive callers via `Authorization: Bearer`, alongside the browser session. The whole REST API is documented as OpenAPI with **Swagger UI at `/docs`** (an Authorize box takes a token), so the spec drives client codegen.
- **Multiple packs in one run.** A spec can name additional eventgen packs beyond its primary one; the control plane merges them into a single synthesised bundle at provision time — the union of their stanzas and samples, namespaced per pack so two packs that both ship a `web.sample` cannot collide — so the worker contract is unchanged and a merged run paces exactly like a single-pack one. The run's rate is split across every stanza of the merged set by the usual declared-rate weighting, not evenly per pack. eventgen only: rawreplay is a single dataset pinned to one worker and metric packs are built from a `metricgen` config, so a merge involving either is refused at submit (`422 multi_pack_engine_unsupported`).
- **Packs from git — or uploaded.** Register a git repo (HTTPS PAT or SSH deploy key); Stoker clones it, indexes pack roots, lints them and resyncs on a GitHub push webhook (per-repo HMAC). No git access? Upload a pack as a tarball/zip from the Packs page (`POST /api/packs/upload`; extraction is traversal/symlink/zip-bomb hardened), and **Download** any pack back out as the same shape of archive (`GET /api/packs/{id}/export`) to carry it to another instance — a rawreplay pack's dataset is embedded on the way out, so it replays without internet access. A local pack directory can also be registered directly (`POST /api/packs`).
- **Bundled starter packs, out of the box.** The server image ships the repo's `packs/` set (web/AWS/tutorial eventgen packs, the attack-replay Piston pack, the operational metric packs) and registers them automatically at boot — a fresh deployment has runnable packs with no git repo or sideloading. Opt out by unsetting `STOKER_BUILTIN_PACKS_DIR`.
- **Replay is single-worker.** A rawreplay run is forced to one worker (a multi-worker replay spec is rejected `409 replay_single_worker` at submit, and pinned at provision and scale).
- **Materialise attack_data from `security_content`.** `tools/security_content_packs.py` turns a `splunk/security_content` checkout into rawreplay packs — one per detection's `attack_data` dataset — so you can replay the exact telemetry a chosen detection fires on against a target. It reuses the SSRF-safe `dataset_url` fetch; see [docs/PACKS.md](docs/PACKS.md#materialising-packs-from-splunksecurity_content).
- **Dogfood telemetry.** The control plane can stream its own run metrics to a HEC target for self-observability (off unless configured). The shippable [`dashboards/stoker-observability`](dashboards/stoker-observability/README.md) Splunk app renders that stream: a fleet overview (delivered-vs-target eps, pacing lag, HEC outcomes, all runs) and a per-run drill-down.

## Quick starts

### Worker, standalone (no control plane)

Run a single worker against Splunk directly. The `eventgen` engine templating the bundled `flatline` pack at 100 EPS for 120 s:

```bash
docker run --rm \
  -e STOKER_STANDALONE=1 \
  -e STOKER_BUNDLE=/packs/flatline \
  -e STOKER_HEC_URL=http://splunk:8088 \
  -e STOKER_HEC_TOKEN=<token> \
  -e STOKER_INDEX=loadtest \
  -e STOKER_RATE_MODE=eps -e STOKER_RATE_VALUE=100 \
  -e STOKER_DURATION_S=120 \
  -v "$(pwd)/packs:/packs:ro" \
  ghcr.io/livehybrid/stoker-worker:latest
```

Piston raw-replay instead: point at the `attack-replay` pack and select the `rawreplay` engine. In rate mode the recorded dataset loops and is re-stamped to now, delivered at the token-bucket rate:

```bash
docker run --rm \
  -e STOKER_STANDALONE=1 \
  -e STOKER_ENGINE=rawreplay \
  -e STOKER_BUNDLE=/packs/attack-replay \
  -e STOKER_HEC_URL=http://splunk:8088 \
  -e STOKER_HEC_TOKEN=<token> \
  -e STOKER_INDEX=main \
  -e STOKER_RATE_MODE=eps -e STOKER_RATE_VALUE=50 \
  -e STOKER_DURATION_S=120 \
  -v "$(pwd)/packs:/packs:ro" \
  ghcr.io/livehybrid/stoker-worker:latest
```

#### Several standalone agents on one host

Each standalone agent gets its own output socket by default (`stoker-output-<pid>-<random>.sock` in the temp dir), so several agents started on one host never share one. If you set `STOKER_OUTPUT_SOCKET` yourself, give every agent a different path: an agent whose path is already being listened on by another process refuses to start (exit `2`, `output socket <path> is already in use ... Give each agent its own path`) instead of taking it over, while a stale socket left by a dead agent is cleaned up automatically. The metrics exporter defaults to port `9100` for every agent; when the port is taken the agent warns (`metrics port 9100 is already in use ...; continuing WITHOUT the Prometheus exporter`) and keeps delivering events. Set a distinct `STOKER_METRICS_PORT` per agent to scrape each one, or `0` to disable it:

```bash
STOKER_STANDALONE=1 STOKER_METRICS_PORT=9101 STOKER_BUNDLE=packs/flatline ... python -m stoker_agent &
STOKER_STANDALONE=1 STOKER_METRICS_PORT=9102 STOKER_BUNDLE=packs/flatline ... python -m stoker_agent &
```

Containers each get their own `/tmp` and network namespace, so this only matters when they share `/tmp` or run with `--network host`. Managed (control-plane) workers are unaffected. Details in [docs/WORKER-CONTRACT.md](docs/WORKER-CONTRACT.md#several-agents-on-one-host).

See [docs/WORKER-CONTRACT.md](docs/WORKER-CONTRACT.md) for the full environment contract (managed and standalone modes), the socket protocol and the pacing mechanism.

### Control plane

Deploy the control plane (FastAPI + built UI + Postgres 16) as a Docker Swarm stack via the Portainer API:

```bash
cd infra/stacks/stoker
cp .env.example .env   # set STOKER_DB_PASSWORD, PORTAINER_HOST/TOKEN, PUBLIC_BASE_URL, admin/SSO
python deploy.py            # create or update the stack
python deploy.py --status   # show the stack + services
```

`deploy.py` creates the `stoker_master_key` swarm secret once (a Fernet key persisted in `.env` so encrypted data survives redeploys) and injects env from `.env`. Kubernetes manifests are under `infra/k8s/`; EKS Terraform under `infra/aws/stoker-eks/`.

### API access (CI/CD) and Swagger

Every operator action is a REST call, so a pipeline can drive Stoker with an API token instead of a browser session. An admin mints a role-scoped token once (the secret is shown only on create), then it is presented as a bearer credential:

```bash
# Mint an operator token (needs an admin session or an admin token); secret shown once
curl -sX POST https://stoker.mydomain.com/api/tokens \
  -H "Authorization: Bearer $STOKER_ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"github-ci","role":"operator","expires_in_days":90}'

# Use it from CI to launch a run against an existing spec
curl -sX POST https://stoker.mydomain.com/api/specs/42/run \
  -H "Authorization: Bearer $STOKER_CI_TOKEN" -H 'Content-Type: application/json' -d '{}'
```

A token carries its own role (a CI token can be `operator` without holding admin), can be revoked (`DELETE /api/tokens/{id}`) or expired, and is attributed in the audit trail (`started_by = token:github-ci`). Interactive docs: **Swagger UI at `/docs`**, ReDoc at `/redoc`, spec at `/openapi.json` (the `bearerAuth` scheme drives the Authorize box and client codegen).

To capture an existing spec as reproducible automation, `GET /api/specs/{id}/export` returns the `POST /api/specs` body, the pack/target it references (by id **and** name, for remapping across environments), and a ready-to-run curl — so a spec built once in the UI can be checked into a pipeline. Targets and specs are created the same way (`POST /api/targets`, `POST /api/specs`); the export never includes the target's HEC token, so inject that from a CI secret when recreating the target.

```bash
# Export a spec built in the UI, then recreate it elsewhere
curl -s https://stoker.mydomain.com/api/specs/42/export \
  -H "Authorization: Bearer $STOKER_CI_TOKEN" | jq -r .curl
```

## Configuration

Everything is set through environment variables, parsed once at boot into a
frozen `Settings`. The full list is in
[server/CONTROL-PLANE.md](server/CONTROL-PLANE.md#config-env); the table below is
the subset that matters for a fleet deployment. Secrets (`*_TOKEN`,
`*_PASSWORD`, `STOKER_MASTER_KEY`) are never logged.

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./stoker.db` | Postgres in prod: `postgresql+psycopg://…`. |
| `STOKER_MASTER_KEY` / `…_FILE` | dev key (loud warning) | Fernet key encrypting target tokens at rest. **Set a stable one** or every stored token becomes undecryptable on restart. |
| `PUBLIC_BASE_URL` | `http://localhost:<PORT>` | What workers use to reach the control plane. In-cluster: the Service URL, **not** the external ALB. |
| `WORKER_IMAGE` | `ghcr.io/livehybrid/stoker-worker:latest` | Worker image the drivers launch; pin `@sha256:…` in prod. |
| **`K8S_NAMESPACE`** | `stoker` | Namespace the seeded `k8s-local` fleet runs worker Jobs in. Point it at the namespace the control plane actually runs in. |
| **`K8S_NODE_SELECTOR`** | unset | Fleet-wide default nodeSelector for worker Jobs, `key=value[,key=value…]` (e.g. `workload=stoker`). Lands workers on dedicated node groups. |
| **`K8S_TOLERATIONS`** | unset | Fleet-wide default pod tolerations for worker Jobs, `key[=value][:effect][,…]` (e.g. `workload=stoker:NoSchedule`). Lets workers land on a **tainted** (reserved) node group so its taint can stay `NoSchedule`; a spec's `driver_opts.tolerations` overrides. nodeSelector chooses the node, the toleration is what a taint requires. |
| **`STOKER_MAX_EPS_PER_WORKER`** | `10000` (eventgen; `5000` for rawreplay and Python-pinned specs) | Submit-time per-worker events/second ceiling (every engine). `0`/negative disables it. |
| **`STOKER_MAX_GB_DAY_PER_WORKER`** | `250` (eventgen; `25` for rawreplay and Python-pinned specs) | Submit-time per-worker GB/day ceiling (every engine). `0`/negative disables it. |
| `STOKER_MAX_EPS_PER_WORKER_<ENGINE>` | — | Same, narrowed to one engine (e.g. `…_EVENTGEN`). |
| `STOKER_MAX_GB_DAY_PER_WORKER_<ENGINE>` | — | Same, narrowed to one engine. |
| `STOKER_BACKPRESSURE_DRAIN` | off | Opt-in: act on a run whose HEC target is failing to accept data (sustained 5xx/timeouts). |
| `STOKER_BACKPRESSURE_ACTION` | `step_down` | What to do when it triggers: `step_down` (halve the rate, keep running) or `drain` (stop the run). |
| `STOKER_BACKPRESSURE_STEP_FACTOR` | `0.5` | Multiplier applied to the run rate on each step down. |
| `STOKER_BACKPRESSURE_MIN_RATE_FRACTION` | `0.1` | Floor, as a fraction of the originally requested rate. Still failing at the floor escalates to a drain. |
| `STOKER_BACKPRESSURE_MIN_FAILED_FRACTION` | `0.5` | Share of recent fleet delivery attempts that must fail to count as struggling. |
| `STOKER_BACKPRESSURE_SUSTAINED_S` | `60` | How long that must hold before acting (and between successive steps). |
| `DOGFOOD_HEC_URL` / `DOGFOOD_HEC_TOKEN` | unset | Enable self-telemetry (`stoker:job` / `stoker:metrics`) to a HEC target — feeds the [observability dashboards](dashboards/stoker-observability/README.md). |
| `STOKER_ADMIN_USER` / `STOKER_ADMIN_PASSWORD` | first-visit setup | Bootstrap admin; unset shows a first-visit setup screen instead. |
| `PORTAINER_HOST` / `PORTAINER_TOKEN` / `PORTAINER_ENDPOINT` | — / — / `6` | Swarm fleet only (Portainer API). |

Both per-worker ceilings **and** the worker node placement resolve through the
same precedence: a per-run/per-fleet value wins, then env, then the built-in
default.

**Per-worker ceiling resolution** (EPS and GB/day, independently; whichever
binds first wins, so raising only EPS does not lift a run whose GB/day still
trips):

```mermaid
flowchart LR
    A["per-worker ceiling"] --> B{"fleet config_json<br/>max_eps_per_worker /<br/>max_gb_day_per_worker?"}
    B -- set --> U1["use fleet value"]
    B -- unset --> C{"STOKER_MAX_..._PER_WORKER_&lt;ENGINE&gt;?"}
    C -- set --> U2["use per-engine env"]
    C -- unset --> D{"STOKER_MAX_..._PER_WORKER?"}
    D -- set --> U3["use global env"]
    D -- unset --> E["built-in default<br/>eventgen 10k EPS / 250 GB/day"]
    U1 --> N["0 or negative<br/>at any layer = disabled"]
    U2 --> N
    U3 --> N
```

**Worker node placement** (Kubernetes fleets):

```mermaid
flowchart LR
    A["worker Job nodeSelector"] --> B{"spec driver_opts<br/>node_selector?"}
    B -- set --> U1["use the spec selector<br/>(this run only)"]
    B -- unset --> C{"fleet config_json<br/>node_selector?<br/>(seeded from K8S_NODE_SELECTOR)"}
    C -- set --> U2["use the fleet default"]
    C -- unset --> D["no nodeSelector<br/>scheduler places anywhere"]
```

> On Kubernetes, `K8S_NODE_SELECTOR` seeds the `k8s-local` fleet's default
> nodeSelector **at first boot only**. To change it on an existing database,
> delete the `k8s-local` fleet row and restart so it re-seeds; on an
> ephemeral/rebuilt estate a fresh boot picks it up automatically.

## Live deployment

- UI + operator API: **https://stoker.mydomain.com** (protected by app-level auth)
- LAN: **http://192.168.0.112:8091**
- Portainer swarm stack 107, Postgres 16 backing store.
- Images: `ghcr.io/livehybrid/stoker` (control plane) and `ghcr.io/livehybrid/stoker-worker` (worker), both multi-arch (amd64, arm64) and cosign-signed.

## Bundled packs

Stoker ships a set of ready-to-run packs under [`packs/`](packs/), each mapped to
its Splunk-native sourcetype so events land under the right field extractions.
Pick one at submit, set a rate (EPS or GB/day) and go; author your own with
[docs/PACKS.md](docs/PACKS.md).

| Pack | Engine | Sourcetype | What it generates |
|---|---|---|---|
| `flatline` | eventgen | `stoker:flatline` | Steady single-line web-service log at a constant rate — the exact-rate baseline. |
| `apigw` | eventgen | `stoker:apigw` | API gateway access log with a diurnal `hourOfDayRate` curve and a weighted status mix. |
| `web-access` | eventgen | `access_combined` | Generic website access log (NCSA combined): browsers, mobiles, API clients, search bots and scanner probes, diurnal curve. |
| `aws-cloudtrail` | eventgen | `aws:cloudtrail` | AWS CloudTrail JSON — S3 data events (GetObject/PutObject/DeleteObject/HeadObject/ListObjects) plus management events (ConsoleLogin, AssumeRole, RunInstances, CreateBucket, KMS). |
| `aws-s3-access` | eventgen | `aws:s3:accesslogs` | S3 server access logs — the space-delimited per-request log, weighted REST operation mix. |
| `aws-elb-alb` | eventgen | `aws:elb:accesslogs` | Application Load Balancer access logs — full ALB field order, weighted http/https/h2 and status mix. |
| `splunk-tutorial-web` | eventgen | `access_combined_wcookie` | Splunk Search Tutorial-style Buttercup Games web access log — product/category/cart actions with `productId`/`categoryId`/`JSESSIONID`. Synthetic reproduction of the tutorial format, not Splunk's copyrighted files. |
| `splunk-tutorial-secure` | eventgen | `linux_secure` | Splunk Search Tutorial-style secure.log — Linux sshd auth events (Failed/Accepted password, invalid user), brute-force heavy. |
| `splunk-tutorial-vendor-sales` | eventgen | `vendor_sales` | Splunk Search Tutorial-style vendor_sales.log — `VendorID`/`Code`/`AcctID` sales records (the tutorial's lookup dataset). |
| `attack-replay` | rawreplay (Piston) | `XmlWinEventLog` | Byte-for-byte replay of a recorded Sysmon/Windows-Security attack capture, re-stamped to now. |
| `web-store-metrics` | metrics | `stoker:metric` | Synthetic web-store KPIs as Splunk **metric** points (request/error counts, CPU, checkout latency) across service × region, with day-shaped patterns (a business double-hump, error spikes, a CPU sine). Deliver to a metrics-type index. |
| `host-infra-metrics` | metrics | `stoker:metric` | Host/server infrastructure metrics (CPU, memory, disk, load, network) across host × region — a CPU sine, a slow disk ramp, a memory random-walk. |
| `api-service-red-metrics` | metrics | `stoker:metric` | Service RED metrics (request rate, 5xx errors, latency p50/p95/p99) across service × method, with a business double-hump and error spikes. |
| `k8s-workload-metrics` | metrics | `stoker:metric` | Kubernetes workload metrics (container CPU/memory, pod restarts, ready replicas, network) across namespace × workload, with HPA-style scaling and restart spikes. |
| `database-metrics` | metrics | `stoker:metric` | Database metrics (connections, queries/sec, cache hit ratio, replication lag, slow queries) across cluster × role, with lag spikes on replicas. |
| `message-queue-metrics` | metrics | `stoker:metric` | Message-queue/streaming metrics (publish/consume rates, consumer lag, queue depth) across topic × consumer group, with lag bursts. |
| `network-interface-metrics` | metrics | `stoker:metric` | Network interface metrics (in/out throughput, utilisation, errors, discards) across device × interface, business-hours shaped with error spikes. |

All eventgen packs re-stamp timestamps to now, randomise source IPs and apply a
realistic weighted status/event mix. The `*-metrics` packs are **metric** packs
(a `metricgen` block in `stoker.json`) covering common operational domains
(infrastructure, services/RED, Kubernetes, databases, messaging, network) plus
the `web-store-metrics` business example; author your own in the UI or as a
directory pack, and see [docs/PACKS.md](docs/PACKS.md#metric-packs-metricgen).
Want real recorded captures instead of synthetic templates? See
["Sourcing real datasets"](docs/PACKS.md#sourcing-real-datasets) for public
corpora (BOTSv3, attack_data, NASA-HTTP, …) you can wire in as `rawreplay`
`dataset_url` packs.

## Releases

Push a `vMAJOR.MINOR.PATCH` tag on `main` (`git tag v0.2.0 && git push origin
v0.2.0`). CI tests it, publishes and signs `ghcr.io/livehybrid/stoker:v0.2.0`
and `stoker-worker:v0.2.0`, then creates the GitHub Release with the Splunk app
attached as `stoker_observability-0.2.0.tgz` plus `SHA256SUMS`. The app
version comes from the tag; `app.conf` in the tree is not edited.

## Repo layout

```
### The operator UI

The console is built from **Splunk's own component library** (`@splunk/react-ui`,
`@splunk/themes`) with **`@splunk/visualizations`** for the charts, so its
tables, dialogs, form controls, chips, messages, tabs, side panels, axes,
legends and tooltips are the ones an operator already knows from Splunk Web,
and the whole page follows the light and dark themes with the product. It
replaced a hand-rolled Tailwind component set and recharts, which drew
perfectly good charts that looked like nothing else in Splunk.

```bash
cd ui
npm install
npm run dev        # vite, proxying /api to a local control plane on :8080
npm run build      # tsc --noEmit, then the production build into ui/dist
npm run smoke      # renders every route of a build in jsdom
```

Four things are worth knowing:

- **React is pinned to 18.3.1.** Splunk UI 5 peers on React <= 18 and
  `@splunk/visualizations` on `^18.3.1`; there is no Splunk UI release that
  supports React 19. Nothing in this app used a React 19 API.
- **Nothing hard-codes a colour, a size or a font.** Everything comes from
  `@splunk/themes`, either as a `variables.*` interpolation in a
  styled-component or from `useSplunkTheme()` where a value is needed in
  JavaScript (the charts). That is what makes the light scheme work without a
  second palette maintained by hand. Tailwind is gone.
- **The chart library expects Splunk Web's page globals.** The charting bundle
  underneath it is the same code Splunk Web ships, and it reads `locale_name`
  and `$C` off `window` *while it is being evaluated*.
  `ui/src/splunk-web-globals.ts` defines them and is imported first in
  `main.tsx`; without it the bundle throws `window.locale_name is not a
  function` on load.
- **Charts are lazily loaded.** `@splunk/visualizations` is by far the largest
  dependency (it carries Highcharts and its own jQuery), and most pages have no
  chart on them, so `ui/src/components/chart/` splits it into its own chunk.

The shared pieces live in `ui/src/components/`: `Button`, `Card`, `Badge`,
`Field`, `Table`, `Toast` and `text.tsx` wrap Splunk components behind the prop
names this app already used, so pages did not have to be rewritten around a new
API. `text.tsx` holds the layout and typography primitives (`Stack`, `Inline`,
`Grid`, `Muted`, `Mono`, `Panel`, `Callout` and friends) that replaced the
Tailwind utility classes.

Two Splunk conventions the console now follows deliberately:

- **Toasts are gone.** Splunk UI deprecates the pattern outright: a message
  that removes itself is a message somebody never received. `useToast()` keeps
  its API but renders a dismissible `MessageBar` at the top of the page, and
  only the newest, because stacking breaks the tie between a message and the
  action that caused it.
- **Only set a colour when it carries meaning.** A target rate, an error count
  and a concurrency ceiling earn one; an ordinary series takes Splunk's default
  categorical palette.

worker/    agent (control-plane protocol, token-bucket pacing, HEC client)
           + engines: firebox (submodule, Rust eventgen), vendored eventgen 7.2.1,
             rawreplay/Piston, metrics
server/    FastAPI control plane: routes (agent/operator/auth/users/tokens),
           lifecycle, drivers (swarm/k8s/fake), gitsync, bundles, crypto, models
ui/        React / Vite / TanStack Router single-page app, built from Splunk's
           own component library (built into the image; see "The operator UI")
packs/     bundled packs (see "Bundled packs"): flatline, apigw, web-access,
           aws-cloudtrail, aws-s3-access, aws-elb-alb, splunk-tutorial-web,
           splunk-tutorial-secure, splunk-tutorial-vendor-sales (eventgen)
           + attack-replay (Piston) + web-store-metrics and a starter set of
           operational metric packs (host/service/k8s/db/mq/network) (metrics)
infra/     stacks/stoker (swarm stack + deploy.py), k8s/ manifests,
           aws/stoker-eks/ Terraform
docs/      WORKER-CONTRACT.md, PACKS.md and design references
harness/   integration harness: pytest that drives a live deployment over the
           API and asserts the indexed counts in Splunk
tools/     hec_sink test collector + smoke scripts
```

## Documentation

The full docs are published at **[livehybrid.github.io/stoker](https://livehybrid.github.io/stoker/)** (rendered from `docs/`).

- [docs/WORKER-CONTRACT.md](docs/WORKER-CONTRACT.md) — the worker image's environment contract, socket protocol, pacing, backfill and drain behaviour.
- [server/CONTROL-PLANE.md](server/CONTROL-PLANE.md) — the control-plane data model, agent + operator API (incl. API tokens + OpenAPI), auth, run lifecycle and the **full environment-variable reference**.
- [docs/PACKS.md](docs/PACKS.md) — the authoritative pack-format reference (eventgen, Piston and metric packs, `dataset_url` safety, git sync, materialising `security_content` attack_data).
- [dashboards/stoker-observability/README.md](dashboards/stoker-observability/README.md) — the shippable Splunk app (Dashboard Studio + Simple XML) over the dogfood telemetry: fleet overview + per-run drill-down.
- [harness/README.md](harness/README.md) — the integration harness: minting an operator token, the env vars, and running the live end-to-end checks.
- [packs/attack-replay/README.md](packs/attack-replay/README.md) — the pack format worked through a real raw-replay pack.
- [infra/k8s/README.md](infra/k8s/README.md), [infra/aws/stoker-eks/README.md](infra/aws/stoker-eks/README.md) — Kubernetes and EKS deployment.

## Licence

Stoker is licensed under the **Apache License 2.0** — see [`LICENSE`](LICENSE) and the attribution [`NOTICE`](NOTICE).

It vendors [splunk/eventgen](https://github.com/splunk/eventgen) 7.2.1 (Apache-2.0; see `worker/engines/eventgen/VENDOR.md`) and redistributes third-party open-source dependencies in its container images. Those components, their versions and licences are inventoried in [`licenses/THIRD-PARTY-LICENSES.md`](licenses/THIRD-PARTY-LICENSES.md), with the full licence texts under [`licenses/`](licenses/).
