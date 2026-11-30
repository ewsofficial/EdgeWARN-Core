# Detection pipeline

Storm-cell detection is implemented under `src/EdgeWARN/process/detect`.
Config: `config/detection.yaml` (`detection`, `tracker`, `gatemapper`,
`morphology`, `alert_matching`, `save`, `hail`, `tracking_disabled_defaults`,
`schema_version`) + `config/kalman.yaml` + `config/lineage.yaml` +
`config/api_index.yaml`. Schema `config/schema/detection.schema.json`.

## Module layout

```text
src/EdgeWARN/process/detect/
├── main.py                  # orchestration entry point
├── config.py                # DetectionConfig + section() loader
├── detect.py                # cell extraction
├── track.py                 # StormCellTracker: matching + Kalman + lineage
├── kalman/                  # 6-D constant-acceleration filter, assignment, confidence
├── lineage/                 # merge/split detection + pending buffer
└── tools/                   # gatemapper, morphology, save, vecmath, alert matcher, utils
```

## Entry point `main(...)`

```python
main(
    radar_old, radar_new,      # MRMS reflectivity frames (two consecutive scans)
    ps_old, ps_new,            # ProbSevere GeoJSON frames
    pt_old, pt_new,            # PrecipFlag frames
    lat_bounds, lon_bounds,    # (min, max) analysis domain
    detection_config=None,     # DetectionConfig; loaded from configured root
    radar_old_obj=None, ps_old_obj=None, pt_old_obj=None,  # cached prior datasets
    disable_tracking=False,
    disable_polygon_expansion=False,
    cleanup_stormcells=True,
)
```

Inputs are per-frame pairs of `MergedReflectivityQCComposite_00.50`,
`ProbSevere`, `PrecipFlag_00.00`, selected from pinned readiness or
latest-N with single-frame fallback. `lat_bounds`/`lon_bounds`. Optional
CLI `--refl-threshold`, `--min-seed-percentage`, `--drop-offset` (CLI > env
> YAML); `--disable-tracking`, `--disable-polygon-expansion`, `--no-*`.
`detection_config` carries `refl_threshold`, `min_seed_percentage`,
`drop_offset`. `radar_old_obj`/`ps_old_obj`/`pt_old_obj` are cached datasets
from the prior scan. Frozen config is passed to spawned workers.

Returns `(path, cached_datasets)`:
`(<BASE_DIR>/data/stormcells/stormcells_YYYYMMDD-HHMMSS.json,
(radar_obj, ps_obj, pt_obj))`, `(path, None)` single-frame, `(None, None)`
when no valid radar frame. **The persisted output path cannot be redirected;
callers cannot choose it.** Publication (indexes, SQLite, CTAM journal)
happens later, after integration commits — detection only writes the
intermediate snapshot and is **not** in the public index until integration
commits.

`cleanup_stormcells=True`: `clean_files_by_age` on `data/stormcells` by
`detection.stormcell_cleanup_max_age_minutes` (**360**), safe-inside-root.
Missing inputs nulled after existence checks; no valid current radar → no
output. Scan timestamp resolved from radar filename (`YYYYMMDD-HHMMSS`,
`_renamed`, NEXRAD `sYYYYDDDHHMMSS`, UTC/raw-string fallbacks), output
`stormcells_{final_ts}.json`, `latest_timestamp` ISO.

## Detection modes

- **Dual-frame** (radar_new + ps_new + pt_new available): full detection on
  new scan + tracking/lineage/Kalman; `dt_seconds` from scan times
  (fallback `detection.fallback_dt_seconds`, **120**).
- **Single-frame fallback**: no tracking when any new radar, ProbSevere, or
  PrecipType input is missing; a valid current radar alone suffices;
  available old/current inputs are reused; `single_frame`; no `tracking_mode`
  fields added; still vector + alert matching + atomic snapshot. Prior
  ProbSevere used only as tracking context, never required for detection.
- **Previous state**: loaded from **StormProb SQLite first** (recover
  pending projections; `latest_cycle_before`), then latest earlier
  `stormcells_*.json` snapshot (not current/future; not arbitrary latest),
  then **old-scan re-detection fallback**; previous cells older than
  `api_index.inactive_cell_max_age_minutes` (**360**) discarded; **tracking
  starts fresh when previous cycle exceeds inactive-cell retention**;
  `timestamp` strictly earlier; missing current never selects arbitrary
  latest.

