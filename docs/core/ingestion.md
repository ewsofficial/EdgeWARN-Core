# Weather acquisition and Core readiness

`run_ingest.py` independently acquires MRMS, RAP, and scan-time GLM; **Core
never performs realtime remote discovery** and consumes exact validated
readiness records. NEXRAD owns separate Level-II acquisition/rendering.
NWS alerts run in a background thread beside acquisition. Historical
processing uses the staged Core coordinator with an isolated runtime root.
Start ingest before Core. `--mrms-core-only` disables RAP + GLM + NEXRAD;
`--disable-glm`; `--disable-nws`; both choices must agree ingest/Core.

## MRMS (schema v2 registry)

`config/ingest.yaml`, schema `ingest.v2.schema.json`, `schema_version: 2`.
Release-owned `src/common/ingest/mrms/core-contract.json`. Three **protected**
detection/check inputs, code-owned, cannot be disabled or redefined:

1. `MRMS_MergedReflectivityQCComposite_00.50`
2. `MRMS_PrecipFlag_00.00`
3. `MRMS_ProbSevere`

`mrms.products` adds **18 optional** products. **Product identity** = full
upstream name incl. elevation `MRMS_<base>_<DD.DD>`; local directory strips
only final elevation; `MRMS_ProbSevere` special; case-insensitive path
collisions + reserved duplicates rejected; `MRMS_*_DIR` legacy aliases
supported through 3.x (canonical generated paths only while products enabled;
`fs.MRMS_PATHS[...]`/`getattr` for hyphenated names); **raw acquisition
never adds a public API/render product**; **mandatory integration** separate
(13 StormProb MRMS products + RAP + GLM when enabled); `schema_version: 1`
v1 trees rejected with migration hint (`edgewarn migrate-mrms`, see
[migration](mrms_migration.md)).

**Sources**: S3 `noaa-mrms-pds`, region `CONUS`/`ProbSevere`, date folders,
UTC, listing windows (`scheduler.s3_lookback_hours`, `scheduler.ingest_*`,
`listing_*` bounds, `runtime.ingest`); **S3 first, HTTPS fallback**
(NCEP `https://mrms.ncep.noaa.gov/data/2D`, ProbSevere `/data/ProbSevere`;
`ncep_https.*`; `match_window_seconds`); ProbSevere own JSON source + grammar
(previous-hour marker across midnight); `mrms.downloads.max_concurrency`
**1–64, default 8**; `mrms.downloads.optional_timeout_seconds` **default 30,
≤3600**; `mrms.decompress_chunk_size_bytes`; `mrms.remove_old_files`;
`mrms.cleanup_max_age_minutes`. Discovery bounded (`listing_page_size`,
`listing_max_pages`, `listing_max_objects`, `pending_max_jobs` backpressure,
no advancing incomplete cursor; `listing_*` overflow backpressure).

**Exact-time selection**: canonical even-minute UTC scan times; encoded
timestamps (not mtime); `exact` matching; per-product tolerances
(`mrms_tolerance_seconds`, `goes_tolerance_seconds`, `rap_max_age_seconds`);
future bounded; **previous history strictly earlier, never arbitrary latest,
missing current never substitutes**; `previous_optional`/`previous_detection`;
`role=current|previous`; **one committed observation cannot be replaced with
conflicting bytes; mirrors share one input identity; `InputIdentityConflict`.**

**Acquisition**: unique staging `state/mrms/staging`, `.part`, full-length +
gzip CRC/EOF checks, **GRIB2 validation** (edition 2, message lengths,
section framing 1–7, `7777`, ecCodes decode ≥1 value, no undecodable/empty),
**ProbSevere GeoJSON FeatureCollection validation**, payload digest, atomic
publish (`os.link`, no overwrite, existing revalidated), quarantine
(`state/mrms/quarantine`, bounded **16 entries / 64 MiB**, malformed payloads),
staging GC, **retry** `runtime.ingest.retry_*` + S3 bounded retry, **timeouts**
listing/download/decode/auxiliary, `scan_deadline_seconds`, shutdown bound;
`runtime.ingest` `listing_concurrency`, `download_concurrency`,
`decode_concurrency`, `auxiliary_concurrency`, `pending_max_jobs`,
`retry_max_attempts`, `retry_initial_seconds`, `retry_max_seconds`,
`retention_minutes`, `disk_budget_mb`, `shutdown_timeout_seconds`,
`reconcile_interval_seconds`, `*_timeout_seconds`. **Protected products
scheduled first; optional work reserves a slot; optional deadline at batch
entry; optional cannot revise final snapshot.** Async with intentional sync
fallback; caches reset across gaps/errors.

## RAP

`synoptic_rap.rap` (`schema_version` 1). Analysis-hour timestamps; `bucket
noaa-rap-pds`; `rap.t{HH}z.awp130pgrbf00.grib2`; NOMADS HTTPS fallback;
`RAP.<date>-<HH>z...` local; **freshness `max_age_minutes` 180, bounded
backward search `lookback_step_hours` 1, `max_files` 3**; reuse of one
analysis preserves committed identity; GRIB2 validation; atomic; retention;
invalid local removed or `preserve_existing`; `nomads_*`. RAP acquisition
participates in `core-integration-ready` unless `mrms_core_only`. RAP
decoded-field cache `data/cache/rap_fields`. **ABI imagery acquisition is
removed.**

## Scan-time GLM

