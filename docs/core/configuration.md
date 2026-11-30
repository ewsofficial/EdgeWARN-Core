# Configuration ownership

EdgeWARN is configured by **14 YAML catalogs**, each with a JSON schema in
`config/schema/`, validated identically by both loaders (Python
`common.config`, Node `src/api/config`) at startup and by `edgewarn configure`
edits. Unknown names/keys, unsupported schema keywords, wrong types, and
invalid semantics are rejected. Copy the **complete `config/` tree including
schemas**; keep it read-only during operation; **restart every process after
edits**; edits are written atomically with validation before commit. No
hard-coded defaults in code duplicate catalog values.

## Catalogs

| Catalog | Owner |
| --- | --- |
| `runtime` | Service topology, resource limits, Core retries, supervision, logging, readiness cadence, handoff, NEXRAD coordination, consumers, disable flags |
| `historical` | Historical scan selection and isolated processing |
| `filesystem` | Runtime base-directory defaults and generic cleanup defaults |
| `detection` | Detection thresholds, tracking selection, alert matching, polygon controls, stormcell retention |
| `lineage` | Lineage and split/merge policy + pending buffer |
| `kalman` | Kalman tracking state, assignment, gating, confidence |
| `integration` | MRMS statistics (25 `stats_datasets`), ProbSevere field map, RAP products/derived, GLM, output precision, `stats_file_workers` |
| `api_index` | Core publication and retention (`remove_old_cells`, `inactive_cell_max_age_minutes`, `stormprob_inactive_cell_max_age_minutes`, `initialize_at_startup`) |
| `scheduler` | Discovery/check cadence and listing window |
| `ingest` | schema v2 MRMS registry, protected + 18 optional products, bounded acquisition, scan-time GLM (`goes`) |
| `synoptic_rap` | RAP acquisition, source validation, retention |
| `nws` | NWS active-alert fetching, event filtering, geometry mapping, zone-asset sync, retention |
| `nexrad` | Level-II acquisition, selection, render cadence, retention, display mapping, `gui` |
| `api` | HTTP security, service gates, limits, caching, pagination, radar products, artifact bounds |

14 catalogs total.

## Locations and precedence

- **Configuration root**: `--config-dir` (direct services), `EDGEWARN_CONFIG_DIR`,
  then installation discovery. The package command uses `--config-path`.
- **Runtime root** (base directory): `--base-dir`/`--base_dir`,
  `EDGEWARN_BASE_DIR`, legacy `BASE_DIR`, then `filesystem.yaml`. Defaults
  `~/EdgeWARN_input` (POSIX), `C:\EdgeWARN_input` (Windows). Runtime artifacts
  live beneath it; cleanup is constrained to the resolved root.
- CLI > environment > YAML for supported overlays (e.g. `--refl-threshold`,
  `--min-seed-percentage`, `--drop-offset`, `--lat_limits`, `--lon_limits`,
  feature switches incl. `--no-*`, `EDGEWARN_RAP_MAX_AGE_MINUTES`, `EDGEWARN_*`).
- Boolean feature switches support `--no-*`; `runtime.run.disable_*`
  (`disable_tracking`, `disable_polygon_expansion`, `disable_ctam`,
  `disable_ctam_modules`, `disable_stormprob`, `disable_glm`, `disable_nws`,
  `mrms_core_only`, `disable_nexrad`, ...) and CLI forms.

## Editing

```bash
edgewarn configure runtime.ingest.disk_budget_mb 8192
edgewarn configure nexrad.gui.max_workers 8
edgewarn configure detection.refl_threshold 40
npm run validate-config
PYTHONPATH=src python -m common.config.validate
```

`edgewarn configure` applies the same semantic validation as disk loading,
writes atomically, and **rejects unknown names/keys**. Migration tool
`edgewarn migrate-mrms` converts a v1 tree to schema v2 offline — see
[MRMS migration](mrms_migration.md). Incomplete or corrupt MRMS migration
journals block startup. Both runtimes reject unsupported schema keywords.

## Acquisition and readiness

- `ingest` uses **schema version 2**. Three **protected** inputs are code-owned
  and cannot be redefined or disabled: `MRMS_MergedReflectivityQCComposite_00.50`,
  `MRMS_PrecipFlag_00.00`, `MRMS_ProbSevere`. `mrms.products` adds **18
  optional** products. Product identity is the full upstream name including
  elevation; raw acquisition **never adds a public API/render product**.
  Frozen registry + dependency fingerprints must match between ingest and
  Core (including CTAM/StormProb, GLM, RAP settings); required missing inputs
  fail closed.
- `runtime.ingest` bounds listing/download/decode/auxiliary concurrency, queue
  depth, retries, timeouts, retention, disk budget, shutdown. **Raw retention
  must cover the discovery window.** `mrms.downloads.max_concurrency` (1–64,
  default 8); `mrms.downloads.optional_timeout_seconds` (default 30, ≤3600);
  `mrms.ncep_https.*`; `mrms.cleanup_max_age_minutes`; `goes.*`.
- **Staged readiness**: `core-start-ready` → `core-integration-ready` →
  `core-final-ready`; mandatory integration = enabled StormProb requirements
  + RAP + GLM; optional acquisition terminates at its deadline and cannot
  revise the final immutable snapshot. `runtime.consumers.core_readiness_seconds`
  (0.1–1).
- **Core/ingest agreement** incl. `mrms-core-only` both sides matching:
  `mrms_core_only` disables RAP + GLM + NEXRAD; `--disable-glm`; `--disable-nws`.
- `runtime.logging`, `runtime.supervisor`, `runtime.handoff`,
  `runtime.nexrad_coordination`, `runtime.consumers`, `scheduler`.
- **NEXRAD**: `nexrad.gui` owns render cadence + `gui/NEXRAD` cleanup; moment
  display keys in `nexrad.variable_colormaps`; **only NEXRAD owns
  `gui/NEXRAD` cleanup**; `nexrad` acquisition/selection/retention.
- **NWS**: `nws.active_alerts_url`, `nws.dropped_events`, `nws.registry_ttl_hours`
  (6), `nws.edgewarn_alert_retention_minutes` (360), `nws.tornado_upgrade`,
  `nws.geomapper`, `nws.zone_sync`, `runtime.background_intervals.nws_seconds`
  (60). Zone assets required (`edgewarn sync-nws-zones --apply`) unless NWS
  disabled. `--disable-nws`.
- **Retention**: `api_index`, `detection.stormcell_cleanup_max_age_minutes`
  (360), `nws.*`, `nexrad.gui`, `synoptic_rap.rap.max_files`, ingest raw
  retention; **nothing outside resolved root deleted; no automatic retirement
  purge; existing retired files are operator-owned.**

See [ingestion](ingestion.md), [service contracts](service_registry.md),
[MRMS migration](mrms_migration.md), and `config/` for full key lists and
defaults. `docs/core/configuration.md` is the ownership reference.
