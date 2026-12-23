"""Regenerate deterministic serialization fixtures with the production encoders.

Run with PYTHONPATH=src python tests/fixtures/serialization/generate_fixtures.py.
"""
import json
from pathlib import Path
import numpy as np
from EdgeWARN.ctam.sdk import encode_grid
from NEXRAD import render as nexrad_render
FIXTURES_ROOT = Path(__file__).resolve().parent
TIMESTAMP = "20260317-200000"

def build_nexrad_field(out_root: Path) -> None:
    """One DBZH field (2 azimuths x 3 ranges) in the GUI variable-bin layout."""
    data = np.array([[1.0, 2.0, 3.0], [4.0, 5.0, np.nan]], dtype=np.float32)
    azimuths = np.array([0.5, 1.5], dtype=np.float32)
    ranges = np.array([125.0, 250.0, 375.0], dtype=np.float32)
    field_path = (
        out_root / "nexrad" / "KTLH" / "0.5"
        / nexrad_render.nexrad_render_variable_bin_name(
            "KTLH", TIMESTAMP, "0.5", "DBZH"
        )
    )
    field_path.parent.mkdir(parents=True, exist_ok=True)
    nexrad_render._write_nexrad_variable_bin(field_path, data, azimuths, ranges)

GEOMETRY = {"first_lat": 35.995, "first_lon": -99.995, "dlat": 0.01, "dlon": 0.02}
EWGRID_CASES = {
    "uint8": {"values": [[0, 5, 10], [100, 200, 255]], "dtype": "uint8"},
    "uint8_scaled": {"values": [[0, 1], [20, 255]], "dtype": "uint8", "scale": 5.0, "nodata": 255},
    "int16_signed": {
        "values": [[-32768, -300, 0], [1, 300, 32767]], "dtype": "int16",
        "scale": 0.1, "offset": -2.5, "nodata": -32768},
    "empty": {"values": [], "dtype": "uint8"},
}

def build_ewgrid(out_root: Path) -> None:
    """Every EWGRIDv1 feature, with the values that any decoder must produce."""
    folder = out_root / "ewgrid"
    folder.mkdir(parents=True, exist_ok=True)
    expected = {}
    for name, case in EWGRID_CASES.items():
        (folder / f"{name}.bin.gz").write_bytes(
            encode_grid(**case, **GEOMETRY, cycle_id=TIMESTAMP))
        scale, offset, nodata = case.get("scale", 1.0), case.get("offset", 0.0), case.get("nodata")
        expected[name] = {
            "validUnixMs": 1773777600000, "dtype": case["dtype"], "nodata": nodata,
            "scale": scale, "offset": offset, **GEOMETRY,
            "rows": len(case["values"]), "cols": len(case["values"][0]) if case["values"] else 0,
            "stored": case["values"],
            "displayed": [[None if value == nodata else value * scale + offset for value in row]
                          for row in case["values"]],
        }
    (folder / "expected.json").write_text(json.dumps(expected, indent=2) + "\n")

BUILDERS = {"nexrad_field": build_nexrad_field, "ewgrid": build_ewgrid}

def build_all(out_root):
    out_root = Path(out_root)
    for build in BUILDERS.values():
        build(out_root)
    return out_root

if __name__ == "__main__":
    build_all(FIXTURES_ROOT)
