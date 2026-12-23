# API implementation

The Node API is an ES-module Express service (`src/api`, port 5000,
`npm run api`; 3001 debug). It deploys separately from the Python pipeline and
reads **only published files** under the resolved runtime root; it never calls
Core/NEXRAD/ingest directly and performs no artifact generation.

## App construction (`src/api/app.js`)

`createApp()`/`createApp(config)`:

1. `requireCompletedMigration(configDir)` — refuse startup when an MRMS
   migration journal is incomplete or corrupt.
2. `validateAllConfigs(configDir)` — validate every catalog against its schema
   before listener startup.
3. Resolve base directory, CLI/env settings, allowed origins, trust proxy
   (`src/api/config/index.js`); `GET` of `api.yaml` yields `config.api`.
   `loadConfig` + `resolveBaseDir`. Redacted diagnostics are published
   (`apiConfigPublic`); secrets never logged. Trust-proxy parsing rejects
   blanket trust and unsafe IPv6 subnets; production rejects `TRUST_PROXY=true`.
4. Read `src/api/openapi/v3.yaml`; build `ArtifactRepository` roots
   `{data, gui}` with `api.artifacts.size_limits_bytes`, `json_cache`,
   `list_limit`.
5. `createServiceRegistry` (`src/api/services/serviceRegistry.js`) with
   `staleAfterSeconds: api.server.service_stale_after_seconds`,
   `progressStaleAfterSeconds: api.server.service_progress_stale_after_seconds`.
6. `createAnalysisService(repository)`, `createAncillaryServices(repository,
   {validation})`, `createModulesService(repository)`.

### Middleware order

`requestId` → `createAccessLog` (`api_access` JSON; route template or
`unmatched`) → `securityMiddleware` (`helmet` CSP `defaultSrc` +
`strictTransportSecurity`, `compression` skipping `compression_skip_media`)
→ `createCors` → `createRateLimiters` (per-second + per-minute;
`RATE_LIMIT_MAX_SEC`/`RATE_LIMIT_MAX_MIN`; 429) → `requestTimeout`
(`api.server.request_timeout_ms`, default 30000; `REQUEST_TIMEOUT_MS`; 503
`{error}`) → app routes → `/api/v3` router → `notFound` → `errorHandler`.

- **CORS**: no `Origin` → no CORS headers; `*` or exact allowed origin echo;
  disallowed origin → 403 `CORS_ORIGIN_DENIED`; `credentials: false`;
  methods `GET, HEAD, OPTIONS`; `maxAge` 600; `Vary: Origin`; preflight 204.
  `ALLOWED_ORIGINS`.
- **`requestId`**: `X-Request-Id` reused if `/^[A-Za-z0-9_-]{8,128}$/`, else
  UUID; echoed on response and in problem bodies; allowed request header.
- **`notFound`**: 404 problem+json `no-store`, `title: "Not Found"`.
- **`errorHandler`**: RFC 9457 `application/problem+json`, `no-store`,
  `type: "about:blank"`, `code` when present, `instance`, `requestId`;
  5xx `detail` genericized; `ArtifactError` status mapping
  (`NOT_FOUND`→404, `INVALID_PATH`→400, `INVALID_ARTIFACT`/`IN_PROGRESS`/
  `MODULE_ROUTE_UNAVAILABLE`→503); `api_error` JSON log; headers not sent
  guard. **Express's default weak `ETag` applies to `res.json` responses and
  `req.fresh` yields `304`.**
- App-level routes (ungated): `GET /` (`service`, `version`, `links`),
  `GET /robots.txt`, `GET /health/live`, `GET /health/ready`.
  `GET /health/ready` requires `data/`, `gui/`, and every
  `api.server.enabled_services` ∈ {`active`, `degraded`}; returns
  `{status, requestId, services}` with `{state, phase, lastSeen,
  degradedChildren}`; 503 `not-ready`.
- `GET /health/live` always `200 {status:"ok", requestId}`.
- `production_version_label` in production.

## v3 router (`src/api/routes/v3/index.js`)

Mounted at `/api/v3`. Registration order: `validateQuery` → `GET` routes →
`methodNotAllowed` → 404. Routes and exact behavior are in
[Unified API v3](unified_v3.md); per-route caching/errors in
`src/api/openapi/v3.yaml`. `resourcePaths` derives known-path matching from
OpenAPI `paths`, so OpenAPI, routes, and tests must agree.

- **Query validation**: `api.query.allowed_params` (`cursor`, `limit`; `source`
  added on `/alert-snapshots`, `/alert-snapshots/:timestamp`, `/alerts/:id`);
  non-string, repeated, over-long (`max_value_length`), unknown keys → 400;
  `limit` against `api.query.limit_pattern`.
- **Pagination** `src/api/services/validation.js::page`: in-memory, identity
  cursor, `api.pagination.default_limit`/`max_limit`; pruned cursor → 400
  `INVALID_PATH`.
