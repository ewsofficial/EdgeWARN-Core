import json
import copy
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import util.file as fs
from common.ingest.manifest import CycleInputManifest
from util.grib_loader import eccodes_thread_safe
from util.io import IOManager
from util.performance import tracker as perf_tracker

from EdgeWARN.process.detect.tools.save import CellDataSaver
from EdgeWARN.process.integrate.config import get_datasets_config, probsevere_field_map, stats_file_workers
from EdgeWARN.process.integrate.integrate import StormCellIntegrator
from EdgeWARN.process.integrate.integrate_glm import integrate_glm
from EdgeWARN.process.integrate.integrate_rap import get_rap_output_roots, integrate_rap
from EdgeWARN.process.integrate.utils import StatFileHandler

io_manager = IOManager("[CellIntegration]")
_GLM_OUTPUT_KEYS = {"GLM_FLASH_COUNT", "GLM_TOTAL_ENERGY"}
_AZSHEAR_SUPPORT_ENABLED = False


def _run_step(step_name, action):
    try:
        perf_tracker.start(step_name)
        result = action()
        perf_tracker.stop(step_name)
        return result
    except Exception:
        if step_name in perf_tracker.active_timers:
            perf_tracker.stop(step_name)
        raise


def _selected_input_path(filepath, input_manifest, product=None):
    from common.ingest.mrms.config import get_registry
    registry = get_registry()
    if product is None:
        from common.ingest.mrms.core_contract import LEGACY_ALIASES
        product = next((identity for alias, identity in LEGACY_ALIASES.items()
                        if getattr(fs, alias, None) == filepath), None)
    if product is not None and registry is not None and not registry.is_enabled(product):
        return None
    if input_manifest is not None:
        if product is not None:
            records = [r for r in input_manifest.current_inputs(family="mrms")
                       if r.product == product and r.validated]
            record = max(records, key=lambda r: r.analysis_time, default=None)
        else:
            record = input_manifest.latest_for_directory(filepath)
        return record.local_path if record is not None else None

    latest_files = fs.latest_files(filepath, 1)
    return latest_files[-1] if latest_files else None


def _selection_label(input_manifest):
    return "pinned" if input_manifest is not None else "latest"


def _stats_scratch_cells(cells):
    """Write targets for one statistics file: id plus an empty property bag.

    ``integrate_multi_stats`` only reads ``id`` and the shared cell contexts and
    only writes its own configured keys, so each file can fill a scratch copy
    concurrently. A cell without ``properties`` keeps that shape so the merge
    adds the mapping exactly where the serial loop would have.
    """
    scratch = []
    for cell in cells:
        scratch_cell = {"id": cell.get("id")}
        if "properties" in cell:
            scratch_cell["properties"] = {}
        scratch.append(scratch_cell)
    return scratch


