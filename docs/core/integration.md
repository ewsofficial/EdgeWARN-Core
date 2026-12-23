# Integration pipeline

Post-detection enrichment under `src/EdgeWARN/process/integrate`, called by
`src/EdgeWARN/pipeline.py::run_edgewarn_integration_phase` against **pinned
local inputs**. Preserve staged order: **detection readiness → integration
readiness → final optional-input readiness.** Config `config/integration.yaml`
(+ `api_index`, `detection`, `ingest`, `nws`, `kalman`, CTAM/StormProb).

## Module layout

```text
src/EdgeWARN/process/integrate/
├── main.py            # re-exports pipeline.main
├── pipeline.py        # orchestration, parallel workers, StormProb, CTAM, publication
├── config.py          # catalog access (stats_datasets, probsevere_field_map, rap_products...)
├── integrate.py       # StormCellIntegrator + stats
├── integrate_glm.py
├── integrate_rap.py
├── integrate_azshear.py + azshear/
├── core/              # integrator, stats, subset, polygon
├── geometry/          # cell polygon construction
├── io/                # stat files, timestamps
├── history.py         # CellHistoryManager
├── grid_index.py
└── utils.py
```

## Entry point

```python
main(
    json_path=None,          # required at runtime (ValueError if None); detection snapshot
    remove_old_cells=None,   # None -> api_index.remove_old_cells (realtime true / historical false)
    disable_ctam=False,
    disable_ctam_modules=False,  # keep built-in StormProb; skip external CTAM modules
    disable_stormprob=False,
    mrms_core_only=False,    # skip GLM + RAP; StormProb still applies
    frozen_discovery=None,   # reuse CTAM module discovery
    input_manifest=None,     # CycleInputManifest pinned by the tandem coordinator
    final_input_provider=None,  # staged final optional-input snapshot callback
)
```

`remove_old_cells=None` uses realtime default `True`; historical passes
explicitly `False`; boolean overrides. `input_manifest` pins exact validated
inputs. `final_input_provider()` must return a `CycleInputManifest`;
`None` → `RuntimeError`. `_run_enrichment_serial` test-only;
`_AZSHEAR_SUPPORT_ENABLED = False` module constant (separate AzShear feature
off; **AzShear stats still active**).

## Integration stages (`pipeline.py`)

1. **Load** detection snapshot `features` + `latest_timestamp` (`StatFileHandler`).
2. **Enrichment pass 1** `_run_parallel_enrichment`, two concurrent worker
   branches merged back onto the same storm-cell set (failure-isolated per
   step; unknown ids warned; originals not mutated; patches deep-merged):
   - **`stats` worker**: `_integrate_dataset_groups` — 25 `stats_datasets`.
   - **`support` worker** sequential: `_integrate_probsevere` →
     `_integrate_glm` (if `not mrms_core_only`) → `_integrate_rap`
     (if `not mrms_core_only`).
   - optional `azshear` worker when flag enabled.
3. **Staged final optional-input readiness** `final_input_provider()` →
   `core-final-ready` manifest; **second enrichment pass** on newly added
   `optional` inputs only (no GLM/RAP re-run); `input_manifest` replaced;
   late arrivals cannot revise.
4. **StormProb inputs** (when `not disable_ctam and not disable_stormprob`):
   `build_observation_record` additive `cell["stormprob"]["observation"]`
   (schema `stormprob-input/v1`, `stormprob-input` 135-value vector + radial
   history building; source times from manifest; `absent-source`;
   predicted-only tracks explicitly skipped, still strict-revalidated on
   reacquisition), `feature_schema`, source-time resolution; `mrms_core_only`
   does **not** disable StormProb.
5. **Pre-CTAM commit** `StormProbRepository.commit_cycle(...,
   forecast_policy="preserve", write_pending_forecasts=False)`; separate
   transaction; `validate_stormprob_cycle` strict (fail closed; scan with
   incomplete enrichment rejected → no forecasts/alerts; Core continues next
   scan); failure-isolated warning.
