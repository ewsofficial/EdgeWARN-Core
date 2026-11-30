# Service registry and heartbeat contract

The Python `src/util/runtime/services.py` is the schema owner; the Node
`src/api/services/serviceRegistry.js` mirrors it read-only. **Canonical
names: `ingest`, `edgewarn`, `nexrad`.** Each service owns
`<BASE_DIR>/state/realtime/services/<name>.json` (heartbeat) and an adjacent
`<name>.lock` (single-instance). Discovery reads **only** canonical files;
unknown/retired filenames are ignored. Registry directory also holds
`ingest-mrms-registry.json` / `edgewarn-mrms-registry.json` agreement records;
input leases live under `state/realtime/leases`.

## Roles

- **`ingest`**: independent MRMS/RAP/GLM acquisition + readiness producer +
  NWS loop. **Diagnostic only** — never proof an input is ready; **not
  route-gated**; an ingest outage does not block already-published artifacts.
- **`edgewarn`**: Core consumes readiness and publishes analysis.
- **`nexrad`**: Level-II acquisition + compressed polar products; supervises
  `NEXRAD Ingest` + `NEXRAD Render` children; `phase: supervising`;
  `degraded_children` lists crash-loop-disabled children. Optional
  `PrimaryActivityLease` `state/realtime/leases/primary-active.json` lets
  NEXRAD yield to Core's bounded activity.

## Heartbeat record (schema version 1)

Atomically published compact JSON (`util.atomic.atomic_write_json`: sibling
temp + `os.replace` + `fsync`; readers never see partial). **Required**:
`schema_version: 1`, `service` (canonical), positive integer `pid`, `run_id`,
`updated_at` (ISO-8601 UTC; naive→UTC). **Optional**: `phase` (default
`unknown`; ingest `starting|polling|acquiring|degraded|stopping`; Core
`starting|waiting|cycling|degraded`; nexrad `supervising`), `version`
(release), `last_successful_activity` (ISO-8601 UTC `null` or valid;
progress source), `degraded_children` (string array; `[]`). Unknown keys
ignored. Published immediately then every `HEARTBEAT_MIN_INTERVAL_SECONDS`
(2s ingest/Core; ~15s NEXRAD); publisher errors retry; **on clean shutdown
the heartbeat file is removed → `disabled`; on crash it lingers → `stale`.**
Services `run_id` per process. Container readiness probe:
`python -m util.runtime.healthcheck` (read-only; active/degraded accepted).

## State classification

Order; first match wins. `age = now - updated_at`.

1. **`disabled`** — file absent (never started / cleanly stopped).
2. **`unsupported-schema`** — file exists but unreadable/invalid JSON/not an
   object/`schema_version != 1`/missing or invalid required fields/`pid`
   not positive int/`service` mismatch (Node also requires service match
   filename; Python requires canonical)/`last_successful_activity` invalid/
   `degraded_children` not string array.
3. **`stale`** — `|age| > service_stale_after_seconds` (also future-skewed
   timestamps). Boundary equality not stale.
4. **`stalled`** — only when progress bound configured (Node always passes
   `service_progress_stale_after_seconds`; Python scan does not): missing
   `last_successful_activity` counts as infinitely old; applies to `ingest`
   + `edgewarn` (or any service with activity); `activity_age >
   progress_stale_after_seconds || activity_age < -service_stale_after_seconds`.
   **A fresh heartbeat does not prove work is progressing; live PIDs can be
   stalled; `stalled` still serves published artifacts.**
5. **`degraded`** — `degraded_children` non-empty. **Degraded services
   still serve and count as ready.**
6. **`active`**.

`SERVICE_STATES = active, stale, stalled, disabled, degraded, unsupported-schema`.
Node caches reads 1s per base dir. **A fresh heartbeat never overrides
staged readiness.**

## Bounds (api.yaml)

- `api.server.service_stale_after_seconds`: **30** (required, >0; no env;
  clock-skew bound too).
- `api.server.service_progress_stale_after_seconds`: **600** (required, >0).
- `api.server.enabled_services`: **`[ingest, edgewarn, nexrad]`**, subset of
  canonical; **readiness-only** (not route gating, not which workers start).
  Match deployed topology. `GET /health/ready` additionally requires `data/`
  + `gui/`. `edgewarn run core` starts no NEXRAD; NEXRAD-less runs must drop
  `nexrad`. `edgewarn run nexrad` only NEXRAD.
- Related but **not** api.yaml: heartbeat interval 2s; NEXRAD child
  `nexrad.timeouts.heartbeat_stale_seconds` 240 / `heartbeat_startup_grace_seconds`
  60; supervisor restarts `runtime.supervisor`; `runtime.nexrad_coordination.*`.

## Single-instance lock

`ServiceLock(base_dir, name)`; canonical name; `_AdvisoryFileLock`
cross-process `flock`/`msvcrt`, non-blocking, single attempt; failure →
service exits; crashed owner releases OS lock; **no stale-lock stealing; the
lock file is never read by the API; not removed on release**; lock adjacent
to heartbeat. Heartbeat removed before lock release. Separate bounded
`input_lock` (`state/input-pins.lock`, `runtime.handoff.input_lock_timeout_seconds`
30), `PrimaryActivityLease` lock, and NEXRAD per-site locks are not the
service registry.

## Route gating + readiness

`createServiceGate`; **`requiredServiceForRoute`** (longest prefix):
`/api/v3/cells→edgewarn`, `/api/v3/storm-snapshots→edgewarn`,
`/api/v3/alert-snapshots→edgewarn`, `/api/v3/alerts→edgewarn`,
`/api/v3/radar-sites→nexrad`. (`ingest` never gates; `/modules` and
`/stormprob-fields` are gated at the router but are not in this advisory map.)
Pass on
`active`/`degraded`; else **503 `SERVICE_NOT_ENABLED`** `{service, state,
lastSeen}`. **Published analysis artifacts stay readable during Core/ingest
outages** (`/cells`, `/storm-snapshots`, `/alert-snapshots`, `/alerts`);
`/modules`, `/stormprob-fields`, `/radar-sites` retain gating. Readiness
(503) is independent. See [API v3](../api/unified_v3.md).

## Correctness is not heartbeat

Core scheduling uses **committed staged readiness**
(`state/realtime/ingest/v1`, `core-start-ready`/`core-integration-ready`/
`core-final-ready`, `terminal`), registry/dependency agreement
(`ingest-mrms-registry.json`, `edgewarn-mrms-registry.json`,
`schema_version`, `contract_version`, `fingerprint`, `dependency_fingerprint`,
`run_id` match, producer `ingest`, stale check on `ingest` heartbeat
`active`/`degraded`, **not** `stalled` progress, no substitution for valid
local inputs), and exact input validation (identity, digest, contained path,
alignment, fingerprints). `runtime.consumers.core_readiness_seconds` (0.1–1).
Signals and shutdown bounded; child degradation visible in the owning
heartbeat. **Python and Node canonical names, schema version, and route maps
must agree.** See [ingestion](ingestion.md).
