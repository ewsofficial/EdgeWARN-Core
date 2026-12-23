"""Both producers on the grid path: built-in StormProb and an external module."""
from __future__ import annotations

import gzip
import importlib.util
import json
import shutil
from pathlib import Path

import eccodes
import numpy as np
import pytest

import util.file as fs
from EdgeWARN.ctam.discovery import discover_modules
from EdgeWARN.ctam.display import description_problems
from EdgeWARN.ctam.readiness import READY, CatalogFile, CTAMCycleCatalog
from EdgeWARN.ctam.run import CTAMRunResult
from EdgeWARN.ctam.runner import ExternalModuleRunner
from EdgeWARN.ctam.sdk.grid import check_grid, cycle_unix_ms, read_grid_header
from EdgeWARN.process.integrate import pipeline
from EdgeWARN.stormprob import field

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = REPO_ROOT / "examples" / "ctam_grid_module"
CYCLE = "20260805-120000"
ANALYSIS_TIME = "2026-08-05T12:00:00+00:00"
PRODUCT = "MergedReflectivityQCComposite_00.50"
CHANGE = ("reflectivity_change", "change")


@pytest.fixture(scope="module")
def example():
    spec = importlib.util.spec_from_file_location("ctam_grid_example", EXAMPLE / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    data = tmp_path / "base" / "data"
    monkeypatch.setattr(fs, "BASE_DIR", tmp_path / "base")
    monkeypatch.setattr(fs, "DATA_DIR", data)
    monkeypatch.setattr(fs, "CELL_DIR", data / "cells")
    monkeypatch.setattr(fs, "STORMCELL_DIR", data / "stormcells")
    monkeypatch.setattr(fs, "STORMPROB_FIELDS_DIR", data / "stormprob" / "fields")
    monkeypatch.setattr(pipeline, "_update_api_indexes", lambda *args: None)
    return data / "ctam" / "public" / "grids"


def _grib(path, values):
    """A small MRMS-like message: 0.01 degrees from 36 N, 260 E."""
    handle = eccodes.codes_grib_new_from_samples("regular_ll_sfc_grib2")
    rows, cols = values.shape
    for key, value in {
        "Ni": cols, "Nj": rows,
        "latitudeOfFirstGridPointInDegrees": 35.995,
        "longitudeOfFirstGridPointInDegrees": 260.005,
        "latitudeOfLastGridPointInDegrees": 35.995 - 0.01 * (rows - 1),
        "longitudeOfLastGridPointInDegrees": 260.005 + 0.01 * (cols - 1),
        "iDirectionIncrementInDegrees": 0.01, "jDirectionIncrementInDegrees": 0.01,
        "bitsPerValue": 16,
    }.items():
        eccodes.codes_set(handle, key, value)
    eccodes.codes_set_values(handle, values.astype(float).ravel())
    path.write_bytes(eccodes.codes_get_message(handle))
    eccodes.codes_release(handle)
    return path


def _scans():
    """Echo that grows, fades, stays, starts and has an uncovered part."""
    previous = np.full((20, 30), -99.0)
    current = previous.copy()
    previous[4:6, 6:8], current[4:6, 6:8] = 20.0, 45.5
    previous[8:10, 10:12], current[8:10, 10:12] = 50.0, 30.0
    previous[10:12, 14:16] = current[10:12, 14:16] = 35.0
    current[12:14, 18:20] = 25.0
    current[6:8, 20:22] = 40.0
    previous[6:8, 20:22] = -999.0
    return current, previous


def _run_example(tmp_path, current, previous, *, previous_time="2026-08-05T11:58:00+00:00"):
    root = tmp_path / "modules"
    folder = root / "reflectivity_change"
    shutil.copytree(EXAMPLE, folder)
    # The runner passes no PYTHONPATH; an operator has the package installed.
    main = folder / "main.py"
    main.write_text(f"import sys; sys.path.insert(0, {str(REPO_ROOT / 'src')!r})\n" + main.read_text())
    [found] = discover_modules(root).runnable
    files = tuple(
        CatalogFile(
            f"input:mrms:{PRODUCT}:{role}", "input", "mrms", PRODUCT, role, moment, True, True,
            READY, None, None, "application/x-grib2", _grib(tmp_path / f"{role}.grib2", values))
        for role, moment, values in (
            ("current", ANALYSIS_TIME, current), ("previous", previous_time, previous)))
    runner = ExternalModuleRunner(
        catalog=CTAMCycleCatalog(CYCLE, ANALYSIS_TIME, False, 0, files), cells=[],
        manifests={found.module_id: found.manifest})
    [result] = runner.run()
    assert result.state == "completed", result.stderr
    assert "warning" not in result.stderr.lower() and "not uploaded" not in result.stderr
    return CTAMRunResult(
        cells=[], manifests=(found.manifest,), module_results=(result,),
        committed_routes=runner.transactions.committed_routes(), cycle_id=CYCLE,
        committed_grids=runner.transactions.committed_grids())


def _displayed(payload):
    header = read_grid_header(payload)
    stored = np.frombuffer(gzip.decompress(payload[80:]), "<i2" if header.dtype == 2 else "u1")
    values = stored.reshape(header.rows, header.cols) * header.scale + header.offset
    if header.flags:
        values = np.where(stored.reshape(values.shape) == header.nodata, np.nan, values)
    return header, values


def _timestamps(root, key):
    return json.loads((root.joinpath(*key) / "index.json").read_text())["timestamps"]


def test_example_grid_is_signed_with_missing_data(tmp_path):
    result = _run_example(tmp_path, *_scans())
    payload = result.committed_grids["reflectivity_change"]["change"]
    header, values = _displayed(payload)
    assert header.dtype == 2 and header.dlat == header.dlon == 0.02
    # Cropped to rows 2-6 and columns 3-9 of the coarsened grid.
    expected = np.full((5, 7), np.nan)
    expected[0, 0], expected[2, 2], expected[3, 4], expected[4, 6] = 25.5, -20.0, 0.0, 25.0
    np.testing.assert_allclose(values, expected, atol=0.5)
    assert values[3, 4] == 0  # unchanged echo is a value, not missing data
    assert header.first_lat == pytest.approx(35.995 - 0.005 - 2 * 0.02)
    assert header.first_lon == pytest.approx(-99.995 + 0.005 + 3 * 0.02)
    description = result.committed_routes["reflectivity_change"]["ui"]
    assert description_problems(result.manifests[0], description) == []


def test_example_publishes_an_empty_grid_for_a_quiet_scan(tmp_path):
    quiet = np.full((20, 30), -99.0)
    result = _run_example(tmp_path, quiet, quiet)
    payload = result.committed_grids["reflectivity_change"]["change"]
    assert len(payload) == 80
    assert check_grid(payload, valid_unix_ms=cycle_unix_ms(CYCLE)).rows == 0


def test_example_skips_the_grid_when_the_last_scan_is_too_old(tmp_path):
    result = _run_example(tmp_path, *_scans(), previous_time="2026-08-05T11:40:00+00:00")
    assert result.committed_grids == {}
    assert "ui" in result.committed_routes["reflectivity_change"]


def test_example_fits_the_limits_on_a_full_conus_grid(example):
    """Worst case for size: noisy echo everywhere, on the real MRMS shape."""
    rng = np.random.default_rng(3)
    current = np.repeat(np.repeat(
        rng.uniform(0, 60, (350, 700)).astype(np.float32), 10, axis=0), 10, axis=1)
    previous = np.roll(current, 7, axis=1)
    payload = example.change_grid(
        current, previous, north=54.995, west=230.005, spacing=0.01, cycle_id=CYCLE)
    header = check_grid(payload, valid_unix_ms=cycle_unix_ms(CYCLE))
    assert (header.rows, header.cols) == (1750, 3500)
    assert header.first_lon == pytest.approx(-129.99)


def _publish(cells, ctam_result, **options):
    pipeline._publish_cycle(
        None, ANALYSIS_TIME, cells, fs.STORMCELL_DIR / f"stormcells_{CYCLE}.json", False,
        ctam_result=ctam_result, **options)


def _stormprob_cell():
    mask = np.zeros((3, 4), dtype=np.uint32)
    mask[0, 1:] = 0b1111
    mask[2, 0] = (1 << 20) - 1
    return {
        "id": 7, "timestamp": ANALYSIS_TIME, "modules": {"StormProb": {"status": "skipped"}},
        "stormprob": {"field_patch": {"row": 1900, "col": 3000, "mask": mask}}}


def test_stormprob_and_an_unrelated_grid_share_the_path(tmp_path, runtime):
    result = _run_example(tmp_path, *_scans())
    _publish([_stormprob_cell()], result)

    assert _timestamps(runtime, CHANGE) == _timestamps(runtime, field.GRID_KEY) == [CYCLE]
    assert (runtime.joinpath(*CHANGE) / f"{CYCLE}.bin.gz").read_bytes() == (
        result.committed_grids["reflectivity_change"]["change"])

    grid = (runtime.joinpath(*field.GRID_KEY) / f"{CYCLE}.bin.gz").read_bytes()
    check_grid(grid, valid_unix_ms=cycle_unix_ms(CYCLE))
    header, percent = _displayed(grid)
    # The old artifact is still written, and both describe the same plane.
    old = field.decode_field((fs.STORMPROB_FIELDS_DIR / f"stormprob_field_{CYCLE}.bin.gz").read_bytes())
    np.testing.assert_array_equal(percent, old["member_count"] * 5.0)
    assert percent[2, 0] == 100 and percent[0, 1] == 20 and percent[1, 1] == 0
    assert header.flags == 0  # 0 % is a value
    assert header.first_lat == 35.995 and header.first_lon == -99.995
    # Grids never reach the closed key set of the module registry.
    registry = json.loads((fs.DATA_DIR / "ctam/public/registry.json").read_text())
    assert [module["id"] for module in registry["modules"]] == ["reflectivity_change"]
    assert set(registry["modules"][0]) == {"id", "name", "version", "href", "routes"}


def test_a_quiet_stormprob_scan_is_an_empty_grid(runtime):
    _publish([], None)
    grid = (runtime.joinpath(*field.GRID_KEY) / f"{CYCLE}.bin.gz").read_bytes()
    assert len(grid) == 80
    assert check_grid(grid, valid_unix_ms=cycle_unix_ms(CYCLE)).rows == 0


def test_a_failed_run_keeps_the_grid_listed_without_this_scan(tmp_path, runtime):
    result = _run_example(tmp_path, *_scans())
    _publish([], CTAMRunResult(
        cells=[], manifests=result.manifests, module_results=(), committed_routes={},
        cycle_id=CYCLE))
    assert _timestamps(runtime, CHANGE) == []


@pytest.mark.parametrize("broken", ["publish_grids", "atomic_write_bytes"])
def test_a_failed_grid_write_does_not_fail_the_cycle(tmp_path, runtime, monkeypatch, broken):
    from EdgeWARN.ctam import grid_store

    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(grid_store, broken, fail)
    indexed = []
    monkeypatch.setattr(pipeline, "_update_api_indexes", lambda *args: indexed.append(args))
    _publish([_stormprob_cell()], _run_example(tmp_path, *_scans()))
    assert (fs.STORMCELL_DIR / f"stormcells_{CYCLE}.json").exists()
    assert (fs.STORMPROB_FIELDS_DIR / f"stormprob_field_{CYCLE}.bin.gz").exists()
    assert len(indexed) == 1


def test_grids_are_written_after_the_cycle_json(tmp_path, runtime, monkeypatch):
    from EdgeWARN.ctam import grid_store

    write = grid_store.atomic_write_bytes
    seen = []

    def record(path, payload):
        seen.append((fs.STORMCELL_DIR / f"stormcells_{CYCLE}.json").exists()
                    and (fs.DATA_DIR / "ctam/public/registry.json").exists())
        return write(path, payload)

    monkeypatch.setattr(grid_store, "atomic_write_bytes", record)
    _publish([_stormprob_cell()], _run_example(tmp_path, *_scans()))
    assert seen == [True, True]


def test_stormprob_grid_matches_mrms_across_the_domain():
    """Recovering the crop index from a float32 header must not shift a pixel."""
    domain = field.Domain(20.0, 230.0, 55.0, 300.0)
    mask = np.ones((1, 1), dtype=np.uint32)
    for row, col in [(0, 0), (3499, 6999), (1234, 4321), (17, 6998), (3498, 1)]:
        old = field.encode_field([{"row": row, "col": col, "mask": mask}], ANALYSIS_TIME, domain=domain)
        header = read_grid_header(field.as_grid(old, domain=domain))
        assert header.first_lat == pytest.approx(54.995 - row * 0.01, abs=1e-9)
        assert header.first_lon == pytest.approx(-129.995 + col * 0.01, abs=1e-9)