def _integrate_dataset_groups(integrator, cells, input_manifest=None):
    grouped_configs = defaultdict(list)
    for config in get_datasets_config():
        grouped_configs[config["filepath"]].append(config)

    cell_contexts = integrator.build_cell_contexts(cells)

    jobs = []
    for filepath, group_list in grouped_configs.items():
        name_list = [c["name"] for c in group_list]
        name_str = ", ".join(name_list)

        try:
            selected_file = _selected_input_path(filepath, input_manifest, group_list[0].get("product"))
            if selected_file is None:
                io_manager.write_warning(f"No files found for {name_str} at {filepath}, skipping")
                continue

            io_manager.write_info(
                f"Using {_selection_label(input_manifest)} input for "
                f"{name_str}: {selected_file}"
            )
            jobs.append((name_str, selected_file, group_list))
        except Exception as e:
            io_manager.write_error(f"Failed to integrate {name_str} data: {e}")

    def _run_job(job):
        name_str, selected_file, group_list = job
        # Manifest records intentionally retain ``Path`` values so their
        # identity is immutable through the cycle.  The statistics
        # integrator predates that contract and determines its reader via
        # ``str.endswith``; convert only at this legacy boundary.
        return _run_step(
            f"Integration - {name_str}",
            lambda: integrator.integrate_multi_stats(
                str(selected_file),
                _stats_scratch_cells(cells),
                group_list,
                cell_contexts=cell_contexts,
            ),
        )

    # GRIB decodes release the GIL, so GRIB files decode concurrently. Each
    # decode holds a full CONUS grid, which is why the pool is small and
    # configured. HDF5/netCDF reads are not thread safe, so any non-GRIB file
    # stays on the calling thread, exactly as before.
    outcomes = [None] * len(jobs)

    def _record(index):
        try:
            outcomes[index] = (jobs[index], _run_job(jobs[index]), None)
        except Exception as e:
            outcomes[index] = (jobs[index], None, e)

    pooled = [index for index, job in enumerate(jobs) if str(job[1]).endswith(".grib2")]
    max_workers = min(stats_file_workers(), len(pooled))
    if max_workers < 2 or not eccodes_thread_safe():
        pooled = []
    pooled_set = set(pooled)

    if pooled:
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="stats-file") as executor:
            futures = [executor.submit(_record, index) for index in pooled]
            for index in range(len(jobs)):
                if index not in pooled_set:
                    _record(index)
            for future in futures:
                future.result()
    else:
        for index in range(len(jobs)):
            _record(index)

    # Merge in catalog order so property insertion order and last-writer
    # semantics match the former one-file-at-a-time loop.
    result_cells = cells
    for (name_str, _selected_file, _group_list), scratch, error in outcomes:
        if error is not None:
            io_manager.write_error(f"Failed to integrate {name_str} data: {error}")
            continue
        if result_cells is cells:
            result_cells = copy.deepcopy(cells)
        for target_cell, scratch_cell in zip(result_cells, scratch):
            if "properties" in scratch_cell:
                target_cell.setdefault("properties", {}).update(scratch_cell["properties"])
        io_manager.write_debug(f"Integration completed for {name_str}")

    return result_cells


def _integrate_azshear(integrator, cells, input_manifest=None):
    if not _AZSHEAR_SUPPORT_ENABLED:
        io_manager.write_info("AzShear support feature integration disabled")
        return cells

    try:
        from common.ingest.mrms.config import get_registry
        registry = get_registry()
        low = "MergedAzShear_0-2kmAGL_00.50"
        mid = "MergedAzShear_3-6kmAGL_00.50"
        if registry is not None and not all(registry.is_enabled(p) for p in (low, mid)):
            io_manager.write_warning("AzShear support inputs disabled by ingestion configuration")
            return cells
        low_file = _selected_input_path(fs.MRMS_AZSHEARLOW_DIR, input_manifest, low)
        mid_file = _selected_input_path(fs.MRMS_AZSHEARMID_DIR, input_manifest, mid)
        if low_file and mid_file:
            io_manager.write_info(f"Integrating AzShear support features for {len(cells)} cells")
            return _run_step(
                "Integration - AzShear Features",
                lambda: integrator.integrate_azshear_features(
                    str(low_file),
                    str(mid_file),
                    cells,
                ),
            )

        io_manager.write_warning("AzShear feature extraction skipped due to missing low/mid AzShear files")
    except Exception as e:
        io_manager.write_error(f"Failed to integrate AzShear support features: {e}")

    return cells


def _integrate_probsevere(integrator, cells, input_manifest=None):
    try:
        selected_file = _selected_input_path(
            fs.MRMS_PROBSEVERE_DIR,
            input_manifest,
            "ProbSevere",
        )
        if selected_file is None:
            io_manager.write_warning("No ProbSevere files found, skipping ProbSevere integration")
            return cells

        with open(selected_file, "r") as f:
            probsevere_data = json.load(f)
        io_manager.write_info(
            f"Using {_selection_label(input_manifest)} ProbSevere input: "
            f"{selected_file}"
        )

        cells = _run_step(
            "Integration - ProbSevere",
            lambda: integrator.integrate_probsevere(probsevere_data, cells),
        )
        io_manager.write_debug("Successfully integrated ProbSevere data")
    except Exception as e:
        io_manager.write_error(f"Failed to integrate ProbSevere data: {e}")

    return cells