- **Service gating** `src/api/middleware/serviceGate.js::createServiceGate`:
  `requireService('edgewarn')` / `requireService('nexrad')`; passes on
  `active`/`degraded`; else 503 `SERVICE_NOT_ENABLED`. **Published analysis
  artifacts remain readable during Core/ingest outages**; `modules` and
  `stormprob-fields` retain gating; `nexrad` routes require `nexrad`. `GET /`
  and `/api/v3/openapi.json` ungated; ingest never gates. 1s cache on
  service-state reads. `GET /health/ready` uses the same states independently.
- **Method handling**: `Allow: GET, HEAD`, `405` on known paths; `400` wins
  over `405`; `HEAD` no body.

## Services

### `services/analysis.js`

Reads `data/cells`, `data/stormcells`, `data/Alerts`, `data/stormprob/fields`:

- `listCells` from `cell_index.json.cellIds`; `NOT_FOUND`→[].
- `listStormSnapshots` from `stormcell_index.json.timestamps`, newest first;
  `NOT_FOUND`→[].
- `getStormSnapshot` reads `stormcells_<ts>.json`; wraps `{timestamp,
  validTime, cells}`; **`cells` = complete snapshot file; records at `cells.features`**; snapshot-level
  keys (`source`, `product`, `version`, `modified`, `latest_timestamp`) live
  inside `cells`. `NOT_FOUND`→404; `IN_PROGRESS`→503; `INVALID_ARTIFACT`→503.
- `getCell` reads `data/cells/<id>.json` history array; id `/^[1-9][0-9]*$/`.
- `listAlertSnapshots` / `getAlertSnapshot` / `getAlert`: `source` `official`
  → `data/Alerts/official`, `edgewarn` → `data/Alerts/EdgeWARN`; snapshot
  files `timestamps/<ts>.json`, ids `ids/<safe-id>.json`; snapshot `alerts`
  array extracted; missing snapshot→`alerts: []`; `alertId` validated; `.`
  `..`, `__proto__`, `constructor`, `prototype` rejected; `:`→`_`.
- `listStormProbFields`, `getStormProbField` (binary, `stormprob_field_<ts>.bin.gz`).

### `services/ancillary.js`

Reads `gui/NEXRAD`; `radarAvailability`; `radarField`; `listRadarSites`;
`api.validation.radar_products`; `NOT_FOUND`→404/`[]`, `INVALID_PATH`→400.

### `services/modules.js`

Reads `data/ctam/public/registry.json`, `schema_version==1`, allowlisted ids,
`href` exact, `available`; `modules/<id>/<route>.json`, `schema_version==1`,
cycle ids, `publishedAt`, strict exact-key validation; `NOT_FOUND`→404,
`INVALID_ARTIFACT`→503, `MODULE_ROUTE_UNAVAILABLE`→503. `listGridScans` and
`getGrid` read `grids/<id>/<grid>/index.json` and `<timestamp>.bin.gz`; a missing
index means the grid is not declared (404), whatever files remain.

### `services/serviceRegistry.js`

`CANONICAL_SERVICE_NAMES = ingest, edgewarn, nexrad`; reads
`state/realtime/services/<name>.json`; schema-version-1 validation; state
classification; `requiredServiceForRoute`; see
[service registry](../core/service_registry.md).

## `repositories/artifactRepository.js`

Path containment, safe segments, symlink rejection (`lstat`, no follow),
regular-file checks, size caps, bounded JSON cache invalidated by
`size`/`mtime`/`ino`, directory listing cap (`api.artifacts.list_limit`),
`NOT_FOUND`, `IN_PROGRESS`, `INVALID_ARTIFACT`. `openFile` returns `{stream
factory, size, etag}`; handles opened `O_RDONLY|O_NOFOLLOW`; closed in
`finally`. Weak `ETag` = `W/"<size>-<mtimeMs>-<ino>"`.

## `streamArtifact.js`

`streamArtifact(req, res, opened, contentType, headers, cacheHeaders)`: sets
`Content-Type`, `Content-Length`, `Cache-Control`, `ETag`, applies `req.fresh`
→ `304`, `HEAD` no body, streams with `pipeline`, closes handles in `finally`,
swallows client disconnects. Read-only full-artifact streaming with immutable
caching; `Content-Length`; `HEAD`; conditional `If-None-Match`; byte-size
cap applies. (No `Range`/`Content-Range`/`206` partial content is emitted;
complete bytes are served.)

## Configuration (`src/api/config/index.js`)

Loads `api.yaml`, `filesystem.yaml`; `api.*` validated; CLI `--base-dir`,
env `EDGEWARN_BASE_DIR`, legacy `BASE_DIR`, then `filesystem.yaml`; `PORT`;
`REQUEST_TIMEOUT_MS`; `ALLOWED_ORIGINS`; `TRUST_PROXY_IPS`; no unknown keys;
redacted diagnostics; `api.server.enabled_services`, `v3_api_version`,
`production_version_label`, `openapi_spec`, `service_stale_after_seconds`,
`service_progress_stale_after_seconds`, `request_timeout_ms`; `api.query.*`;
`api.pagination.*`; `api.cache_control_max_age.*`; `api.artifacts.*`;
`api.security.*`; `api.validation.radar_products`. `npm run validate-config`
runs `scripts/validate-config.js`.

See [API v3](unified_v3.md), [data keys](data_keys.md),
[deployment](deployment.md).
