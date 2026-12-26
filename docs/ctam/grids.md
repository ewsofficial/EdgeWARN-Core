# CTAM grids

A module can publish regular latitude/longitude grids, one file per scan. Clients
match them to the timeline and draw them from the module's
[display description](module-development.md#describing-output-for-display).
Projected grids are not supported. [`examples/ctam_grid_module`](../../examples/ctam_grid_module)
is a complete module.

## Publish a grid

1. Declare it in `module.toml`. A module may declare up to 4 grids:

   ```toml
   [[grids]]
   id = "prob"
   description = "Hail probability grid"
   ```

2. Encode one scan. `values` holds the stored integers, row 0 northernmost:

   ```python
   from EdgeWARN.ctam.sdk import CTAMClient, encode_grid

   client = CTAMClient.from_environment()
   payload = encode_grid(
       values, cycle_id=client.cycle()["cycle_id"], dtype="uint8", nodata=255,
       first_lat=54.995, first_lon=-129.995, dlat=0.01, dlon=0.01)
   ```

3. Upload it with `client.register_grid("prob", payload)`, then commit.

The rules a module must follow:

- Publish every scan. When there is nothing to show, pass `values` without rows:
  the file is then the header alone. It tells clients "nothing here", which
  differs from "the module did not run".
- Send only the area that holds data.
- Do not cross 180° longitude.
- `GET /cycle` lists `publish_grids` in `allowed_operations` when Core accepts
  grids. `register_grid()` checks this, and skips the grid on an older Core.

`register_grid()` runs the same checks as Core. If the file is invalid or Core
refuses it, the SDK logs the reason and returns `None`, and the module can still
commit its other data.

## File format: `EWGRIDv1`

An 80-byte uncompressed header, then one gzip stream of values. All numbers are
little-endian. Rows run north to south, columns run west to east.

| Offset | Type | Field | Meaning |
| ---: | --- | --- | --- |
| 0 | 8 bytes | `magic` | ASCII `EWGRIDv1` |
| 8 | uint64 | `valid_unix_ms` | Scan time; must equal the cycle time |
| 16 | uint8 | `dtype` | 1 = `uint8`, 2 = `int16` |
| 17 | uint8 | `flags` | Bit 0 set: `nodata` is used. Other bits are 0 |
| 18 | uint16 | `reserved` | 0 |
| 20 | int32 | `nodata` | Stored value that means no data |
| 24 | float64 | `scale` | Finite and not 0 |
| 32 | float64 | `offset` | Finite |
| 40 | float64 | `first_lat` | Centre of the north-west cell |
| 48 | float64 | `first_lon` | Centre of the north-west cell, −180 to 180 |
| 56 | float64 | `dlat` | Row spacing in degrees, above 0 |
| 64 | float64 | `dlon` | Column spacing in degrees, above 0 |
| 72 | uint32 | `rows` | 0 for an empty grid |
| 76 | uint32 | `cols` | 0 for an empty grid |

The displayed value is `stored * scale + offset`. In Python the header is
`struct.Struct("<8sQBBHi6d2I")`. A changed layout gets a new magic.

`tests/fixtures/serialization/ewgrid/` holds one file per feature and an
`expected.json` with the values that every decoder must produce.

## Checks at upload

Core answers 400 `invalid_grid` unless all of these hold:

- Every header field follows the table, also in an empty grid. `rows` and `cols`
  are both 0 or both above 0.
- `valid_unix_ms` is the time of this cycle.
- All cell centres lie between −90 and 90 latitude and −180 and 180 longitude.
- The values are exactly one valid gzip stream that inflates to
  `rows × cols × value size`, with nothing after it. Core stops inflating as soon
  as the output passes that size.

An undeclared grid id answers 403 `grid_not_declared`. A file above 8 MiB, values
above 32 MiB uncompressed, or more than 16 MiB of files per module and cycle
answer 413 `request_too_large`. [internal-api-limits.md](internal-api-limits.md#grids)
explains the numbers.

## Storage and expiry

Files are written to
`data/ctam/public/grids/<module id>/<grid id>/<YYYYMMDD-HHMMSS>.bin.gz` after the
cycle's JSON is in place. A failed grid write logs a warning and never fails the
cycle.

`index.json` beside the files is rebuilt from the files on disk in every cycle. It
is also how the public API learns that a grid is declared: a declared grid without
files has an empty index, and an unknown grid has none. `registry.json` does not
list grids, because the API rejects unknown registry keys.

Grids expire with the storm snapshots
(`detection.stormcell_cleanup_max_age_minutes`, 360 by default). Historical runs
keep them. When a grid is no longer declared, its index goes at once, the API
answers 404, and its files age out.

At the limits, one module keeps up to about 2.8 GiB on disk (16 MiB × 180 scans in
360 minutes), and 8 modules up to about 23 GiB.

## Public API

- `GET /api/v3/modules/{moduleId}/grids/{gridId}` lists the scan times, newest first.
- `GET /api/v3/modules/{moduleId}/grids/{gridId}/{timestamp}` returns the file as
  `application/octet-stream`.

A module that declares grids but no public route works, but `/api/v3/modules` does
not list it, so clients cannot find it. Declare a `ui` route as well.

## StormProb

The built-in StormProb publishes its swept probability field on this path too, as
module `stormprob`, grid `swept-probability`. Values are member counts with a scale
of 5, so the displayed value is a percentage. `/api/v3/stormprob-fields` serves the
same plane in its older format and keeps working.

StormProb has no manifest, so `/api/v3/modules` does not list it and it has no `ui`
description.