def _integrate_glm(cells, input_manifest=None):
    try:
        io_manager.write_info(f"Integrating GLM data for {len(cells)} cells")
        selected_file = _selected_input_path(fs.GOES_GLM_DIR, input_manifest)
        if selected_file:
            io_manager.write_info(
                f"Using {_selection_label(input_manifest)} GLM input: "
                f"{selected_file}"
            )
            cells = _run_step("Integration - GLM", lambda: integrate_glm(cells, selected_file))
            io_manager.write_debug("Successfully integrated GLM data")
        else:
            io_manager.write_warning("No GLM files found, skipping GLM integration")

    except Exception as e:
        io_manager.write_error(f"Failed to integrate GLM data: {e}")

    return cells


def _integrate_rap(cells, input_manifest=None):
    try:
        io_manager.write_info(f"Integrating RAP data for {len(cells)} cells")
        selected_file = _selected_input_path(fs.RAP_DIR, input_manifest)
        if selected_file:
            io_manager.write_info(
                f"Using {_selection_label(input_manifest)} RAP input: "
                f"{selected_file}"
            )
            cells = _run_step("Integration - RAP", lambda: integrate_rap(cells, selected_file, io_manager))
            io_manager.write_debug("Successfully integrated RAP data")
        else:
            io_manager.write_warning("No RAP files found, skipping RAP integration")
    except Exception as e:
        io_manager.write_error(f"Failed to integrate RAP data: {e}")

    return cells


def _clone_cells_for_worker(cells, preserve_properties=False):
    worker_cells = []
    for cell in cells:
        worker_cell = {"id": cell.get("id"), "properties": {}}
        for key in ("bbox", "centroid", "timestamp"):
            if key in cell:
                worker_cell[key] = copy.deepcopy(cell[key])

        if preserve_properties:
            worker_cell["properties"] = copy.deepcopy(cell.get("properties", {}))

        worker_cells.append(worker_cell)

    return worker_cells


def _stringify_cell_id(cell):
    cell_id = cell.get("id")
    if cell_id is None:
        return None
    return str(cell_id)


def _extract_patch_for_keys(worker_cells, owned_keys):
    patch = {}
    for cell in worker_cells:
        cell_id = _stringify_cell_id(cell)
        if cell_id is None:
            continue

        props = cell.get("properties", {})
        delta = {key: props[key] for key in owned_keys if key in props}
        if delta:
            patch[cell_id] = delta

    return patch


def _merge_property_value(existing_value, incoming_value):
    if isinstance(existing_value, dict) and isinstance(incoming_value, dict):
        for key, value in incoming_value.items():
            if key in existing_value:
                existing_value[key] = _merge_property_value(existing_value[key], value)
            else:
                existing_value[key] = copy.deepcopy(value)
        return existing_value

    return copy.deepcopy(incoming_value)


def _merge_property_patch(result_cells, patch):
    if not patch:
        return result_cells

    cell_index = {}
    for cell in result_cells:
        cell_id = _stringify_cell_id(cell)
        if cell_id is not None:
            cell_index[cell_id] = cell

    for cell_id, delta in patch.items():
        target_cell = cell_index.get(cell_id)
        if target_cell is None:
            io_manager.write_warning(f"Worker patch returned unknown cell id {cell_id}, ignoring")
            continue

        target_props = target_cell.setdefault("properties", {})
        for key, value in delta.items():
            if key in target_props:
                target_props[key] = _merge_property_value(target_props[key], value)
            else:
                target_props[key] = copy.deepcopy(value)

    return result_cells


def _stats_owned_keys():
    return {config["key"] for config in get_datasets_config()}


def _support_owned_keys():
    return set(probsevere_field_map().keys()) | set(_GLM_OUTPUT_KEYS) | set(get_rap_output_roots())


def _run_enrichment_serial(
    integrator,
    cells,
    *,
    include_glm=True,
    include_rap=True,
    input_manifest=None,
):
    result_cells = cells
    result_cells = _integrate_dataset_groups(
        integrator,
        result_cells,
        input_manifest,
    )
    if _AZSHEAR_SUPPORT_ENABLED:
        result_cells = _integrate_azshear(integrator, result_cells, input_manifest)
    result_cells = _integrate_probsevere(integrator, result_cells, input_manifest)
    if include_glm:
        result_cells = _integrate_glm(result_cells, input_manifest)
    if include_rap:
        result_cells = _integrate_rap(result_cells, input_manifest)
    return result_cells