## Core processing steps

1. Null missing inputs after existence checks.
2. Resolve scan timestamp (UTC/raw fallbacks).
3. Load prior stormcell state (SQLite → older JSON → old-scan re-detection).
4. Detect cells from radar + ProbSevere + PrecipType (loaded concurrently,
   `detection.dataset_load_max_workers`, **3**).
5. If tracking: `detect_lineage_events` (merge/split, hysteresis buffer) →
   `update_cells` with Kalman continuity → persist `lineage_buffer.json`.
6. `StormVectorCalculator.calculate_vectors` (displacement `dx`/`dy`/`dt`;
   previous taken before tracking mutation; fallback prior history; skipped
   if `dt <= 0`, same timestamp, or no prior).
7. Match configured NWS alerts to cells (`alert_matching`).
8. Atomic-write `stormcells_YYYYMMDD-HHMMSS.json`.
9. Return integration input; integration publishes public indexes after DB
   + JSON commit. Non-finite numbers rejected; output compatibility-sensitive.

## Cell extraction

- **Radar gates → ProbSevere polygons**: `GateMapper` rasterizes ProbSevere
  (antimeridian-aware; negative lon +360), `all_touched`; per-cell assignment.
- **Baseline mask**: reflectivity ≥ `min(baseline_refl_floor, refl_threshold)`
  (`gatemapper.baseline_refl_floor` **37.5**, `refl_threshold` **37.5 dBZ**);
  non-finite excluded; grid cropped + `crop_pad_px` **2**.
- **`min_seed_percentage`** (**0.001**, [0,1]): polygon triggered only if
  seeded gates ≥ `pixel_counts * min_seed_percentage`.
- **Per-cell dynamic threshold** (`drop_offset` **10.0**,
  `dynamic_min_threshold` `{switch_max_refl 45, low 37.5, high 40.0}`,
  `max_refl_clamp` **52.0**): `min_thresh = low if max_refl < switch else
  high`; `dyn_thresh = max(min_thresh, min(max_refl, clamp) - drop_offset)`.
- **Watershed expansion** (`skimage.segmentation.watershed`, distance
  transform, per connected component, seeded by valid cells; `numpy`/`scipy`).
- **Reassign + minimum size**: pixels below `dyn_thresh` re-zeroed; cells
  with `<= reject_clusters_at_or_below_gates` **5** gates rejected (gate
  count, not km²); no polygon cells unless `disable_polygon_expansion`.
- **`disable_polygon_expansion`**: skip GateMapper watershed; cells come
  straight from original ProbSevere geometry (still normalized/rasterized
  for the detection mask; ProbSevere polygons used as footprints).
- **Geometry** (`draw_bbox`, `save`): longest `find_contours` contour
  (`contour_level` **0.5**), adaptive downsampling (`contour_downsample`
  **8**, `keep_all_step` 1 / `coarse_step` 4, `coordinate_decimals` **3**),
  grid snapping, `bbox` `[lat, lon%360]`; rounding `save.polygon_decimals`
  **3**; `centroid_decimals` **3**; hail-core polygon from PrecipFlag class
  **6** (`hail.contour_*`, `hail.preciptype_class`, `hail.contour_sampling_step`,
  `hail.contour_level`).
- **`num_gates`** = gate count; **`max_refl`** max radar in mask; **centroid
  is reflectivity-weighted** (`exp(refl - max_refl)`, uniform fallback,
  lon%360); cells without finite centroid dropped.
- **`event_type=ACTIVE`** initially; `parent_ids=[]`, `split_from=null`.
- **ProbSevere**: original (not watershed-expanded) polygon preserved for
  StormProb (`stormprob.geometry.centroid_full`, `polygon_full`, `radial`
  64 rays ≤100 km, km, 0.1 km floor); cell `id` = ProbSevere `properties.ID`;
  missing ProbSevere ⇒ no cells in watershed mode / single-frame; PrecipType
  missing degrades hail-core only. **StormProb interplay**: previous committed
  cycle `modules.StormProb` 15-min `ok` lead seeds Kalman velocity +
  control input; current-cycle inference never a control input.
