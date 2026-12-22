#!/usr/bin/env python3
"""Download WorldPop rasters, crop them to the MRMS domain and compute the grids.

    python scripts/download_population.py [--dir assets/population]

1. Download the raw rasters (WorldPop Global2 R2025A, 2025, USA, 1 km,
   constrained, UN-adjusted) into a temporary directory, verifying sha256.
2. Crop each raster to the MRMS domain.
3. Calculate: counts are resampled conservatively (area-overlap sums, so totals
   are preserved) onto the 0.01 degree MRMS grid as ``W_lat @ src @ W_lon.T``
   with sparse separable weights. Uncompressed ``.npy`` plus ``manifest.json``
   go to ``<dir>/grid`` so readers can memory-map them.

Run with the ``EdgeWARN`` environment active. Reader: src/common/population.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping

import numpy as np
import requests
import scipy.sparse as sp

# MRMS grid contract. Restated here (common must not import EdgeWARN) and covered
# by tests/unit/test_population_grid.py against EdgeWARN.stormprob.field.
GRID_ROWS = 3500
GRID_COLS = 7000
GRID_RES = 0.01
GRID_NORTH = 55.0  # northern edge; first row centre is 54.995
GRID_WEST = -130.0  # western edge; first column centre is -129.995

SOURCE_NAME = "WorldPop R2025A 1km 2025"
LICENCE = "CC BY 4.0"
ATTRIBUTION = (
    "Population data: WorldPop (www.worldpop.org), School of Geography and "
    "Environmental Science, University of Southampton, Global2 R2025A, 2025 epoch, "
    "constrained 1 km, UN-adjusted, licensed CC BY 4.0. Counts are top-down model "
    "estimates, not a census enumeration."
)
CAVEAT = "Top-down model estimates; not a census. Edges blur by up to about 1 km."

_AGESEX = (
    "https://data.worldpop.org/GIS/AgeSex_structures/Global_2015_2030/R2025A/2025/"
    "USA/v1/1km_ua/constrained/"
)
_TOTAL = (
    "https://data.worldpop.org/GIS/Population/Global_2015_2030/R2025A/2025/"
    "USA/v1/1km_ua/constrained/"
)
TOTAL_FILE = "usa_pop_2025_CN_1km_R2025A_UA_v1.tif"
UNDER_5_BANDS = (0, 1)
AGE_65_PLUS_BANDS = (65, 70, 75, 80, 85, 90)


def _agesex_file(sex: str, band: int) -> str:
    return f"usa_{sex}_{band:02d}_2025_CN_1km_R2025A_UA_v1.tif"


def source_urls() -> dict[str, str]:
    """File name -> URL for every raster the build needs."""
    urls = {TOTAL_FILE: _TOTAL + TOTAL_FILE}
    for band in UNDER_5_BANDS + AGE_65_PLUS_BANDS:
        for sex in ("f", "m"):
            name = _agesex_file(sex, band)
            urls[name] = _AGESEX + name
    return urls


# Pinned after the first verified download (file name -> sha256).
SOURCE_SHA256: dict[str, str] = {
    "usa_pop_2025_CN_1km_R2025A_UA_v1.tif": "caff7324ce3bdd042763d479bc7fb9aa8bdbd7b06c53b4f77fae6a0806b0b354",
    "usa_f_00_2025_CN_1km_R2025A_UA_v1.tif": "2d6f9ee76c255ed1506e1438a9835f77db25648ddb999a67ec2fee76917c896d",
    "usa_m_00_2025_CN_1km_R2025A_UA_v1.tif": "2f0104c579c02e10d67c193583936ed309f579bc3ec1c653a2d921612bda3aaf",
    "usa_f_01_2025_CN_1km_R2025A_UA_v1.tif": "ded5b241c5cade675c2879d4c047741d86edd17002234cb80b73274e0c6f0be0",
    "usa_m_01_2025_CN_1km_R2025A_UA_v1.tif": "5b14ef7001c5b1274b1e8d38b0a12fcb6b6fce76481cbf3ef8f7b5b74142286e",
    "usa_f_65_2025_CN_1km_R2025A_UA_v1.tif": "ca3297d5bfeea7b604273b705c6e5be11a423008e149862a8ac9e8310a3ab25c",
    "usa_m_65_2025_CN_1km_R2025A_UA_v1.tif": "42017073ecf8580bb93ae2284d7f81c6c8ebec56d303dbc9ee8734e8030a1e30",
    "usa_f_70_2025_CN_1km_R2025A_UA_v1.tif": "9bdb95082eb3dc82405a82106ba803ad88b1b5fba8737b2965381a4c33096d2b",
    "usa_m_70_2025_CN_1km_R2025A_UA_v1.tif": "3577b5cb06b1d81c53f983f982742617c78b27079d04a0c1ca93a28765c4d283",
    "usa_f_75_2025_CN_1km_R2025A_UA_v1.tif": "6da2c199cd7f56fab5c5263f8aa4b51e95323d662eafc4a2ef90a7c2b122cc28",
    "usa_m_75_2025_CN_1km_R2025A_UA_v1.tif": "b3adf0d628c5d011ed66a45dfdd50d527caa2f3790199b31694a257c5a3d1a44",
    "usa_f_80_2025_CN_1km_R2025A_UA_v1.tif": "b749f304bc06891f19896f907da4f3f58e154a7c6f02d4155a2505ca42d86415",
    "usa_m_80_2025_CN_1km_R2025A_UA_v1.tif": "63466c0d0b3de1b9bb5bf3c2eefa53086dd996a615d84f7dd8df022f607cdf30",
    "usa_f_85_2025_CN_1km_R2025A_UA_v1.tif": "9e0aa1e3d2349697b8ef87d77374227e1aa1c193ad892ade2b04fa3c3cf5ced7",
    "usa_m_85_2025_CN_1km_R2025A_UA_v1.tif": "2d1a3220f8ad891e63bc4ab6ab453fa49ff148054d938475c14d88eadcfb9da9",
    "usa_f_90_2025_CN_1km_R2025A_UA_v1.tif": "5a7c3513d6456392bf7a5e37292ba941d112c181d78497740d7965ebbb0c392f",
    "usa_m_90_2025_CN_1km_R2025A_UA_v1.tif": "583c4700edb714d3903c431fb3a4371b4c9119720893be2f0793f22272fc3d4d",
}


def overlap_matrix(src_origin: float, src_res: float, n_src: int,
                   tgt_res: float, n_tgt: int, *, per: str) -> sp.csr_matrix:
    """Sparse ``(n_tgt, n_src)`` overlap weights along one axis.

    Axes run from the target grid's origin edge (0) in the direction the index
    grows. ``src_origin`` is the source's first edge on that axis. ``per="source"``
    gives the fraction of each source pixel inside the target cell (count
    conservation); ``per="target"`` gives the fraction of the target cell covered by
    each source pixel (coverage).
    """
    rows, cols, vals = [], [], []
    tgt_lo = np.arange(n_tgt) * tgt_res
    first = np.floor((tgt_lo - src_origin) / src_res + 1e-9).astype(np.int64)
    span = int(np.ceil(tgt_res / src_res)) + 2
    denom = src_res if per == "source" else tgt_res
    for d in range(span):
        k = first + d
        ok = (k >= 0) & (k < n_src)
        lo = np.maximum(tgt_lo, src_origin + k * src_res)
        hi = np.minimum(tgt_lo + tgt_res, src_origin + (k + 1) * src_res)
        length = np.clip(hi - lo, 0.0, None)
        ok &= length > 1e-12
        rows.append(np.nonzero(ok)[0])
        cols.append(k[ok])
        vals.append(length[ok] / denom)
    return sp.csr_matrix(
        (np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))),
        shape=(n_tgt, n_src),
    )


def regrid(src: np.ndarray, w_lat: sp.csr_matrix, w_lon: sp.csr_matrix) -> np.ndarray:
    """``W_lat @ src @ W_lon.T`` as float64."""
    left = w_lat @ src.astype(np.float64, copy=False)
    return np.asarray((w_lon @ left.T).T)


class SourceRaster:
    """One WorldPop raster windowed to the MRMS domain with its weight matrices."""

    def __init__(self, path: Path):
        import rasterio
        from rasterio.windows import from_bounds

        with rasterio.open(path) as ds:
            if abs(ds.transform.a) != abs(ds.transform.e) and not np.isclose(
                    abs(ds.transform.a), abs(ds.transform.e)):
                raise ValueError(f"{path.name}: non-square pixels")
            west, south = GRID_WEST, GRID_NORTH - GRID_ROWS * GRID_RES
            east = GRID_WEST + GRID_COLS * GRID_RES
            window = from_bounds(west, south, east, GRID_NORTH, ds.transform)
            col0 = max(int(np.floor(window.col_off + 1e-9)), 0)
            row0 = max(int(np.floor(window.row_off + 1e-9)), 0)
            col1 = min(int(np.ceil(window.col_off + window.width - 1e-9)), ds.width)
            row1 = min(int(np.ceil(window.row_off + window.height - 1e-9)), ds.height)
            window = rasterio.windows.Window(col0, row0, col1 - col0, row1 - row0)
            data = ds.read(1, window=window).astype(np.float32)
            nodata = ds.nodata
            tf = ds.window_transform(window)
        invalid = ~np.isfinite(data)
        if nodata is not None:
            invalid |= data == np.float32(nodata)
        invalid |= data < 0
        self.valid = ~invalid
        self.data = np.where(invalid, 0.0, data).astype(np.float32)
        self.res_lon = float(tf.a)
        self.res_lat = float(-tf.e)
        origin_lon = tf.c - GRID_WEST
        origin_lat = GRID_NORTH - tf.f
        n_lat, n_lon = self.data.shape
        self.w_lat = overlap_matrix(origin_lat, self.res_lat, n_lat, GRID_RES,
                                    GRID_ROWS, per="source")
        self.w_lon = overlap_matrix(origin_lon, self.res_lon, n_lon, GRID_RES,
                                    GRID_COLS, per="source")
        self.c_lat = overlap_matrix(origin_lat, self.res_lat, n_lat, GRID_RES,
                                    GRID_ROWS, per="target")
        self.c_lon = overlap_matrix(origin_lon, self.res_lon, n_lon, GRID_RES,
                                    GRID_COLS, per="target")
        self.window_total = float(self.data.sum(dtype=np.float64))

    def counts(self) -> np.ndarray:
        return regrid(self.data, self.w_lat, self.w_lon)

    def coverage(self) -> np.ndarray:
        """Fraction (0-1) of each target cell covered by valid source area."""
        area = regrid(self.valid.astype(np.float32), self.c_lat, self.c_lon)
        return np.clip(area, 0.0, 1.0)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def download(urls: Mapping[str, str], directory: Path,
             log: Callable[[str], None] = print) -> dict[str, str]:
    """Fetch every URL into ``directory`` unless a pinned-hash match exists."""
    directory.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    for name, url in urls.items():
        target = directory / name
        pinned = SOURCE_SHA256.get(name)
        if target.is_file() and pinned and sha256_file(target) == pinned:
            hashes[name] = pinned
            continue
        log(f"download {name}")
        partial = target.with_suffix(".part")
        with requests.get(url, stream=True, timeout=(15, 120)) as response:
            response.raise_for_status()
            with partial.open("wb") as handle:
                for block in response.iter_content(1 << 20):
                    handle.write(block)
        hashes[name] = sha256_file(partial)
        if pinned and pinned != hashes[name]:
            partial.unlink()
            raise RuntimeError(f"sha256 mismatch for {name}: {hashes[name]} != {pinned}")
        partial.replace(target)
    return hashes


def _accumulate(paths: Iterable[Path]) -> tuple[np.ndarray, float]:
    total = np.zeros((GRID_ROWS, GRID_COLS), dtype=np.float64)
    source = 0.0
    for path in paths:
        raster = SourceRaster(path)
        total += raster.counts()
        source += raster.window_total
    return total, source


def build(source_dir: Path, out_dir: Path, *, hashes: Mapping[str, str] | None = None,
          log: Callable[[str], None] = print) -> dict:
    """Sample the rasters in ``source_dir`` onto the MRMS grid and write ``out_dir``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    urls = source_urls()
    under_5 = [source_dir / _agesex_file(s, b) for b in UNDER_5_BANDS for s in "fm"]
    over_65 = [source_dir / _agesex_file(s, b) for b in AGE_65_PLUS_BANDS for s in "fm"]

    log("total")
    total_raster = SourceRaster(source_dir / TOTAL_FILE)
    total = total_raster.counts()
    coverage = total_raster.coverage()
    log("under 5")
    u5, u5_src = _accumulate(under_5)
    log("65+")
    o65, o65_src = _accumulate(over_65)

    arrays = {
        "total.npy": total.astype(np.float32),
        "under_5.npy": u5.astype(np.float32),
        "age_65_plus.npy": o65.astype(np.float32),
        "coverage.npy": np.rint(coverage * 100).astype(np.uint8),
    }
    for name, array in arrays.items():
        np.save(out_dir / name, array)

    manifest = {
        "source": SOURCE_NAME,
        "release": "R2025A",
        "epoch": 2025,
        "licence": LICENCE,
        "attribution": ATTRIBUTION,
        "caveat": CAVEAT,
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "urls": urls,
        "sha256": dict(hashes or SOURCE_SHA256),
        "demographics": {
            "under_5": "age bands 0 and 1, male + female",
            "age_65_plus": "age bands 65, 70, 75, 80, 85, 90, male + female",
        },
        "grid": {
            "rows": GRID_ROWS, "cols": GRID_COLS,
            "dlat": GRID_RES, "dlon": GRID_RES,
            "first_cell_center": [GRID_NORTH - GRID_RES / 2, GRID_WEST + GRID_RES / 2],
            "row_order": "north_to_south",
            "crs": "EPSG:4326",
        },
        "units": {"total": "persons per cell", "under_5": "persons per cell",
                  "age_65_plus": "persons per cell", "coverage": "percent 0-100"},
        "files": {name: {"dtype": str(a.dtype), "shape": list(a.shape)}
                  for name, a in arrays.items()},
        "totals": {
            "source_window": {"total": total_raster.window_total,
                              "under_5": u5_src, "age_65_plus": o65_src},
            "sampled": {"total": float(total.sum()), "under_5": float(u5.sum()),
                        "age_65_plus": float(o65.sum())},
        },
    }
    tmp = out_dir / ".manifest.json.tmp"
    tmp.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    tmp.replace(out_dir / "manifest.json")
    (out_dir / "README.md").write_text(README, encoding="utf-8")
    return manifest


README = f"""# Population grid

Gridded population sampled onto the 0.01 degree MRMS grid (3500 x 7000, rows north
to south, first cell centre 54.995 N, -129.995 E). Built by
`scripts/download_population.py` (`scripts/download_population.py`).

- `total.npy`, `under_5.npy`, `age_65_plus.npy`: float32 persons per cell.
- `coverage.npy`: uint8, 0-100 % of the cell covered by valid source data.
- `manifest.json`: provenance, hashes, grid definition and totals.

{ATTRIBUTION}
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dir", type=Path,
                        default=Path(__file__).resolve().parents[1] / "assets" / "population",
                        help="population asset directory; the grids go to <dir>/grid")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="population-") as tmp:
        hashes = download(source_urls(), Path(tmp))
        build(Path(tmp), args.dir / "grid", hashes=hashes)
    return 0


if __name__ == "__main__":
    sys.exit(main())
