# Changelog

## [Unreleased]

### Added: CTAM display descriptions
- A CTAM module can describe its output on a public route with the reserved id
  `ui`, so that clients can draw it without module-specific code. The format is
  `docs/ctam/schema/ui-description.schema.json`. `CTAMClient.register_ui()`
  checks a description and skips an invalid one; Core checks it again at upload
  and logs a warning.
- **Action needed** for a module that already publishes other JSON on a route
  named `ui`: rename that route. A later release will reject the upload with 400.

### Added: CTAM grids
- A CTAM module can publish regular latitude/longitude grids, one `EWGRIDv1` file
  per scan. It declares them with `[[grids]]`, encodes them with
  `EdgeWARN.ctam.sdk.encode_grid()`, and uploads them with
  `CTAMClient.register_grid()`. See [docs/ctam/grids.md](docs/ctam/grids.md) and
  `examples/ctam_grid_module`.
- API v3 `GET /api/v3/modules/{moduleId}/grids/{gridId}` lists the scans and
  `/{timestamp}` serves a file. Grids expire with the storm snapshots.
- StormProb's swept probability field is also published on the grid path, as
  `stormprob` / `swept-probability`. `/api/v3/stormprob-fields` is unchanged.
- Core logs a warning when external modules together take more than 30 seconds in
  one cycle. It does not stop or skip any module.
- The grid format is not stable yet: its size limits still need tests on the
  production server and on a phone.

### Fixed
- `GET /api/v3/modules/{moduleId}/{routeId}` no longer answers 503
  `INVALID_ARTIFACT` when a module's version changed and its next run failed. It
  serves the last committed payload, and `meta.moduleVersion` names the version
  that produced it.

### Added: population exposure for alerts
- Official NWS alert snapshots, every `status == "ok"` StormProb lead
  (T+15/30/45/60), and the 0-30 min swept StormProb alert now carry a
  `population` object: `total`, `under_5`, `age_65_plus` (persons), `coverage`
  (0-1 valid-source share of the counted cells) and `source`. It is `null` when
  the asset is missing or the geometry is invalid; alerts and StormProb never
  wait on it. The StormProb SQLite schema and field binary are unchanged.
- `scripts/download_population.py` downloads, crops and computes
  `assets/population/grid` from WorldPop Global2 R2025A (2025, USA, 1 km,
  constrained, UN-adjusted), resampled conservatively onto the 0.01 degree MRMS
  grid. The reader uses `assets/population/grid`; the container
  fallback is `EDGEWARN_BUNDLED_POPULATION_DIR` (a directory holding the `grid/` contents).
- Population data: WorldPop (www.worldpop.org), University of Southampton,
  CC BY 4.0. Counts are top-down model estimates, not a census.

## [3.2.1]

### Fixed
- Official NWS alert snapshots no longer fail with 503 `INVALID_ARTIFACT` when
  many alerts are active. Indented JSON had pushed them past the API's 8 MiB
  JSON artifact limit: 603 alerts took 10.9 MB and now take 2.6 MB.

### Changed
- Official and EdgeWARN alert files (`ids/` and `timestamps/`) are written as
  compact JSON. Content and API responses are unchanged.
- `api.artifacts.size_limits_bytes.json` rises from 8 MiB to 32 MiB, so
  oversized snapshots already on disk are readable again. A deployment that
  mounts its own `config/` keeps its old value until that file is updated.
- Package, image, and API v3 contract versions advance to 3.2.1.

## [3.2.0]

### Added: realtime Core execution-time profiler
- `scripts/bench_realtime_pipeline.py` replays one realtime scan through the
  Core cycle worker over `--trials` isolated trials (default 2). It reports
  wall time, CPU and memory for each process, stage, tracker phase, lazy
  import, function and call path, as mean/median/p95/p99, and saves the
  results as CSV. See [docs/core/profiling.md](docs/core/profiling.md).

