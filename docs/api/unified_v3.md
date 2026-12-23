# Unified API v3

EdgeWARN exposes a read-only HTTP service over artifacts published on the
filesystem by Core and NEXRAD. Start with `npm run api` (port 5000;
`npm run debug:api` uses port 3001; `PORT` overrides). **The authoritative
contract is `/api/v3/openapi.json`**, served from `src/api/openapi/v3.yaml`.
Everything in this document is a summary of that contract plus the observed
middleware behavior; where they disagree, OpenAPI and `src/api` win.

## Base, versioning, discovery

- All API v3 resources live under `/api/v3`. `/api/v3` itself returns a
  capability document:
  `{data: {version, links: {openapi, cells, modules}}, meta: {}}`, where
  `version` is `api.server.v3_api_version` (e.g. `3.2.0`). It is not
  service-gated.
- `GET /api/v3/openapi.json` returns the raw OpenAPI document as JSON,
  unmodified, with no `Cache-Control`. It is not service-gated.
- `GET /` returns `{service, version, links}`; `GET /robots.txt` disallows all
  crawlers. In production, `version` is `api.server.production_version_label`.
- There is no API v1/v2. Unknown or retired paths return 404 (see
  [Removed resources](#removed-resources)). All routes are `GET`; `HEAD` is
  implicit. `OPTIONS` is handled by CORS preflight only.
- **Everything else is read-only.** No request body is read. Only published
  files beneath the resolved base directory are served; runtime layout and
  base-directory precedence are described in
  [Core runtime](../core/README.md) and [deployment](deployment.md).

## Resources

| Path | Operation | Notes |
| --- | --- | --- |
| `/api/v3` | `getApiDiscovery` | Capability document; not gated |
| `/api/v3/openapi.json` | `getOpenApi` | Raw OpenAPI JSON; not gated |
| `/api/v3/cells` | `listCells` | Collection of cell IDs from `data/cells/cell_index.json` |
| `/api/v3/cells/{cellId}` | `getCell` | One cell-history array; `cellId` is a positive integer string |
| `/api/v3/storm-snapshots` | `listStormSnapshots` | Collection of snapshot timestamps, newest first |
| `/api/v3/storm-snapshots/{timestamp}` | `getStormSnapshot` | One storm-cell snapshot; `YYYYMMDD-HHMMSS` UTC |
| `/api/v3/stormprob-fields` | `listStormProbFields` | Collection of swept-field timestamps, newest first |
| `/api/v3/stormprob-fields/{timestamp}` | `getStormProbField` | Binary `EWSPv2U1` artifact (below) |
| `/api/v3/alert-snapshots` | `listAlertSnapshots` | Collection of alert timestamps, newest first; `source` required |
| `/api/v3/alert-snapshots/{timestamp}` | `getAlertSnapshot` | Alert snapshot; `source` required; missing file → empty `alerts` |
| `/api/v3/alerts/{alertId}` | `getAlert` | One alert; `source` required; `alertId` `[A-Za-z0-9_.:-]{1,200}` |
| `/api/v3/modules` | `listModules` | Collection of published CTAM modules |
| `/api/v3/modules/{moduleId}` | `getModule` | One CTAM module |
| `/api/v3/modules/{moduleId}/{routeId}` | `getModuleRoute` | Committed CTAM route artifact |
| `/api/v3/modules/{moduleId}/grids/{gridId}` | `listModuleGridScans` | Collection of scan times of one module grid, newest first |
| `/api/v3/modules/{moduleId}/grids/{gridId}/{timestamp}` | `getModuleGrid` | Binary `EWGRIDv1` file (below) |
| `/api/v3/radar-sites` | `listRadarSites` | Collection of NEXRAD sites; service-gated on `nexrad` |
| `/api/v3/radar-sites/{siteId}/availability` | `getRadarAvailability` | Per-elevation scan/product listing; service-gated on `nexrad` |
| `/api/v3/radar-sites/{siteId}/scans/{timestamp}/elevations/{elevation}/products/{productId}` | `getRadarField` | Binary NEXRAD `.bin.gz`; service-gated on `nexrad` |
| `/health/live` | `getLiveness` | `200 {status:"ok", requestId}` always |
| `/health/ready` | `getReadiness` | `200` ready / `503` not-ready with per-service detail |

### Path parameters

- `cellId`: `/^[1-9][0-9]*$/`.
- `timestamp`: `/^\d{8}-\d{6}$/`, parsed as UTC, round-trip validated; the
  snapshot key format is `YYYYMMDD-HHMMSS`.
- Alert `source` query: **required**, `official` or `edgewarn`; no default.
- `source=official` reads `data/Alerts/official/...` (NWS alerts acquired by
  the ingest NWS loop; official acquisition itself is outside this API);
  `source=edgewarn` reads `data/Alerts/EdgeWARN/...` (Core/CTAM-generated
  alerts). There is no alerts collection (`/alerts` alone is 404).
- CTAM `moduleId`/`routeId`: `/^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/`, no `.` or
  `..`, no pre-encoded characters, no controls.
- Radar `siteId`: `/^[A-Z0-9]{4}$/` (lowercase input is uppercased);
  `elevation`: `/^\d{1,3}(\.\d{1,2})?$/`; `productId` ∈ `api.validation.radar_products`
  (`DBZH`, `VRADH`, `WRADH`, `PHIDP`, `CCORH`, `RHOHV`, `ZDR` by default).
  Radar artifact filenames are `<SITE>_<PRODUCT>_<ELEVATION>_<TIMESTAMP>.bin.gz`
  under `gui/NEXRAD/<SITE>/<ELEVATION>/`; binary bytes are served unchanged.
- `GET /api/v3/alerts/{alertId}` filenames sanitize `:` to `_`.

## Envelopes

- **Collections** (`/cells`, `/storm-snapshots`, `/stormprob-fields`,
  `/alert-snapshots`, `/modules`, `/radar-sites`):
  `{data: [...], meta: {nextCursor}}`. No other `meta` fields.
- **Resources**: `{data: {...}, meta: {}}`.
  - `/storm-snapshots/{timestamp}` `data` is
    `{timestamp, validTime, cells}` where `validTime` is UTC ISO-8601 `Z`.
    `cells` is the complete snapshot file (`{source, product, version, modified, latest_timestamp, features}`); storm-cell records are `cells.features`.
  - `/alert-snapshots/{timestamp}` `data` is `{timestamp, validTime, alerts}`;
    missing snapshot file → `alerts: []`.
  - `/alerts/{alertId}` `data` is the stored `feature` object when present,
    else the stored registry entry.
  - `/modules/{moduleId}/{routeId}` is **not** a plain resource envelope:
    `meta` is `{moduleId, moduleVersion, routeId, cycleId, publishedAt}`.
  - `/radar-sites/{siteId}/availability` `data` maps elevation →
    `[{timestamp, validTime, products[]}]`, scans newest first, `products`
    sorted, `{}` when none.
- **Binary**: `/stormprob-fields/{timestamp}` and radar `.bin.gz` return raw
  bytes (`application/gzip`), and module grids return raw bytes
  (`application/octet-stream`); no JSON wrapper.
- The raw OpenAPI document and radar bytes are the only exceptions to JSON
  enveloping. See `docs/api/data_keys.md` for backing-file shapes and
  `docs/api/unified_v3.md`-aligned schemas in OpenAPI.

### StormProb swept fields (`EWSPv2U1`)

`/stormprob-fields` lists published timestamps (`YYYYMMDD-HHMMSS`, newest
first, from `data/stormprob/fields/field_index.json`; empty `data` when the
index is absent); invalid timestamps → 400, unpublished → 404. Both routes
require the `edgewarn` service. `/stormprob-fields/{timestamp}` streams
`data/stormprob/fields/stormprob_field_<timestamp>.bin.gz` as `application/gzip`
with `ETag`, `304`, `HEAD`, and immutable caching. One artifact per cycle,
written after the cycle's JSON snapshots commit; retained by scan age.

Layout: **gzip (level 6, `mtime=0`)** of a 64-byte little-endian header then
`uint8[rows][cols]`. Header: magic `EWSPv2U1`; `analysis_unix_ms` u64; window
start/end minutes u16 (15/60); ensemble size u16 (20); reserved u16; cell
count u32; flags u32; domain bounds 4×f32 (`first_lat`, `first_lon`, `dlat`,
`dlon`); crop origin 2×f32 (north-west pixel centre); crop shape 2×u32
(rows, cols; `0×0` means no cells). The grid matches MRMS 0.01° centres on
`[20,55]×[230,300]`, row 0 northernmost, rows step south, columns east;
`first_lat`/`first_lon`/crop origin are pixel **centres**. Values are integer
0–20 ensemble member counts; **probability = value / ensemble_size**, the
fraction of members covering the point at any time in T+0 to T+60. No
calibration; no float plane.

### CTAM module grids (`EWGRIDv1`)

`/modules/{moduleId}/grids/{gridId}` lists the scan times of one module grid
(`YYYYMMDD-HHMMSS`, newest first). A declared grid without scans returns an empty
list; an unknown module or grid → 404; a malformed identifier → 400.
`/modules/{moduleId}/grids/{gridId}/{timestamp}` streams the file as
`application/octet-stream` with `ETag`, `304`, `HEAD`, and immutable caching, and is
never compressed again. Both routes require the `edgewarn` service. The file format
is in [CTAM grids](../ctam/grids.md). StormProb's swept field is also available
here, as `stormprob` / `swept-probability`.

## Pagination

Only the collections, module grid lists included, accept `cursor` and `limit`. `limit` is
`1..api.pagination.max_limit` (default 1000) clamped, default
`api.pagination.default_limit` (default 100); `query.limit_pattern`
(default `^(?:[1-9][0-9]{0,2}|1000)$`) is enforced as a string. **Cursor is an
opaque identity** (`id`, else the item string), not an offset: items after the
cursor id are returned. `nextCursor` is the last id of the current page when
more items exist, else `null`. An unknown or pruned cursor → **400**
`INVALID_PATH` ("Cursor no longer exists; restart pagination"); restart
without a cursor. Repeated/non-string keys → 400. `api.query.allowed_params`
(default `['cursor','limit']`, plus `source` on alert routes) controls allowed
keys; values ≤ `api.query.max_value_length` (256); no other parameters are
accepted. Pagination rejects a pruned cursor with 400; restart the collection.

## Errors

RFC 9457 `application/problem+json`, `type: "about:blank"`, with `status`,
`title`, `detail`, `instance`, `requestId`, and `code` where applicable:

- 400 `INVALID_PATH` — invalid identifier, timestamp, source, cursor, query,
  or unknown query parameter. Title `Bad Request`.
- 404 `NOT_FOUND` — missing artifact or unknown route/module. Two shapes:
  unknown routes get `title: "Not Found"`, `detail: "The requested resource
  does not exist."`; missing artifacts go through the error handler with
  `title: "Bad Request"`, `code: "NOT_FOUND"`. Both `no-store`. Unknown
  collections return `data: []`, not 404 (`/cells`, snapshots, alert
  snapshots, `/modules`, `/radar-sites`); unknown alert snapshots return
  `alerts: []`; unknown `/alerts/{id}` and `/modules/...` are 404.
- 405 — known path, unsupported method; `Allow: GET, HEAD`.
- 429 — rate limit exceeded (not problem+json).
- 503 `SERVICE_NOT_ENABLED` — required service not active/degraded (below).
- 503 `INVALID_ARTIFACT`, `IN_PROGRESS`, `MODULE_ROUTE_UNAVAILABLE` —
  malformed/oversized/being-published artifacts or unavailable module route;
  `detail` is generic for 5xx. `MODULE_ROUTE_UNAVAILABLE` when a registry
  route has `available: false`.
- 503 `{error: "Request timed out"}` after `api.server.request_timeout_ms`
  (default 30000; `REQUEST_TIMEOUT_MS`); not problem+json.
- 403 `CORS_ORIGIN_DENIED` — disallowed browser origin.

**Request IDs**: `X-Request-Id` echoed back; a valid incoming
`X-Request-Id` (`[A-Za-z0-9_-]{8,128}`) is reused, else a UUID is generated.
**Caching**: collections `Cache-Control: public, max-age=<collection>`
(default 5), resources `public, max-age=<resource>` (default 60)
(`api.cache_control_max_age`); binary `public, max-age=31536000, immutable`
with weak `ETag`; JSON also carries an `ETag`, and conditional
`If-None-Match` → `304`. Errors `no-store`. `If-Modified-Since` has no effect.
**CORS**: `ALLOWED_ORIGINS` or `api.security.allowed_origins`
(default `*`); no credentials; `Vary: Origin`. **Rate limits**:
`api.rate_limits.per_second` (30/1s) and `api.rate_limits.per_minute`
(1800/1min) (`RATE_LIMIT_MAX_SEC`/`RATE_LIMIT_MAX_MIN`; `0` disables); `429`. **Security**:
helmet, compression, trusted proxies (`TRUST_PROXY_IPS`, never blanket trust; plain addresses or
IPv4 CIDR; an IPv6 trust subnet must not mask to `::`, e.g. rejected
`::ffff:10.0.0.0/8`, write `::ffff:10.0.0.0/104` or plain IPv4); production
rejects blanket `TRUST_PROXY=true`. Security headers,
timeouts, and artifact size caps are in `config/api.yaml` (`api.security`,
`api.artifacts`, `api.validation`). Path containment, no-symlink reads, and
bounded JSON/binary sizes are enforced; in-progress artifacts → 503.

## Configuration and health

Base-directory precedence: `--base-dir`, `EDGEWARN_BASE_DIR`, legacy
`--base_dir`/`BASE_DIR`, then `filesystem.yaml`. `PORT`, `ALLOWED_ORIGINS`,
`TRUST_PROXY_IPS` for deployment; `EDGEWARN_CONFIG_DIR`/`--config-dir` selects
the catalog root; configuration is validated before listener startup and all
settings require restart. See [deployment](deployment.md) and
[configuration](../core/configuration.md).

`GET /health/live` → `200 {status:"ok", requestId}`. `GET /health/ready` →
`200 {status:"ready", ...}` or `503 {status:"not-ready", ...}`; body
`{status, requestId, services}` where each service has `state`, `phase`,
`lastSeen`, `degradedChildren`. Readiness requires `data/` and `gui/` under
the runtime root **and** every service in `api.server.enabled_services`
(default `[ingest, edgewarn, nexrad]`) to be `active` or `degraded`.
Readiness reports only `ingest`, `edgewarn`, `nexrad`. States: `active`,
`stale`, `stalled`, `disabled`, `degraded`, `unsupported-schema`. Tunables:
`api.server.service_stale_after_seconds` (30) and
`api.server.service_progress_stale_after_seconds` (600). Set
`api.server.enabled_services` to the deployed topology. See
[service registry](../core/service_registry.md).

## Service gating

Analysis and module routes require `edgewarn`; radar routes require `nexrad`;
ingest is diagnostic and never gates. Gate passes when service state is
`active` or `degraded`; otherwise **503 `SERVICE_NOT_ENABLED`**
`{service, state, lastSeen}`. **Published analysis artifacts remain
accessible during producer outages**: `/cells`, `/storm-snapshots`,
`/alert-snapshots`, `/alerts` are served even when `edgewarn` is not active.
`/modules`, `/stormprob-fields`, and `/radar-sites` retain their gates. A
producer outage does not make already-published artifacts unreadable, but
readiness still reports not-ready.

## Removed resources

The API never restores retired routes from artifacts on disk. All return
RFC 9457 404, no redirects. `CHANGELOG.md` documents operator migration.

- Raster render-products, RAP display arrays, WPC surface analysis, and
  **METAR observations** have no producer or reader.
- All legacy v1/v2 paths, `/features`, `/data`, `/renders/*`, `/rap/*`,
  `/wpc/*`, `/nexrad/*`, `/colormaps`, `/health`, `/healthz`.
- Retired render/RAP/WPC/METAR product routes; unknown CTAM module routes are
  404; unavailable committed routes are 503 `MODULE_ROUTE_UNAVAILABLE`.

See [API endpoints](api_endpoints.md), [implementation](api_implementation.md),
[data keys](data_keys.md), and [deployment](deployment.md).