def _run_parallel_enrichment(
    integrator,
    cells,
    *,
    include_glm=True,
    include_rap=True,
    input_manifest=None,
):
    if not cells:
        return cells

    stats_keys = _stats_owned_keys()
    support_keys = _support_owned_keys()

    def run_stats_worker():
        worker_cells = _clone_cells_for_worker(cells)
        worker_result = _run_step(
            "Integration - Worker Stats",
            lambda: _integrate_dataset_groups(
                integrator,
                worker_cells,
                input_manifest,
            ),
        )
        return _extract_patch_for_keys(worker_result, stats_keys)

    def run_azshear_worker():
        worker_cells = _clone_cells_for_worker(cells, preserve_properties=True)
        worker_result = _run_step(
            "Integration - Worker AzShear",
            lambda: _integrate_azshear(
                integrator,
                worker_cells,
                input_manifest,
            ),
        )
        return _extract_patch_for_keys(worker_result, {"azshear"})

    def run_support_worker():
        worker_cells = _clone_cells_for_worker(cells)

        def _run():
            staged_cells = _integrate_probsevere(
                integrator,
                worker_cells,
                input_manifest,
            )
            if include_glm:
                staged_cells = _integrate_glm(staged_cells, input_manifest)
            if include_rap:
                staged_cells = _integrate_rap(staged_cells, input_manifest)
            return staged_cells

        worker_result = _run_step("Integration - Worker Support", _run)
        return _extract_patch_for_keys(worker_result, support_keys)

    future_order = ["stats", "support"]
    if _AZSHEAR_SUPPORT_ENABLED:
        future_order.insert(1, "azshear")
    patches = {name: {} for name in future_order}

    with ThreadPoolExecutor(max_workers=len(future_order)) as executor:
        futures = {
            "stats": executor.submit(run_stats_worker),
            "support": executor.submit(run_support_worker),
        }
        if _AZSHEAR_SUPPORT_ENABLED:
            futures["azshear"] = executor.submit(run_azshear_worker)

        for worker_name in future_order:
            try:
                patches[worker_name] = futures[worker_name].result()
                io_manager.write_debug(f"[{worker_name}] worker completed")
            except Exception as exc:
                io_manager.write_error(f"[{worker_name}] worker failed: {exc}")
                patches[worker_name] = {}

    def _merge_all():
        merged_cells = cells
        for worker_name in future_order:
            merged_cells = _merge_property_patch(merged_cells, patches[worker_name])
        return merged_cells

    return _run_step("Integration - Merge", _merge_all)


def _resolve_stormprob_source_times(input_manifest):
    """Map source families to analysis times for the StormProb audit.

    Returns ``{}`` when no manifest is available (audit skipped; readiness is
    purely value-based). With a manifest, unresolvable families map to None
    so records flag ``absent-source:<family>`` explicitly.
    """
    if input_manifest is None:
        return {}

    def _latest_time(predicate):
        candidates = [record for record in input_manifest.current_inputs()
                      if predicate(record)]
        if not candidates:
            return None
        return max(candidates, key=lambda record: record.analysis_time).analysis_time

    return {
        "rap": _latest_time(lambda record: record.family == "rap"),
        "mrms": _latest_time(lambda record: record.family == "mrms"),
        "probsevere": _latest_time(
            lambda record: "probsevere" in record.product.lower()),
    }


def _attach_stormprob_inputs(cells, timestamp, input_manifest=None):
    """Phase 1 StormProb input collection (post-enrichment, pre-inference).

    Runs after MRMS/RAP/ProbSevere enrichment and before CTAM/inference.
    Additive only (``cell["stormprob"]["observation"]``); failure-isolated so
    enrichment output always survives.
    """
    try:
        from EdgeWARN.stormprob.records import build_observation_record

        source_times = _resolve_stormprob_source_times(input_manifest)
        for cell in cells:
            try:
                record = build_observation_record(
                    cell,
                    analysis_time=cell.get("timestamp") or timestamp,
                    source_times=source_times,
                    cycle_manifest=input_manifest,
                )
                stormprob = cell.setdefault("stormprob", {})
                stormprob["observation"] = record
                stormprob["feature_schema"] = record["schema_version"]
            except Exception as exc:
                io_manager.write_warning(
                    f"StormProb observation skipped for cell {cell.get('id')}: {exc}"
                )
    except Exception as exc:
        io_manager.write_warning(f"StormProb input collection skipped: {exc}")
    return cells


