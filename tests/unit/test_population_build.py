"""Conservative regridding for the population asset."""
import numpy as np
import pytest

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "download_population",
    Path(__file__).resolve().parents[2] / "scripts" / "download_population.py")
build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build)


def _weights(src_origin, src_res, n_src, n_tgt, per="source"):
    return build.overlap_matrix(src_origin, src_res, n_src, 0.01, n_tgt, per=per)


def test_regrid_preserves_total_at_1_2_ratio():
    rng = np.random.default_rng(1)
    res = 0.01 / 1.2
    src = rng.random((60, 120))
    w_lat = _weights(0.0, res, 60, 50)
    w_lon = _weights(0.0, res, 120, 100)
    out = build.regrid(src, w_lat, w_lon)
    # source spans 0.5 x 1.0 degrees = exactly 50 x 100 target cells
    assert out.sum() == pytest.approx(src.sum(), rel=1e-6)


def test_overlap_fractions_for_1_2_ratio():
    w = _weights(0.0, 0.01 / 1.2, 12, 10).toarray()
    # target 0 covers source 0..ceil(1.2): full pixels 0 and 1 minus nothing, 20% of pixel 1
    assert w[0, 0] == pytest.approx(1.0)
    assert w[0, 1] == pytest.approx(0.2 / 1.0)
    assert w[1, 1] == pytest.approx(0.8)
    assert w.sum(axis=0) == pytest.approx(np.ones(12))


def test_coverage_weights_sum_to_one_inside_source():
    w = _weights(0.0, 0.01 / 1.2, 12, 10, per="target").toarray()
    assert w.sum(axis=1) == pytest.approx(np.ones(10))


def test_nodata_lowers_coverage_and_is_zero_people(tmp_path):
    rasterio = pytest.importorskip("rasterio")
    from rasterio.transform import from_origin

    path = tmp_path / "n.tif"
    data = np.full((10, 10), 2.0, dtype=np.float32)
    data[:, 5:] = -99999
    tf = from_origin(build.GRID_WEST, build.GRID_NORTH, 0.01, 0.01)
    with rasterio.open(path, "w", driver="GTiff", height=10, width=10, count=1,
                       dtype="float32", crs="EPSG:4326", transform=tf, nodata=-99999) as ds:
        ds.write(data, 1)
    raster = build.SourceRaster(path)
    assert raster.coverage()[:10, :5].min() == pytest.approx(1.0)
    assert raster.coverage()[:10, 5:10].max() == pytest.approx(0.0)
    assert raster.counts()[:10, 5:10].sum() == 0.0
    assert raster.counts()[:10, :5].sum() == pytest.approx(100.0)


def test_row_order_is_north_to_south(tmp_path):
    rasterio = pytest.importorskip("rasterio")
    from rasterio.transform import from_origin

    path = tmp_path / "t.tif"
    data = np.zeros((20, 20), dtype=np.float32)
    data[0:10, :] = 1.0  # northern half
    tf = from_origin(build.GRID_WEST, build.GRID_NORTH, 0.01, 0.01)
    with rasterio.open(path, "w", driver="GTiff", height=20, width=20, count=1,
                       dtype="float32", crs="EPSG:4326", transform=tf, nodata=-99999) as ds:
        ds.write(data, 1)
    raster = build.SourceRaster(path)
    out = raster.counts()
    assert out[:10, :20].sum() == pytest.approx(200.0)
    assert out[10:20, :20].sum() == pytest.approx(0.0)
    assert raster.coverage()[0, 0] == pytest.approx(1.0)
    assert raster.coverage()[0, 25] == pytest.approx(0.0)