### Added: StormProb swept probability field
- Core publishes one domain-wide swept probability field per scan: the fraction
  of the 20 ensemble members whose footprint covers each 0.01° cell of the
  configured runtime domain at any time in T+0 to T+60, as raw `count/20`.
  Each member sweeps from the current shape to its T+15 footprint, so the
  field joins the current polygon to the forecast.
  Each artifact is `<BASE_DIR>/data/stormprob/fields/stormprob_field_<cycle>.bin.gz`
  with an `EWSPv2U1` header and a gzip member-count plane on the MRMS grid
  (cell centres, row 0 northernmost, so pixels overlay MRMS one-to-one), published alongside
  the existing per-lead polygons, which are unchanged. Fields are listed in
  `field_index.json` and expire with `detection.stormcell_cleanup_max_age_minutes`.
  Postprocessing advances to `stormprob-postprocess/v4`.
- API v3 `GET /api/v3/stormprob-fields` and `/stormprob-fields/{timestamp}`
  serve the StormProb swept T+0→T+60 probability field (`EWSPv2U1` gzip,
  `ETag`/`304`/`HEAD`, immutable caching), gated on the `edgewarn` service.

### Added
- The Docker build accepts an optional `nws_zones_seed` build context, for
  example `--build-context nws_zones_seed=assets/nws_zones`, so an image can
  bundle a pre-synchronized NWS zone snapshot instead of downloading zones from
  api.weather.gov. Without it the build still syncs zones from NWS. See
  `INSTALLATION.md`.
- `integration.performance.stats_file_workers` (default 3, minimum 1) sets how
  many MRMS statistics GRIB2 files Core decodes concurrently. Each decode holds
  about 300 MB; `1`, or omitting the section, restores one-file-at-a-time
  decoding.
- Core logs at startup whether JSON parsing is orjson-accelerated or using the
  standard library.

### Changed: StormProb joint model (`stormprob/v2`)
- Replaced the radial model and isotonic calibrator with a joint radial/centroid
  ensemble, and updated both packaged ONNX graphs (`stormprob_radial.onnx`,
  `stormprob_motion.onnx`) and `normalization-stats.json` to the newer
  checkpoints (manifest 0.3.0). Probability is the raw 20-member fraction at
  the 0.25 threshold; the calibrator asset is no longer shipped.
- Each of the 20 members pairs an independent shape draw with an independent
  centroid draw (fixed seed 42). Lead metadata carries `centroid_std_km`, the
  east/north marginal standard deviations of the centroid distribution.
- Forecast rows use `stormprob/v2`. A lead whose 0.25 contour is empty is
  persisted as `no-polygon` with reason `empty-0.25-contour`, including when the
  module reports `partial`. `stormprob.audit` evaluates `stormprob/v2` rows only.

### Changed
- API rate limits are lowered from 100/s and 6000/min to 30/s and 1800/min
  (`api.rate_limits`).
- Package, image, and API v3 contract versions advance to 3.2.0.
- `orjson` is a new runtime dependency in `environment.yml`. Update existing
  Conda environments; without it Core falls back to the standard-library JSON
  parser.

### Performance
- Core decodes PNG-packed MRMS GRIB2 (template 5.41, 8 or 16 bits, no bitmap)
  with OpenCV and a float32 lookup table, bit-identical to ecCodes. Other
  encodings fall back to ecCodes unchanged.
- Decoded fields of the hourly RAP file are cached under
  `<BASE_DIR>/data/cache/rap_fields`, and older cache entries are pruned.
- History, projection, and CTAM catalog reads use orjson when available, and
  CTAM catalog artifacts are parsed once per file version.
- Detection gate expansion works only on polygon and assigned pixels, with
  identical output.
- Alert matching skips registry entries whose snapshot name is not a matched
  convective or flood event (including tornado upgrades) before opening their
  feature files. Entries without a string name are loaded as before.
- StormProb reads each cell's history once per CTAM cycle, builds model inputs
  only for the retained 30-row window, vectorizes the 64-ray radial profile,
  and skips parsing saved projections that contain no pruned cell id. Results
  are identical to the previous code.

### Testing
- The launcher cleanup test no longer signals a real process group that shares
  its fake child pid.