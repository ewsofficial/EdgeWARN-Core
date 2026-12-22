"""Read the sampled population grid and summarise GeoJSON polygons.

Population is advisory: every failure here returns ``None`` and never raises, so
alerts and StormProb are not blocked by a missing or damaged asset.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Optional

import numpy as np

from common.config.loader import repo_root
from common.config.overlay import resolve
from util.io import IOManager

# MRMS grid contract; scripts/download_population.py writes the same values and
# tests/unit/test_population_grid.py checks them against EdgeWARN's domain.
GRID_ROWS = 3500
GRID_COLS = 7000
GRID_RES = 0.01
GRID_NORTH = 55.0
GRID_WEST = -130.0
SOURCE_NAME = "WorldPop R2025A 1km 2025"

io_manager = IOManager("[Population]")

_FILES = ("total", "under_5", "age_65_plus", "coverage")
_lock = threading.Lock()
_loaded: dict[Path, Optional[dict[str, np.ndarray]]] = {}
_warned: set[str] = set()


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        io_manager.write_warning(message)


def _assets_dir() -> Path:
    """``<repo>/assets/population/grid``, then the bundled-image fallback.

    Resolved per call because the config root is exported after import.
    """
    configured = repo_root() / "assets" / "population" / "grid"
    if (configured / "manifest.json").is_file():
        return configured
    bundled = resolve(None, env_names=("EDGEWARN_BUNDLED_POPULATION_DIR",), yaml_value=None)
    if bundled and (Path(bundled) / "manifest.json").is_file():
        return Path(bundled)
    return configured


def _open(directory: Path) -> Optional[dict[str, np.ndarray]]:
    try:
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        grid = manifest["grid"]
        if (grid["rows"], grid["cols"]) != (GRID_ROWS, GRID_COLS) \
                or grid["dlat"] != GRID_RES or grid["dlon"] != GRID_RES \
                or grid["row_order"] != "north_to_south" \
                or list(grid["first_cell_center"]) != [GRID_NORTH - GRID_RES / 2,
                                                       GRID_WEST + GRID_RES / 2]:
            raise ValueError("grid definition does not match the MRMS grid")
        arrays = {name: np.load(directory / f"{name}.npy", mmap_mode="r") for name in _FILES}
        for name, array in arrays.items():
            if array.shape != (GRID_ROWS, GRID_COLS):
                raise ValueError(f"{name}.npy has shape {array.shape}")
        return arrays
    except Exception as exc:  # advisory data must never break the pipeline
        _warn_once(f"open:{directory}", f"Population grid unavailable in {directory}: {exc}")
        return None


def _arrays() -> Optional[dict[str, np.ndarray]]:
    directory = _assets_dir()
    with _lock:
        if directory not in _loaded:
            _loaded[directory] = _open(directory)
        return _loaded[directory]


def _wrap(coords: Any) -> Any:
    if not isinstance(coords[0], (list, tuple)):  # a position; NWS parses numbers as Decimal
        lon = float(coords[0])
        return (lon - 360.0 if lon > 180.0 else lon, float(coords[1]))
    return [_wrap(item) for item in coords]


def summarize(geometry: Any) -> Optional[dict[str, Any]]:
    """People inside a GeoJSON Polygon/MultiPolygon (lon, lat), or ``None``.

    A cell counts when its centre is inside the polygon. ``coverage`` is the mean
    valid-source fraction (0-1) over the counted cells; 0 when none are counted.
    """
    try:
        arrays = _arrays()
        if arrays is None:
            return None
        if not isinstance(geometry, dict) or geometry.get("type") not in ("Polygon", "MultiPolygon"):
            return None
        from rasterio.features import geometry_mask
        from rasterio.transform import Affine

        shape = {"type": geometry["type"], "coordinates": _wrap(geometry["coordinates"])}
        flat = np.array([pt for pt in _points(shape["coordinates"])], dtype=np.float64)
        if flat.size == 0 or not np.isfinite(flat).all():
            return None
        i0 = max(int(np.floor((GRID_NORTH - flat[:, 1].max()) / GRID_RES)), 0)
        i1 = min(int(np.ceil((GRID_NORTH - flat[:, 1].min()) / GRID_RES)), GRID_ROWS)
        j0 = max(int(np.floor((flat[:, 0].min() - GRID_WEST) / GRID_RES)), 0)
        j1 = min(int(np.ceil((flat[:, 0].max() - GRID_WEST) / GRID_RES)), GRID_COLS)
        if i1 <= i0 or j1 <= j0:
            return {"total": 0, "under_5": 0, "age_65_plus": 0, "coverage": 0.0,
                    "source": SOURCE_NAME}
        transform = Affine(GRID_RES, 0, GRID_WEST + j0 * GRID_RES,
                           0, -GRID_RES, GRID_NORTH - i0 * GRID_RES)
        inside = ~geometry_mask([shape], out_shape=(i1 - i0, j1 - j0),
                                transform=transform, all_touched=False)
        window = (slice(i0, i1), slice(j0, j1))
        count = int(inside.sum())
        coverage = float(arrays["coverage"][window][inside].mean() / 100.0) if count else 0.0
        return {
            "total": int(round(float(arrays["total"][window][inside].sum(dtype=np.float64)))),
            "under_5": int(round(float(arrays["under_5"][window][inside].sum(dtype=np.float64)))),
            "age_65_plus": int(round(float(arrays["age_65_plus"][window][inside].sum(dtype=np.float64)))),
            "coverage": coverage,
            "source": SOURCE_NAME,
        }
    except Exception as exc:
        _warn_once(f"summarize:{type(exc).__name__}", f"Population summary failed: {exc}")
        return None


def _points(coords: Any):
    if coords and isinstance(coords[0], tuple):
        yield from coords
    else:
        for item in coords:
            yield from _points(item)
