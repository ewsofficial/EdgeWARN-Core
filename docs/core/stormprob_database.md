# StormProb database (input schema v1)

Core's publication process writes `<BASE_DIR>/data/stormprob/stormprob.sqlite3`
(`src/EdgeWARN/stormprob/database.py::StormProbRepository`). **`feature_schema_version`
/ `stormprob-input/v1`; DB `PRAGMA user_version = 1`; model `MODEL_VERSION =
"stormprob/v2"`; packaged ONNX `stormprob_radial.onnx` + `stormprob_motion.onnx`
(batch 128, opset 18, CPU); `PENDING_MODEL_VERSION = "stormprob-pending/v1"`.**
SQLite **WAL**, `busy_timeout=5000`, `foreign_keys=ON`, `timeout=5`,
**transactional cycle writes** (`BEGIN IMMEDIATE` + commit/rollback; single
writer = publication process; **read-only readers** `mode=ro` + `query_only`;
5s busy timeout; `vacuum()` separate 30s connection). **Only the EdgeWARN
publication process opens a writer.** `stormprob.sqlite3` is the source of
model features; generated `stormcells_*.json` + `cells/<id>.json` are
**compatibility projections** (public; **private `stormprob` input record
omitted**; `modules.StormProb` reduced). Don't delete old JSON; historical
uses same DB with retention off. Recovery/`recover_projections` restores
`pending` projections + rebuilds indexes; **not** general startup gate; CTAM
readiness still validates derived JSON.

## Schema

`_migrate()`, `DB_VERSION=1`, `CREATE TABLE IF NOT EXISTS`, additive indexes,
refuses newer DB, `PRAGMA user_version`. **Timestamps UTC ISO-8601 (microseconds;
`Z`→`+00:00`; naive→UTC). SQL numeric fields finite; `-999` missing sentinel;
JSON `allow_nan=False`; non-finite legacy→`null`.**

### `cycles`

```sql
cycle_id TEXT PRIMARY KEY,             -- normalized UTC analysis time
analysis_time TEXT NOT NULL,           -- canonical analysis time
source_manifest_json TEXT NOT NULL,    -- selected source manifest
state TEXT NOT NULL,                   -- 'inputs-committed' | 'legacy-imported'
projection_hash TEXT,
projection_json TEXT,                  -- recovery projection
projection_path TEXT,                  -- JSON snapshot path
projection_state TEXT NOT NULL DEFAULT 'none',  -- 'none'|'pending'|'published'
committed_at TEXT NOT NULL
```

### `cell_observations`

```sql
cell_id TEXT NOT NULL,
analysis_time TEXT NOT NULL,
feature_schema_version TEXT NOT NULL,  -- 'stormprob-input/v1'
cycle_id TEXT NOT NULL REFERENCES cycles(cycle_id),
lineage_json TEXT NOT NULL,            -- stable identity, lineage, tracking_mode...
centroid_json TEXT NOT NULL,           -- full-precision [lat, lon]
polygon_json TEXT NOT NULL,            -- original ProbSevere polygon
geometry_status TEXT NOT NULL,         -- 'ok'|'skipped'
inference_ready INTEGER NOT NULL,      -- 0/1
reasons_json TEXT NOT NULL,            -- quality/not-ready reasons
legacy_projection_json TEXT NOT NULL,  -- legacy-shaped projection (no stormprob)
PRIMARY KEY(cell_id, analysis_time, feature_schema_version)
```

**Upsert `(cell_id, analysis_time, feature_schema_version)`.** `geometry_status`
ok/skipped; predicted-only tracks kept for continuity but excluded from model
feature/trajectory history and strictly revalidated on reacquisition.

### `feature_values`

```sql
cell_id TEXT NOT NULL, analysis_time TEXT NOT NULL,
feature_schema_version TEXT NOT NULL, order_checksum TEXT NOT NULL,
values_f32 BLOB NOT NULL,              -- little-endian float32[135]
raw_values_json TEXT NOT NULL, units_json TEXT NOT NULL,
quality_json TEXT NOT NULL, source_times_json TEXT NOT NULL,
PRIMARY KEY(cell_id, analysis_time, feature_schema_version),
FOREIGN KEY(...) REFERENCES cell_observations ON DELETE CASCADE
```

