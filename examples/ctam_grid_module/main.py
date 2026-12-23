"""CTAM grid module: composite reflectivity change since the last scan.

The field is signed and has missing data. Install EdgeWARN-Core in the Python
environment that runs this module: it uses the SDK, NumPy and ecCodes from there.
"""
from datetime import datetime, timedelta

import eccodes
import numpy as np

from EdgeWARN.ctam.sdk import CTAMClient, encode_grid

PRODUCT = "input:mrms:MergedReflectivityQCComposite_00.50"
NO_COVERAGE = -900.0  # MRMS writes -999 outside radar coverage and -99 for no echo.
ECHO_FLOOR = 0.0      # dBZ. Anything weaker counts as no echo.
BLOCK = 2             # 0.01 to 0.02 degrees: CONUS as int16 would exceed the size limit.
SCALE = 0.5           # dBZ per stored step, the resolution of the MRMS product.
NODATA = -32768
MAX_GAP = timedelta(minutes=10)  # An older scan is not "the last scan".

DESCRIPTION = {
    "schema": 1,
    "title": "Reflectivity change",
    "hint": "Composite reflectivity change since the last scan.",
    "layers": [{
        "id": "change", "kind": "grid", "grid": "change",
        "label": "Reflectivity change", "units": "dBZ", "decimals": 1,
        "resampling": "nearest",
        "colormap": {
            "range": [-30, 30],
            "interpolate": True,
            "thresholds": [
                {"value": -30, "rgb": [33, 102, 172]},
                {"value": 0, "rgb": [247, 247, 247], "alpha": 0},
                {"value": 30, "rgb": [178, 24, 43]},
            ],
        },
    }],
}


def read_field(message):
    """One GRIB2 message as ``(values, north latitude, west longitude, spacing)``."""
    handle = eccodes.codes_new_from_message(message)
    try:
        shape = eccodes.codes_get(handle, "Nj"), eccodes.codes_get(handle, "Ni")
        values = eccodes.codes_get_values(handle).reshape(shape).astype(np.float32)
        return (values,
                eccodes.codes_get(handle, "latitudeOfFirstGridPointInDegrees"),
                eccodes.codes_get(handle, "longitudeOfFirstGridPointInDegrees"),
                eccodes.codes_get(handle, "iDirectionIncrementInDegrees"))
    finally:
        eccodes.codes_release(handle)


def coarsen(values):
    rows, cols = values.shape[0] // BLOCK, values.shape[1] // BLOCK
    return values[:rows * BLOCK, :cols * BLOCK].reshape(
        rows, BLOCK, cols, BLOCK).max(axis=(1, 3))


def change_grid(current, previous, *, north, west, spacing, cycle_id):
    """Encode ``current - previous``, cropped to the area with echo."""
    now, before = coarsen(current), coarsen(previous)
    known = (now > NO_COVERAGE) & (before > NO_COVERAGE)
    now, before = np.maximum(now, ECHO_FLOOR), np.maximum(before, ECHO_FLOOR)
    # Echo that did not change is a real 0; a place without echo is missing data.
    shown = known & ((now > ECHO_FLOOR) | (before > ECHO_FLOOR))
    stored = np.where(shown, np.rint((now - before) / SCALE), NODATA).astype(np.int16)
    row = np.flatnonzero(shown.any(axis=1))
    col = np.flatnonzero(shown.any(axis=0))
    top, left = (int(row[0]), int(col[0])) if row.size else (0, 0)
    if row.size:
        stored = stored[top:row[-1] + 1, left:col[-1] + 1]
    else:
        stored = stored[:0]  # A quiet scan is an empty grid, not a skipped one.
    step = spacing * BLOCK
    edge = spacing * (BLOCK - 1) / 2  # From the first cell's centre to its block's.
    return encode_grid(
        stored, cycle_id=cycle_id, dtype="int16", scale=SCALE, nodata=NODATA,
        first_lat=north - edge - top * step,
        first_lon=(west + edge + left * step + 180) % 360 - 180,
        dlat=step, dlon=step)


def main():
    client = CTAMClient.from_environment()
    client.register_ui(DESCRIPTION)
    now, before = (
        datetime.fromisoformat(client.file(f"{PRODUCT}:{role}")["analysis_time"])
        for role in ("current", "previous"))
    if now - before <= MAX_GAP:
        current, north, west, spacing = read_field(client.content(PRODUCT + ":current"))
        previous = read_field(client.content(PRODUCT + ":previous"))[0]
        client.register_grid("change", change_grid(
            current, previous, north=north, west=west, spacing=spacing,
            cycle_id=client.cycle()["cycle_id"]))
    client.commit_transaction()


if __name__ == "__main__":
    main()