`goes` (`noaa-goes19`, `GLM-L2-LCFA`, `GOES_GLM_DIR`, `max_files_per_spec`,
`max_entries`, `hour_lookback`, `cleanup_max_age_minutes`,
`bucket_path_pattern`); `data/GOES_GLM`. Per scan: S3 `(dt-1min, dt]` flashes,
**NetCDF `flash_lat`, `flash_lon`, `flash_energy` shape + finiteness +
cycle alignment**, merge, atomic publication, inventory-owned observations
never replaced, staged before immutable publication; `family=goes`, `'GLM'`;
`goes_tolerance_seconds` **1200**; `family=rap`/`goes` separate auxiliary
slots; participates in `core-integration-ready` unless `--disable-glm`;
**both choices must agree ingest/Core**. `--disable-glm` controls Core
lightning acquisition. `mrms_core_only` disables it. `GOES/ABI` removed.

## NWS alerts

Background daemon thread `nws-alerts` (`src/util/runtime/nws_loop.py`)
downloads active-alert feed `nws.active_alerts_url`
(default `https://api.weather.gov/alerts/active`) every
`runtime.background_intervals.nws_seconds` **60**, **never inside** the
MRMS/RAP/GLM path; failure can't delay acquisition/readiness; backoff.
`nws.dropped_events` blocklist dropped one-way; UGC zones → geometry
(`nws.geomapper`; `zone_sync`); **deduplicated registry reconciled against
active ID set**; `nws.registry_ttl_hours` **6**; `nws.edgewarn_alert_retention_minutes`
**360** for Core alerts. `<BASE_DIR>/data/Alerts/official/` `ids/` +
`timestamps/`, `<BASE_DIR>/data/Alerts/EdgeWARN/`. **Zone assets operator
prerequisite**: `edgewarn sync-nws-zones --apply`; **ingest refuses to start
(exit 1)** without assets unless NWS disabled. `--disable-nws`
(`runtime.run.disable_nws`); `--mrms-core-only` disables NWS. Core matching
reads published registry; Core does not itself fetch official alerts (it can
consume externally published ones). Cell matching rejects stale snapshots
(`detection.alert_matching.snapshot_max_age_seconds` **600**) + expired
warnings incl. cached. **Tornado upgrade** `nws.tornado_upgrade`. NWS
fetching degraded state `degraded_children` `nws-alerts`. `nws.dropped_events`
list. `docs/ctam` alerts produced by Core are separate.

## Durable handoff and retention

`InputInventory.commit_input()` persists validated **`input_id`, `sha256`,
source `path`, `source_locator`, `remote_version`, `analysis_time` (encoded
UTC, exact), `family`, `product`, `source`, `role`, `validated`, provenance,
`fingerprint`, `run_id`, `schema_version`, `kind`, `published_at`, `validation`**
under `state/realtime/ingest/v1/inputs/`, atomic; reconciliation validates
existing observations, adopts explicitly enumerated sources through payload
validator, completes interrupted retention, rehashes on restart; **no render
outbox.** `state/realtime/ingest/v1/`.

**Staged readiness order**: `core-start-ready` (detection check + protected
+ previous history, immutable selections) → `core-integration-ready`
(pinned + mandatory incl. enabled StormProb + RAP + GLM) → `core-final-ready`
(pinned + successful aligned optional + history; **optional dispositions
`available|failed|expired`; `optional_timeout_seconds`; bounded; cannot be
revised by late arrivals; optional can't fail whole cycle**). `terminal`
records explain skipped/expired/abandoned. Core consumes exact product/
family/role selections; missing current data never selects arbitrary latest;
required missing sources fail closed; **frozen dependency fingerprints
must match**; previous history strictly earlier. **Ordered staged flow
detection → integration → final optional.**

**Bounded cross-process input lease** shared publication/selection/worker
pins/retention; **`runtime.handoff.input_lock_timeout_seconds` 30**;
`state/input-pins.lock`. **Reference-aware retention**: only unreferenced
observations outside rediscovery window retire; identity tombstones before
deletion + restart reconciliation; live phases, worker pins, previous
history, `protected_products` preserved; retention minutes cover discovery
window; disk budget; newest-per-product; `family_before`; compaction;
pins swept safely; cache validation by file versions; source time from
encoded data; **nothing outside resolved root; no automatic retirement
purge; existing retired files operator-owned.** Ingest timer errors retry
next poll; deferred cleanup flushed by realtime maintenance; Core checks
local readiness at consumer cadence (`runtime.consumers.core_readiness_seconds`
**0.1–1**), bounded cycle waits (`runtime.cycle.max_cycle_seconds`, retry
policy), transient failures retried.

## NEXRAD + storage

Level-II bounded scans, per-site timeouts, worker heartbeats, stale-worker
recovery, staged writes, retention; `data/NEXRAD_Level2`;
`gui/NEXRAD/<SITE>/<ELEVATION>` compressed polar + manifests;
`nexrad.gui` render cadence/retention; **only NEXRAD owns `gui/NEXRAD`
cleanup**; v3 radar serves bytes unchanged. **Atomic publication everywhere;
shared umask/group permissions** so independent Node can read. Core can
match published official alerts; this runtime contains no official-alert
acquisition service. `runtime.*`, `nexrad.*`, `scheduler.*`,
`synoptic_rap.*`, `nws.*`. See [configuration](configuration.md),
[integration](integration.md), [service registry](service_registry.md),
[migration](mrms_migration.md), [production hardening](production_hardening.md).
