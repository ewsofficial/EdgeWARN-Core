"""The ``EWGRIDv1`` grid file: encoder and checks.

A file is an 80-byte little-endian header followed by one gzip stream of
row-major values. Rows run north to south and columns west to east; the header
gives the centre of the north-west cell. ``displayed = stored * scale + offset``.
A quiet scan is the header alone, with zero rows and columns.

Standard library only, like the rest of the SDK. Core runs the same checks at
upload, so a file that passes here is one Core accepts.
"""

from __future__ import annotations

import math
import re
import struct
import sys
import zlib
from array import array
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any, NamedTuple

GRID_MAGIC = b"EWGRIDv1"
GRID_HEADER = struct.Struct("<8sQBBHi6d2I")
GRID_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}\Z"
FLAG_NODATA = 0x1

# docs/ctam/internal-api-limits.md is the decision record for these three.
MAX_GRID_VALUE_BYTES = 33_554_432
MAX_GRID_FILE_BYTES = 8_388_608
MAX_GRID_TOTAL_BYTES = 16_777_216

_GZIP = 31  # zlib window bits for exactly one gzip member
_CHUNK = 65_536
_INFLATE_CHUNK = 1_048_576


class _DataType(NamedTuple):
    code: int
    size: int
    typecode: str
    low: int
    high: int


_DATA_TYPES = {
    "uint8": _DataType(1, 1, "B", 0, 255),
    "int16": _DataType(2, 2, "h", -32_768, 32_767),
}
_VALUE_SIZES = {dtype.code: dtype.size for dtype in _DATA_TYPES.values()}


class GridError(ValueError):
    """A grid file breaks the format. ``limit`` is set when it is too large."""

    def __init__(self, message: str, *, limit: int | None = None) -> None:
        super().__init__(message)
        self.limit = limit


class GridHeader(NamedTuple):
    magic: bytes
    valid_unix_ms: int
    dtype: int
    flags: int
    reserved: int
    nodata: int
    scale: float
    offset: float
    first_lat: float
    first_lon: float
    dlat: float
    dlon: float
    rows: int
    cols: int


