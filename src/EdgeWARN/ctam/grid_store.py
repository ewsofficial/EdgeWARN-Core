"""Published grid files: ``data/ctam/public/grids/<module>/<grid>/``.

Each scan is one ``<YYYYMMDD-HHMMSS>.bin.gz`` file. ``index.json`` lists the scans
and also tells the API that the grid is declared, because ``registry.json`` has a
closed set of keys. A declared grid therefore always has an index, and a grid
that is no longer declared has none and answers 404 while its files age out.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path

from util.atomic import atomic_write_bytes, atomic_write_json

from .manifest import MODULE_ID_PATTERN
from .sdk.grid import GRID_ID_PATTERN

GridKey = tuple[str, str]
INDEX_NAME = "index.json"
_FILE_SUFFIX = ".bin.gz"
_FILE_PATTERN = re.compile(r"^[0-9]{8}-[0-9]{6}\.bin\.gz\Z")


def _published_directories(root: Path) -> dict[GridKey, Path]:
    """Grid directories on disk. Anything this module did not name is ignored."""
    def children(parent: Path, pattern: str) -> list[Path]:
        if not parent.is_dir():
            return []
        return [child for child in parent.iterdir()
                if re.search(pattern, child.name) and child.is_dir() and not child.is_symlink()]

    return {
        (module.name, grid.name): grid
        for module in children(root, MODULE_ID_PATTERN)
        for grid in children(module, GRID_ID_PATTERN)
    }


def _refresh(directory: Path, *, declared: bool, cutoff: float | None) -> None:
    """Rewrite one grid's index from its files, then delete the expired ones."""
    current, expired = [], []
    if directory.is_dir():
        for path in directory.iterdir():
            if not _FILE_PATTERN.search(path.name) or path.is_symlink():
                continue
            is_expired = cutoff is not None and path.stat().st_mtime < cutoff
            (expired if is_expired else current).append(path)
    index = directory / INDEX_NAME
    # The index drops a file before the file goes, so it never lists a missing grid.
    if declared:
        atomic_write_json(index, {
            "timestamps": sorted(path.name.removesuffix(_FILE_SUFFIX) for path in current),
            "lastUpdated": datetime.now(timezone.utc).isoformat(),
        }, indent=2)
    else:
        index.unlink(missing_ok=True)
    for path in expired:
        path.unlink(missing_ok=True)
    if not declared and not any(directory.iterdir()):
        directory.rmdir()


def publish_grids(
    root: Path, cycle_id: str, grids: Mapping[GridKey, bytes], *,
    declared: Iterable[GridKey] | None, max_age_minutes: float | None,
    warn: Callable[[str], None],
) -> None:
    """Write one cycle's grids and bring every index up to date.

    ``declared=None`` means this cycle did not learn which grids are declared, so
    every grid keeps its current state. ``max_age_minutes=None`` keeps all files.
    A failure is reported through ``warn`` and never raised: a grid must not fail
    the cycle, and one module's grid must not affect another's.
    """
    for (module_id, grid_id), payload in grids.items():
        try:
            atomic_write_bytes(root / module_id / grid_id / f"{cycle_id}{_FILE_SUFFIX}", payload)
        except Exception as exc:
            warn(f"Failed to publish grid {module_id}/{grid_id}: {exc}")
    try:
        directories = _published_directories(root)
    except OSError as exc:
        warn(f"Failed to list published grids: {exc}")
        return
    if declared is None:
        wanted = {key for key, path in directories.items() if (path / INDEX_NAME).is_file()}
        wanted.update(grids)
    else:
        wanted = set(declared)
    cutoff = (None if max_age_minutes is None
              else datetime.now(timezone.utc).timestamp() - max_age_minutes * 60)
    for key in sorted(wanted | set(directories)):
        try:
            _refresh(root / key[0] / key[1], declared=key in wanted, cutoff=cutoff)
        except Exception as exc:
            warn(f"Failed to update the index of grid {'/'.join(key)}: {exc}")