def _run_ctam_if_enabled(cells, timestamp, disable_ctam, json_path=None, input_manifest=None,
                         disable_ctam_modules=False, disable_stormprob=False, frozen_discovery=None):
    if disable_ctam:
        io_manager.write_info("CTAM module execution disabled via command-line flag")
        return cells, None

    try:
        from EdgeWARN.ctam.run import run_ctam_result

        io_manager.write_info(f"Running CTAM modules for {len(cells)} cells")
        cycle_id = timestamp
        try:
            cycle_id = datetime.fromisoformat(str(timestamp)).strftime("%Y%m%d-%H%M%S")
        except (TypeError, ValueError):
            pass
        ctam_result = _run_step(
            "Integration - CTAM",
            lambda: run_ctam_result(
                cells,
                timestamp=cycle_id,
                json_path=json_path,
                input_manifest=input_manifest,
                disable_ctam_modules=disable_ctam_modules,
                disable_stormprob=disable_stormprob,
                frozen_discovery=frozen_discovery,
            ),
        )
        cells = ctam_result.cells
        io_manager.write_debug("CTAM module execution completed successfully")
    except Exception as e:
        from EdgeWARN.ctam.preflight import StormProbDependencyError
        if isinstance(e, StormProbDependencyError):
            raise
        io_manager.write_error(f"Failed to run CTAM modules: {e}")

        ctam_result = None
    return cells, ctam_result


def _save_cells(handler, timestamp, cells, json_path):
    data = CellDataSaver(None, None, None, None, None, None).create_json_structure(timestamp, cells)
    handler.write_json(data, json_path)


def _public_route_payloads(timestamp, ctam_result):
    """Build host-owned registry/wrappers while retaining declared LKG routes."""
    if ctam_result is None:
        return {}
    public_root = fs.DATA_DIR / "ctam" / "public"
    prior = {}
    try:
        prior_doc = json.loads((public_root / "registry.json").read_text(encoding="utf-8"))
        prior = {item["id"]: item for item in prior_doc.get("modules", []) if isinstance(item, dict) and isinstance(item.get("id"), str)}
    except (OSError, ValueError, TypeError):
        pass
    published_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    cycle_id = ctam_result.cycle_id or str(timestamp)
    payloads = {}
    modules = []
    for manifest in ctam_result.manifests:
        if not manifest.public_routes:
            continue
        routes = []
        for declaration in manifest.public_routes:
            value = ctam_result.committed_routes.get(manifest.module_id, {}).get(declaration.route_id)
            prior_path = public_root / "modules" / manifest.module_id / f"{declaration.route_id}.json"
            was_available = prior_path.is_file() and any(route.get("id") == declaration.route_id and route.get("available") is True for route in prior.get(manifest.module_id, {}).get("routes", []) if isinstance(route, dict))
            available = value is not None or was_available
            href = f"/api/v3/modules/{manifest.module_id}/{declaration.route_id}"
            routes.append({"id": declaration.route_id, "description": declaration.description, "href": href, "available": available})
            if value is not None:
                payloads[public_root / "modules" / manifest.module_id / f"{declaration.route_id}.json"] = {
                    "schema_version": 1, "module_id": manifest.module_id,
                    "module_version": manifest.version, "route_id": declaration.route_id,
                    "cycle_id": cycle_id, "published_at": published_at, "data": value,
                }
        modules.append({"id": manifest.module_id, "name": manifest.name, "version": manifest.version,
                        "href": f"/api/v3/modules/{manifest.module_id}", "routes": routes})
    payloads[public_root / "registry.json"] = {"schema_version": 1, "modules": modules}
    return payloads