def cycle_unix_ms(cycle_id: str) -> int:
    """Scan time of a ``YYYYMMDD-HHMMSS`` cycle id, as the header stores it."""
    if not isinstance(cycle_id, str) or re.fullmatch(r"[0-9]{8}-[0-9]{6}", cycle_id) is None:
        raise GridError("cycle id must look like 20260805-120000")
    moment = datetime.strptime(cycle_id, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
    return int(moment.timestamp()) * 1000


def read_grid_header(payload: bytes) -> GridHeader:
    """Decode the header and check every field that needs no outside knowledge."""
    if len(payload) < GRID_HEADER.size:
        raise GridError(f"file is shorter than its {GRID_HEADER.size}-byte header")
    header = GridHeader(*GRID_HEADER.unpack_from(payload))
    if header.magic != GRID_MAGIC:
        raise GridError("file does not start with EWGRIDv1")
    if header.dtype not in _VALUE_SIZES:
        raise GridError("dtype must be 1 (uint8) or 2 (int16)")
    if header.flags & ~FLAG_NODATA or header.reserved:
        raise GridError("unused flag bits and the reserved field must be 0")
    if not math.isfinite(header.scale) or header.scale == 0 or not math.isfinite(header.offset):
        raise GridError("scale must be finite and not 0, and offset must be finite")
    if not all(map(math.isfinite, header[8:12])) or header.dlat <= 0 or header.dlon <= 0:
        raise GridError("coordinates must be finite, with dlat and dlon above 0")
    if (header.rows == 0) != (header.cols == 0):
        raise GridError("rows and cols must both be 0 for an empty grid")
    # The last centre may miss a boundary by rounding error alone.
    last_lat = header.first_lat - max(header.rows - 1, 0) * header.dlat
    last_lon = header.first_lon + max(header.cols - 1, 0) * header.dlon
    if header.first_lat > 90 or last_lat < -90 - header.dlat * 1e-6:
        raise GridError("rows must lie between 90 and -90 degrees latitude")
    if header.first_lon < -180 or last_lon > 180 + header.dlon * 1e-6:
        raise GridError("columns must lie between -180 and 180 degrees longitude")
    if header.rows * header.cols * _VALUE_SIZES[header.dtype] > MAX_GRID_VALUE_BYTES:
        raise GridError(
            f"values exceed {MAX_GRID_VALUE_BYTES} bytes uncompressed; "
            "crop or coarsen the grid", limit=MAX_GRID_VALUE_BYTES)
    return header


def check_grid(payload: bytes, *, valid_unix_ms: int) -> GridHeader:
    """Check a whole file for one scan, or raise :class:`GridError`.

    The body is inflated in pieces and dropped, and inflation stops as soon as it
    passes the size the header declares, so a small file cannot exhaust memory.
    """
    if len(payload) > MAX_GRID_FILE_BYTES:
        raise GridError(
            f"file exceeds {MAX_GRID_FILE_BYTES} bytes", limit=MAX_GRID_FILE_BYTES)
    header = read_grid_header(payload)
    if header.valid_unix_ms != valid_unix_ms:
        raise GridError("valid_unix_ms must equal the time of this cycle")
    if not header.rows:
        if len(payload) != GRID_HEADER.size:
            raise GridError("an empty grid must be the header alone")
        return header
    _check_body(memoryview(payload)[GRID_HEADER.size:],
                header.rows * header.cols * _VALUE_SIZES[header.dtype])
    return header


def _check_body(body: memoryview, expected: int) -> None:
    inflater = zlib.decompressobj(_GZIP)
    inflated = position = 0
    pending = b""
    try:
        while not inflater.eof:
            if not pending:
                if position >= len(body):
                    raise GridError("values end before the gzip stream does")
                pending = bytes(body[position:position + _CHUNK])
                position += len(pending)
            while pending and not inflater.eof:
                inflated += len(inflater.decompress(pending, _INFLATE_CHUNK))
                pending = inflater.unconsumed_tail
                if inflated > expected:
                    raise GridError("values inflate to more than rows x cols")
    except zlib.error:
        raise GridError("values are not one valid gzip stream") from None
    if inflated != expected:
        raise GridError("values inflate to less than rows x cols")
    if inflater.unused_data or position < len(body):
        raise GridError("file has trailing bytes after the gzip stream")


def _packed(values: Any, dtype: _DataType) -> tuple[int, int, bytes]:
    """``(rows, cols, little-endian bytes)`` for a 2-D buffer or nested rows."""
    try:
        view = memoryview(values)
    except TypeError:
        return _packed_rows(values, dtype)
    if view.ndim != 2 or view.format.lstrip("@=") != dtype.typecode:
        raise GridError("values must be a 2-D array whose type matches dtype")
    if 0 in view.shape:
        return 0, 0, b""
    # tobytes() is always row-major, so a cropped slice needs no copy first.
    return (*view.shape, _little_endian(array(dtype.typecode, view.tobytes())))


def _packed_rows(values: Sequence[Sequence[int]], dtype: _DataType) -> tuple[int, int, bytes]:
    rows = [list(row) for row in values]
    if not rows or not rows[0]:
        if any(rows):
            raise GridError("every row must have the same length")
        return 0, 0, b""
    if any(len(row) != len(rows[0]) for row in rows):
        raise GridError("every row must have the same length")
    packed = array(dtype.typecode)
    try:
        for row in rows:
            packed.extend(row)
    except (OverflowError, TypeError):
        raise GridError("values must be integers that fit dtype") from None
    return len(rows), len(rows[0]), _little_endian(packed)


def _little_endian(values: array) -> bytes:
    if sys.byteorder == "big":
        values.byteswap()
    return values.tobytes()


def encode_grid(
    values: Any, *, cycle_id: str, first_lat: float, first_lon: float,
    dlat: float, dlon: float, dtype: str = "uint8", scale: float = 1.0,
    offset: float = 0.0, nodata: int | None = None,
) -> bytes:
    """Encode one scan's stored integer values as an ``EWGRIDv1`` file.

    ``values`` is a 2-D NumPy array (or other 2-D buffer) whose type is ``dtype``,
    or a list of equal-length rows of integers. Row 0 is the northernmost.
    ``values`` with no rows encode a quiet scan, which a module must publish too:
    it says "nothing here" rather than "the module did not run".
    """
    if dtype not in _DATA_TYPES:
        raise GridError(f"dtype must be one of {', '.join(_DATA_TYPES)}")
    data_type = _DATA_TYPES[dtype]
    if nodata is not None and not data_type.low <= nodata <= data_type.high:
        raise GridError("nodata must be a value that dtype can store")
    rows, cols, raw = _packed(values, data_type)
    try:
        header = GRID_HEADER.pack(
            GRID_MAGIC, cycle_unix_ms(cycle_id), data_type.code,
            0 if nodata is None else FLAG_NODATA, 0, nodata or 0,
            scale, offset, first_lat, first_lon, dlat, dlon, rows, cols)
    except struct.error as error:
        raise GridError(f"header fields must be numbers: {error}") from None
    read_grid_header(header)
    if not rows:
        return header
    # zlib writes a gzip header without a timestamp, so equal grids are equal files.
    compressor = zlib.compressobj(6, zlib.DEFLATED, _GZIP)
    payload = b"".join((header, compressor.compress(raw), compressor.flush()))
    if len(payload) > MAX_GRID_FILE_BYTES:
        raise GridError(
            f"file exceeds {MAX_GRID_FILE_BYTES} bytes; crop or coarsen the grid",
            limit=MAX_GRID_FILE_BYTES)
    return payload
