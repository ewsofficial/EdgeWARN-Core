# Developing a CTAM module

Start from [`examples/ctam_module`](../../examples/ctam_module). Copy it to an
operator-owned directory outside this repository, rename the directory and the
manifest `id`, then declare every required input and output in `module.toml`.
The SDK client is `EdgeWARN.ctam.sdk.CTAMClient`; it uses only Python's standard
library and the documented HTTP API.

Modules are trusted executable code. Installing one grants it the EdgeWARN
service account's OS permissions; the loopback API restricts the supported data
contract but is not a container or sandbox.

Use a module-owned virtual environment when dependencies differ from EdgeWARN:
set the manifest entrypoint to that environment's Python executable followed by
the module program. The entrypoint is an argument vector, never a shell command.
Keep lockfiles and dependencies beside the module, not in EdgeWARN-Core.

At runtime a module receives `CTAM_API_URL`, `CTAM_API_TOKEN`, `CTAM_CYCLE_ID`,
and `CTAM_MODULE_ID`. Authenticate every request with the bearer token, read
only declared selectors, stage owned JSON patches, and call
`/transaction/commit` only after all intended changes are staged. Do not write
stormcells, histories, indexes, or alerts directly.

For every `[[public_routes]]` declaration, stage or replace its JSON value with
`client.register_route(route_id, payload)` before committing. Registration is a
transactional `PUT`: repeating it replaces that route's staged value, and a
failed, abandoned, timed-out, or uncommitted run publishes none of it.

## Describing output for display

A module that wants clients to draw its output declares a public route with the
id `ui` and publishes one JSON description there every cycle. Clients decide how
to draw it; a module never ships code, HTML or styles.

```python
client.register_ui({
    "schema": 1,
    "title": "HailNet",
    "hint": "Model hail probability.",
    "cell": {"metrics": [
        {"path": ["prob"], "label": "Severe hail", "units": "%",
         "range": [0, 100], "tone": "hail"},
    ]},
    "layers": [
        {"id": "tracks", "kind": "geojson", "route": "tracks",
         "label": "Hail tracks", "tone": "hail"},
    ],
})
```

[`ui-description.schema.json`](schema/ui-description.schema.json) lists every
field, limit and rule. The points that are easy to miss:

- `path` starts inside the module's own data: `["prob"]` means
  `modules.HailNet.prob`. The module needs a `[[writes]]` grant for
  `/features/*/modules/HailNet`.
- A metric value is a finite number. For a missing value, omit the key or write
  `null`. Never write a sentinel such as `-999`.
- Everything under `modules.<Name>` is public. Do not write private or debug data.
- Do not use `cells.history` patches to build a graph. Core copies each finished
  cell, module output included, into its history. `PATCH
  /cells/{cell_id}/entries/{timestamp}` currently answers 404 in every cycle.
- Layer ids are public once released, because saved links use them.

`register_ui()` checks the description first. If it is invalid, or Core refuses
it, the SDK logs the reason through the `EdgeWARN.ctam.sdk.client` logger,
returns `None`, and the module can still commit its cell data. By default that
message goes to the module's stderr, which Core captures but does not log. Core
repeats the check at upload, adds the checks that need the manifest, and logs a
warning. A later release will answer 400.

If a run fails, Core keeps the last committed description, also when the module's
version has changed. `meta.moduleVersion` names the version that produced it.

### Grid layers

A `grid` layer names a `[[grids]]` entry of the same manifest and needs `units`,
which may be empty text. Name a website colormap with `{"ref": "..."}`, or give
inline `thresholds` for a scale the website does not have. Use `nearest`
resampling for categories. [grids.md](grids.md) explains how to publish the grid.

### GeoJSON layers

A `geojson` layer draws an ordinary public route, so it needs no extra Core
support:

- The route holds a bare `FeatureCollection` in longitude, latitude order. A
  `MultiPolygon` uses all 8 JSON levels Core allows, so any wrapper is rejected.
- Use `Point`, `LineString`, `Polygon` and their `Multi` forms.
  `GeometryCollection` is not supported.
- In a quiet cycle, publish an empty `features` list. Otherwise the last cycle's
  shapes stay up.
- Only the latest cycle is kept. Clients compare `meta.cycleId` with the frame on
  screen and hide the layer when they differ.

See [module-manifest.md](module-manifest.md) for declarations and
[internal-api.md](internal-api.md) plus the [OpenAPI contract](openapi/ctam-internal-v1.json)
for the wire format.