def _publish_grids(timestamp, ctam_result, field_payload, remove_old_cells, *, disable_stormprob):
    """Publish committed module grids and StormProb's field as a grid.

    Nothing here may fail the cycle, whose JSON is already in place.
    """
    try:
        from EdgeWARN.api_integration.config import (
            remove_old_cells_realtime,
            stormprob_field_max_age_minutes,
        )
        from EdgeWARN.ctam.grid_store import publish_grids
        from EdgeWARN.stormprob import field as stormprob_field

        grids = {}
        declared = None
        if ctam_result is not None:
            grids = {(module_id, grid_id): payload
                     for module_id, files in ctam_result.committed_grids.items()
                     for grid_id, payload in files.items()}
            declared = {(manifest.module_id, grid.grid_id)
                        for manifest in ctam_result.manifests for grid in manifest.grids}
        root = fs.DATA_DIR / "ctam" / "public" / "grids"
        if field_payload is not None:
            try:
                grids[stormprob_field.GRID_KEY] = stormprob_field.as_grid(field_payload)
            except Exception as exc:
                io_manager.write_warning(f"Failed to encode the StormProb grid: {exc}")
        # StormProb is built in, so no manifest declares its grid. Like its field
        # index, the grid stays listed while a restart has StormProb disabled.
        if declared is not None and (
                not disable_stormprob or root.joinpath(*stormprob_field.GRID_KEY).is_dir()):
            declared.add(stormprob_field.GRID_KEY)
        expire = remove_old_cells_realtime() if remove_old_cells is None else remove_old_cells
        publish_grids(
            root, stormprob_field.cycle_key(timestamp), grids, declared=declared,
            max_age_minutes=stormprob_field_max_age_minutes() if expire else None,
            warn=io_manager.write_warning)
    except Exception as exc:
        io_manager.write_warning(f"Failed to publish CTAM grids: {exc}")