135-value ordered `stormprob-input/v1` vector + **order checksum** (readers
raise on mismatch); raw named values, units, source analysis times, quality
flags; missing `-999`. **Model tensors rebuilt solely from committed
`feature_values` + `radial_profiles` + centroids; 30-step chronological
left-padded history; `HISTORY_STEPS=30`; no forecast silently reused.**

### `radial_profiles`

```sql
cell_id TEXT NOT NULL, analysis_time TEXT NOT NULL,
feature_schema_version TEXT NOT NULL,
radii_f32 BLOB NOT NULL,               -- little-endian float32[64], km
log_area REAL,                         -- nullable
area_km2 REAL NOT NULL,
PRIMARY KEY(...), FOREIGN KEY(...) ON DELETE CASCADE
```

**64 km radii; start east, counterclockwise; 0.1 km floor; polygon log area;
never opposite-direction boundary points; `geometry_status != ok` invalid.**

### `forecasts`

```sql
cell_id TEXT NOT NULL, analysis_time TEXT NOT NULL,
lead_minutes INTEGER NOT NULL CHECK(lead_minutes IN (15,30,45,60)),
model_version TEXT NOT NULL,           -- 'stormprob/v2' | 'stormprob-pending/v1'
radial_checkpoint_id TEXT, motion_checkpoint_id TEXT,
cycle_id TEXT NOT NULL REFERENCES cycles(cycle_id),
status TEXT NOT NULL,                  -- 'ok'|'no-polygon'|'skipped'|'error'
reason TEXT,
east_km REAL, north_km REAL,           -- km displacement
centroid_json TEXT,                    -- predicted [lat, lon]
polygon_json TEXT,                     -- GeoJSON [lon,lat], adaptive 4-12 + 1km buffer
probability_threshold REAL,            -- 0.25
metadata_json TEXT NOT NULL,           -- postprocess version, geometry_kind...
PRIMARY KEY(cell_id, analysis_time, lead_minutes, model_version)
```

**One row per cell, analysis time, lead (15/30/45/60), model version;**
`valid_time = analysis_time + lead`. Upsert `(cell_id, analysis_time,
lead_minutes, model_version)`. **Pending companion rows** `not-computed/
model-not-deployed` or `skipped/input-not-ready`, model `stormprob-pending/v1`,
**not predictions**; inserted when inputs not ready; never satisfy model.
**`probability_threshold=0.25`.** Forecast geometry failure `status=error`,
`reason=geometry-failed`, `partial`, successful leads retained; `partial`
module. **Alerts require ok 15-min + 30-min; tracking ok 15-min.** Forecast
rows inserted through `commit_cycle(..., forecasts=...)`; `model_version`
groups complete `LEADS`; conflicting duplicates rejected. `status=ok`
requires `east_km`, `north_km`, `polygon`. `no-polygon`. `inference_duration_ms`
cell prep + shared batch + own postprocessing, not isolated ONNX kernel.

**Indexes**: `observation_history(cell_id, analysis_time DESC)`,
`observations_cycle_cell`, `cycles_published`. `legacy_sources` migration
bookkeeping. (+ `legacy-imported`.)

## Transactions

`commit_cycle(...)` single transaction: cycle upsert `state='inputs-committed'`
+ `source_manifest_json`, per-cell observation/feature/radial upserts,
optional forecasts, `projection_*`. **`forecast_policy`**: `invalidate`
(default; removes forecasts from deployed model versions for touched
observation before replacing inputs) vs `preserve` (controlled replay only).
**No forecast silently reused after input revision.** **Separate boundaries**:
**pre-CTAM pending-observation commit** (`preserve`, no pending, no
forecasts) → CTAM → **publication-time forecast/projection commit**; **not
one atomic transaction.** `mark_projection_published` separate; prune
separate; `vacuum` separate. Pre-CTAM commit failure-isolated. Recovery:
`recover_projections`, CTAM `recover()`, `legacy-imported`; transient
SQLite lock leaves prepared work; corrupt journal isolated; `PENDING`
recreated from SQLite; `projection_state` `none→pending→published`; `PENDING`
cycles included in index only after files restored; intentional retention
doesn't resurrect.