6. **CTAM handoff** unless `disable_ctam`: `run_ctam_result(cells,
   timestamp=cycle_normalized_YYYYMMDD-HHMMSS, json_path, input_manifest,
   disable_ctam_modules, disable_stormprob, frozen_discovery)`. Built-in
   **StormProb first**, in-process, not shadowable; then external modules;
   `disable_ctam_modules=True` keeps built-in StormProb; outputs persisted
   under `cell["modules"]`, `properties`; `CTAMRunResult`;
   `cleanup_expired`; phase-1 discovery dry-run. See [CTAM](../ctam/README.md).
7. **Publication** `_publish_cycle` (below). Failure re-raises.

### Stats enrichment (`stats_datasets`, 25 entries)

`config/integration.yaml`. `{name, product, key, method, percentile?}`;
`method` `max|mean|percentile`; `percentile` 50/90/95. Full upstream product
identity; registry resolves raw paths; disabled products omitted; pinned
manifest selection **family + product + role**; missing pinned input **skips
that statistic** without scanning another file; `PROCESSING_ERROR` on
raster error; no polygon → zero; `output.decimals` **2**; `stats_file_workers`
**3** bounded GRIB parallel; no `MRMS_` prefix on `product`. Keys:

| # | name | key | method | product |
|---|------|-----|--------|---------|
|1|Ref0|Ref0|max|Reflectivity_0C_00.50|
|2|Ref5|Ref5|max|Reflectivity_-5C_00.50|
|3|Ref15|Ref15|max|Reflectivity_-15C_00.50|
|4|NLDN|maxCGFlashDensity|max|NLDN_CG_001min_AvgDensity_00.00|
|5|EchoTop18|maxEchoTop18|max|EchoTop_18_00.50|
|6|EchoTop18 (95th)|p95EchoTop18|percentile 95|EchoTop_18_00.50|
|7|EchoTop18 (90th)|p90EchoTop18|percentile 90|EchoTop_18_00.50|
|8|EchoTop30|maxEchoTop30|max|EchoTop_30_00.50|
|9|EchoTop30 (90th)|p90EchoTop30|percentile 90|EchoTop_30_00.50|
|10|EchoTop50 (90th)|p90EchoTop50|percentile 90|EchoTop_50_00.50|
|11|VIL|maxVIL|max|VIL_00.50|
|12|VIL (95th)|p95VIL|percentile 95|VIL_00.50|
|13|VIL (90th)|p90VIL|percentile 90|VIL_00.50|
|14|VIL (50th)|p50VIL|percentile 50|VIL_00.50|
|15|VIL Density|maxVILDensity|max|VIL_Density_00.50|
|16|VIL Density (95th)|p95VILDensity|percentile 95|VIL_Density_00.50|
|17|VIL Density (90th)|p90VILDensity|percentile 90|VIL_Density_00.50|
|18|VIL Density (50th)|p50VILDensity|percentile 50|VIL_Density_00.50|
|19|AzShear Low|maxAzShearLow|max|MergedAzShear_0-2kmAGL_00.50|
|20|AzShear Low (95th)|p95AzShearLow|percentile 95|MergedAzShear_0-2kmAGL_00.50|
|21|AzShear Mid|maxAzShearMid|max|MergedAzShear_3-6kmAGL_00.50|
|22|AzShear Mid (95th)|p95AzShearMid|percentile 95|MergedAzShear_3-6kmAGL_00.50|
|23|PrecipRate|maxPrecipRate|max|PrecipRate_00.00|
|24|Reflectivity at Lowest Altitude|maxRALA|max|MergedReflectivityAtLowestAltitude_00.50|
|25|VII|maxVII|max|VII_00.50|

Products resolve via ingest v2 registry + `MRMS_*` + legacy aliases.
**MESH is not an MRMS statistic group**; it reaches cells only as a copied
ProbSevere field via `probsevere_field_map`, carries no percentile variants.
`NLDN` = lightning density stat; GLM is separate.

### ProbSevere fields (`probsevere_field_map`, 40 entries)

