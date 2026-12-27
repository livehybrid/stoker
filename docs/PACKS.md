# Stoker pack format

A **pack** is the unit Stoker turns into a load-generation workload. It carries
the event material (an eventgen template + samples, or a recorded dataset), the
metadata the worker stamps onto events, and a volume estimate. The control plane
lints a pack, builds a content-addressed bundle from it, and the worker unpacks
that bundle and streams events to HEC.

This file is the authoritative pack-format reference. It is verified against:

- `server/bundles.py` — `lint_pack` / `lint_rawreplay_pack` (the linter) and
  `parse_replay_config` (the `replay:` validator).
- `server/gitsync/sync.py` — pack discovery, the custom-code guards, the
  `verified` flag and path-escape rejection.
- `worker/stoker_agent/bundle.py` — how the worker reads a bundle at run time.

The buildable worker spec is [`WORKER-CONTRACT.md`](WORKER-CONTRACT.md); this file
expands the "pack / bundle shape" it references.

There are **three pack kinds**, selected by the engine:

| | eventgen (default) | rawreplay (Piston) | metrics |
|---|---|---|---|
| Purpose | *Template* events from a sample, tokens re-randomised each pass | *Replay* a recorded dataset **byte-for-byte**, re-timestamped to now | *Generate* Splunk **metric** data points over a shaped time series |
| Required file | `default/eventgen.conf` | `pack.yaml` with `engine: rawreplay` + a `replay:` section | a `metricgen` config: `stoker.json` in a directory pack, or UI/API-authored |
| Payload | `samples/*` | a dataset file (`replay.dataset`) or an https `replay.dataset_url` | dimensions + metrics + patterns (no sample files) |
| Examples | `packs/flatline`, `packs/apigw`, `packs/web-access`, `packs/aws-cloudtrail`, `packs/aws-s3-access`, `packs/aws-elb-alb`, `packs/splunk-tutorial-web`, `packs/splunk-tutorial-secure`, `packs/splunk-tutorial-vendor-sales` | `packs/attack-replay` | `packs/web-store-metrics`, or the **metric builder** UI |
| Workers | fan-out across N | **1** (control plane forces it; `409 replay_single_worker`) | fan-out across N (the series matrix is sharded by slot) |

Both kinds share the same `pack.yaml` metadata block (`name`, `description`,
`engine`, `estimates`, `defaults`). Output-side metadata (index, sourcetype,
host, source) is **stamped by the worker agent from the run slice** — never set
in `default/eventgen.conf`. The `defaults:` block in `pack.yaml` supplies the
pack's suggested index/sourcetype that the control plane pre-fills at submit.

---

## `pack.yaml`

`pack.yaml` is parsed by a deliberately small **flat two-level scalar subset**
parser (`stoker_agent.bundle.parse_pack_yaml`, mirrored in
`server/bundles._parse_pack_yaml` so the control plane needs no worker import).
It is **not** a YAML parser. The rules:

- Top-level `key: value` scalars, and **one** indented level of `key: value`
  under a bare `key:` line. Nothing deeper.
- **Every value must be on a single line.** Multi-line and block scalars are not
  supported.
- **List values are dropped** (a `- item` line is skipped with a warning). This
  is why `tags:` in a synced pack is usually ignored unless written as a
  single-line comma string (`tags: web, access`), which git-sync splits on
  commas.
- Comments (`#` to end of line, outside quotes) and blank lines are ignored.
- Scalars coerce: `true/false/yes/no/on/off` → bool, `null/~/empty` → null,
  then int, then float, else string. Quote a value to force a string.

Recognised keys:

