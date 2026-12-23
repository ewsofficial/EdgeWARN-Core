"""
CTAM Pipeline Entry Point

Provides a single entry point for CTAM processing on storm cell data:

- The reserved built-in StormProb module runs in-process through the host
  service boundary and always runs first.
- External modules are discovered from manifests below ``ctam_modules/`` and
  executed out of process in dependency order through the internal API v1.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from EdgeWARN.alerts import AlertManager
from common.ingest.manifest import CycleInputManifest

from . import discovery, readiness
from .manifest import ModuleManifest
from .runner import ModuleRunResult

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class CTAMRunResult:
    """Cycle output retained by the integration publication boundary."""

    cells: list[dict[str, Any]]
    manifests: tuple[ModuleManifest, ...]
    module_results: tuple[ModuleRunResult, ...]
    committed_routes: dict[str, dict[str, Any]]
    cycle_id: str | None = None
    committed_grids: dict[str, dict[str, bytes]] = field(default_factory=dict)


def _run_phase1_discovery_dry_run(
    cells: list[dict[str, Any]],
    timestamp: str,
    json_path: str | None,
    input_manifest: CycleInputManifest | None,
    frozen_discovery=None,
) -> None:
    """Discover external modules and record per-cycle readiness. Launches nothing.

    This pre-execution pass must never block the pipeline, so every failure
    here is caught and logged rather than raised.
    """
    try:
        started_at = datetime.now(timezone.utc)
        catalog = readiness.build_catalog(
            cells=cells,
            timestamp=timestamp,
            stormcell_path=json_path,
            input_manifest=input_manifest,
        )
        discovery_result = frozen_discovery or discovery.discover_modules()

        evaluations = {}
        for module in discovery_result.modules:
            if module.manifest is None:
                continue
            evaluations[module.module_id] = readiness.evaluate_requirements(
                module.manifest, catalog
            )

        status = readiness.cycle_status(
            catalog=catalog,
            discovery=discovery_result,
            evaluations=evaluations,
            state=readiness.CYCLE_STATE_REQUIREMENTS_EVALUATED,
            started_at=started_at,
            finished_at=datetime.now(timezone.utc),
        )
        readiness.write_cycle_status(status)
        _LOG.info(
            "CTAM discovery: root=%s root_present=%s runnable=%d/%d",
            discovery_result.root, discovery_result.root_present,
            len(discovery_result.runnable), len(discovery_result.modules),
        )
    except Exception as exc:
        _LOG.warning("CTAM discovery/readiness pass failed: %s", exc)


def _run_external_modules(cells, timestamp, json_path, input_manifest, *, frozen_discovery=None):
    """Execute only already-discovered manifests; legacy built-ins stay separate."""
    if not timestamp:
        return cells, (), (), {}, {}
    manifests = {}
    try:
        from .runner import ExternalModuleRunner
        catalog = readiness.build_catalog(
            cells=cells, timestamp=timestamp, stormcell_path=json_path,
            input_manifest=input_manifest)
        discovered = frozen_discovery or discovery.discover_modules()
        manifests = {
            item.module_id: item.manifest for item in discovered.runnable
            if item.manifest is not None
        }
        if not manifests:
            return cells, tuple(manifests.values()), (), {}, {}
        runner = ExternalModuleRunner(catalog=catalog, cells=cells, manifests=manifests)
        results = runner.run()
        result_states = {result.module_id: result.state for result in results}
        evaluations = {
            module_id: readiness.evaluate_requirements(manifest, catalog)
            for module_id, manifest in manifests.items()
        }
        required_failed = any(
            manifests[result.module_id].required
            and result.state not in {"completed", "skipped_missing_requirements"}
            for result in results)
        readiness.write_cycle_status(readiness.cycle_status(
            catalog=catalog, discovery=discovered, evaluations=evaluations,
            state=(readiness.CYCLE_STATE_FAILED if required_failed
                   else readiness.CYCLE_STATE_COMPLETED),
            started_at=datetime.now(timezone.utc), finished_at=datetime.now(timezone.utc),
            module_states=result_states,
        ))
        for result in results:
            _LOG.info(
                "CTAM external module %r: %s (%.3fs)",
                result.module_id, result.state, result.duration_seconds)
            if result.state != "completed" and manifests[result.module_id].required:
                raise RuntimeError(
                    f"required external CTAM module {result.module_id!r} "
                    f"{result.state}: {result.reason}")
        # Only sealed transactions have made it into the runner's working set.
        by_id = runner.transactions.cells
        return (
            [by_id.get(str(cell.get("id")), cell) for cell in cells],
            tuple(manifests.values()),
            tuple(results),
            runner.transactions.committed_routes(),
            runner.transactions.committed_grids(),
        )
    except Exception as exc:
        _LOG.warning("CTAM external module execution failed: %s", exc)
        return cells, tuple(manifests.values()), (), {}, {}


def _select_stormprob_candidates(cells: list[dict[str, Any]], service) -> list[dict[str, Any]]:
    """Audit every candidate before the first batch can infer or publish."""
    from .builtins.stormprob import BuiltinStormProbAdapter as _StormProbAdapter, InputNotReady

    candidates = []
    for cell in cells:
        if cell.get("tracking_mode") == "predicted":
            candidates.append(cell)
            continue
        try:
            if cell.get("stormprob", {}).get("status") == "unavailable":
                raise InputNotReady(cell["stormprob"]["reason"])
            service.validate_cell(cell)
        except Exception as exc:
            cell.setdefault("stormprob", {}).update(status="unavailable", reason=str(exc))
            _StormProbAdapter.record_failure(cell, InputNotReady(str(exc)), time.perf_counter())
            _LOG.info("StormProb skipped cell %s: %s", cell.get("id"), exc)
        else:
            candidates.append(cell)
    return candidates


def _log_stormprob_timing(forecast_seconds: float, forecast_parts: dict[str, float],
                          alert_lookup_seconds: float, alert_seconds: float) -> None:
    _LOG.info(
        "CTAM StormProb timing: forecast=%.3fs, prepare=%.3fs, inference=%.3fs, "
        "postprocess=%.3fs, field=%.3fs, alert_lookup=%.3fs, "
        "alert_generation_and_publish=%.3fs",
        forecast_seconds, forecast_parts["prepare_seconds"],
        forecast_parts["inference_seconds"], forecast_parts["postprocess_seconds"],
        forecast_parts["field_seconds"], alert_lookup_seconds, alert_seconds,
    )


def _run_builtin_stormprob(cells, input_manifest=None):
    """Run the reserved built-in before any discovered external module.

    StormProb is deliberately not obtained from the import-time registry here:
    an operator-installed manifest cannot shadow it and every data dependency
    crosses the same narrow host-service boundary.
    """
    from EdgeWARN.stormprob.onnx_runtime import BATCH_SIZE
    from .builtins import BuiltinStormProbAdapter, StormProbCycleService
    from .preflight import validate_stormprob_cycle

    service = StormProbCycleService()
    validate_stormprob_cycle(cells, input_manifest)
    candidates = _select_stormprob_candidates(cells, service)
    alert_lookup_started = time.perf_counter()
    service.preload_previous_alerts(cell.get("id") for cell in cells)
    alert_lookup_seconds = time.perf_counter() - alert_lookup_started
    _LOG.info(
        "StormProb alert_lookup cells=%d elapsed=%.3fs",
        len(cells), alert_lookup_seconds)
    adapter = BuiltinStormProbAdapter(service)
    alert_count = 0
    forecast_seconds = 0.0
    forecast_parts = {
        "prepare_seconds": 0.0,
        "inference_seconds": 0.0,
        "postprocess_seconds": 0.0,
        "field_seconds": 0.0,
    }
    for batch_start in range(0, len(candidates), BATCH_SIZE):
        batch = candidates[batch_start:batch_start + BATCH_SIZE]
        forecast_started = time.perf_counter()
        adapter.run_batch(batch)
        batch_timing = getattr(adapter, "last_batch_timing", {})
        for name in forecast_parts:
            forecast_parts[name] += batch_timing.get(name, 0.0)
        forecast_seconds += time.perf_counter() - forecast_started
    failed = [cell for cell in cells
              if cell.get("modules", {}).get(adapter.name, {}).get("status") not in {"success", "partial"}
              and not (cell.get("tracking_mode") == "predicted"
                       and cell.get("modules", {}).get(adapter.name, {}).get("status") == "skipped")]
    error_count = len(failed)
    for cell in failed:
        cell.setdefault("stormprob", {}).update(
            status="unavailable",
            reason=cell.get("modules", {}).get(adapter.name, {}).get("error", "inference failed"))
    _LOG.info("StormProb unavailable_cells=%d total_cells=%d", error_count, len(cells))
    success_count = sum(
        cell.get("modules", {}).get(adapter.name, {}).get("status") in {"success", "partial"}
        for cell in cells)
    alerts_started = time.perf_counter()
    for cell in cells:
        if cell.get("modules", {}).get(adapter.name, {}).get("status") not in {"success", "partial"}:
            continue
        publish_started = time.perf_counter()
        published = adapter.publish_alerts(adapter.alerts(cell))
        alert_count += published
        _LOG.info(
            "StormProb publish_alerts cell_id=%r count=%d elapsed=%.3fs",
            cell.get("id"), published, time.perf_counter() - publish_started)
    alert_seconds = time.perf_counter() - alerts_started
    _log_stormprob_timing(forecast_seconds, forecast_parts, alert_lookup_seconds, alert_seconds)
    return success_count, error_count, alert_count


def _log_stormprob_summary(cells: list[dict[str, Any]]) -> None:
    stormprob_status_counts: dict[str, int] = {}
    stormprob_alert_eligibility_counts = {True: 0, False: 0, None: 0}
    stormprob_alert_outcome_counts: Counter = Counter()
    stormprob_alert_blocker_counts: Counter = Counter()

    for cell in cells:
        stormprob_result = cell.get("modules", {}).get("StormProb")
        if not stormprob_result:
            continue
        status = stormprob_result.get("status", "unknown")
        stormprob_status_counts[status] = stormprob_status_counts.get(status, 0) + 1
        eligibility = stormprob_result.get("can_generate_alerts")
        if eligibility is True:
            stormprob_alert_eligibility_counts[True] += 1
        elif eligibility is False:
            stormprob_alert_eligibility_counts[False] += 1
        else:
            stormprob_alert_eligibility_counts[None] += 1
        alert_outcome = stormprob_result.get("alert_outcome")
        if alert_outcome:
            stormprob_alert_outcome_counts[alert_outcome] += 1
        for blocker in stormprob_result.get("alert_blockers", []):
            stormprob_alert_blocker_counts[str(blocker)] += 1

    if not stormprob_status_counts:
        return
    status_summary = ", ".join(
        f"{status}={count}" for status, count in sorted(stormprob_status_counts.items()))
    eligibility_summary = (
        f"true={stormprob_alert_eligibility_counts[True]}, "
        f"false={stormprob_alert_eligibility_counts[False]}, "
        f"none={stormprob_alert_eligibility_counts[None]}"
    )
    _LOG.info(
        "CTAM StormProb summary: status[%s] can_generate_alerts[%s]",
        status_summary, eligibility_summary)
    if stormprob_alert_outcome_counts:
        outcome_summary = ", ".join(
            f"{name}={count}"
            for name, count in sorted(stormprob_alert_outcome_counts.items()))
        _LOG.info("CTAM StormProb alert outcomes: %s", outcome_summary)
    if stormprob_alert_blocker_counts:
        blocker_summary = ", ".join(
            f"{name}={count}"
            for name, count in sorted(stormprob_alert_blocker_counts.items()))
        _LOG.info("CTAM StormProb alert blockers: %s", blocker_summary)


def run_ctam_result(
    cells: list[dict[str, Any]],
    timestamp: str | None = None,
    *,
    json_path: str | None = None,
    input_manifest: CycleInputManifest | None = None,
    disable_ctam_modules: bool = False,
    disable_stormprob: bool = False,
    frozen_discovery=None,
) -> CTAMRunResult:
    """
    Run CTAM on the provided storm cells.

    The reserved built-in StormProb module runs first, in-process. Discovered
    external modules then execute out of process in dependency order through
    the internal API; only their sealed transactions reach the working set.

    Args:
        cells: List of storm cell dictionaries, each with 'properties' key.
        timestamp: Optional scan timestamp (e.g. YYYYMMDD-HHMMSS) to save as an alert snapshot.
        json_path: Optional path to this cycle's stormcell snapshot, used to pin
            the cycle file catalog.
        input_manifest: Optional pinned CycleInputManifest used to build the
            cycle file catalog.

    Returns:
        The list of cells with 'modules' populated by each completed module.
    """
    start_time = time.time()
    if timestamp and not disable_ctam_modules:
        _run_phase1_discovery_dry_run(
            cells, timestamp, json_path, input_manifest, frozen_discovery)

    # Clean up expired alerts before running modules
    # This prevents expired alerts from piling up on disk
    try:
        AlertManager.cleanup_expired()
    except Exception as exc:
        _LOG.warning("CTAM failed to clean up expired alerts: %s", exc)

    _LOG.info("CTAM starting CTAM pipeline...")
    _LOG.info("CTAM built-in modules: %s", [] if disable_stormprob else ["StormProb"])
    _LOG.info("CTAM processing %d storm cell(s)...", len(cells))

    # Step 1: Run cell-based modules
    if disable_stormprob:
        cell_success_count = cell_error_count = builtin_alert_count = 0
    else:
        cell_success_count, cell_error_count, builtin_alert_count = _run_builtin_stormprob(
            cells, input_manifest)

    _log_stormprob_summary(cells)

    total_elapsed = time.time() - start_time
    _LOG.info(
        "CTAM pipeline complete: %d built-in success, %d built-in error(s), "
        "%d alert(s) in %.3fs",
        cell_success_count, cell_error_count, builtin_alert_count, total_elapsed)

    # Generate timestamp snapshot of active alerts if provided
    if disable_ctam_modules:
        manifests, module_results, committed_routes, committed_grids = (), (), {}, {}
    else:
        cells, manifests, module_results, committed_routes, committed_grids = (
            _run_external_modules(
                cells, timestamp, json_path, input_manifest,
                frozen_discovery=frozen_discovery,
            ))

    if timestamp:
        try:
            AlertManager.create_snapshot(timestamp)
        except Exception as exc:
            _LOG.warning("CTAM failed to create alert snapshot for %s: %s", timestamp, exc)

    return CTAMRunResult(
        cells, manifests, module_results, committed_routes, timestamp, committed_grids)


def run_ctam(
    cells: list[dict[str, Any]],
    timestamp: str | None = None,
    *,
    json_path: str | None = None,
    input_manifest: CycleInputManifest | None = None,
    disable_ctam_modules: bool = False,
    disable_stormprob: bool = False,
    frozen_discovery=None,
) -> list[dict[str, Any]]:
    """Compatibility wrapper returning only the updated storm cells."""
    return run_ctam_result(
        cells,
        timestamp,
        json_path=json_path,
        input_manifest=input_manifest,
        disable_ctam_modules=disable_ctam_modules,
        disable_stormprob=disable_stormprob,
        frozen_discovery=frozen_discovery,
    ).cells