def _publish_cycle(handler, timestamp, cells, json_path, remove_old_cells, input_manifest=None,
                   ctam_result=None, *, disable_stormprob=False):
    """Commit StormProb inputs, then publish derived JSON and indexes."""
    from EdgeWARN.ctam.publication import CTAMPublicationCoordinator
    from EdgeWARN.stormprob.database import StormProbRepository, clean_public_projection
    from .history import CellHistoryManager

    projected_cells = [clean_public_projection(copy.deepcopy(cell)) for cell in cells]
    for cell in projected_cells:
        cell.pop("stormprob", None)
    snapshot = CellDataSaver(None, None, None, None, None, None).create_json_structure(timestamp, projected_cells)
    histories = CellHistoryManager(io_manager).prepare_cell_history_updates(projected_cells)
    payloads = {json_path: snapshot, **histories, **_public_route_payloads(timestamp, ctam_result)}
    manifest_record = None
    if input_manifest is not None:
        manifest_record = {
            "cycle_time": input_manifest.cycle_time,
            "inputs": [{"family": item.family, "product": item.product,
                        "analysis_time": item.analysis_time,
                        "local_path": str(item.local_path), "validated": item.validated}
                       for item in input_manifest.inputs],
        }
    repository = StormProbRepository()
    forecasts = []
    for cell in cells:
        result = (cell.get("modules") or {}).get("StormProb") or {}
        if result.get("status") in {"success", "partial", "error", "skipped"}:
            forecasts.extend(result.get("leads", []))
    publication_started = time.perf_counter()
    sqlite_started = time.perf_counter()
    repository.commit_cycle(str(timestamp), timestamp, cells, manifest_record,
                            projection_cells=projected_cells, projection_path=json_path,
                            forecasts=forecasts or None,
                            forecast_policy="preserve" if disable_stormprob else "invalidate",
                            write_pending_forecasts=not disable_stormprob)
    sqlite_seconds = time.perf_counter() - sqlite_started
    field_payload = None
    field_seconds = 0.0
    if not disable_stormprob:
        field_started = time.perf_counter()
        try:
            from EdgeWARN.stormprob import field as stormprob_field

            patches = []
            failed_fields = 0
            for cell in cells:
                if not isinstance(cell, dict):
                    continue
                result = (cell.get("modules") or {}).get("StormProb") or {}
                if result.get("field_status") == "error":
                    failed_fields += 1
                record = cell.get("stormprob")
                if isinstance(record, dict) and isinstance(record.get("field_patch"), dict):
                    patches.append(record["field_patch"])
            payload = stormprob_field.encode_field(patches, timestamp)
            if not payload.startswith(stormprob_field.MAGIC):
                raise ValueError("encoded field artifact lacks its magic header")
            field_payload = payload
            if failed_fields:
                io_manager.write_warning(
                    f"StormProb probability field omitted {failed_fields} cell(s) "
                    "after rasterization errors"
                )
        except Exception as exc:
            io_manager.write_warning(f"Failed to encode StormProb probability field: {exc}")
        field_seconds = time.perf_counter() - field_started
    coordinator = CTAMPublicationCoordinator(fs.DATA_DIR / "ctam" / "transactions")
    coordinator.recover()
    index_seconds = 0.0
    field_publish_seconds = 0.0

    def _publish_indexes():
        nonlocal index_seconds, field_publish_seconds
        field_started = time.perf_counter()
        if field_payload is not None:
            # The field is written only after every JSON target of this cycle
            # has been replaced, so an artifact never appears for an unpublished
            # scan. A field failure still publishes the cycle and its indexes.
            try:
                from EdgeWARN.stormprob.database import field_path
                from util.atomic import atomic_write_bytes

                atomic_write_bytes(field_path(timestamp), field_payload)
            except Exception as exc:
                io_manager.write_warning(
                    f"Failed to publish StormProb probability field: {exc}"
                )
        _publish_grids(timestamp, ctam_result, field_payload, remove_old_cells,
                       disable_stormprob=disable_stormprob)
        field_publish_seconds = time.perf_counter() - field_started
        index_started = time.perf_counter()
        try:
            _update_api_indexes(projected_cells, remove_old_cells, timestamp)
        finally:
            index_seconds = time.perf_counter() - index_started

    filesystem_started = time.perf_counter()
    snapshot["modified"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    coordinator.publish(payloads, publish_indexes=_publish_indexes, transaction_id=str(timestamp).replace(":", "-"),
                        db_dependency={"path": str(repository.path), "cycle_id": str(timestamp)})
    filesystem_seconds = (time.perf_counter() - filesystem_started
                          - index_seconds - field_publish_seconds)
    repository.mark_projection_published(str(timestamp))
    from EdgeWARN.api_integration.config import (
        remove_old_cells_realtime,
        stormprob_inactive_cell_max_age_minutes,
    )
    prune_inactive = remove_old_cells_realtime() if remove_old_cells is None else remove_old_cells
    if prune_inactive and not disable_stormprob:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=stormprob_inactive_cell_max_age_minutes())
        try:
            (
                forecasts_removed,
                observations_removed,
                projections_scrubbed,
                cycles_removed,
            ) = repository.prune_inactive_cells(cutoff)
            if forecasts_removed or observations_removed or projections_scrubbed or cycles_removed:
                io_manager.write_info(
                    "Pruned inactive StormProb data "
                    f"forecasts={forecasts_removed} observations={observations_removed} "
                    f"cycle_projections={projections_scrubbed} cycles={cycles_removed}"
                )
        except Exception as exc:
            io_manager.write_warning(f"Failed to prune inactive StormProb data: {exc}")
    io_manager.write_info(
        "Publication phases "
        f"cycle_id={timestamp} cells={len(projected_cells)} "
        f"sqlite_transaction_seconds={sqlite_seconds:.6f} "
        f"field_seconds={field_seconds:.6f} "
        f"field_publish_seconds={field_publish_seconds:.6f} "
        f"filesystem_publication_seconds={filesystem_seconds:.6f} "
        f"api_index_seconds={index_seconds:.6f} "
        f"total_seconds={time.perf_counter() - publication_started:.6f}"
    )


def _update_history(cells, timestamp):
    try:
        from .history import CellHistoryManager

        history_manager = CellHistoryManager(io_manager)
        _run_step("Integration - History", lambda: history_manager.update_cell_histories(cells, timestamp))
    except Exception as e:
        io_manager.write_error(f"Failed to update cell history: {e}")


