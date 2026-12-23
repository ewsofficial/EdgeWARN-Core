# Public API endpoints

The supported HTTP surface is API v3 under `/api/v3`. Start with `npm run api`
(port 5000). The authoritative contract is `/api/v3/openapi.json`, generated
from `src/api/openapi/v3.yaml`. Legacy v1/v2 and retired render/RAP/WPC/METAR
routes return RFC 9457 404 responses with no redirects.

All routes are `GET` (plus implicit `HEAD`); known paths with other methods
get `405 Allow: GET, HEAD`. Responses are `{data, meta}` JSON; application
errors are `application/problem+json`; `X-Request-Id` is preserved or
generated. Analysis/module routes require the `edgewarn` service; radar routes
require `nexrad`; published analysis artifacts stay readable during producer
outages; service `active`/`degraded` passes. Collections paginate with opaque
`cursor` + `limit`, `meta.nextCursor`. Full detail in
[Unified API v3](unified_v3.md).

## Resources

**Cells and snapshots** (service `edgewarn`, published-artifact access retained):

- `GET /api/v3/cells` — collection of `cell_index.json` `cellIds` (numeric
  order as indexed); `cursor`/`limit`.
- `GET /api/v3/cells/{cellId}` — one cell-history array `data/cells/{id}.json`;
  positive integer id; 404 if unpublished.
- `GET /api/v3/storm-snapshots` — collection of `stormcell_index.json`
  `timestamps`, `YYYYMMDD-HHMMSS`, newest first; `cursor`/`limit`.
- `GET /api/v3/storm-snapshots/{timestamp}` — `{data: {timestamp, validTime,
  cells}, meta: {}}`; `cells` is the complete snapshot file; storm-cell records are `cells.features`; 400 invalid
  timestamp, 404 unpublished.
- `GET /api/v3/stormprob-fields` — collection of `field_index.json`
  `timestamps`, newest first; empty when the index is absent; `cursor`/`limit`.
- `GET /api/v3/stormprob-fields/{timestamp}` — binary `EWSPv2U1` gzip field
  (see [Unified API v3](unified_v3.md)); `application/gzip`, `ETag`, `304`,
  `HEAD`, immutable cache; 400/404/503.

**Alerts** (service `edgewarn`, published-artifact access retained):

- `GET /api/v3/alert-snapshots?source=...` — collection of snapshot
  timestamps, newest first; `cursor`/`limit`.
- `GET /api/v3/alert-snapshots/{timestamp}?source=...` — `{data:
  {timestamp, validTime, alerts}, meta: {}}`; missing file → `alerts: []`.
- `GET /api/v3/alerts/{alertId}?source=...` — one alert; official returns the
  nested `feature`, 404 if unknown.
- `source` is **required** on all three: `official` (NWS alerts in
  `data/Alerts/official/`) or `edgewarn` (Core/CTAM alerts in
  `data/Alerts/EdgeWARN/`). There is no `/alerts` collection.
- EdgeWARN alerts: `alert_type`, `source`, `id`, `cell_id`, `geometry`,
  `effective`, `expires`, `severity`, `threats`. Official alerts are NWS
  GeoJSON features with CAP properties. See
  [data keys](data_keys.md).

**CTAM modules** (service `edgewarn`; retained gate):

- `GET /api/v3/modules` — collection of published modules from
  `data/ctam/public/registry.json`; `cursor`/`limit`.
- `GET /api/v3/modules/{moduleId}` — one module `{id, name, version, href,
  routes: [{id, description, href, available}]}`; 400/404.
- `GET /api/v3/modules/{moduleId}/{routeId}` — committed artifact
  `data/ctam/public/modules/{id}/{routeId}.json`;
  `meta: {moduleId, moduleVersion, routeId, cycleId, publishedAt}`, where
  `moduleVersion` is the version that produced the payload; 404 unknown
  route; **503 `MODULE_ROUTE_UNAVAILABLE`** when `available: false` or the
  artifact is missing; malformed → 503 `INVALID_ARTIFACT`. Module lists come
  from Core's publication; CTAM itself is documented in
  [CTAM](../ctam/README.md).
- `GET /api/v3/modules/{moduleId}/grids/{gridId}` — collection of scan times from
  `data/ctam/public/grids/{moduleId}/{gridId}/index.json`, newest first;
  `cursor`/`limit`; 404 unknown grid; malformed index → 503 `INVALID_ARTIFACT`.
- `GET /api/v3/modules/{moduleId}/grids/{gridId}/{timestamp}` — binary `EWGRIDv1`
  file (see [CTAM grids](../ctam/grids.md)); `application/octet-stream`, `ETag`,
  `304`, `HEAD`, immutable cache; 400/404/503.

**Radar** (service `nexrad`; gated):

- `GET /api/v3/radar-sites` — collection of four-character sites under
  `gui/NEXRAD`; `cursor`/`limit`.
- `GET /api/v3/radar-sites/{siteId}/availability` — per-elevation scan list:
  `{elevation: [{timestamp, validTime, products}]}`.
- `GET /api/v3/radar-sites/{siteId}/scans/{timestamp}/elevations/{elevation}/products/{productId}`
  — binary `.bin.gz` compressed polar field; `application/gzip`, `ETag`,
  `304`, `HEAD`, immutable cache; `productId` ∈ `DBZH`, `VRADH`, `WRADH`,
  `PHIDP`, `CCORH`, `RHOHV`, `ZDR`. NEXRAD product format and rendering are
  documented in `src/NEXRAD` and `config/nexrad.yaml`.

**Discovery and health:**

- `GET /api/v3` — capability document with `openapi`, `cells`, `modules`
  links.
- `GET /api/v3/openapi.json` — raw OpenAPI document.
- `GET /health/live` — `200 {status:"ok"}`.
- `GET /health/ready` — `200 ready` / `503 not-ready`; checks `data/`, `gui/`
  and `api.server.enabled_services` (`ingest`, `edgewarn`, `nexrad`;
  `active`/`degraded` required).

## Cross-cutting behavior

- `X-Request-Id`; `ETag`/`If-None-Match` (304); `Cache-Control`
  (`api.cache_control_max_age`, defaults 5/60/31536000); `no-store` on
  errors; HEAD; immutable caching on binary; `Allow: GET, HEAD`.
- Unknown query parameters → 400; `api.query.allowed_params`
  (`cursor`,`limit`, plus `source` on alerts); `api.query.limit_pattern`
  (default `1..1000`); `api.pagination` (`default_limit` 100, `max_limit`
  1000); pruned cursors → 400.
- CORS (`ALLOWED_ORIGINS`, no credentials), rate limits (429), request timeout
  (503 `Request timed out`), helmet/security headers, trusted proxies.
- Path containment, no-symlink reads, bounded sizes
  (`api.artifacts.size_limits_bytes`), `IN_PROGRESS` while being published,
  `INVALID_ARTIFACT` for malformed artifacts.

See [implementation](api_implementation.md), [deployment](deployment.md),
[service registry](../core/service_registry.md), and
[data keys](data_keys.md).