ProbSevere JSON `data/MRMS_ProbSevere`, match by `properties.ID`, `float`,
`MATCH_ERROR`, unmatched untouched. Output→source keys incl. `ProbSevere,
ProbWind, ProbHail, ProbTor, MLCAPE, MUCAPE, MLCIN, DCAPE, CAPE_M10M30, LCL,
Wetbulb_0C_Hgt, LLLR, MLLR, EBShear, SRH01km, SRH02km, SRW46km,
MeanWind_1-3kmAGL, LJA, CompRef, Ref10, Ref20, MESH, H50_Above_0C, EchoTop50,
VIL, MaxFED, MaxFCD, AccumFCD, MinFlashArea, TE@MaxFCD, FlashRate,
FlashDensity, MaxLLAz, p98LLAz, p98MLAz, MaxRC_Emiss, ICP, PWAT, avg_beam_hgt`
(see `config/integration.yaml`; `SRH02km→SRW02KM` source).

### GLM fields

`GLM_FLASH_COUNT`, `GLM_TOTAL_ENERGY` from scan-time merged NetCDF
(`data/GOES_GLM`; `flash_lat/flash_lon/flash_energy`; `glm.bin_size_degrees`
**1.0**; cell `bbox` `shapely.vectorized.contains`; `PROCESSING_ERROR`;
`0`/`0.0` none); skipped when `mrms_core_only`; second-stage optional pass
excluded. Ingest `--disable-glm` separate.

### RAP fields

`rap_products` `isobaric_levels_mb` **38** (1000→100 mb): `wind_field.u<level>`,
`wind_field.v<level>`; `u10m`, `v10m`, `temp_2m`, `dewpoint_2m`
(`kelvin_to_celsius`), `freezing_level_m`; **derived** `dewpoint_depression`
(`temp_2m - dewpoint_2m`), `freezing_level_height` (`freezing_level_m/1000`);
`RAPPointExtractor` cache `data/cache/rap_fields`; `get_rap_output_roots`
(8); `wind_field` `u/v`; pinned manifest; missing → `None`. Skipped
`mrms_core_only`.

### Optional AzShear support feature

`_AZSHEAR_SUPPORT_ENABLED = False`. When enabled: `MergedAzShear_0-2kmAGL_00.50`
+ `MergedAzShear_3-6kmAGL_00.50`, `properties.azshear` (`buffer_km`, `low`,
`mid`, `cross_layer`, `_LOW_THRESHOLD` 8, `_MID_THRESHOLD` 6, `_MIN_GATE_COUNT`
5, `_MAX_PAIR_SEPARATION_KM` 12, history 5, persistence). Not read from
config. AzShear stats are independently always active.

## StormProb + publication

`_publish_cycle`:

1. **Cleaned public projection** `clean_public_projection`; **private
   `stormprob` input removed from JSON**; `modules.StormProb` reduced to
   `{status, analysis_time, leads}`; non-finite→`null`.
2. **Snapshot** `stormcells_<cycle>.json`, `CellDataSaver`, `modified` UTC Z,
   `latest_timestamp`, `features`, `cycle_id YYYYMMDD-HHMMSS`.
3. **Cell history** `data/cells/<id>.json` atomic updates from SQLite
   projection (`CellHistoryManager`; one SQLite read snapshot for touched
   IDs; duplicate timestamp replace; no timestamp skipped; unreadable
   preserved; `properties.timestamp` popped; history length cap; untouched
   cells preserved).
4. **CTAM journal** `CTAMPublicationCoordinator` (`data/ctam/transactions`):
   `schema_version=1`, `prepared`→`committed`, temp + `os.replace` + sha256
   pre/post + parse check, **recover()** at start of valid detection cycle
   (complete prepared CTAM JSON journals first; verify committed cycle in
   SQLite; pending projection recovery; isolate corrupt; quarantine; skip
   sqlite-locked; no resurrection of pruned `published`), **same transaction
   as snapshot + history + public routes**.
