"""Population reader: polygon summary over a synthetic asset."""
import json

import numpy as np
import pytest

from common.population import grid


@pytest.fixture
def asset(tmp_path, monkeypatch):
    """Sparse synthetic asset: 1 person/cell total in a 10x10 block at rows/cols 100..110."""
    manifest = {"grid": {"rows": grid.GRID_ROWS, "cols": grid.GRID_COLS,
                         "dlat": 0.01, "dlon": 0.01, "row_order": "north_to_south",
                         "first_cell_center": [54.995, -129.995]}}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    for name, dtype in (("total", "float32"), ("under_5", "float32"),
                        ("age_65_plus", "float32"), ("coverage", "uint8")):
        arr = np.lib.format.open_memmap(tmp_path / f"{name}.npy", mode="w+", dtype=dtype,
                                        shape=(grid.GRID_ROWS, grid.GRID_COLS))
        if name != "coverage":
            arr[100:110, 100:110] = {"total": 10, "under_5": 1, "age_65_plus": 2}[name]
        else:
            arr[100:110, 100:110] = 100
        arr.flush()
        del arr
    monkeypatch.setattr(grid, "_assets_dir", lambda: tmp_path)
    monkeypatch.setattr(grid, "_loaded", {})
    return tmp_path


def _square(lon0, lat0, lon1, lat1):
    return [[lon0, lat0], [lon1, lat0], [lon1, lat1], [lon0, lat1], [lon0, lat0]]


# Cells 100..109 span lon -129.0..-128.9 and lat 54.0..53.9 (north to south).
BLOCK = _square(-129.0, 53.9, -128.9, 54.0)


def test_exact_count_on_known_square(asset):
    result = grid.summarize({"type": "Polygon", "coordinates": [BLOCK]})
    assert result == {"total": 1000, "under_5": 100, "age_65_plus": 200, "coverage": 1.0,
                      "source": "WorldPop R2025A 1km 2025"}


def test_partial_square_counts_cell_centres(asset):
    half = _square(-129.0, 53.9, -128.95, 54.0)  # 5 of 10 columns
    assert grid.summarize({"type": "Polygon", "coordinates": [half]})["total"] == 500


def test_decimal_coordinates(asset):
    from decimal import Decimal

    ring = [[Decimal(str(lon)), Decimal(str(lat))] for lon, lat in BLOCK]
    result = grid.summarize({"type": "Polygon", "coordinates": [ring]})
    assert result["total"] == 1000


def test_multipolygon_and_wrapped_longitude(asset):
    wrapped = [[lon + 360.0, lat] for lon, lat in BLOCK]
    geom = {"type": "MultiPolygon", "coordinates": [[wrapped], [_square(-120, 40, -119.9, 40.1)]]}
    result = grid.summarize(geom)
    assert result["total"] == 1000
    assert result["coverage"] == pytest.approx(100 / 200)  # block cells + 100 empty cells


def test_outside_domain_is_zero_not_none(asset):
    result = grid.summarize({"type": "Polygon", "coordinates": [_square(10, 10, 11, 11)]})
    assert result["total"] == 0 and result["coverage"] == 0.0


def test_invalid_geometry_returns_none(asset):
    assert grid.summarize(None) is None
    assert grid.summarize({"type": "Point", "coordinates": [0, 0]}) is None


def test_missing_asset_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(grid, "_assets_dir", lambda: tmp_path)
    monkeypatch.setattr(grid, "_loaded", {})
    assert grid.summarize({"type": "Polygon", "coordinates": [BLOCK]}) is None


def test_constants_match_stormprob_domain():
    from EdgeWARN.stormprob.field import Domain

    domain = Domain(lat_min=20.0, lon_min=-130.0, lat_max=55.0, lon_max=-60.0)
    assert (domain.rows, domain.cols) == (grid.GRID_ROWS, grid.GRID_COLS)
    assert domain.resolution_deg == grid.GRID_RES
    assert (domain.lat_max, domain.lon_min) == (grid.GRID_NORTH, grid.GRID_WEST)