**Model inference**: packaged `stormprob/v2`, fixed **batch 128**, chunks,
zero-pad last, skipped/invalid don't occupy slots, outputs mapped back;
radial `[B,30,64]`, stats `[B,30,1]`, current `[B,135]`, masks `[B,30]`,
trajectory `[B,30,16]`; read-only DB; `inference_duration_ms`. Re-export
needs pinned checkpoints + `scripts/export_stormprob_batch128.py`.
StormProb can't be disabled in a way that hides failure; `--disable-stormprob`,
`--disable-ctam`, `--disable-ctam-modules` semantics; `disable_stormprob`
prevents pruning. Rejected scan publishes no forecasts/alerts; **predicted-only
tracks explicitly skipped**, strict validation on reacquisition; observed
cells + shared dependencies strict.

## Pruning

Realtime publication prunes a cell's StormProb forecasts + observations once
its newest observation is older than
`api_index.stormprob_inactive_cell_max_age_minutes` (**20 min** default),
independent of compatibility cell retention. Realtime `remove_old_cells`
gate; **historical runs don't prune; skipped when StormProb or CTAM
disabled.** `feature_values` + `radial_profiles` cascade; `forecasts` removed;
**pruned IDs scrubbed from stored cycle projections**; orphan cycles removed;
`projection_hash` reset. **Freed SQLite pages reused by later cycles;
`StormProbRepository.vacuum()` for explicit maintenance** (not automatic
per-scan; don't require `VACUUM` to reclaim logical space). Separate field
artifact retention. Operators can call `vacuum()`. Per-cycle pruning reuses
freed pages. Pruned `published` cycles are not resurrected.

## Migration (`src/EdgeWARN/stormprob/migrate.py`)

```bash
cd src
python -m EdgeWARN.stormprob.migrate --base-dir /path/to/runtime --dry-run
python -m EdgeWARN.stormprob.migrate --base-dir /path/to/runtime
```

Offline; **`stormcells_*.json` first, then `data/cells/*.json`** (excluding
`cell_index.json`); entry counts, identities, parseable timestamps, **SHA-256**;
**atomic per source file; identical reruns skip; changed source bytes fail
closed**; legacy sources retained; absent fields stay missing
(sentinel/quality policy; **no synthetic weather**); **SQLite integrity +
foreign-key checks**; dry-run; report. `audit.py` read-only pre-promotion
audit. **Rollback**: restore previous JSON/API projection + stop reading DB;
**leave DB + model assets intact**; no automatic removal. `edgewarn
migrate-mrms` is separate MRMS v1→v2 (not StormProb).

## Swept probability field artifacts

Publication writes one swept field per cycle to
`<BASE_DIR>/data/stormprob/fields/stormprob_field_<cycle>.bin.gz`. Not a
SQLite table; **no cross-scan state**. **`EWSPv2U1`**: **plain 64-byte
little-endian header** then **gzip (level 6, `mtime=0`) of row-major `uint8`
member counts 0–20**; `analysis_unix_ms`, 15/60-min window, ensemble **20**,
cell count, flags, domain `(first_lat, first_lon, dlat, dlon)`, crop origin,
crop shape; `0×0` no ready cells → **header only**. Grid = MRMS 0.01° centres
row 0 northernmost, rows south, columns east; `first_lat`/`first_lon`/crop
origin = **pixel centres**; default `[20,55]×[230,300]` starts 54.995 N /
230.005 E like MRMS CONUS; every pixel overlays one MRMS pixel; probability
`count/20`; **no calibration, no float plane**. Crop union of cell patches,
row bands cap **256 rows**, pixel budget, no full-crop allocation; no ready
cells → header-only. Cell `field_patch` until publication, never persisted;
public cell projection unchanged. Written only **after** JSON committed;
`field_index.json` canonical `YYYYMMDD-HHMMSS` keys (same as
`stormcell_index.json` + filenames); retained by scan age
(`detection.stormcell_cleanup_max_age_minutes`); `data/stormprob/fields`.
Served by `GET /api/v3/stormprob-fields[/{timestamp}]`. See
[API v3](../api/unified_v3.md) and [data keys](../api/data_keys.md).

See [integration](integration.md), [production hardening](production_hardening.md),
[API v3](../api/unified_v3.md).
