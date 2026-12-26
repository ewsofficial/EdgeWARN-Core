# EdgeWARN API data keys

This document describes **backing-file shapes** used by the v3 API. The v3
contract itself — envelopes, status codes, caching, service gating — is in
[unified_v3.md](unified_v3.md) and `src/api/openapi/v3.yaml`. The v3 API wraps
most JSON resources in `data` + `meta`, extracts snapshot `alerts`, adds
`timestamp`/`validTime`, and returns CTAM module routes with structured `meta`.
Raw OpenAPI and NEXRAD binary artifacts are exceptions. There is **no METAR
route** and no WPC resource in v3; those retired products return 404.

When a route serves a file directly, the response shape is usually the same as
the file shape. Some files are passed through as-is, so producer-specific keys
may appear in addition to the fields listed here. All persisted JSON rejects
`NaN`/Infinity; non-finite legacy numbers in cell projections become `null`.
Timestamps are UTC ISO-8601; snapshot keys are `YYYYMMDD-HHMMSS`.

## Cells

### `cells/cell_index.json`

Used by `GET /api/v3/cells`.

- `cellIds` (`number[]`, sorted): known cell IDs. Non-numeric cell files are
  skipped when the index is built. Missing index → empty `data`.
- `lastUpdated` (string, ISO 8601): when the index was last written.

### `cells/{id}.json`

Used by `GET /api/v3/cells/:cellId` (`id` `/^[1-9][0-9]*$/`).

A **history array** served as-is (wrapped in `{data, meta}` by the API); each
item is a detection/tracking snapshot, chronologically ordered. Per-cell
history is written atomically from the SQLite-backed projection with
duplicate-timestamp replacement; entries with no timestamp are skipped.
Public projections omit the private `stormprob` input record and reduce
`modules.StormProb` to `{status, analysis_time, leads}`. Exact fields depend
on the pipeline; common keys:

- `id` (`number|string`): cell identifier.
- `timestamp` (string, optional): scan timestamp; `properties.timestamp` is
  popped to top level in history entries.
- `event_type` (string, optional): `ACTIVE`, `MERGE`, `SPLIT`, `DISSIPATED`.
- `tracking_mode` (string, optional): `active`, `predicted`, `decaying`,
  `dissipated`.
- `centroid` (`number[2]`, optional): `[latitude, longitude]`.
- `bbox` (`number[2][]`, optional): bounding polygon `[latitude, longitude]`.
- `num_gates` (number): radar gates in the cell.
- `max_refl` (number, optional): max reflectivity (dBZ).
- `hail_core` (`number[2][]` or null): hail-core polygon.
- `properties.morphology` (object, optional): `linearity`, `branching_factor`,
  `solidity`, `defect_max_depth`, `defect_bearing`, `aspect_ratio`.
- `merged_cells` (`number[]`, optional): non-dominant parent IDs merged in.
- `merged_to` (number, optional): child ID this cell merged into.
- `parent_ids` (`number[]`, optional): lineage parents.
- `split_from` (`number|null`, optional): split parent.
- `confidence`, `prediction_count`, `decay_scan_count` (number, optional).
- `kalman_predicted_centroid`, `kalman_state` (optional): tracking state.
- `dx`, `dy`, `dt` (number, optional): displacement meters + seconds since
  previous observation.
- `alerts` (string array, optional): matched NWS alert IDs.
- `modules` (object, optional): CTAM outputs, incl. `modules.StormProb`
  `{status, analysis_time, leads}` with per-lead `{lead_minutes, valid_time,
  status, reason?, east_km?, north_km?, predicted_centroid?, polygon?}`
  (`east_km`/`north_km`/`predicted_centroid`/`polygon` when `status == ok`,
  else `reason`); producer-specific extra keys may appear on raw files.

## Stormcell snapshots

### `stormcells/stormcell_index.json`

Used by `GET /api/v3/storm-snapshots`.

- `timestamps` (`string[]`, sorted): `YYYYMMDD-HHMMSS`. The API returns
  newest first. Missing index → empty `data`.
- `lastUpdated` (string, ISO 8601).