- **Morphology** `properties.morphology`: `linearity`, `branching_factor`,
  `solidity`, `defect_max_depth`, `defect_bearing`, `aspect_ratio`; tiny
  cells (`< min_pixels_full_analysis` **25**) get defaults; skeleton +
  convexity defects (`min_contour_points_for_defects` **10**;
  `morphology.*`).

## Tracking + lineage

`StormCellTracker`, re-instantiated per scan; only `lineage_buffer.json`
persists. `event_type` vs `tracking_mode` are separate axes.

**Matching order** (`update_cells`):

1. **Lineage first** (`detect_lineage_events`, hysteresis `min_confirmations`
   **2** consecutive scans, `max_pending` **100**, `prune_after_scans` **5**,
   `scan_interval_seconds` **120**; `tracked_overlap_ratio` **0.10**
   parent-area overlap; antimeridian; `bounds_prefilter_buffer_deg` **0**;
   `lineage_buffer.json` in stormcell dir):
   - **MERGE** child `event_type=MERGE`, `parent_ids`, `merged_cells`
     (non-dominant parents), `split_from=null`, dominant parent = highest
     `max_refl`, tie `num_gates`, same-ID preferred; KF migration; merged-out
     parents emitted once `event_type=DISSIPATED`, `tracking_mode=dissipated`,
     `merged_to=child`, `merged_cells`.
   - **SPLIT** dominant child `ACTIVE`, secondary `SPLIT`, `split_from`
     parent, `split_from=null` when dominant keeps parent ID; `parent_ids=[]`
     on splits; KF migration + reset.
2. **Exact id match** `event_type=ACTIVE`, Kalman `update`, reset prediction.
3. **Secondary assignment** on leftovers (`assignment.method`, **kalman.yaml**,
   `greedy` default; `hybrid`/`hungarian` Hungarian + `prefilter_radius_km`
   **16 km** prefilter; **gating `gating_threshold` 6.0 Mahalanobis** with
   `min_radius_km` **2.0** haversine fallback; infeasible matrices keep
   finite partial matches; cost = `1.0*d_mahalanobis +
   2.0*(1-cosθ) + 0.5*size_similarity`, `MAX_DIRECTIONAL_COST` 2.0,
   `weight_size_similarity` 0.5, `default_dt_seconds` 120; production
   greedy ascending-cost one-to-one; lineage `unmatched_old` respected;
   re-acquisition `event_type=ACTIVE`, `tracking_mode=active`).
4. **Unmatched old cells** → **predicted-only tracks** (`tracking_mode=
   predicted`, `event_type` unchanged, no observation; `prediction_count`,
   `confidence`, `kalman_predicted_centroid`, `kalman_state`; centroid
   advances by Kalman `predict`; **control input** from previous cycle
   StormProb 15-min `east_km`/`north_km`; **terminate when `confidence <
   tracking.confidence_threshold` 0.4 or `tracking.max_prediction_time_minutes`
   6.0 (360 s)**; not emitted as `DISSIPATED`; StormProb records **explicit
   skipped forecast**, excluded from model feature/trajectory history,
   continuity rows remain for tracking but reacquisition revalidation
   applies; emitted
   with `tracking_mode=predicted`; StormProb-ready reacquired cells strict).
   Unmatched tracks lineage didn't classify and assignment can't pair carry
   into prediction; lineage-unmatched don't.
5. **Remaining unmatched tracks** `event_type=DISSIPATED`,
   `tracking_mode=dissipated`, emitted once, then dropped; orphan KFs removed.
6. **Remaining unmatched detections** `event_type=ACTIVE`, `tracking_mode=
   active`, `prediction_count=0`, `confidence=1.0`, new KF.

**Decay**: matched cell `max_refl < tracker.decay_max_refl_dbz` **30** →
`tracking_mode=decaying`, `decay_scan_count+=1`, `confidence *= 0.85` floor
**0.3**; else `active`, reset, `confidence=1.0`. `tracking_mode` values:
`active`, `predicted`, `decaying`, `dissipated`. **`disable_tracking`**: no
lineage/Kalman; `detection.tracking_disabled_defaults`
(`active`/`prediction_count 0`/`event_type active`); vectors + alerts still
run; CLI `--disable-tracking`.