def _update_api_indexes(cells, remove_old_cells, timestamp):
    try:
        from EdgeWARN.api_integration.index_manager import APIIndexManager

        api_index = APIIndexManager(io_manager, remove_old_cells=remove_old_cells)

        active_cell_ids = [cell["id"] for cell in cells if "timestamp" in cell]

        def _update():
            rebuild_started = time.perf_counter()
            api_index.publish_cycle_indexes(
                datetime.fromisoformat(str(timestamp).replace("Z", "+00:00")).strftime("%Y%m%d-%H%M%S"),
                active_cell_ids,
            )
            rebuild_seconds = time.perf_counter() - rebuild_started
            io_manager.write_info(
                "API index rebuild "
                f"cycle_id={timestamp} active_cells={len(active_cell_ids)} "
                f"projection_timestamps={len(api_index.stormcell_timestamps)} "
                f"projection_cells={len(api_index.cell_timestamps)} "
                f"projection_query_seconds={api_index.projection_query_seconds:.6f} "
                f"projection_reused={api_index.projection_reused} "
                "sqlite_indexes=cycles_published,observations_cycle_cell "
                f"rebuild_seconds={rebuild_seconds:.6f} "
                f"cleanup_seconds={api_index.cleanup_seconds:.6f} "
                f"index_write_seconds={api_index.index_write_seconds:.6f}"
            )

        _run_step("Integration - API Index", _update)
    except Exception as e:
        io_manager.write_error(f"Failed to update API indexes: {e}")
        raise


def main(
    json_path=None,
    remove_old_cells=None,
    disable_ctam=False,
    disable_ctam_modules=False,
    disable_stormprob=False,
    frozen_discovery=None,
    mrms_core_only=False,
    input_manifest: CycleInputManifest | None = None,
    final_input_provider=None,
):
    handler = StatFileHandler(io_manager)
    integrator = StormCellIntegrator(io_manager)

    if json_path is None:
        raise ValueError("json_path must be provided to integration.main")

    cells, timestamp = handler.load_json(json_path)
    result_cells = cells

    result_cells = _run_parallel_enrichment(
        integrator,
        result_cells,
        include_glm=not mrms_core_only,
        include_rap=not mrms_core_only,
        input_manifest=input_manifest,
    )
    if final_input_provider is not None:
        final_manifest = final_input_provider()
        if final_manifest is None:
            raise RuntimeError("Final optional-input snapshot was not published")
        initial = set(input_manifest.inputs) if input_manifest is not None else set()
        added = tuple(record for record in final_manifest.current_inputs()
                      if record not in initial)
        if added:
            result_cells = _run_parallel_enrichment(
                integrator, result_cells, include_glm=False, include_rap=False,
                input_manifest=CycleInputManifest(cycle_time=final_manifest.cycle_time, inputs=added),
            )
        input_manifest = final_manifest
    if not disable_ctam and not disable_stormprob:
        result_cells = _run_step(
            "Integration - StormProb Inputs",
            lambda: _attach_stormprob_inputs(result_cells, timestamp, input_manifest),
        )
        from EdgeWARN.ctam.preflight import validate_stormprob_cycle
        validate_stormprob_cycle(result_cells, input_manifest)
    # Forecast inference reads only committed database rows. Commit the input
    # side of this cycle before CTAM; publication below upgrades the pending
    # four-lead rows and publishes the derived projections afterward.
    try:
        from EdgeWARN.stormprob.database import StormProbRepository
        StormProbRepository().commit_cycle(
            str(timestamp), timestamp, result_cells,
            forecast_policy="preserve", write_pending_forecasts=False)
    except Exception as exc:
        io_manager.write_warning(f"StormProb input commit failed before CTAM: {exc}")
    ctam_output = _run_ctam_if_enabled(
        result_cells,
        timestamp,
        disable_ctam,
        json_path=json_path,
        input_manifest=input_manifest,
        disable_ctam_modules=disable_ctam_modules,
        disable_stormprob=disable_stormprob,
        frozen_discovery=frozen_discovery,
    )
    # Preserve compatibility with tests and integrations that replace the
    # historical helper and return only the cell list.
    if isinstance(ctam_output, tuple) and len(ctam_output) == 2:
        result_cells, ctam_result = ctam_output
    else:
        result_cells, ctam_result = ctam_output, None

    try:
        _run_step("Integration - Publication", lambda: _publish_cycle(
            handler, timestamp, result_cells, json_path, remove_old_cells,
            input_manifest, ctam_result,
            disable_stormprob=disable_ctam or disable_stormprob))
    except Exception as exc:
        io_manager.write_error(f"Failed to save integrated stormcells to {json_path}: {exc}")
        raise