### `stormcells/stormcells_{timestamp}.json`

Used by `GET /api/v3/storm-snapshots/:timestamp`. The on-disk file is served
as-is (no `timestamp`/`cells` member on disk); the API responds
`{data: {timestamp, validTime, cells}, meta: {}}` where `cells` is the whole
file. Current producer shape:

- `source` (`"Edgemont Weather Service"`)
- `product` (`"EdgeWARN Storm Cells"`)
- `version` (release version string)
- `modified` (string): UTC ISO 8601 `Z`, snapshot publication time.
- `latest_timestamp` (string): latest storm-cell data time; may differ from
  `modified`.
- `features` (`object[]`): storm-cell records; keys as in
  [Cells](#cellsidjson), with public `modules.StormProb` projection; private
  `stormprob` omitted.

Do not assume a top-level `timestamp` or `cells` member in the backing file;
read `features`, not `cells`, inside it.

## Official NWS alerts

Official alerts are NWS GeoJSON features acquired by the ingest NWS loop;
acquisition is outside this API. `source=official`. Official and EdgeWARN alert
files are compact JSON; do not parse them by line.

### `Alerts/official/ids/{safe_alert_id}.json`

Used by `GET /api/v3/alerts/:alertId?source=official`. The producer's
`safe_alert_id` replaces `:` and `/` with `_`; the API maps `:`→`_` and
`alertId` cannot contain `/`. The stored file is a registry entry; the API
returns nested `feature` when it exists, else the entry.

- `id` (string): source alert id, typically the full NWS alert URL; `urn_oid`
  is used for registry keys/safe filenames.
- `first_seen`, `last_seen` (ISO 8601): first/last observed.
- `expires` (`string|null`): expiration when available.
- `feature` (object): GeoJSON `Feature` (`type`, `geometry` `|null`,
  `properties` CAP metadata incl. `id`, `event`, `headline`, `severity`,
  `effective`, `expires`, `description`, `instruction`, `affectedZones`...).
- `tornado upgrade`: `Tornado Emergency` / `PDS Tornado Warning` derived
  snapshot names appear in official snapshots.

### `Alerts/official/timestamps/{timestamp}.json`

Backs `GET /api/v3/alert-snapshots/:timestamp?source=official`. On-disk
wrapper `{timestamp, count, alerts}`; **the API returns only `alerts`**;
missing file → `[]`. `timestamp` `YYYYMMDD-HHMMSS` for the filename and the
wrapper's ISO 8601 snapshot time. Each `alerts[]` item:

- `id` (string): alert identifier (URN portion of the NWS id).
- `name` (`string|null`): event name.
- `urn_oid` (string): `urn:oid` identifier (same as `id`).
- `effective`, `expires` (`string|null`, ISO 8601).
- `severity` (`string|null`, optional).
- `geometry` (`object|null`, GeoJSON).

## EdgeWARN alerts

Core/CTAM-generated alerts. `source=edgewarn`. See `docs/ctam` for producing
modules; alert files are retained `nws.edgewarn_alert_retention_minutes`
(default 360).

### `Alerts/EdgeWARN/ids/{safe_alert_id}.json`

Used by `GET /api/v3/alerts/:alertId?source=edgewarn`.

- `alert_type` (string): e.g. `severe_weather`, `flash_flood`.
- `source` (string): producing CTAM module.
- `id` (string): stable alert id.
- `cell_id` (string): associated cell.
- `geometry` (`number[2][]`): `[latitude, longitude]` polygon.
- `effective`, `expires` (ISO 8601): activation/expiration.
- `severity` (string, default `warning`).
- `threats` (object): module-specific threat metadata.

### `Alerts/EdgeWARN/timestamps/{timestamp}.json`

Backs `GET /api/v3/alert-snapshots/:timestamp?source=edgewarn`. On-disk
wrapper `{timestamp, count, alerts}`; **the API returns only `alerts`**;
missing file → `[]`. Each `alerts[]` item contains `id`, `severity`. `count`
is active-alert count; `timestamp` snapshot time ISO 8601.

## CTAM modules

### `ctam/public/registry.json`

Used by `GET /api/v3/modules`. `schema_version == 1`, `modules[]`, exact keys,
`href` exact `/api/v3/modules/<id>`, 1–16 `routes`. Module
`{id, name, version, href, routes: [{id, description, href, available}]}`.
Missing registry → `data: []`; malformed → 503 `INVALID_ARTIFACT`.

### `ctam/public/modules/{moduleId}/{routeId}.json`

Used by `GET /api/v3/modules/{moduleId}/{routeId}`. `schema_version == 1`,
exact keys, `module_id`/`route_id` match, `module_version` non-empty (it may be
older than the registry's after a version change whose next run failed), `cycle_id`
non-empty, `published_at` ISO. `available: false` or missing artifact → 503
`MODULE_ROUTE_UNAVAILABLE`. Response `meta`:
`{moduleId, moduleVersion, routeId, cycleId, publishedAt}`.

### `ctam/public/grids/{moduleId}/{gridId}/index.json`

Used by `GET /api/v3/modules/{moduleId}/grids/{gridId}`. `timestamps`
`YYYYMMDD-HHMMSS`, `lastUpdated`. Written for every declared grid, also without
files; missing index → 404.

### `ctam/public/grids/{moduleId}/{gridId}/{timestamp}.bin.gz`

Used by `GET /api/v3/modules/{moduleId}/grids/{gridId}/{timestamp}`. Binary
`EWGRIDv1`: an 80-byte plain header, then one gzip stream of `uint8` or `int16`
values. Despite its name the file is not itself a gzip file. Full contract:
[CTAM grids](../ctam/grids.md).

## StormProb swept fields

### `stormprob/fields/field_index.json`

Used by `GET /api/v3/stormprob-fields`. `timestamps` `YYYYMMDD-HHMMSS`
(canonical cycle keys matching `stormcell_index.json`); newest first; missing
index → empty `data`; retained by scan age.

### `stormprob/fields/stormprob_field_{timestamp}.bin.gz`

Used by `GET /api/v3/stormprob-fields/{timestamp}`. Binary `EWSPv2U1`,
`application/gzip`. **gzip level 6, `mtime=0`, of a 64-byte little-endian
header + `uint8[rows][cols]` member counts (0–20); probability = count /
ensemble_size (20).** Header: magic `EWSPv2U1`, `analysis_unix_ms` u64, window
start/end u16 (15/60), ensemble u16, reserved u16, cell count u32, flags u32,
domain 4×f32, crop origin 2×f32, crop shape 2×u32; `0×0` no cells. Grid =
MRMS 0.01° centres on `[20,55]×[230,300]`, row 0 northernmost, rows south,
columns east; values at pixel **centres**. Full contract:
[unified_v3.md](unified_v3.md).

## NEXRAD radar artifacts

### `gui/NEXRAD/<SITE>/<ELEVATION>/<SITE>_<PRODUCT>_<ELEVATION>_<TIMESTAMP>.bin.gz`

Used by `GET /api/v3/radar-sites/{siteId}/scans/{timestamp}/elevations/{elevation}/products/{productId}`.
Binary gzip-compressed polar field served unchanged; `SITE` 4-char, `ELEVATION`
`\d{1,3}(\.\d{1,2})?`, `TIMESTAMP` `YYYYMMDD-HHMMSS`, `PRODUCT` ∈ `DBZH`,
`VRADH`, `WRADH`, `PHIDP`, `CCORH`, `RHOHV`, `ZDR`. Site listing reads
`radarAvailability`; availability reads scan directories. NEXRAD binary format
is coordinated writer/reader; see `src/NEXRAD` and `config/nexrad.yaml`.

## Removed

METAR observations, WPC surface analysis, raster render-products, RAP display
arrays, legacy v1/v2 paths, `/features`, `/data`, `/renders/*`, `/rap/*`,
`/wpc/*`, `/nexrad/*`, `/colormaps`, `/health`, `/healthz`, and retired
render/RAP/WPC/METAR product routes return 404. See
[unified_v3.md](unified_v3.md).