## Kalman filter (`kalman/`, `config/kalman.yaml`)

6-D constant-acceleration state `[lat, lon, u, v, a_lat, a_lon]` (deg, deg,
m/s east/north, m/s²; lon 0-360 normalized); **`F`** per-scan `dt`;
**eastward velocity applied to longitude, northward to latitude; acceleration
and process-noise axes follow the same order**; position-only observation
**H**; **process noise white-jerk `kalman_filter.process_noise.acceleration`
0.1**; measurement noise `kalman_filter.measurement_noise.position` **0.5
km**; `innovation_covariance_regularization` 1e-6 / `singular_retry` 1e-4;
`initial_position_uncertainty_km` 1, `initial_velocity_variance` 100,
`initial_acceleration_variance` 1; `dt=fallback 120`. `kalman_state`
serialized `{lat, lon, u, v, a_lat, a_lon, P}`. **Confidence**
(`kalman.confidence`): `scan_confidence=base * confidence_decay_factor^scans`,
`time_factor`, `motion_factor`, `position_factor`, clamped [0,1].
**`dt_seconds`** real scan interval. `assignment.*`, `tracking.*`,
`confidence.*` in kalman.yaml.

## Alert matching (`tools/alert_matcher.py`, `detection.alert_matching`)

Called after vector calc; reads **official NWS alerts** published by ingest
(`data/Alerts/official`, `ids/`, `timestamps/`); `match_alerts_to_cells`.
**Event allowlist** (`alert_matching.events`, **7**): **Tornado Warning,
Severe Thunderstorm Warning, Tornado Watch, Severe Thunderstorm Watch,
Special Weather Statement, Severe Weather Statement, Flash Flood Warning**.
**Tornado upgrade** (`nws.tornado_upgrade`): `Tornado Emergency`, `PDS
Tornado Warning`. **Snapshot**: latest snapshot `≤ target`, none if newer
only; **`snapshot_max_age_seconds` 600**; snapshot cache **8**, geometry
cache **512**; `properties.expires` filtered (unparseable dropped); blocked
events never written; cell `alerts` = list of alert IDs. **Geometry**: alert
`Polygon`/`MultiPolygon`, ring repair; cell `bbox` polygon else **centroid
point**; **`polygon_match_buffer_deg` 0.005**, `point_match_buffer_deg`
**0.01**; `shapely.STRtree`, `intersects`. **Snapshot rejection** also in
production hardening: reject stale snapshots + expired cached features.
`match_alerts_to_cells` never raises for missing alerts.

## Output

`stormcells_YYYYMMDD-HHMMSS.json` written atomically (reject non-finite;
`indent=2`, `default=str`). Envelope `{source: "Edgemont Weather Service",
product: "EdgeWARN Storm Cells", version, modified (UTC Z), latest_timestamp,
features[]}`. Per-feature keys as in [data keys](../api/data_keys.md):
`id`, `num_gates`, `centroid`, `bbox`, `hail_core`, `max_refl`, `event_type`,
`parent_ids`, `split_from`, `merged_cells`, `merged_to`, `tracking_mode`,
`prediction_count`, `confidence`, `decay_scan_count`, `kalman_predicted_centroid`,
`kalman_state`, `properties.morphology`, `timestamp`, `dx`, `dy`, `dt`,
`alerts`, `stormprob.geometry`, plus downstream `modules`/`stormprob`.
`lineage_buffer.json` sidecar. **`lineage_buffer.json` pending state +
schema; `tracking` state not otherwise persisted (Kalman re-seeded per
scan).** Saved schema + timestamp naming are compatibility-sensitive: outputs
feed integration, CTAM, alerting, API indexes, StormProb, snapshots.

**Inactive-cell retention**: `detection.stormcell_cleanup_max_age_minutes`
(360, snapshot files by mtime); `api_index.inactive_cell_max_age_minutes`
(360, previous-cycle loading + cell files + index, `remove_old_cells`);
`api_index.stormprob_inactive_cell_max_age_minutes` (20, StormProb);
tracking prediction 6 min / confidence 0.4; lineage 5 scans; see
[integration](integration.md) and [production hardening](production_hardening.md).