| Key | Level | Meaning |
|---|---|---|
| `name` | top | Pack name (the row key within a repo). Falls back to the directory basename, or the repo URL slug for a repo-root pack. |
| `description` | top | Free-text description surfaced in the UI/API. |
| `engine` | top | `eventgen` (default) or `rawreplay`. |
| `estimates.bytes_per_event` | nested | Mean event size in bytes; drives `per_day_gb` pacing. Measured from the first sample (eventgen) or the dataset (rawreplay) when omitted. |
| `estimates.per_day_gb` | nested | Optional declared daily volume the pack is shaped for. |
| `defaults.index` | nested | Suggested index (pre-filled at submit; the run slice's index wins). |
| `defaults.sourcetype` | nested | Suggested sourcetype (also read by the linter). |
| `defaults.source` | nested | Suggested source (rawreplay passes this through to the engine). |
| `replay.*` | nested | rawreplay only — see [below](#rawreplay-piston-packs). |

> `estimates.bytes_per_event` may also be given as top-level `declared_per_day_gb`
> for the per-day figure; the nested `estimates.per_day_gb` is preferred.

---

## eventgen packs

### Layout

```
packs/<name>/
  pack.yaml               # name / engine / estimates / defaults (metadata)
  default/eventgen.conf   # REQUIRED: one or more sample/replay stanzas
  samples/                # sample files referenced by the stanzas
    <name>.sample
    ...
```

`default/eventgen.conf` is the required file — its presence is what marks a
directory as an eventgen pack root. The engine runs with its working directory
rooted at the pack, so file-token paths (`token.N.replacement = samples/foo`)
resolve against the pack.

### What the linter checks (`lint_pack`)

- The conf parses (`RawConfigParser`, `delimiters=("=",)`, `optionxform = str`
  so keys stay case-sensitive).
- At least one non-`[global]`/`[default]` stanza exists.
- Every stanza's `mode` is `sample` or `replay` (default `sample`). Anything
  else is an error.
- A sample-mode stanza resolves a sample file: `sampleFile = <name>` (or the
  stanza name) must exist under `samples/` or at the pack root.
- Every `*.token` value is a compilable regex.
- Derives `sourcetypes` (from the stanzas and `defaults.sourcetype`), `stanzas`,
  `engines` and a `bytes_per_event` estimate (measured from the first sample
  when `pack.yaml` omits it).

Output-side keys in the conf (`index`, `sourcetype`, `host`, `source`,
`outputMode`) are tolerated but ignored — the worker strips them and stamps
metadata from the slice. **Do not rely on them; set metadata via `defaults:` and
the run slice.**

### Minimal working example — `packs/flatline`

`pack.yaml`:

```yaml
name: flatline
engine: eventgen
description: "Steady single-line web service log at a constant rate"
estimates:
  bytes_per_event: 120
defaults:
  index: main
  sourcetype: stoker:flatline
```

`default/eventgen.conf`:

```ini
[flatline.sample]
mode = sample
interval = 1
count = 100
earliest = -1s
latest = now

token.0.token = \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}
token.0.replacementType = timestamp
token.0.replacement = %Y-%m-%dT%H:%M:%S
```

`samples/flatline.sample` (one representative event per line):

```
2026-07-10T12:00:00.000Z host=web1 svc=checkout level=INFO msg="request completed" status=200 bytes=5312 dur_ms=48 trace=a1b2c3
```

The worker rewrites `interval`/`count` (or `perDayVolume`) for its share of the
rate; `hourOfDayRate` and the other `*Rate` shaping maps are preserved verbatim
in `per_day_gb`/`count_interval` modes (see `packs/apigw` for a diurnal example).

### `count` and how much of your sample actually generates

**Each interval emits `count` events starting again at the sample's first
line**, wrapping through the sample as needed. Both engines behave identically
here (measured: 20 sample lines at `count = 5` gives lines 1 to 5, four times,
over four intervals; lines 6 to 20 never appear). So:

| `count` vs sample size | What generates |
|---|---|
| `count = -1` | the whole sample, once per interval |
| `count` below the sample size | only the first `count` lines, for ever |
| `count` above the sample size | the whole sample, wrapping; a final partial pass when it is not a whole multiple |

Which `count` the pack's own value survives depends on the run's rate mode:

- **`eps`** replaces it with the worker's share, so at any real rate the whole
  sample is used (10,000 eps over a 1,000-line sample wraps ten times a second).
- **`per_day_gb`** replaces it too.
- **`count_interval`** keeps the pack's `count` and **splits it across the
  workers** by largest remainder, so two workers each emit half of it. The one
  exception is `-1`, which is left unsplit, so every worker emits the whole
  sample.

**`-1` sets the pack's own rate in `count_interval` mode.** That mode is
engine-paced with no token bucket, so a whole-sample pack emits
`sample size / interval` events per second **per worker**: a 5,000-event pack at
`interval = 1` on three workers is 15,000 events per second into the index,
where the old `count = 10` default was ten. Launch it as `eps` or `per_day_gb`
to choose the rate instead, or raise the pack's interval. The builder states the
implied figure before you build.

**`-1` is what the pack builder writes for a new pack**, because a positive
count below the sample size silently generates a prefix of an upload and reads
as a failed upload. A pack written before this used `count = 10`; reopen it in
the builder and turn on "whole sample every interval", or set a count that is a
whole multiple of the sample. The builder's preview mirrors whichever applies
and warns when a count would under-cover the sample.

> **Telemetry note for a digest-pinned worker.** A worker older than the
> whole-sample change counts `-1` as no work, so a `count_interval` run reports
> `assigned_work: 0` and the run roster says the slot will generate nothing,
> while events flow correctly. Estates whose worker image floats on a tag are
> unaffected, because every run resolves the tag to the current digest at launch;
> a deployment pinned to an older digest should roll its worker image to get
> correct telemetry.

### Token replacement: capture groups and the `%s` epoch gotcha

Two behaviours of the vendored eventgen (7.2.1) matter when authoring tokens, and
both are honoured by the in-app [preview renderer](#) too:

- **Capture group replaces the group, not the whole match.** A `token.N.token`
  regex with a capturing group has **only group 1** substituted; the literal text
  on either side of it (inside the match) is preserved. This is what lets a JSON
  or delimited pack rewrite a value in place: `"sourceIPAddress":"(\d+\.\d+\.\d+\.\d+)"`
  keeps the key and quotes, `\] (\d+\.\d+\.\d+\.\d+)` keeps the `] ` before the
  address, and `srcip=(\d...)` keeps `srcip=`. A **groupless** regex replaces the
  whole match (use this for a bare timestamp like `\d{4}-\d{2}-\d{2}T...`).
- **Avoid `%s` epoch timestamps.** The vendored eventgen builds an epoch for a
  `%s` replacement as `str(epoch).rstrip("0")`, which strips trailing zeros — so
  any epoch ending in `0` is silently corrupted (e.g. `1625097600` → `16250976`).
  Do **not** use `%s` timestamp tokens. For a format that carries a Unix epoch
  (e.g. VPC Flow Logs), either leave the recorded epoch (the agent stamps the HEC
  envelope `time` to now regardless, so `_time` is correct) or template the event
  around a human-readable timestamp field instead.

### Time-of-day shaping in eps runs (`rate_shape`)

An eps run is a flat rate by default, and the conf rewrite strips the pack's
`hourOfDayRate` / `dayOfWeekRate` / `minuteOfHourRate` / `dayOfMonthRate` /
`monthOfYearRate` maps so the engine cannot under-produce. Set a spec's **Rate
shape** to *Pack's time-of-day curve* (`rate_shape: pack`) and the maps move
into the agent instead: the engine is rewritten to produce the curve's peak, and
the agent's token bucket follows `eps x factor(t) / mean factor`, re-aimed on
every tick with owed events kept continuous (no burst or stall at an hour
boundary). The configured eps is therefore the **average**: a day of a pack
whose busy hours run at twice its quiet hours delivers the same volume as a flat
run, shaped. Factors use eventgen's rules (local time, Sunday = 0, a missing key
leaves the factor alone); the mean is the product of each map's mean. Only for
eventgen eps runs (backfill stays flat). The per-worker ceiling is checked
against the average; size the fleet for the peak (`peak / mean` times the
share, logged when the run starts).

### sample vs replay mode inside eventgen.conf

`mode` in `eventgen.conf` is an eventgen concept distinct from the pack engine:

- `mode = sample` — eventgen picks lines from the sample and re-applies tokens
  each pass (the normal templated pack).
- `mode = replay` — eventgen streams the sample in order at the recorded cadence
  (`timeMultiple`). This is eventgen's own replay and is a valid, lint-passing
  fallback. **It is not Piston.** A pack that wants true byte-for-byte Piston
  replay declares `engine: rawreplay` (next section); a rawreplay pack also ships
  a `mode = replay` conf purely to satisfy the eventgen-pack contract.

The worker never rewrites a `mode = replay` stanza's pacing keys.

---

## rawreplay (Piston) packs

Piston replays a recorded dataset **byte-for-byte**, re-timestamped to now — the
`splunk/security_content` `attack_data` use case. A rawreplay pack is recognised
(by both the linter and git-sync) from its `pack.yaml`: `engine: rawreplay`, **or**
a `replay:` section carrying a `dataset` / `dataset_url`. It has **no**
`default/eventgen.conf` requirement of its own — the `replay:` section replaces it.

A rawreplay pack can also be sent as a [trigger](TRIGGERS.md): the whole
dataset, once, on demand, by the control plane rather than a fleet. That is
the way to fire one detection's events for a test or a demo; the bundled
`ssh-brute-force`, `ssh-root-login`, `windows-logon-brute-force`,
`windows-password-spray` and `aws-console-brute-force` packs (tagged
`trigger`, generated by `tools/gen_trigger_packs.py`) exist for it.

### The `replay:` section (verified against `parse_replay_config`)

| Key | Required | Meaning |
|---|---|---|
| `dataset` | one of `dataset`/`dataset_url` | Pack-relative path to the recorded capture. Must stay inside the pack root (absolute paths and `..` traversal are rejected) and exist. |
| `dataset_url` | one of `dataset`/`dataset_url` | An **https** URL to a public host, fetched at build time **only when there is no local `dataset`**. See [safety](#dataset_url-safety). |
| `mode` | no (default `rate`) | `rate` or `cadence`. Any other value is a lint error. |
| `time_multiple` | no (default `1.0`) | Cadence gap stretch/compress factor; must be `> 0` at lint time. `1.0` = real time, `<1` faster, `>1` slower. |
| `dataset_sha256` | no | Lowercase hex sha256 that a fetched `dataset_url` must match (pinned dataset). |
| `ts_regex` | no | Cadence-mode timestamp hint (regex to find the event time). |
| `ts_strptime` | no | Cadence-mode `strptime` format for the captured timestamp. |
| `ts_field` | no | Cadence-mode field name holding the timestamp. |

`sourcetype` and `source` come from `defaults:` (a rawreplay pack has no eventgen
output-side keys). The agent stamps index/sourcetype/host/source from the run
slice exactly as for eventgen.

**`dataset` vs `dataset_url` precedence.** A local `dataset` always wins: when it
is present, any `dataset_url` beside it is **provenance only** (recorded, never
fetched, not host-checked). `dataset_url` is the actionable fetch source **only**
when the pack ships no local `dataset`.

### rate vs cadence

- **rate** (`mode: rate`; run rate_mode `eps` / `per_day_gb`): the engine emits
  events hot with `time = null`; the agent stamps *now* and its token bucket
  paces to the exact rate. The dataset **loops** to fill the run duration.
- **cadence** (`mode: cadence`; run rate_mode `count_interval`): the engine
  self-paces, reproducing the recorded inter-event gaps × `time_multiple` and
  setting `time = now + offset`. Not token-bucket gated (engine-paced) — which is
  why replay is pinned to one worker.

### Why a rawreplay pack ALSO ships `default/eventgen.conf`

A rawreplay pack does not *need* `default/eventgen.conf` to be recognised (the
`replay:` section is enough). Ship one anyway with a single `mode = replay`
stanza, because:

1. **Pack contract.** A pack is a well-formed eventgen pack too; tooling that
   expects `default/eventgen.conf` keeps working.
2. **Graceful fallback.** If the run is ever forced onto the eventgen engine,
   `mode = replay` streams the same dataset (eventgen's own replay), rather than
   failing.

**Piston never reads this conf.** For `engine == rawreplay` the agent skips the
eventgen conf-rewrite entirely; Piston reads its config from the bundle's
`stoker.json` (built from `pack.yaml`'s `replay:` section). Keep the conf's
`sampleFile` pointed at the same dataset for the fallback to be faithful.

### Minimal working example — `packs/attack-replay`

`pack.yaml`:

```yaml
name: attack-replay
engine: rawreplay
description: "Replays a recorded Sysmon/Windows-Security attack_data capture byte-for-byte, re-stamped to now"
replay:
  dataset: dataset/events.log
  mode: rate
  time_multiple: 1.0
  dataset_url: https://github.com/splunk/security_content/tree/develop/datasets/attack_techniques
estimates:
  bytes_per_event: 1591
  per_day_gb: 0.05
defaults:
  index: main
  sourcetype: XmlWinEventLog
```

`default/eventgen.conf` (the fallback stanza; skipped by Piston):

```ini
[attack-replay]
mode = replay
sampleFile = dataset/events.log
timeMultiple = 1.0
token.0.token = SystemTime='(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6})
token.0.replacementType = replaytimestamp
token.0.replacement = %Y-%m-%dT%H:%M:%S.%f
```

Layout:

```
packs/attack-replay/
  pack.yaml               # name / engine: rawreplay / replay / estimates / defaults
  default/eventgen.conf   # one mode=replay stanza (contract + eventgen fallback)
  dataset/events.log      # the recorded capture Piston replays byte-for-byte
```

A `dataset_url`-only variant (no local dataset — the control plane fetches and
embeds the capture at build time):

```yaml
name: t1003-lsass
engine: rawreplay
description: "LSASS credential dump replay (fetched attack_data)"
replay:
  dataset_url: https://media.githubusercontent.com/media/splunk/attack_data/master/datasets/attack_techniques/T1003.001/atomic_red_team/windows-sysmon.log
  dataset_sha256: <64-hex-of-the-capture>
  mode: rate
estimates:
  bytes_per_event: 1600
defaults:
  index: main
  sourcetype: XmlWinEventLog
```

The fetched payload lands inside the bundle at `dataset/replay.dat`; the
manifest's `replay.dataset` points the worker there, so the worker never
re-fetches from the network.

### `dataset_url` safety

A `dataset_url` can originate from an untrusted synced repo, and its bytes are
embedded in a bundle then replayed to a HEC target, so the control-plane fetch is
guarded as both an SSRF sink and a read/exfiltration primitive
(`server/bundles._assert_fetchable_url` / `_fetch_dataset_url`):

- **https only.** A non-https scheme is refused.
- **Public host only.** The host is resolved and **every** address it resolves
  to must be global unicast. Refused: loopback (`127/8`, `::1`), link-local
  (`169.254/16`, incl. the cloud-metadata IP `169.254.169.254`), private
  (`10/8`, `172.16/12`, `192.168/16`, `fc00::/7`) and reserved/multicast ranges.
  The linter additionally rejects an obvious internal **IP literal** cheaply at
  index time (a hostname is left to the fetch-time resolve so flaky DNS does not
  fail lint).
- **No embedded credentials.** A `user:pass@host` URL is refused.
- **Redirects re-validated.** Auto-redirects are disabled; each hop (max 3) is
  re-checked against the same rules, so a public URL cannot 30x into an internal
  one.
- **Size cap.** The body streams and aborts past the cap
  (`RAWREPLAY_MAX_DATASET_BYTES`, default **512 MiB**); timeout
  `RAWREPLAY_FETCH_TIMEOUT_S`, default **120 s**.
- **sha pin.** When `dataset_sha256` is set, the fetched bytes must match or the
  build fails.

Residual: a sub-second DNS rebind between the resolve and the socket connect is
not defeated here; the practical holes (an internal literal, or a redirect to
one) are closed, and reaching this fetch already requires an operator to have
wired an untrusted repo plus a rawreplay pack.

> `attack_data` captures are large and stored via Git LFS. Point `dataset_url`
> at the `media.githubusercontent.com/media/...` raw URL (or vendor the file and
> use a local `dataset:`), **not** the GitHub HTML `/tree/` or `/blob/` page.


**Compressed datasets.** A dataset served as gzip (magic bytes `1f 8b`, e.g.
`*.log.gz`) is decompressed at build time, concatenated members included, and
the bundle carries the plain text. The decompressed size is held to the same
`RAWREPLAY_MAX_DATASET_BYTES` cap as the download, so a small gzip bomb is
refused. A declared `dataset_sha256` is checked against the bytes served (the
compressed file).

### Materialising packs from `splunk/security_content`

`tools/security_content_packs.py` turns a **security_content checkout** into
rawreplay packs automatically — one pack per `tests[].attack_data[]` dataset —
so you can replay the exact telemetry a chosen detection fires on. It never
downloads a dataset: each emitted pack records the `dataset_url`, and Stoker's
own rawreplay build fetches it through the [SSRF-safe path](#dataset_url-safety)
when a run launches.

```bash
git clone --depth 1 https://github.com/splunk/security_content
python tools/security_content_packs.py \
    --checkout ./security_content --out ./sc-packs \
    --subset T1003,lsass,cloudtrail   # optional: name / MITRE id / source substrings
    # --limit 25   --index attack   --mode cadence   --dry-run
```

**Curating a set.** All of security_content is about 2,000 datasets. To pick a
representative, bounded set, pass ATT&CK technique ids (a parent id matches its
sub-techniques):

```bash
python tools/security_content_packs.py --checkout ./security_content --out ./packs \
    --techniques T1003.001,T1110.003,T1021.002,T1078.004,T1486 \
    --per-technique 2 --max-bytes 52428800
```

Each dataset is used once; within a technique, sourcetypes not yet picked come
first; `--max-bytes` skips datasets whose HEAD `Content-Length` is larger (or
unknown).

Each pack carries the detection's name, id, description and MITRE ids (as tags),
plus the dataset's `source` / `sourcetype`, and a `default/eventgen.conf` with
one `mode = replay` stanza over `dataset/replay.dat` (where the bundle build
embeds the fetched dataset). The worker agent refuses a bundle without that
file, so packs from earlier versions of the tool never ran; re-materialise them. Register the output like any pack
directory: git-sync a repo of them, `POST /api/packs` with the path, or drop it
under `STOKER_BUILTIN_PACKS_DIR`. Requires PyYAML (`pip install pyyaml`) for the
checkout parse.

**Replaying faithfully vs looping.** The engine mode follows the **run's**
pacing, not the pack (see [rate vs cadence](#rate-vs-cadence)): launch a spec
with `rate_mode = count_interval` for a single faithful pass at the recorded
cadence, re-stamped to now (the right choice for a finite `attack_data`
capture — it lands each event once); use `eps` to loop the capture at a fixed
rate. The pack's declared `mode` is advisory.

**Refreshing.** Re-run the tool against an updated checkout; output is
deterministic (packs are named `sc-<detection>` and sorted), so re-materialising
overwrites in place and a git diff shows exactly which detections changed.

### Packs from security_content data sources (`sc-ds-*`)

`tools/sc_datasource_packs.py` covers the other half of security_content: its
`data_sources/*.yml` describe every Splunk data source the detections use, and
most carry an `example_log`. The tool runs each example through the pack
builder's analyser and writes an ordinary eventgen pack (`sc-ds-<data source>`)
with the data source's sourcetype and source as the pack defaults, its MITRE
components as tags, and the source file named in the description.

```bash
git clone --depth 1 --filter=blob:none --sparse https://github.com/splunk/security_content
git -C security_content sparse-checkout set data_sources
python tools/sc_datasource_packs.py --checkout ./security_content --out ./packs \
    --report sc-ds-report.json      # --subset sysmon,cloudtrail to narrow
```

A pack is kept only when the example fits the builder limits, the analyser
finds at least one field to vary besides the timestamp, the preview renders
without warnings and changes the event, and the pack passes lint. The report
records why every other data source was skipped or rejected (most often: no
example, or an example truncated to a bare timestamp upstream). The published
set lives in [livehybrid/stoker-sample-packs](https://github.com/livehybrid/stoker-sample-packs)
under `packs/sc-ds-*`.

---

## Metric packs (metricgen)

A **metric pack** generates synthetic Splunk **metric** data points (`event:"metric"`
+ a `fields` object) over a shaped time series, instead of log events. Its
`metricgen` config is synthesised into a bundle (`bundles.build_from_metrics_config`)
that flows through specs/runs like any other pack. See
[WORKER-CONTRACT.md](WORKER-CONTRACT.md#metrics-engine) for the engine side.

You can author a metric pack two ways, and they converge on the same stored
`metricgen` config:

- **In the UI / API** — the **metric builder** (or `POST /api/metric-packs`)
  stores the config directly.
- **As a directory pack** — a directory with `engine: metrics` in `pack.yaml`
  and the `metricgen` block in `stoker.json` (the flat `pack.yaml` subset cannot
  carry the nested `dimensions`/`metrics` lists). This is a normal pack: it is
  git-synced or registered like any other, lints via `bundles.lint_pack`, and its
  validated `metricgen` is stored as the pack's builder config so every downstream
  path treats it identically to a UI-authored one. It also runs standalone
  (`STOKER_ENGINE=metrics`, `STOKER_BUNDLE=<dir>`). The bundled metric packs are
  such packs: [`web-store-metrics`](../packs/web-store-metrics) (a business
  example) plus a starter set for common operational domains —
  [`host-infra-metrics`](../packs/host-infra-metrics),
  [`api-service-red-metrics`](../packs/api-service-red-metrics),
  [`k8s-workload-metrics`](../packs/k8s-workload-metrics),
  [`database-metrics`](../packs/database-metrics),
  [`message-queue-metrics`](../packs/message-queue-metrics) and
  [`network-interface-metrics`](../packs/network-interface-metrics).

### The `metricgen` config

```json
{
  "resolution_s": 10,
  "tz_offset_hours": 0,
  "seed": 1974,
  "sourcetype": "stoker:metric",
  "dimensions": [
    {"key": "product", "values": ["checkout", "search", "catalog"]},
    {"key": "region",  "values": ["eu-west-1", "us-east-1"]}
  ],
  "metrics": [
    {
      "name": "store.requests", "kind": "count", "unit": "requests",
      "min": 5, "p95": 800, "max": 1500, "noise": 0.15,
      "pattern": {"type": "business_double_hump",
                  "morning_peak_h": 10, "afternoon_peak_h": 15, "lunch_dip": 0.5},
      "scale": {"product": {"checkout": 1.0, "search": 2.5, "catalog": 1.8}}
    },
    {
      "name": "host.cpu.usage", "kind": "gauge", "unit": "percent",
      "min": 3, "p95": 65, "max": 98, "noise": 0.2,
      "pattern": {"type": "sine", "peak_h": 14}
    }
  ]
}
```

- **The matrix.** The runtime series are the cross-product of the `dimensions`
  (here 3 products × 2 regions = 6 series). Each dimension key/value becomes a
  metric dimension on the event. The cross-product is capped at **5000 series**.
- **Multi-metric events.** At each `resolution_s` tick, each series emits **one**
  event carrying every metric (`{"metric_name:store.requests": …,
  "metric_name:host.cpu.usage": …, "product": …, "region": …}`).
- **`kind`.** `gauge` = the value itself (CPU %, latency); `count` = an integer
  per-interval count (requests/orders); `counter` = a monotonic cumulative total
  (Splunk `rate()` recovers the throughput).
- **Value model.** `value(t) = min + activity(t)·(p95 − min)` plus noise, clamped
  to `[min, max]`: **min = quiet-hours floor, p95 = typical busy level (the
  pattern peaks here), max = rare ceiling.** `noise` (0–1) sets the scatter.
- **`scale`.** Optional per-metric, per-dimension-value multipliers, so one metric
  fans out into series of different magnitudes (search sells 2.5× checkout) from a
  single definition.
- **Patterns** (`pattern.type` + params, from `metricpatterns.py`): `constant`,
  `sine` (`period_h`, `peak_h`), `business_hours` (`start_h`, `end_h`, `ramp_h`),
  `business_double_hump` (`morning_peak_h`, `afternoon_peak_h`, `width_h`,
  `lunch_dip`), `ramp` (`from`, `to`), `spike` (`spikes_h`, `amplitude`, `width_h`),
  `random_walk` (`step`, `revert`). Deterministic given `seed`, so the builder's
  live preview matches what the worker emits.

### How it runs

- A metric pack has `engine: metrics` and runs `rate_mode: count_interval`
  (engine-paced on the resolution grid). The control plane sets `interval` =
  `resolution_s` and `count` = the series count when you launch from the builder;
  the largest-remainder apportioner then **shards the series across workers**
  (each worker owns `series[slot::total_workers]`).
- The target's index must be a **metrics-type index** in Splunk (you create it
  there); the pack's `sourcetype` defaults to `stoker:metric`.
- `run_spec` enforces the pairing: a metrics pack must run under the metrics
  engine with `count_interval`, and vice versa (`422 engine_pack_mismatch` /
  `metrics_rate_mode`).
- **Backfill.** Launch a run with `backfill_window_s` (see the job wizard's
  Backfill section, or `POST /specs/{id}/run {backfill_window_s}`) to generate the
  last N of history instead of streaming live: the metrics engine walks the window
  in time order (preserving the daily shape) and finishes. Eventgen packs backfill
  too (uniform density). Both are delivered at a cap and detailed in
  [WORKER-CONTRACT.md](WORKER-CONTRACT.md#backfill). Re-running a backfill
  duplicates points, so run each window once.

> Author a metric pack in the UI / `POST /api/metric-packs {name, config}`, or as a
> directory pack (`engine: metrics` + a `metricgen` block in `stoker.json`) that is
> git-synced or registered like any other. The preview endpoint
> (`POST /api/metric-packs/preview`) computes a metric's 24 h curve without
> running anything.

## Packs from a git repo (git-sync)

A repo (registered under `/api/repos`) is shallow-cloned, pinned to a SHA, and
walked for pack roots by `server/gitsync/sync.py`.

### Discovery — where packs must live

`_find_pack_roots` looks in exactly two places:

- the **repo root** (a repo that *is* a single pack), and
- each immediate subdirectory of **`packs/`** (`packs/<name>/`).

A directory is a pack root when it holds `default/eventgen.conf` (eventgen) **or**
its `pack.yaml` declares rawreplay (`engine: rawreplay` / a `replay:` section with
a dataset). Nested deeper than `packs/<name>/` is not discovered. This is the
**monorepo `packs/<name>/` layout** — the same layout as this repo's `packs/`.

### Per-pack indexing

For each discovered pack (`index_packs`):

- **Synthesised `pack.yaml`.** An eventgen pack with no `pack.yaml` gets a minimal
  one synthesised (with a measured `bytes_per_event`). A rawreplay pack always
  ships its own `pack.yaml` (that is how it is recognised) so it is never
  synthesised.
- **Lint** via `bundles.lint_pack` (same linter as local packs).
- **Custom-code default-deny.** A pack is rejected unless the repo is flagged
  `trusted_code` when it contains either a non-empty **`bin/`** directory
  (arbitrary Python eventgen would import and run in a worker) or any
  **`generator = <name>`** stanza where `<name>` is not `default` (a custom
  generator plugin). The `bin/` tree is never included in the bundle regardless.
- **Path-escape rejection.** Any `token.N.replacement` guarded by
  `replacementType = file|mvfile` whose path escapes the pack root is rejected
  (a malicious pack must not read arbitrary host files). The same containment
  applies to a rawreplay `replay.dataset` path.
- **Upsert** a `Pack` row keyed on `(repo_id, name)` with `indexed_sha` = the
  repo head SHA, `engines_json` (`["rawreplay"]` for a rawreplay pack),
  `lint_status`, `lint_errors_json` and `verified`.

### `trusted` vs `verified` — two independent flags

- **`repo.trusted_code`** (operator-set per repo): allows the custom-code
  constructs above (`bin/`, custom `generator =`). Without it, such packs fail
  lint. It is about *whether arbitrary code is permitted to run*.
- **`pack.verified`** (derived per pack): `true` only when the pack lints clean
  **and** shipped an author-supplied `pack.yaml` (not synthesised). It is about
  *whether the pack's metadata is author-declared*. A synthesised-`pack.yaml`
  pack, or any lint failure, is `verified = false`.

The two are orthogonal: a pack can be verified but from an untrusted repo (no
custom code), or trusted-code but unverified (synthesised metadata).

Credential handling for private repos (PAT via `GIT_ASKPASS`, deploy-key via
`GIT_SSH_COMMAND`, transports restricted to `https:ssh:git:file`, secrets never
on argv or in logs) is documented in `server/gitsync/sync.py`.

---

## Uploading a pack (no git required)

Not every environment can reach a git remote. For those, a pack can be uploaded
as an **archive** through the Packs page ("Upload pack") or directly via
`POST /api/packs/upload` (multipart: a `file` part plus optional `name` /
`description` form fields; operator role required):

```
tar czf mypack.tar.gz mypack/          # or: zip -r mypack.zip mypack
curl -H "Authorization: Bearer stk_..." \
     -F "file=@mypack.tar.gz" https://stoker.example.com/api/packs/upload
```

- **Formats**: `.tar.gz` / `.tgz` / `.tar` / `.zip`, detected from the file
  *content* (magic bytes), so a mis-named archive still works.
- **Shape**: the archive may be rooted at the pack itself
  (`default/eventgen.conf` at the top) or wrap it in a **single top-level
  directory** (`mypack/default/eventgen.conf` — what `tar czf … mypack/`
  produces). Anything else — no pack markers, two top-level directories — is
  refused with a message describing both accepted shapes.
- **Registration**: the extracted directory registers exactly like a local
  pack directory (`POST /api/packs`): same linter, same `verified` /
  `lint_status` semantics, same bundle build, same runs. A pack that fails
  lint still registers with its errors in the response and on the pack card —
  fix the pack and upload again (run submits stay blocked meanwhile).
- **Storage**: packs land under `PACK_UPLOAD_DIR` (default `/data/uploads`);
  mount a volume there so uploads survive a control-plane restart. An uploaded
  pack can be removed again with `DELETE /api/packs/{id}` (refused while a
  spec references it).
- **Renaming**: a local pack (uploaded, built, imported from the pack source
  or registered from a directory) has a **Rename** button on its card
  (`PATCH /api/packs/{id}` with `{"name": ...}`). The pack keeps its id, so
  specs and past runs follow it unchanged. For a pack under `PACK_UPLOAD_DIR`
  the `name` in `pack.yaml` (and `stoker-builder.json`) is rewritten so a
  download carries the new name. With a writable pack source the archive is
  republished under the new name and the old key removed, so the boot sync
  does not bring the old name back as a second pack; if the bucket cannot
  follow, the rename stands and the response's `warning` says what is left.
  Repo packs take their name from the repo and builtin packs from the image,
  so neither can be renamed here.
- **Safety**: the archive is treated as untrusted input. Extraction refuses
  path-traversal members, symlinks/hardlinks and device nodes, and caps the
  member count, per-file and total uncompressed bytes (streaming-enforced, so
  a lying header does not help) plus the upload body itself — see the
  `PACK_UPLOAD_*` settings in the control-plane reference.

The reverse direction is [Downloading a pack](#downloading-a-pack-moving-packs-between-instances).

---

## Downloading a pack (moving packs between instances)

Every pack has a **Download** button on its card, and
`GET /api/packs/{id}/export` behind it. The response is a `.tar.gz` that
`POST /api/packs/upload` accepts **on another Stoker instance**, so a pack built
here — usually in the pack builder — can move to a colleague's instance, a
customer's air-gapped control plane, or into version control, with no git access
on either side:

```bash
curl -H "Authorization: Bearer stk_..." -OJ \
     https://stoker.example.com/api/packs/7/export
curl -H "Authorization: Bearer stk_..." \
     -F "file=@my-pack.tar.gz" https://other.example.com/api/packs/upload
```

The archive is rooted at one directory named after the pack and carries its
source files: `pack.yaml`, `default/eventgen.conf`, everything under `samples/`,
`stoker.json`, any `README.md`, the rawreplay dataset, and
`stoker-builder.json` — so a builder pack **reopens in the receiving instance's
builder** and stays editable there. It is reproducible (sorted members, fixed
mtime/mode, zeroed gzip mtime), so exporting an unchanged pack twice gives
identical bytes and a checksum is worth comparing across instances.

Works for every kind of pack:

| Pack | What is exported |
|---|---|
| local / uploaded / builder | its directory |
| repo-synced | the tree at the pack's pinned `indexed_sha` — what its runs actually use, not the branch head |
| metric pack (UI-authored) | a synthesised `pack.yaml` + `stoker.json` carrying the `metricgen` config, which the far side lints as a directory metric pack and can edit in its own metric builder |

**rawreplay and the air-gap case.** A pack that only declares a `dataset_url`
is not portable on its own: the receiving instance would have to fetch that URL
when it builds a bundle, which an air-gapped one cannot. So the export fetches
the dataset (through the same SSRF-safe, size-capped, gzip-decompressing path a
bundle build uses), embeds it at `dataset/replay.dat`, and adds a `dataset:` key
to the exported `pack.yaml`'s `replay:` block. A local `dataset` always wins
over `dataset_url`, so the URL stays in the file as provenance and the pack
replays with no network. Pass `?include_dataset=false` for a quick
metadata-only copy instead.

The response headers report what happened: `X-Stoker-Pack-Name`,
`X-Stoker-Export-Members` and `X-Stoker-Dataset-Embedded`.

**Limits.** The export is checked against the `PACK_UPLOAD_MAX_*` limits the
*receiving* instance enforces (member count, per-file bytes, total unpacked
bytes and the compressed body). Over one of them it is refused with `409
pack_export_failed` naming the limit, rather than handing back an archive the
other end would reject — for a very large dataset, export with
`include_dataset=false` and move the data separately.

**What is deliberately NOT exported.** Only the pack-shaped paths above, never a
directory walk of `source_path`. `POST /api/packs` registers an arbitrary
operator-supplied path, so a walk would turn "may register a path" into "may
download any file the control plane can read". Symlinks, and any path whose real
location escapes the pack root, are refused as well (the same guard the bundle
builder applies), so a pack from an untrusted repo cannot smuggle a host file
into the archive.

**Moving many packs at once.** `tools/pack_sync.py` drives these two endpoints
in a loop, with an operator token at each end:

```bash
# both instances reachable from here
tools/pack_sync.py --from https://a.example.com --from-token stk_a \
                   --to   https://b.example.com --to-token   stk_b --filter sc-ds-

# or in two hops across an air gap
tools/pack_sync.py --from https://a.example.com --from-token stk_a --out ./packs-out
tools/pack_sync.py --in ./packs-out --to https://b.example.com --to-token stk_b
```

It skips a pack the destination already has (unless `--replace`), warns when one
imports but fails lint, and exits non-zero if any pack failed. `--dry-run` lists
what would move.

For a large library that needs to stay in step over time, a git repo is still
the better tool: register it on each instance and sync, including over `file://`
from a path on the control plane's disk, which needs no remote at all.
`git bundle create <file> --all` carries a whole repo through an air gap as a
single file, and an incremental bundle carries later updates.

---

## Building a pack from sample events (pack builder)

**Packs → Build pack from events** (`/pack-builder`) turns a handful of real
events into an eventgen pack without writing any `eventgen.conf` by hand.

1. **Paste or upload events**: one per line (access logs, syslog, `key=value`,
   JSON lines), a JSON array or pretty-printed JSON objects, a CSV with a header
   row, a Splunk CSV export (its `_raw` column), or multi-line events such as
   stack traces and XML. The file picker takes **several files at once** and
   joins them in the order selected, for samples that arrive one file per host
   or per day. **Event breaking** defaults to *Detect automatically*; see below
   for the other modes.

   | Limit | Value |
   |---|---|
   | Events per pack | 5,000 |
   | Bytes per event | 64 KB |
   | Total sample size (also the upload guard, combined across files) | 2 MB |
   | Events the analyser examines when suggesting fields | first 2,000 |
   | Fields switched on per pack (`PACK_BUILDER_MAX_FIELDS`) | 2,000 |
   | Fields per pack, including those switched off | 5 x the above |

   Past the first 2,000 events the rest still ship in the pack and still
   generate; they just do not influence which fields are suggested. The 2 MB
   total is usually the binding limit, so 5,000 events needs an average line
   under about 400 bytes. These bound the pack's **template**, not the volume a
   run generates; for replaying a large capture verbatim use a
   [rawreplay pack](#rawreplay-piston-packs) instead.

   Every field is a regex that scans the whole event each time it renders, so
   generation cost grows with fields x event size. As a guide, 100 fields on
   2 KB JSON events render at about 6,000 events/s per Firebox thread; 1,773
   fields on 41 KB events manage about 40. Switch off fields you do not need
   to vary.
2. **Review the suggested fields.** The analyser marks what it would vary and
   recommends a replacement for each. It finds timestamps in the common formats
   (ISO 8601, access log, syslog, `date time`, `%a %b %d %Y`, epoch seconds and
   milliseconds inside keys), JSON and `key=value` fields (classified by value
   shape and key name), access-log method / path / status / bytes / user agent,
   GUIDs, emails, MACs and IPv4 addresses anchored on the text before them (so
   "from" and "to" addresses stay separate fields), `for USER from` / `port N`
   phrases, `name[pid]` process ids, city, country and first names found in
   free text, and every column of a CSV (named from its header). Fields drawn
   from one table are linked (below). Constants are suggested but switched off. Select any other text in
   an event to add it as a field, or add a regex.
3. **Choose replacements**: a word list, a linked table column, "values I list" (the values
   seen, editable, one per line), random IPv4 / GUID / MAC / integer / decimal /
   hex, a sequence number, a fixed value, or the event timestamp in any strftime
   format. Above 30 fields each field is a one-line summary that opens with
   **Edit**, and a filter finds a field by name or by its replacement.
4. **Preview** renders generated events live, with the same token semantics the
   engines apply, and warns about a field whose pattern matches nothing. With
   more than 300 fields on, a preview takes seconds of server time, so it runs
   once for a new sample and then on **Refresh preview**; the **Live** switch
   turns updating after every change back on.
5. **Create pack** writes an ordinary pack under `PACK_UPLOAD_DIR` and registers
   it through the same lint as an uploaded pack, tagged `pack-builder`. **Edit in
   builder** on the pack card reopens it; saving rebuilds the directory in place.
   Runs already provisioned keep their content-addressed bundle.

What the builder writes:

```
<pack>/
  pack.yaml                    name, tags (pack-builder, ...), engine, description,
                               estimates.bytes_per_event, defaults.sourcetype
  default/eventgen.conf        one sample stanza, the tokens in apply order
  samples/<slug>.sample        your events, one per line (or split by `breaker`)
  samples/lists/<list>.sample  every word list, table and value list the tokens use
  stoker-builder.json          the builder config, for reopening the pack
```

Token order is timestamps first, then generated values, then list/value/static
replacements, so no pattern can match inside text another field inserted (an
IPv4 pattern inside `Chrome/128.0.0.0`, say). Patterns avoid lookaround, so
they run on both firebox and the vendored Python eventgen.

**Shipped word lists** (`server/packbuilder/wordlists/`, regenerate with
`python3 tools/gen_wordlists.py`): cities, countries, country codes, first
names, last names, full names, usernames, emails, departments, server hostnames,
workstations, internal IPs (RFC 1918), external IPs, MAC addresses, HTTP methods,
HTTP status codes, URI paths, user agents, process names, actions, severities,
log levels, AWS regions, protocols, common ports, auth results and file
extensions. All values are authored synthetic data. A value repeated in a list is
proportionally more likely, which is how the weighted lists (status codes,
methods, ports) express their mix.

### Event breaking

| Mode | What it does |
|---|---|
| Detect automatically | A JSON array or concatenated JSON objects become one compact event each. A simple CSV (header row, same column count on every row, no quoted cells) drops the header and names the columns. A Splunk export with a `_raw` column takes that column. Otherwise, if the first line starts with a timestamp (any shape the analyser knows, optionally after `[`), epoch seconds or `<Event`, or failing those with a non-blank character, and at least one later line does not, the text is multi-line and that start becomes the breaker. Anything else is one event per line. |
| One event per line | Never breaks on anything but newlines (JSON arrays still split). |
| CSV with a header row | As above, but an error when the text is not a simple CSV. |
| Multi-line, split by a regex | Your breaker regex. |

A multi-line pack writes `breaker = <regex>` into its stanza. eventgen applies
it with `re.M` (so `^` is the start of any line) and each event runs from one
match to the next; firebox does the same. The builder checks that the saved
events re-split to exactly themselves under the breaker, and refuses a breaker
that can match empty text (eventgen would loop forever on it).

### Linked fields (tables)

A *table* is a word list whose rows have several comma-separated columns. The
shipped ones are **identities** (`first_name, last_name, full_name, username,
email, department, city, country`, 300 people whose email and username derive
from their name and whose city and country agree) and **hosts** (`hostname, ip,
os, site, role, environment`, 200 servers). A field set to *Linked: Identities →
email* is written as `replacementType = mvfile` with `replacement =
samples/lists/identities.sample:5`. Every mvfile token naming the same file takes
the same row within one event, so a generated username, its email and its
department always belong to the same person.

The analyser links automatically when two or more fields in the sample map to
one table: usernames, emails, full, first and last names, departments, cities
and countries to identities; keyed hostnames and private IPs (JSON, `key=value`
or CSV, never bare addresses) to hosts. When several fields claim one column
(`user`, `src_user`, `dest_user`), only the unqualified one is linked and the
source/destination peers stay independent draws. The original list replacement
is kept on the suggestion, and the *Replace with* menu switches either way.

The vendored Python eventgen needed a patch for this (see
`worker/engines/eventgen/VENDOR.md`): upstream keyed its per-event row cache by
two spellings of the same path, so the first event a process generated could mix
rows.

### Consistent pseudonyms (keeping an identifier correlatable)

An identifier is a value whose only job is to equal itself somewhere else. Vary
it the ordinary way and the correlation in the data is destroyed: `client_id=123`
in one event and `client_id=123` in another become two unrelated values, so a
search that groups by client, or joins a login to its logout, returns nonsense.

Mark the field **Consistent pseudonym (keyed hash)** instead. The same value
always gets the same stand-in, so the structure survives, and the original is
not in the pack. For the three-event sample

```
user=123 action=login
user=456 action=register
user=123 action=logout
```

the saved pack holds

```
user=583 action=login
user=908 action=register
user=583 action=logout
```

**It happens when the pack is written, not when events are generated.** The
sample text itself is rewritten, so no eventgen token is emitted for the field,
the stand-ins reach Splunk through firebox and the Python engine alike with no
engine change, and no worker can leak anything. That last point is the reason
for the design: both engines silently DROP a `replacementType` they do not
recognise and emit the matched text verbatim, so a pack that carried real
identifiers for an engine to hash would leak them on any un-patched worker.

**Format is kept by default**, so six digits in gives six different digits out
and `\d+` extractions, numeric comparisons and dashboards keep working. That
caps the output space, so the builder states the collision risk before you save:
1,000 six-digit identifiers carry about a 43% chance that two of them merge, and
a merge silently joins two customers' events, which corrupts the very
correlation you are testing. A real collision is refused outright, not warned
about. Widen the field to fixed-length digits, hex or a GUID when the space is
too small; 15 digits makes it vanish.

**The key.** One per Stoker instance, created on the first pseudonymising save,
held as Fernet ciphertext under the control plane's master key exactly like a
target's HEC token. Packs built on one instance therefore correlate with each
other with no configuration, and `pack.yaml` records the key's 8-hex
fingerprint so you can see which packs share one. A save is refused while
`STOKER_MASTER_KEY` is auto-generated, because a key stored under an ephemeral
master key is unreadable after a restart and would orphan every pack built with
it. Losing the key does not break existing packs, whose stand-ins are already
written, but new packs will not correlate with them, and that cannot be undone.

**What this is and is not.** It is pseudonymisation, not anonymisation. The
mapping is a keyed hash, so whoever holds the control-plane database and its
master key can rebuild it, and an identifier space small enough to enumerate
(six digits is a million) can be brute-forced from the key in seconds. Under
GDPR Art 4(5) pseudonymised data about people remains personal data. What you
get is that the pack and the replayed events do not contain the originals, and
that correlation is preserved.

**Your sample is stored in the pack as you supplied it.** Only the fields you
mark are rewritten. Redaction destroys correlation, since nothing groups by
`REDACTED`, which is exactly why pseudonymisation exists for the fields you need
to join on; everything else sensitive, free text, names, emails, payload bodies,
should come out before you upload.

For the values it IS pseudonymising, the builder checks the rest of the pack. If
`client_id=654321` is marked but `654321` also appears in a URL, a message, a
"values I list" field, a pattern or the description, the save is **refused** and
names where, because the pack travels and would carry the identifier you asked
to hide. Turn on **"replace this value everywhere it appears"** for the field and
the other occurrences get the same stand-in, which removes the residue and makes
the identifier correlate in both places. Patterns, field names, value lists and
the description are reported but never rewritten: they are configuration you
wrote, and editing them silently would change what the pack matches.

Two deliberate limits on that check. An original of fewer than five characters
only warns, because a three-digit identifier genuinely does appear inside
`10.0.0.123` or a byte count and refusing those would make the feature unusable.
And a stand-in that happens to equal a *different* original is not reported: with
the format kept the output space is the input space, so that coincidence is
common (about two builds in three at 1,000 six-digit identifiers), it is not a
leak, and "fixing" it would merge two identities.

Other limits worth knowing:

- **Equality is exact text.** `000123` and `123` are different identifiers, and
  so are `ABC` and `abc`. A field captured with its quotes in one pack and
  without in another will not line up.
- **The policy is part of the identity.** The same value at `same` and at
  `digits(15)` gives two different stand-ins, so fields that must correlate need
  the same setting.
- **Correlation is per instance.** Another Stoker has another key.
- **Frequency survives by design.** A client producing 40% of events still does.
- **Reopening a pack** shows the stand-ins, and a rebuild keeps them: the server
  passes the events it read from disk so they are never hashed twice, which
  would silently stop the pack correlating with every other one. To start over,
  re-upload the originals.
- **Rotating a new identity per replay** is a separate switch on the field; see
  below.

#### A new identity each replay (rotation)

A stable stand-in replays the same user for ever. Over the three-event sample
above that means thousands of logins by `user=583`, so anything that counts
users, groups by user or measures session length is meaningless, and a load test
of a system that caches or shards per customer exercises one cache entry.

Turn on **"give every replay of the sample a new identity"** on the field. Each
pass over the sample mints a new identity, and within the pass the login and the
logout still belong to it:

```
pass 1:  user=463222 login    user=695508 register    user=463222 logout
pass 2:  user=693026 login    user=928073 register    user=693026 logout
pass 3:  user=870466 login    user=295851 register    user=870466 logout
```

The identity is a **counter, not a hash**. The identities are synthetic so there
is nothing to conceal, and a counter is collision-free by construction where a
hash is not: it is `(pass x workers + slot) x D + k`, a mixed-radix number, so
two passes and two worker slots can never mint the same identity. It is then put
through a format-preserving permutation so it does not read as 100006, 100007,
100008. Rotation applies on top of the stand-ins, never the originals, so the
pack still contains no real identifiers.

**It needs firebox.** A worker running the fallback Python engine **fails the
run** with a message saying so, rather than quietly emitting the stable stand-in
and leaving you to discover from the data that nothing rotated.

The preview shows rotated events, so you can check that the login and the logout
of one pass share an identity and that the next pass does not. It previews one
worker (slot 0 of 1), because it cannot know how many workers the run will use;
a real multi-worker run produces different identities but the same structure.

**Watch the capacity.** The identities come from the field's own format space,
so a 6-digit id with 1,000 distinct values has 900 passes per worker, which at
load-test rates is seconds. The builder states the figure while you can still
widen the field; 12 digits lasts weeks at 500,000 eps and 15 digits effectively
for ever. The engine logs once and wraps rather than failing a run.

**The event order must be sequential.** `randomizeEvents` picks a line at
random, so there is no pass over the sample and the three events of one user
would land in three different identities. The builder refuses the combination.

**A rotating run cannot be scaled.** The worker's slot is part of the identity,
so changing the worker count would re-mint identities already sent to Splunk.
`POST /runs/{id}/scale` answers 409 `rotation_fixed_fleet`. Stop the run and
start a new one at the size you want, or use the aligned scope below, which does
not depend on the fleet.

#### Lining identities up across sourcetypes

Rotation per replay cannot be joined across sourcetypes, and no setting makes
it so: each stanza counts its own passes over its own sample, so two sourcetypes
are never on the same pass. The only thing two independently running streams
agree on without coordination is the clock.

Tick **"line the identities up across sourcetypes, packs and runs"** and the
identity becomes a function of the value and the clock instead:
`mix(stand-in, epoch / period)`. Every pack, run and worker computes the same
value from the same stand-in, so `client_id` joins between `web` and `auth` and
a correlation search works across them.

Three things to know about the trade:

- **Cardinality is set by the window, not the volume.** One identity per value
  per window, so a 60-second window over 1,000 values gives 1,000 new identities
  a minute however fast you send. A shorter period gives more.
- **It can merge two values**, at the same birthday rate as keeping the format,
  because it is a hash rather than a counter. The same widen setting answers it.
- **It can be scaled**, because it ignores the worker slot entirely.

It hashes the stand-in rather than the original, so there is no key to ship to a
worker, and a worker too old to know the token emits the stable stand-in rather
than leaking an identifier. That also means an **exported pack keeps aligning
after it is imported somewhere else**: the stand-ins travel in the sample and
the identity needs no key, so a pack built here and loaded on the customer's
air-gapped Stoker produces the same identities for the same window. Rotation
per replay is not instance-dependent either, but it counts each pack's own
replays, so two instances running the same pack do not line up unless they are
aligned.

If you are unsure, turn it on. Doing it now costs nothing; doing it after a
round of testing moves every identity.

The analyser suggests this on its own for a field whose name says identifier
(`client_id`, `clientId`, `TargetUserSid`, `order_no`), a person-shaped key
holding digits (`user=123` is an account number, not a name), a digit string too
long to be a number, and a GUID that recurs. It deliberately does not for a code
set: pseudonymising a Windows `EventID` would break every search for 4624.

**Finding out what a value became.** `POST /api/pack-builder/pseudonym-lookup
{values, widen?}` answers "what should I search for", which an operator
otherwise cannot work out: they know client 654321 exists but not which stand-in
is in the index. Pass the field's own `widen` (or null), because the policy is
part of the identity. The mapping is a keyed function rather than a stored table,
so a value that was never in any pack still resolves. This is a deliberate
oracle, and no new privilege - any operator could learn the same mapping by
saving a pack - so the actor and the number of values are logged, and it never
creates a key.

API: `GET /api/pack-builder/pseudonym-key` reports whether a key exists and its
fingerprint, and never creates one. A save needing a key that cannot be created
is `409 pseudonym_key_unavailable`.

### Your own word lists

**Manage lists** under the fields saves a list, or a table when you give column
names, on the control plane (`PACK_UPLOAD_DIR/.wordlists/`, the persistent
volume). It is offered in every pack from then on. A pack copies the values it
uses into its own `samples/lists/`, so deleting a list never breaks a built
pack; only rebuilding that pack in the builder needs the list again. Names are
lower-case letters, digits and `_` and cannot shadow a shipped list. Up to 200
lists of 20,000 values; table rows must have one cell per column, without quotes
or embedded commas.

API: `GET /api/pack-builder/wordlists[/{name}]` (tables include `columns`),
`POST /api/pack-builder/wordlists {name, title, description, values, columns?}`
(201), `DELETE /api/pack-builder/wordlists/{name}` (204), `POST
/api/pack-builder/analyse {text, mode?: auto|line|csv|regex, breaker?}` (returns
`event_list`, `format`, `breaker`, `header` besides the suggestions), `POST /api/pack-builder/preview {config, n, seed}`, `POST
/api/pack-builder/packs {config}` (201), `GET|PUT /api/pack-builder/packs/{id}`.

## Running more than one pack in a job

A spec normally names one pack. It can instead name a **primary pack plus extra
packs**, and the control plane merges them into a single bundle when the run is
provisioned — so a fleet can stream two data types at once against the same
target. In the job wizard, pick the primary pack and use **+ Add** on any other
mergeable pack; over the API, send `extra_pack_ids` alongside `pack_id` on
`POST`/`PUT /api/specs`.

The merge is a *build-time* concern only: the worker still downloads one bundle
and runs one engine, so pacing, sharding, backfill and the whole worker
contract behave exactly as they do for a single pack.

**How the merge works.** Each pack gets a namespace — its name sanitised to
`[A-Za-z0-9_-]`, de-duplicated if two names sanitise alike — and every stanza
and sample file is prefixed `<namespace>--`. Two packs that both ship a
`web.sample` stanza reading `samples/web.sample` therefore merge to:

```
[packa--web.sample]        samples/packa--web.sample
[packb--web.sample]        samples/packb--web.sample
```

The stanza and its sample file are renamed *together*, so each stanza still
resolves its own sample against the single flat `sampleDir` the conf rewrite
stamps. Inputs are sorted by namespace before the tarball is emitted, so the
same set of packs always produces the same bundle digest whatever order you
selected them in — content-addressed dedup still works, and re-running a spec
does not rebuild.

**Rate apportionment.** The merged conf is one stanza set, so the run's rate is
split across *all* the stanzas by the usual declared-rate weighting
(`count`/`interval` per stanza, equal where undeclared) — not evenly per pack.
A pack contributing eight stanzas therefore draws more of the rate than one
contributing a single stanza. If you want a specific ratio between two packs,
set their declared counts to express it, or run them as separate jobs.

**eventgen only.** rawreplay replays one recorded dataset and is pinned to a
single worker, and a metric pack is synthesised from a `metricgen` config
rather than from files on disk — neither has stanzas and samples to merge. A
spec mixing those is refused with `422 multi_pack_engine_unsupported`, at spec
create, spec update and run submit alike. The wizard only offers **+ Add** on
packs that can actually merge.

---

## The built bundle (what the worker consumes)

`server/bundles.build_from_pack` lints the pack, writes a `stoker.json` manifest,
and tars the pack **reproducibly** (sorted members, fixed mtime/uid/gid/mode,
zeroed gzip mtime) so an unchanged pack yields a byte-identical archive. The
tarball is sha256'd and stored content-addressed at `{BUNDLE_DIR}/<digest>.tgz`;
an identical pack dedups to the same digest.

The archive unpacks to `<pack-name>/…` (root-plus-one, which the worker's
`_find_pack_root` accepts). It contains `default/eventgen.conf` (when present),
everything under `samples/`, `pack.yaml`, the generated `stoker.json`, and — for
rawreplay — the dataset (a local `dataset:` in place, or a fetched `dataset_url`
at `dataset/replay.dat`).

`stoker.json` is exact JSON and is preferred by the worker over `pack.yaml`
(which carries the subset-parser caveats). For a rawreplay pack it carries a
`replay` block with the **bundle-relative** dataset path, `mode`, `time_multiple`,
`sourcetype`, `source` and any cadence `ts_*` hints. `dataset_url` and
`dataset_sha256` are **not** carried into the manifest — the dataset is already
embedded, so the worker never re-fetches:

```json
{
  "name": "attack-replay",
  "engine": "rawreplay",
  "estimates": {"bytes_per_event": 1591, "per_day_gb": 0.05},
  "stanzas": [],
  "sourcetypes": ["XmlWinEventLog"],
  "replay": {
    "dataset": "dataset/events.log",
    "mode": "rate",
    "time_multiple": 1.0,
    "sourcetype": "XmlWinEventLog",
    "source": null
  }
}
```

---

## Sourcing real datasets

The bundled eventgen packs (`web-access`, `aws-cloudtrail`, `aws-s3-access`,
`aws-elb-alb`, `apigw`, `flatline`) are **synthetic** — authored in-repo, so they
carry a clean Apache-2.0 licence, template to any volume and re-stamp to now. That
is the recommended default for a public pack.

When you want to replay a **real recorded capture** instead, add a
[`rawreplay` pack](#rawreplay-piston-packs) pointing `replay.dataset_url` at a
public dataset (or vendor the file and use a local `replay.dataset`). Mind the
[`dataset_url` safety rules](#dataset_url-safety) and, above all, the licence of
the source. Some useful public corpora, with their terms as of this writing
(**verify before redistributing — licences change**):

| Source | Contents | Format | Licence |
|---|---|---|---|
| [splunk/botsv3](https://github.com/splunk/botsv3) (also v1/v2) | 80+ sourcetypes: CloudTrail, VPC Flow, S3 access, GuardDuty, DNS, Sysmon, WinEventLog, Azure AD, O365 | Pre-indexed Splunk buckets + JSON export | **CC0** (public domain) |
| [splunk/attack_data](https://github.com/splunk/attack_data) | Attack captures by MITRE ATT&CK technique; Windows/Sysmon-heavy, some nginx/auditd/O365/CloudTrail | Raw log files (Git LFS) | **Apache-2.0** |
| [logpai/loghub](https://github.com/logpai/loghub) | 16+ system-log datasets: Apache, OpenSSH, Linux, Hadoop, HDFS, OpenStack, … | Raw log files | **Research-only** + citation (not for commercial redistribution) |
| [NASA-HTTP](https://ita.ee.lbl.gov/html/contrib/NASA-HTTP.html) / Calgary-HTTP (ITA) | Classic web-server access logs (NCSA combined) | Raw log files | "Freely redistributable" (1995 data) |
| [secrepo.com](https://www.secrepo.com/) | Curated security samples: web logs, network captures, threat intel | Mixed raw | **CC BY 4.0** (attribution) |
| [flaws.cloud CloudTrail](https://summitroute.com/blog/2020/10/09/public_dataset_of_cloudtrail_logs_from_flaws_cloud/) | 1.9M real CloudTrail events (attack traffic) | Gzipped CloudTrail JSON | **Unclear** — shared for community use; do not redistribute without asking the author |

Notes:

- **Best clean-licence real data:** BOTSv3 (CC0) and `attack_data` (Apache-2.0).
  BOTSv3 ships as pre-indexed Splunk buckets — extract raw events from its JSON
  export for replay; the buckets themselves are not directly replayable.
- **Splunk Technology Add-ons** (`Splunk_TA_aws`, `TA-apache_access_eventgen`,
  etc.) ship their own `default/eventgen.conf` + `samples/`, but under the Splunk
  Software Licence Agreement — fine to run locally, **not** to redistribute inside
  your own pack. Treat them as a format reference, not a data source to vendor.
- `attack_data` captures are large and stored via Git LFS: point `dataset_url` at
  the `media.githubusercontent.com/media/...` raw URL, not the GitHub HTML page
  (see the [`dataset_url` note](#rawreplay-piston-packs)).
