"""Host checks for a module's display description.

The SDK rules need only the document. Core also holds the manifest, so it is the
only place that can tell whether the description points at outputs the module
really declared.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .manifest import ModuleManifest
from .sdk.ui_description import UI_ROUTE_ID, ui_description_problems


def _writes_own_cell_data(manifest: ModuleManifest) -> bool:
    own = f"/features/*/modules/{manifest.name}"
    return any(
        grant.resource == "stormcells.current"
        and (grant.json_pointer == own or grant.json_pointer.startswith(own + "/"))
        for grant in manifest.writes)


def description_problems(manifest: ModuleManifest, description: Any) -> list[str]:
    """Every rule ``description`` breaks for the module that ``manifest`` declares.

    Messages name locations and rules only, never submitted values, because the
    host log must not carry module payloads.
    """
    problems = ui_description_problems(description)
    if not isinstance(description, Mapping):
        return problems
    if "cell" in description and not _writes_own_cell_data(manifest):
        problems.append(
            f"{UI_ROUTE_ID}.cell needs a [[writes]] grant for the module's own modules.<Name>")
    layers = description.get("layers")
    routes = {route.route_id for route in manifest.public_routes}
    grids = {grid.grid_id for grid in manifest.grids}
    for index, layer in enumerate(layers if isinstance(layers, (list, tuple)) else ()):
        if not isinstance(layer, Mapping):
            continue
        where = f"{UI_ROUTE_ID}.layers[{index}]"
        route = layer.get("route")
        if layer.get("kind") == "geojson" and isinstance(route, str) and route not in routes:
            problems.append(f"{where}.route is not declared in [[public_routes]]")
        grid = layer.get("grid")
        if layer.get("kind") == "grid" and isinstance(grid, str) and grid not in grids:
            problems.append(f"{where}.grid is not declared in [[grids]]")
    return problems