5. **CTAM public routes** `data/ctam/public/` `registry.json`
   (`schema_version=1`, `available`, LKG) + `modules/<id>/<route>.json`
   (`cycle_id`, `published_at`, ...) served by `/api/v3/modules*`.
6. **StormProb commit** `commit_cycle(..., projection_*, forecasts,
   forecast_policy="invalidate"|"preserve", write_pending_forecasts=...)`;
   `forecasts` harvested `modules.StormProb` `success|partial|error|skipped`;
   `LEADS 15/30/45/60`; `model_version stormprob/v2`; **`invalidate` removes
   forecasts from deployed model versions for touched observation; `preserve`
   only controlled replay; no forecast silently reused after input revision.**
   Pre-CTAM pending commit **separate
   transaction boundary** (not one atomic transaction with forecasts). See
   [StormProb database](stormprob_database.md).
7. **Swept field** `EWSPv2U1` `data/stormprob/fields/stormprob_field_<cycle>.bin.gz`
   after all JSON replaced + StormProb committed; `field_index.json`;
   **field failure still publishes cycle**; `field_patch` never persisted.
   Then **CTAM grids** `data/ctam/public/grids/<module>/<grid>/<cycle>.bin.gz` +
   `index.json` (`EWGRIDv1`; committed module grids and the swept field re-wrapped
   as `stormprob/swept-probability`); **grid failure still publishes cycle**. See
   [CTAM grids](../ctam/grids.md).
8. **API indexes once per cycle** inside publication; `stormcell_index.json`
   (`timestamps`,`lastUpdated`), `cell_index.json` (`cellIds`,`lastUpdated`),
   `field_index.json`; `mark_projection_published`. `data/stormcells`,
   `data/cells`, `data/stormprob`.
9. **Pruning + alerts**: CTAM `cleanup_expired`, `AlertManager`; StormProb
   prune (below); `remove_old_cells`.

`StormProb` result `modules.StormProb` `status success|partial|error|skipped`,
`leads`; `partial` retains successful leads; per-lead `status ok|no-polygon|
skipped|error`, `reason`; **alerts require successful 15- and 30-min leads;
tracking requires successful 15-min; `geometry-failed` per lead `error`.**

## Side effects + retention (`api_index`, `detection`)

- `data/<cells>` history + indexes + CTAM public + StormProb SQLite +
  `stormprob/fields` + alerts. **Indexes written once per cycle.**
- **`remove_old_cells`**: `api_index.remove_old_cells.realtime` **true** /
  `.historical` **false**; `initialize_at_startup.realtime` true / historical
  false. `publish_cycle_indexes`.
- **`api_index.inactive_cell_max_age_minutes` = 360**: inactive `data/cells`
  files unlinked + index rewritten when removal enabled; orphaned cell
  histories participate in cleanup even after SQLite pruning; tracking
  restarts fresh beyond retention.
- **`detection.stormcell_cleanup_max_age_minutes` = 360**: `data/stormcells`
  snapshot files by mtime; also `stormprob_field` and CTAM grid retention age.
- **`api_index.stormprob_inactive_cell_max_age_minutes` = 20**: StormProb
  SQLite prune (see below); independent of cell-file retention; historical
  runs don't prune; skipped when StormProb/CTAM disabled; freed pages reused;
  `StormProbRepository.vacuum()` explicit maintenance.
- `nws.edgewarn_alert_retention_minutes` **360** Core alerts; `nws` official
  TTL **6h**; `alerts.cleanup_max_age_minutes`.
- Committed CTAM journals age out using inactive-cell retention; corrupt
  journal isolated; transient SQLite lock leaves prepared work.
- **Inactive pruning scrubs this cycle's stored projections + removes orphan
  cycles; freed SQLite pages are reused. `vacuum()` is explicit maintenance,
  never automatic.**

See [detection](detection.md), [ingestion](ingestion.md),
[service registry](service_registry.md), [production hardening](production_hardening.md),
[StormProb](stormprob_database.md), [CTAM](../ctam/README.md),
[API v3](../api/unified_v3.md).
